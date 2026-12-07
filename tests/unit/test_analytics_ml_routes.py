from copy import deepcopy
from datetime import datetime
from decimal import Decimal
import json
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app.api.routes import analytics as analytics_routes
from app.main import app
from app.core.config import settings
from app.services import fraud_ml_service
from app.services.fraud_ml_service import (
    FraudMLTrainingResult,
    persist_trained_fraud_model,
    train_and_evaluate_synthetic_fraud_model,
)
from app.services.fraud_prediction_service import (
    clear_fraud_prediction_model_cache,
)


_CREATED_AT = datetime(2026, 12, 2, 14, 30)


@pytest.fixture(scope="module")
def trained_model():
    result = train_and_evaluate_synthetic_fraud_model()
    assert isinstance(result, FraudMLTrainingResult)
    return result


@pytest.fixture
def artifact_root(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "FRAUD_MODEL_ARTIFACT_DIR", tmp_path)
    return tmp_path


@pytest.fixture(autouse=True)
def clear_model_cache():
    clear_fraud_prediction_model_cache()
    yield
    clear_fraud_prediction_model_cache()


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
        "reference_timestamp": _CREATED_AT,
        "currency": "INR",
        "customer": _entity_features(),
        "merchant": _entity_features(),
        "customer_distinct_payment_method_count": 1,
        "transaction_attempt_count_5m": 0,
    }


def _db_with_transaction(transaction):
    db = Mock()
    db.execute.return_value.scalar_one_or_none.return_value = transaction
    return db


def _artifact_directory(root, version="1.0.0"):
    return root / fraud_ml_service.MODEL_NAME / version


def test_prediction_route_is_get_only_and_existing_analytics_paths_remain():
    paths = app.openapi()["paths"]
    existing_paths = {
        "/analytics/overview",
        "/analytics/payments",
        "/analytics/refunds",
        "/analytics/settlements",
        "/analytics/reconciliation",
        "/analytics/ledger",
    }
    prediction_path = "/analytics/fraud/predictions/{transaction_id}"

    assert existing_paths <= set(paths)
    assert prediction_path in paths
    assert set(paths[prediction_path]) == {"get"}
    parameters = {
        parameter["name"]: parameter
        for parameter in paths[prediction_path]["get"]["parameters"]
    }
    assert parameters["transaction_id"]["in"] == "path"
    assert parameters["model_version"]["in"] == "query"
    assert parameters["model_version"]["required"] is True


def test_prediction_route_uses_persisted_model_and_transaction_timestamp(
    artifact_root,
    trained_model,
    monkeypatch,
):
    persist_trained_fraud_model(trained_model)
    payment = SimpleNamespace(
        transaction_id=917,
        created_at=_CREATED_AT,
    )
    db = _db_with_transaction(payment)
    features = _feature_output()
    feature_service = Mock(return_value=features)
    monkeypatch.setattr(
        analytics_routes,
        "get_transaction_fraud_features",
        feature_service,
    )

    response = analytics_routes.get_fraud_demonstration_prediction(
        transaction_id=917,
        model_version="1.0.0",
        db=db,
    )

    assert analytics_routes.FraudDemonstrationPredictionResponse.model_validate(
        response
    )
    assert response["model_version"] == "1.0.0"
    assert response["is_synthetic_demonstration"] is True
    assert response["probability_is_calibrated"] is False
    assert "not a calibrated real-world fraud probability" in response[
        "disclaimer"
    ]
    feature_service.assert_called_once_with(db, 917, _CREATED_AT)
    assert db.execute.call_count == 1
    db.commit.assert_not_called()
    db.add.assert_not_called()
    db.delete.assert_not_called()
    db.flush.assert_not_called()


