from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import json
from unittest.mock import patch

import numpy as np
import pytest

from app.core.config import settings
from app.services import fraud_ml_service, fraud_prediction_service
from app.services.fraud_ml_service import (
    FraudMLTrainingResult,
    FraudModelArtifactError,
    PersistedFraudModel,
    feature_matrix_from_rows,
    flatten_fraud_feature_output,
    load_trusted_fraud_model,
    persist_trained_fraud_model,
    train_and_evaluate_synthetic_fraud_model,
)
from app.services.fraud_prediction_service import (
    FraudPredictionFeatureError,
    clear_fraud_prediction_model_cache,
    predict_transaction_fraud,
)


_CURRENCIES = ("INR", "USD")


@pytest.fixture(scope="module")
def trained_result():
    result = train_and_evaluate_synthetic_fraud_model()
    assert isinstance(result, FraudMLTrainingResult)
    return result


@pytest.fixture
def artifact_root(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "FRAUD_MODEL_ARTIFACT_DIR", tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def clear_prediction_cache():
    clear_fraud_prediction_model_cache()
    yield
    clear_fraud_prediction_model_cache()


@pytest.fixture
def persisted_artifact(artifact_root, trained_result):
    return persist_trained_fraud_model(trained_result)


def _entity_features():
    return {
        "transaction_windows": {
            window: {
                "transaction_count": 0,
                "amount_by_currency": {
                    "INR": Decimal("0"),
                    "USD": Decimal("0"),
                },
            }
            for window in ("5m", "1h", "24h")
        },
        "historical_amount_deviation": {
            "sample_count": 0,
            "historical_mean": None,
            "signed_deviation": None,
            "absolute_deviation": None,
            "standard_deviation": None,
            "z_score": None,
        },
        "recent_failed_provider_attempt_count": 0,
        "recent_retry_count": 0,
        "attempt_count_5m": 0,
        "refund_history": {
            "prior_payment_count": 0,
            "prior_refund_count": 0,
            "refunds_per_payment": Decimal("0"),
            "successful_refund_amount_ratio_by_currency": {},
        },
    }


def _feature_output():
    return {
        "transaction_id": 917,
        "reference_timestamp": datetime(2026, 12, 2, 12, 0),
        "currency": "INR",
        "customer": _entity_features(),
        "merchant": _entity_features(),
        "customer_distinct_payment_method_count": 1,
        "transaction_attempt_count_5m": 0,
    }


def _artifact_version_directory(root):
    return root / fraud_ml_service.MODEL_NAME / fraud_ml_service.MODEL_VERSION


def test_saves_and_loads_trained_model_with_validated_metadata(
    artifact_root,
    trained_result,
):
    artifact_directory = persist_trained_fraud_model(trained_result)
    loaded = load_trusted_fraud_model(trained_result.metadata.model_version)

    assert artifact_directory == _artifact_version_directory(artifact_root)
    assert set(path.name for path in artifact_directory.iterdir()) == {
        "model.joblib",
        "metadata.json",
    }
    assert loaded.metadata.model_name == trained_result.metadata.model_name
    assert loaded.metadata.model_version == trained_result.metadata.model_version
    assert loaded.metadata.training_timestamp == (
        trained_result.metadata.training_timestamp
    )
    assert loaded.metadata.dataset_generator_version == (
        trained_result.metadata.dataset_generator_version
    )
    assert loaded.metadata.feature_columns == (
        trained_result.metadata.feature_columns
    )
    assert loaded.metadata.classification_threshold == (
        trained_result.metadata.classification_threshold
    )
    assert "synthetic labels only" in (
        loaded.metadata.synthetic_data_disclaimer
    )


def test_prediction_matches_before_and_after_persistence(
    artifact_root,
    trained_result,
):
    features = _feature_output()
    columns = trained_result.metadata.feature_columns
    row = flatten_fraud_feature_output(features, columns, _CURRENCIES)
    matrix = feature_matrix_from_rows([row], columns)
    expected_probability = float(
        trained_result.model.predict_proba(matrix)[0, 1]
    )

    persist_trained_fraud_model(trained_result)
    prediction = predict_transaction_fraud(
        features,
        trained_result.metadata.model_version,
    )

    assert prediction["fraud_probability"] == pytest.approx(
        expected_probability
    )


def test_prediction_output_uses_stored_threshold_and_disclaimer(
    artifact_root,
    persisted_artifact,
):
    prediction = predict_transaction_fraud(_feature_output(), "1.0.0")
    loaded = load_trusted_fraud_model("1.0.0")

    assert prediction["predicted_class"] == int(
        prediction["fraud_probability"]
        >= loaded.metadata.classification_threshold
    )
    assert prediction["risk_category"] in {
        "LOW",
        "MEDIUM",
        "HIGH",
        "CRITICAL",
    }
    assert prediction["model_name"] == loaded.metadata.model_name
    assert prediction["model_version"] == loaded.metadata.model_version
    assert prediction["prediction_timestamp"].tzinfo == timezone.utc
    assert prediction["is_synthetic_demonstration"] is True
    assert prediction["probability_is_calibrated"] is False
    assert "not a calibrated real-world fraud probability" in (
        prediction["disclaimer"]
    )


def test_model_loading_is_cached_by_version_and_explicitly_invalidated(
    artifact_root,
    persisted_artifact,
    monkeypatch,
):
    loader = fraud_prediction_service.load_trusted_fraud_model
    loaded_versions = []

    def counting_loader(model_version):
        loaded_versions.append(model_version)
        return loader(model_version)

    monkeypatch.setattr(
        fraud_prediction_service,
        "load_trusted_fraud_model",
        counting_loader,
    )
    predict_transaction_fraud(_feature_output(), "1.0.0")
    predict_transaction_fraud(_feature_output(), "1.0.0")

    assert loaded_versions == ["1.0.0"]

    clear_fraud_prediction_model_cache()
    predict_transaction_fraud(_feature_output(), "1.0.0")
    assert loaded_versions == ["1.0.0", "1.0.0"]


@pytest.mark.parametrize(
    ("probability", "expected_class"),
    [(0.69, 0), (0.70, 1)],
)
def test_classification_uses_stored_threshold(
    trained_result,
    monkeypatch,
    probability,
    expected_class,
):
    class FixedProbabilityModel:
        def predict_proba(self, matrix):
            assert matrix.shape == (1, len(trained_result.metadata.feature_columns))
            return np.array([[1 - probability, probability]])

    metadata = fraud_ml_service.PersistedFraudModelMetadata(
        model_name=trained_result.metadata.model_name,
        model_version=trained_result.metadata.model_version,
        training_timestamp=trained_result.metadata.training_timestamp,
        dataset_generator_version=(
            trained_result.metadata.dataset_generator_version
        ),
        dataset_seed=trained_result.metadata.dataset_seed,
        feature_columns=trained_result.metadata.feature_columns,
        currency_codes=_CURRENCIES,
        classification_threshold=0.70,
        synthetic_data_disclaimer=(
            fraud_ml_service.SYNTHETIC_DATA_DISCLAIMER
        ),
    )
    loaded = PersistedFraudModel(
        model=FixedProbabilityModel(),
        metadata=metadata,
    )
    monkeypatch.setattr(
        fraud_prediction_service,
        "load_trusted_fraud_model",
        lambda model_version: loaded,
    )

    prediction = predict_transaction_fraud(_feature_output(), "1.0.0")

    assert prediction["predicted_class"] == expected_class


@pytest.mark.parametrize(
    ("mutation", "message"),
    [
        (lambda features: features.pop("customer_distinct_payment_method_count"),
         "feature output schema mismatch"),
        (lambda features: features.update({"extra_feature": 1}),
         "feature output schema mismatch"),
        (lambda features: features["customer"].pop("attempt_count_5m"),
         "customer schema mismatch"),
        (lambda features: features["merchant"]["refund_history"].update(
             {"unexpected_feature": 1}
         ),
         "merchant.refund_history schema mismatch"),
        (lambda features: features.update({"currency": "EUR"}),
         "not in the model schema"),
    ],
)
def test_missing_extra_or_incompatible_feature_output_is_rejected(
    artifact_root,
    persisted_artifact,
    mutation,
    message,
):
    features = _feature_output()
    mutation(features)

    with pytest.raises(FraudPredictionFeatureError, match=message):
        predict_transaction_fraud(features, "1.0.0")


def test_unknown_or_path_like_model_versions_are_rejected(artifact_root):
    with pytest.raises(FraudModelArtifactError, match="Unknown fraud model"):
        load_trusted_fraud_model("9.9.9")
    with pytest.raises(FraudModelArtifactError, match="semantic version"):
        load_trusted_fraud_model("../1.0.0")


def test_metadata_and_feature_schema_must_match_estimator(
    artifact_root,
    persisted_artifact,
):
    sidecar_path = persisted_artifact / "metadata.json"
    sidecar = json.loads(sidecar_path.read_text(encoding="utf-8"))
    sidecar["classification_threshold"] = 1.5
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")

    with pytest.raises(
        FraudModelArtifactError,
        match="Classification threshold",
    ):
        load_trusted_fraud_model("1.0.0")

    sidecar["classification_threshold"] = 0.5
    sidecar["feature_schema"]["columns"].pop()
    sidecar_path.write_text(json.dumps(sidecar), encoding="utf-8")
    with pytest.raises(
        FraudModelArtifactError,
        match="feature count does not match metadata",
    ):
        load_trusted_fraud_model("1.0.0")


def test_incomplete_or_corrupt_artifacts_fail_clearly(
    artifact_root,
    trained_result,
):
    version_directory = _artifact_version_directory(artifact_root)
    version_directory.mkdir(parents=True)
    (version_directory / "metadata.json").write_text("{}", encoding="utf-8")

    with pytest.raises(FraudModelArtifactError, match="incomplete"):
        load_trusted_fraud_model("1.0.0")

    (version_directory / "model.joblib").write_bytes(b"not-a-joblib-model")
    with pytest.raises(
        FraudModelArtifactError,
        match="missing or unexpected fields",
    ):
        load_trusted_fraud_model("1.0.0")


def test_model_artifact_checksum_detects_corruption(
    artifact_root,
    persisted_artifact,
):
    model_path = persisted_artifact / "model.joblib"
    model_path.write_bytes(model_path.read_bytes() + b"corruption")

    with pytest.raises(FraudModelArtifactError, match="checksum"):
        load_trusted_fraud_model("1.0.0")


def test_failed_staging_write_does_not_publish_partial_artifact(
    artifact_root,
    trained_result,
):
    model_directory = artifact_root / fraud_ml_service.MODEL_NAME
    with patch.object(
        fraud_ml_service.joblib,
        "dump",
        side_effect=OSError("simulated write failure"),
    ):
        with pytest.raises(OSError, match="simulated write failure"):
            persist_trained_fraud_model(trained_result)

    assert model_directory.exists()
    assert list(model_directory.iterdir()) == []


def test_prediction_does_not_retrain_or_mutate_feature_data(
    artifact_root,
    persisted_artifact,
    monkeypatch,
):
    features = _feature_output()
    original_features = deepcopy(features)

    def fail_if_called(*args, **kwargs):
        raise AssertionError("prediction must not retrain")

    monkeypatch.setattr(
        fraud_ml_service,
        "train_and_evaluate_synthetic_fraud_model",
        fail_if_called,
    )
    prediction = predict_transaction_fraud(features, "1.0.0")

    assert prediction["fraud_probability"] >= 0
    assert features == original_features


def test_artifact_writes_are_confined_to_configured_project_directory(
    artifact_root,
    trained_result,
):
    artifact_directory = persist_trained_fraud_model(trained_result)
    resolved_root = artifact_root.resolve()

    assert artifact_directory.resolve().is_relative_to(resolved_root)
    assert all(
        path.resolve().is_relative_to(resolved_root)
        for path in artifact_directory.iterdir()
    )
    assert not (artifact_root.parent / "model.joblib").exists()