def test_prediction_route_returns_not_found_for_missing_transaction(
    monkeypatch,
):
    db = _db_with_transaction(None)
    feature_service = Mock()
    monkeypatch.setattr(
        analytics_routes,
        "get_transaction_fraud_features",
        feature_service,
    )

    with pytest.raises(HTTPException) as error:
        analytics_routes.get_fraud_demonstration_prediction(
            transaction_id=917,
            model_version="1.0.0",
            db=db,
        )

    assert error.value.status_code == 404
    feature_service.assert_not_called()
    db.commit.assert_not_called()


def test_prediction_route_maps_unknown_model_version_to_not_found(
    artifact_root,
    monkeypatch,
):
    db = _db_with_transaction(
        SimpleNamespace(transaction_id=917, created_at=_CREATED_AT)
    )
    monkeypatch.setattr(
        analytics_routes,
        "get_transaction_fraud_features",
        Mock(return_value=_feature_output()),
    )

    with pytest.raises(HTTPException) as error:
        analytics_routes.get_fraud_demonstration_prediction(
            transaction_id=917,
            model_version="9.9.9",
            db=db,
        )

    assert error.value.status_code == 404
    db.commit.assert_not_called()
    db.add.assert_not_called()


@pytest.mark.parametrize(
    "artifact_state",
    ["missing_model_file", "invalid_metadata"],
)
def test_prediction_route_maps_missing_or_invalid_artifact_to_unavailable(
    artifact_root,
    monkeypatch,
    artifact_state,
):
    version_directory = _artifact_directory(artifact_root)
    version_directory.mkdir(parents=True)
    (version_directory / "metadata.json").write_text(
        json.dumps({"artifact_format_version": 1}),
        encoding="utf-8",
    )
    if artifact_state == "invalid_metadata":
        (version_directory / "model.joblib").write_bytes(b"invalid")

    db = _db_with_transaction(
        SimpleNamespace(transaction_id=917, created_at=_CREATED_AT)
    )
    monkeypatch.setattr(
        analytics_routes,
        "get_transaction_fraud_features",
        Mock(return_value=_feature_output()),
    )

    with pytest.raises(HTTPException) as error:
        analytics_routes.get_fraud_demonstration_prediction(
            transaction_id=917,
            model_version="1.0.0",
            db=db,
        )

    assert error.value.status_code == 503
    db.commit.assert_not_called()
    db.add.assert_not_called()


def test_prediction_route_rejects_incompatible_feature_schema(
    artifact_root,
    trained_model,
    monkeypatch,
):
    persist_trained_fraud_model(trained_model)
    db = _db_with_transaction(
        SimpleNamespace(transaction_id=917, created_at=_CREATED_AT)
    )
    monkeypatch.setattr(
        analytics_routes,
        "get_transaction_fraud_features",
        Mock(return_value={"transaction_id": 917}),
    )

    with pytest.raises(HTTPException) as error:
        analytics_routes.get_fraud_demonstration_prediction(
            transaction_id=917,
            model_version="1.0.0",
            db=db,
        )

    assert error.value.status_code == 422
    assert "features are incompatible" in error.value.detail.lower()
    db.commit.assert_not_called()
    db.add.assert_not_called()


def test_prediction_route_does_not_mutate_existing_transaction_or_features(
    artifact_root,
    trained_model,
    monkeypatch,
):
    persist_trained_fraud_model(trained_model)
    payment = SimpleNamespace(
        transaction_id=917,
        created_at=_CREATED_AT,
        transaction_status="SUCCESS",
        amount=Decimal("125.00"),
    )
    db = _db_with_transaction(payment)
    features = _feature_output()
    initial_features = deepcopy(features)
    feature_service = Mock(return_value=features)
    monkeypatch.setattr(
        analytics_routes,
        "get_transaction_fraud_features",
        feature_service,
    )

    analytics_routes.get_fraud_demonstration_prediction(
        transaction_id=917,
        model_version="1.0.0",
        db=db,
    )

    assert payment.transaction_status == "SUCCESS"
    assert payment.amount == Decimal("125.00")
    assert features == initial_features
    db.commit.assert_not_called()
    db.add.assert_not_called()
    db.delete.assert_not_called()
    db.flush.assert_not_called()
