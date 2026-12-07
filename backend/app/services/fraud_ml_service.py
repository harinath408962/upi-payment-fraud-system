from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import hashlib
import json
import math
import os
from pathlib import Path
import pickle
import re
import tempfile
from collections.abc import Mapping, Sequence
from typing import TypeAlias

import joblib
import numpy as np
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    confusion_matrix,
    f1_score,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder, StandardScaler

from app.core.config import settings
from app.services.fraud_feature_service import TransactionFraudFeatures
from app.services.synthetic_fraud_dataset import (
    SyntheticDatasetConfig,
    SyntheticFraudDataset,
    _flatten_features,
    generate_synthetic_fraud_dataset,
    split_dataset_chronologically,
)


MODEL_NAME = "synthetic-fraud-logistic-regression"
MODEL_VERSION = "1.0.0"
ARTIFACT_FORMAT_VERSION = 1
FEATURE_SCHEMA_VERSION = 1
SYNTHETIC_DATA_DISCLAIMER = (
    "Demonstration model trained on synthetic labels only. Its output is not "
    "a calibrated real-world fraud probability and must not affect payment "
    "authorization or financial decisions."
)
_LABEL_NAMES = (0, 1)
_FORBIDDEN_PREDICTOR_NAMES = {
    "transaction_id",
    "customer_id",
    "merchant_id",
    "fraud_label",
    "label",
    "label_available_at",
    "label_generation_method",
    "fraud_label_count",
    "ordinary_label_count",
    "risk_score",
    "fraud_risk_score",
    "rule_based_risk_score",
    "reference_timestamp",
}

MLFeatureValue: TypeAlias = str | int | float | Decimal | None


@dataclass(frozen=True)
class FraudMLTrainingConfig:
    random_state: int = 20261202
    train_fraction: float = 0.45
    validation_fraction: float = 0.30
    embargo: timedelta = timedelta(days=1)
    max_iterations: int = 1000

    def __post_init__(self) -> None:
        if self.max_iterations < 1:
            raise ValueError("max_iterations must be positive")


@dataclass(frozen=True)
class FraudMLEvaluationMetrics:
    precision: float
    recall: float
    f1_score: float
    average_precision: float
    roc_auc: float
    confusion_matrix: tuple[tuple[int, int], tuple[int, int]]
    classification_threshold: float
    validation_f1_at_threshold: float


@dataclass(frozen=True)
class FraudModelMetadata:
    model_name: str
    model_version: str
    dataset_generator_version: str
    dataset_seed: int
    feature_columns: tuple[str, ...]
    training_timestamp: datetime
    evaluation_timestamp: datetime
    split_configuration: FraudMLTrainingConfig
    classification_threshold: float
    threshold_selection_method: str
    evaluation_metrics: FraudMLEvaluationMetrics
    class_imbalance_strategy: str
    labels_are_synthetic: bool


@dataclass(frozen=True)
class FraudMLTrainingResult:
    model: Pipeline
    metadata: FraudModelMetadata
    dataset_size: int
    split_sizes: dict[str, int]
    class_distributions: dict[str, dict[str, int]]
    purged_size: int


@dataclass(frozen=True)
class PersistedFraudModelMetadata:
    model_name: str
    model_version: str
    training_timestamp: datetime
    dataset_generator_version: str
    dataset_seed: int
    feature_columns: tuple[str, ...]
    currency_codes: tuple[str, ...]
    classification_threshold: float
    synthetic_data_disclaimer: str


@dataclass(frozen=True)
class PersistedFraudModel:
    model: Pipeline
    metadata: PersistedFraudModelMetadata


class FraudMLTrainingError(ValueError):
    """Raised when the synthetic dataset cannot support valid ML evaluation."""


class FraudModelArtifactError(ValueError):
    """Raised when a trusted model artifact is missing or incompatible."""


class InvalidFraudModelVersionError(FraudModelArtifactError):
    """Raised when a model version is not a safe version identifier."""


class UnknownFraudModelVersionError(FraudModelArtifactError):
    """Raised when the selected version is not present in the model store."""


def _validate_feature_columns(columns: tuple[str, ...]) -> None:
    forbidden = _FORBIDDEN_PREDICTOR_NAMES.intersection(columns)
    if forbidden:
        names = ", ".join(sorted(forbidden))
        raise FraudMLTrainingError(
            f"Forbidden identifier or label columns in predictors: {names}"
        )
    if not columns or len(set(columns)) != len(columns):
        raise FraudMLTrainingError(
            "Predictor column names must be non-empty and unique"
        )
    if "currency" not in columns:
        raise FraudMLTrainingError(
            "The currency categorical predictor is required"
        )


def _currencies_from_columns(columns: tuple[str, ...]) -> tuple[str, ...]:
    prefix = "customer_successful_refund_amount_ratio_"
    currencies = tuple(
        column[len(prefix):]
        for column in columns
        if column.startswith(prefix)
    )
    if (
        not currencies
        or len(set(currencies)) != len(currencies)
        or any(
            len(currency) != 3
            or not currency.isalpha()
            or currency != currency.upper()
            for currency in currencies
        )
    ):
        raise FraudMLTrainingError(
            "Predictor columns do not define a valid currency schema"
        )
    return currencies


def _validate_feature_rows(
    feature_rows: Sequence[Mapping[str, MLFeatureValue]],
    columns: tuple[str, ...],
) -> None:
    _validate_feature_columns(columns)
    expected_columns = set(columns)
    for row_index, row in enumerate(feature_rows):
        actual_columns = set(row)
        if actual_columns != expected_columns:
            missing = sorted(expected_columns - actual_columns)
            extra = sorted(actual_columns - expected_columns)
            raise FraudMLTrainingError(
                f"Feature row {row_index} schema mismatch; "
                f"missing={missing}, extra={extra}"
            )
        for column in columns:
            value = row[column]
            if column == "currency":
                if value is not None and not isinstance(value, str):
                    raise FraudMLTrainingError(
                        f"Categorical feature {column!r} must be a string"
                    )
            elif value is not None and not isinstance(
                value,
                (int, float, Decimal),
            ):
                raise FraudMLTrainingError(
                    f"Numeric feature {column!r} has unsupported value type"
                )


def flatten_fraud_feature_output(
    features: TransactionFraudFeatures,
    columns: tuple[str, ...],
    currency_codes: tuple[str, ...],
) -> dict[str, MLFeatureValue]:
    """Flatten the feature-service result with the dataset's training helper."""
    _validate_feature_columns(columns)
    if _currencies_from_columns(columns) != currency_codes:
        raise FraudMLTrainingError(
            "Stored currency codes do not match the predictor schema"
        )

    def require_fields(
        value: object,
        expected: set[str],
        path: str,
    ) -> Mapping:
        if not isinstance(value, Mapping):
            raise FraudMLTrainingError(f"{path} must be a mapping")
        actual = set(value)
        if actual != expected:
            missing = sorted(expected - actual)
            extra = sorted(actual - expected)
            raise FraudMLTrainingError(
                f"{path} schema mismatch; missing={missing}, extra={extra}"
            )
        return value

    top_level = require_fields(
        features,
        {
            "transaction_id",
            "reference_timestamp",
            "currency",
            "customer",
            "merchant",
            "customer_distinct_payment_method_count",
            "transaction_attempt_count_5m",
        },
        "feature output",
    )
    transaction_currency = top_level["currency"]
    if transaction_currency not in currency_codes:
        raise FraudMLTrainingError(
            f"Currency {transaction_currency!r} is not in the model schema"
        )

    entity_fields = {
        "transaction_windows",
        "historical_amount_deviation",
        "recent_failed_provider_attempt_count",
        "recent_retry_count",
        "attempt_count_5m",
        "refund_history",
    }
    amount_deviation_fields = {
        "sample_count",
        "historical_mean",
        "signed_deviation",
        "absolute_deviation",
        "standard_deviation",
        "z_score",
    }
    refund_fields = {
        "prior_payment_count",
        "prior_refund_count",
        "refunds_per_payment",
        "successful_refund_amount_ratio_by_currency",
    }
    for entity_name in ("customer", "merchant"):
        entity = require_fields(
            top_level[entity_name],
            entity_fields,
            entity_name,
        )
        windows = require_fields(
            entity["transaction_windows"],
            {"5m", "1h", "24h"},
            f"{entity_name}.transaction_windows",
        )
        for window_name, window_value in windows.items():
            window = require_fields(
                window_value,
                {"transaction_count", "amount_by_currency"},
                f"{entity_name}.transaction_windows.{window_name}",
            )
            amount_map = window["amount_by_currency"]
            if not isinstance(amount_map, Mapping):
                raise FraudMLTrainingError(
                    f"{entity_name}.{window_name}.amount_by_currency "
                    "must be a mapping"
                )
            unknown_currencies = set(amount_map) - set(currency_codes)
            if unknown_currencies:
                raise FraudMLTrainingError(
                    f"Unsupported currencies in {entity_name}.{window_name}: "
                    f"{sorted(unknown_currencies)}"
                )
        require_fields(
            entity["historical_amount_deviation"],
            amount_deviation_fields,
            f"{entity_name}.historical_amount_deviation",
        )
        refund_history = require_fields(
            entity["refund_history"],
            refund_fields,
            f"{entity_name}.refund_history",
        )
        refund_ratios = refund_history[
            "successful_refund_amount_ratio_by_currency"
        ]
        if not isinstance(refund_ratios, Mapping):
            raise FraudMLTrainingError(
                f"{entity_name}.refund_history currency ratios "
                "must be a mapping"
            )
        unknown_currencies = set(refund_ratios) - set(currency_codes)
        if unknown_currencies:
            raise FraudMLTrainingError(
                f"Unsupported refund currencies for {entity_name}: "
                f"{sorted(unknown_currencies)}"
            )

    try:
        row = _flatten_features(features, currency_codes, columns)
    except KeyError as error:
        raise FraudMLTrainingError(
            f"Feature output is missing required value {error.args[0]!r}"
        ) from error
    _validate_feature_rows([row], columns)
    return row


def feature_matrix_from_rows(
    feature_rows: Sequence[Mapping[str, MLFeatureValue]],
    columns: tuple[str, ...],
) -> np.ndarray:
    """Convert schema-validated rows using the training input conventions."""
    _validate_feature_rows(feature_rows, columns)
    rows: list[list[MLFeatureValue | float]] = []
    for row_index, row in enumerate(feature_rows):
        values = []
        for column in columns:
            value = row[column]
            if column == "currency":
                values.append(np.nan if value is None else value)
            elif value is None:
                values.append(np.nan)
            else:
                numeric_value = float(value)
                if not math.isfinite(numeric_value):
                    raise FraudMLTrainingError(
                        f"Feature {column!r} in row {row_index} is not finite"
                    )
                values.append(numeric_value)
        rows.append(values)
    return np.asarray(rows, dtype=object)


def _validate_dataset(dataset: SyntheticFraudDataset) -> tuple[str, ...]:
    row_count = len(dataset.feature_rows)
    if row_count == 0:
        raise FraudMLTrainingError("The synthetic dataset contains no rows")
    if len(dataset.labels) != row_count:
        raise FraudMLTrainingError(
            "Feature-row and label counts do not match"
        )
    if len(dataset.sample_metadata) != row_count:
        raise FraudMLTrainingError(
            "Feature-row and sample-metadata counts do not match"
        )

    columns = dataset.predictor_columns
    _validate_feature_rows(dataset.feature_rows, columns)

    if any(label not in _LABEL_NAMES for label in dataset.labels):
        raise FraudMLTrainingError("Labels must be binary values 0 or 1")
    return columns


def _feature_matrix(
    dataset: SyntheticFraudDataset,
    columns: tuple[str, ...],
) -> np.ndarray:
    return feature_matrix_from_rows(dataset.feature_rows, columns)


def _build_pipeline(
    columns: tuple[str, ...],
    random_state: int,
    max_iterations: int,
) -> Pipeline:
    numeric_indices = [
        index for index, column in enumerate(columns) if column != "currency"
    ]
    currency_index = columns.index("currency")
    preprocessor = ColumnTransformer(
        transformers=[
            (
                "numeric",
                Pipeline(
                    steps=[
                        (
                            "imputer",
                            SimpleImputer(
                                strategy="median",
                                add_indicator=True,
                                keep_empty_features=True,
                            ),
                        ),
                        ("scaler", StandardScaler()),
                    ]
                ),
                numeric_indices,
            ),
            (
                "currency",
                Pipeline(
                    steps=[
                        (
                            "imputer",
                            SimpleImputer(
                                strategy="most_frequent",
                                keep_empty_features=True,
                            ),
                        ),
                        (
                            "one_hot",
                            OneHotEncoder(handle_unknown="ignore"),
                        ),
                    ]
                ),
                [currency_index],
            ),
        ],
        remainder="drop",
    )
    return Pipeline(
        steps=[
            ("preprocessor", preprocessor),
            (
                "classifier",
                LogisticRegression(
                    class_weight="balanced",
                    max_iter=max_iterations,
                    random_state=random_state,
                    solver="lbfgs",
                ),
            ),
        ]
    )


def _class_distribution(
    labels: np.ndarray,
    indices: tuple[int, ...],
    split_name: str,
) -> dict[str, int]:
    split_labels = labels[list(indices)]
    counts = {
        "ordinary": int(np.count_nonzero(split_labels == 0)),
        "fraud": int(np.count_nonzero(split_labels == 1)),
    }
    if not counts["ordinary"] or not counts["fraud"]:
        raise FraudMLTrainingError(
            f"The {split_name} split must contain both ordinary and fraud "
            f"labels; found {counts['ordinary']} ordinary and "
            f"{counts['fraud']} fraud rows"
        )
    return counts


def _select_validation_threshold(
    labels: np.ndarray,
    fraud_probabilities: np.ndarray,
) -> tuple[float, float]:
    if len(labels) != len(fraud_probabilities) or not len(labels):
        raise FraudMLTrainingError(
            "Validation labels and probability predictions must be non-empty "
            "and have matching lengths"
        )
    if not np.isfinite(fraud_probabilities).all():
        raise FraudMLTrainingError(
            "Validation produced non-finite probability predictions"
        )

    best_threshold = -1.0
    best_f1 = -1.0
    for threshold in sorted(set(float(value) for value in fraud_probabilities)):
        predictions = (fraud_probabilities >= threshold).astype(int)
        score = float(f1_score(labels, predictions, zero_division=0))
        if score > best_f1 or (
            math.isclose(score, best_f1, rel_tol=0.0, abs_tol=1e-12)
            and threshold > best_threshold
        ):
            best_threshold = threshold
            best_f1 = score
    if best_threshold < 0:
        raise FraudMLTrainingError(
            "Unable to select a classification threshold from validation data"
        )
    return best_threshold, best_f1


def train_and_evaluate_synthetic_fraud_model(
    dataset_config: SyntheticDatasetConfig = SyntheticDatasetConfig(),
    training_config: FraudMLTrainingConfig = FraudMLTrainingConfig(),
) -> FraudMLTrainingResult:
    """Train on synthetic training rows and evaluate once on the final test."""
    dataset = generate_synthetic_fraud_dataset(dataset_config)
    columns = _validate_dataset(dataset)
    split = split_dataset_chronologically(
        dataset,
        train_fraction=training_config.train_fraction,
        validation_fraction=training_config.validation_fraction,
        embargo=training_config.embargo,
    )

    labels = np.asarray(dataset.labels, dtype=int)
    class_distributions = {
        "train": _class_distribution(labels, split.train_indices, "training"),
        "validation": _class_distribution(
            labels,
            split.validation_indices,
            "validation",
        ),
        "test": _class_distribution(labels, split.test_indices, "test"),
    }
    features = _feature_matrix(dataset, columns)
    train_indices = list(split.train_indices)
    validation_indices = list(split.validation_indices)
    test_indices = list(split.test_indices)
    training_timestamp = datetime.now(timezone.utc)

    model = _build_pipeline(
        columns,
        training_config.random_state,
        training_config.max_iterations,
    )
    model.fit(features[train_indices], labels[train_indices])

    validation_probabilities = model.predict_proba(
        features[validation_indices]
    )[:, 1]
    threshold, validation_f1 = _select_validation_threshold(
        labels[validation_indices],
        validation_probabilities,
    )

    test_probabilities = model.predict_proba(features[test_indices])[:, 1]
    if not np.isfinite(test_probabilities).all():
        raise FraudMLTrainingError(
            "Test evaluation produced non-finite probability predictions"
        )
    test_predictions = (test_probabilities >= threshold).astype(int)
    test_labels = labels[test_indices]
    matrix = confusion_matrix(
        test_labels,
        test_predictions,
        labels=list(_LABEL_NAMES),
    )
    metrics = FraudMLEvaluationMetrics(
        precision=float(
            precision_score(test_labels, test_predictions, zero_division=0)
        ),
        recall=float(recall_score(test_labels, test_predictions, zero_division=0)),
        f1_score=float(f1_score(test_labels, test_predictions, zero_division=0)),
        average_precision=float(
            average_precision_score(test_labels, test_probabilities)
        ),
        roc_auc=float(roc_auc_score(test_labels, test_probabilities)),
        confusion_matrix=(
            (int(matrix[0, 0]), int(matrix[0, 1])),
            (int(matrix[1, 0]), int(matrix[1, 1])),
        ),
        classification_threshold=threshold,
        validation_f1_at_threshold=validation_f1,
    )
    evaluation_timestamp = datetime.now(timezone.utc)
    metadata = FraudModelMetadata(
        model_name=MODEL_NAME,
        model_version=MODEL_VERSION,
        dataset_generator_version=dataset.metadata.generator_version,
        dataset_seed=dataset.metadata.seed,
        feature_columns=columns,
        training_timestamp=training_timestamp,
        evaluation_timestamp=evaluation_timestamp,
        split_configuration=training_config,
        classification_threshold=threshold,
        threshold_selection_method=(
            "Maximize validation F1; choose the highest threshold on ties"
        ),
        evaluation_metrics=metrics,
        class_imbalance_strategy=(
            "LogisticRegression class_weight='balanced', computed from "
            "training labels only"
        ),
        labels_are_synthetic=True,
    )
    split_sizes = {
        "train": len(split.train_indices),
        "validation": len(split.validation_indices),
        "test": len(split.test_indices),
    }
    return FraudMLTrainingResult(
        model=model,
        metadata=metadata,
        dataset_size=len(dataset.feature_rows),
        split_sizes=split_sizes,
        class_distributions=class_distributions,
        purged_size=len(split.purged_indices),
    )


def _validate_model_version(model_version: str) -> str:
    if not isinstance(model_version, str) or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?",
        model_version,
    ):
        raise InvalidFraudModelVersionError(
            "Model version must be a semantic version such as '1.0.0'"
        )
    return model_version


def _artifact_root() -> Path:
    project_root = Path(__file__).resolve().parents[3]
    configured_root = Path(
        settings.FRAUD_MODEL_ARTIFACT_DIR
    ).expanduser()
    if not configured_root.is_absolute():
        configured_root = project_root / configured_root
    return configured_root.resolve()


def _path_is_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _validate_trained_model(result: FraudMLTrainingResult) -> tuple[str, ...]:
    metadata = result.metadata
    if metadata.model_name != MODEL_NAME or metadata.model_version != MODEL_VERSION:
        raise FraudModelArtifactError(
            "Only the current project model name and version can be persisted"
        )
    _validate_model_version(metadata.model_version)
    if not metadata.labels_are_synthetic:
        raise FraudModelArtifactError(
            "Only synthetic-demonstration models can be persisted here"
        )
    if not isinstance(result.model, Pipeline):
        raise FraudModelArtifactError(
            "The trained estimator must be a scikit-learn Pipeline"
        )
    if not hasattr(result.model, "n_features_in_"):
        raise FraudModelArtifactError(
            "The scikit-learn Pipeline has not been fitted"
        )
    classifier = result.model.named_steps.get("classifier")
    if (
        not isinstance(classifier, LogisticRegression)
        or not hasattr(classifier, "classes_")
        or tuple(int(label) for label in classifier.classes_) != (0, 1)
    ):
        raise FraudModelArtifactError(
            "The trained pipeline does not contain a fitted binary "
            "Logistic Regression classifier"
        )
    _validate_feature_columns(metadata.feature_columns)
    if result.model.n_features_in_ != len(metadata.feature_columns):
        raise FraudModelArtifactError(
            "Trained estimator does not match the stored feature schema"
        )
    if not math.isfinite(metadata.classification_threshold) or not (
        0 <= metadata.classification_threshold <= 1
    ):
        raise FraudModelArtifactError(
            "Trained model has an invalid classification threshold"
        )
    if not metadata.dataset_generator_version:
        raise FraudModelArtifactError(
            "Dataset generator version is required in model metadata"
        )
    if not isinstance(metadata.training_timestamp, datetime) or (
        metadata.training_timestamp.utcoffset() is None
    ):
        raise FraudModelArtifactError(
            "Training timestamp must include a timezone"
        )
    return _currencies_from_columns(metadata.feature_columns)


def _write_synced_json(path: Path, value: dict[str, object]) -> None:
    with path.open("x", encoding="utf-8") as file:
        json.dump(value, file, ensure_ascii=True, indent=2, sort_keys=True)
        file.write("\n")
        file.flush()
        os.fsync(file.fileno())


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def persist_trained_fraud_model(
    result: FraudMLTrainingResult,
) -> Path:
    """Atomically publish a trained model under its project-controlled version."""
    currency_codes = _validate_trained_model(result)
    model_version = _validate_model_version(result.metadata.model_version)
    artifact_root = _artifact_root()
    artifact_root.mkdir(parents=True, exist_ok=True)
    model_directory = artifact_root / MODEL_NAME
    model_directory.mkdir(parents=True, exist_ok=True)
    resolved_model_directory = model_directory.resolve()
    if not _path_is_within(resolved_model_directory, artifact_root):
        raise FraudModelArtifactError(
            "Configured model directory resolves outside the artifact root"
        )

    target_directory = resolved_model_directory / model_version
    if target_directory.exists() or target_directory.is_symlink():
        raise FraudModelArtifactError(
            f"Model version {model_version!r} is already persisted"
        )

    with tempfile.TemporaryDirectory(
        prefix=f".{model_version}.staging-",
        dir=resolved_model_directory,
    ) as temporary_directory:
        staging_directory = Path(temporary_directory)
        model_path = staging_directory / "model.joblib"
        joblib.dump(result.model, model_path, compress=3)
        with model_path.open("rb+") as model_file:
            model_file.flush()
            os.fsync(model_file.fileno())

        model_digest = _sha256_file(model_path)
        sidecar = {
            "artifact_format_version": ARTIFACT_FORMAT_VERSION,
            "model_name": result.metadata.model_name,
            "model_version": model_version,
            "training_timestamp": result.metadata.training_timestamp.isoformat(),
            "dataset_generator_version": (
                result.metadata.dataset_generator_version
            ),
            "dataset_seed": result.metadata.dataset_seed,
            "feature_schema": {
                "version": FEATURE_SCHEMA_VERSION,
                "columns": list(result.metadata.feature_columns),
                "currency_codes": list(currency_codes),
            },
            "classification_threshold": (
                result.metadata.classification_threshold
            ),
            "synthetic_data_disclaimer": SYNTHETIC_DATA_DISCLAIMER,
            "model_sha256": model_digest,
        }
        _write_synced_json(staging_directory / "metadata.json", sidecar)
        try:
            staging_directory.rename(target_directory)
        except FileExistsError as error:
            raise FraudModelArtifactError(
                f"Model version {model_version!r} is already persisted"
            ) from error
    return target_directory


def _load_metadata(
    sidecar_path: Path,
    requested_version: str,
) -> tuple[PersistedFraudModelMetadata, str]:
    try:
        raw = json.loads(sidecar_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise FraudModelArtifactError(
            "Model metadata sidecar is missing or invalid JSON"
        ) from error
    expected_fields = {
        "artifact_format_version",
        "model_name",
        "model_version",
        "training_timestamp",
        "dataset_generator_version",
        "dataset_seed",
        "feature_schema",
        "classification_threshold",
        "synthetic_data_disclaimer",
        "model_sha256",
    }
    if not isinstance(raw, dict) or set(raw) != expected_fields:
        raise FraudModelArtifactError(
            "Model metadata sidecar has missing or unexpected fields"
        )
    if (
        type(raw["artifact_format_version"]) is not int
        or raw["artifact_format_version"] != ARTIFACT_FORMAT_VERSION
    ):
        raise FraudModelArtifactError(
            "Unsupported model artifact format version"
        )
    if raw["model_name"] != MODEL_NAME:
        raise FraudModelArtifactError("Model name does not match this service")
    if raw["model_version"] != requested_version:
        raise FraudModelArtifactError(
            "Model metadata version does not match the selected version"
        )
    _validate_model_version(raw["model_version"])
    if not isinstance(raw["dataset_generator_version"], str) or not (
        raw["dataset_generator_version"]
    ):
        raise FraudModelArtifactError(
            "Dataset generator version is missing from model metadata"
        )
    if type(raw["dataset_seed"]) is not int:
        raise FraudModelArtifactError("Dataset seed must be an integer")
    if raw["synthetic_data_disclaimer"] != SYNTHETIC_DATA_DISCLAIMER:
        raise FraudModelArtifactError(
            "Synthetic-data disclaimer is missing or incompatible"
        )

    try:
        training_timestamp = datetime.fromisoformat(
            raw["training_timestamp"]
        )
    except (TypeError, ValueError) as error:
        raise FraudModelArtifactError(
            "Training timestamp in model metadata is invalid"
        ) from error
    if training_timestamp.utcoffset() is None:
        raise FraudModelArtifactError(
            "Training timestamp must include a timezone"
        )

    threshold = raw["classification_threshold"]
    if (
        isinstance(threshold, bool)
        or not isinstance(threshold, (int, float))
        or not math.isfinite(threshold)
        or not 0 <= threshold <= 1
    ):
        raise FraudModelArtifactError(
            "Classification threshold in model metadata is invalid"
        )

    schema = raw["feature_schema"]
    if (
        not isinstance(schema, dict)
        or set(schema) != {"version", "columns", "currency_codes"}
        or type(schema["version"]) is not int
        or schema["version"] != FEATURE_SCHEMA_VERSION
        or not isinstance(schema["columns"], list)
        or not isinstance(schema["currency_codes"], list)
        or any(not isinstance(column, str) for column in schema["columns"])
        or any(not isinstance(code, str) for code in schema["currency_codes"])
    ):
        raise FraudModelArtifactError(
            "Feature schema metadata is missing or incompatible"
        )
    columns = tuple(schema["columns"])
    currencies = tuple(schema["currency_codes"])
    try:
        _validate_feature_columns(columns)
        expected_currencies = _currencies_from_columns(columns)
    except FraudMLTrainingError as error:
        raise FraudModelArtifactError(
            "Feature schema contains incompatible predictor columns"
        ) from error
    if currencies != expected_currencies:
        raise FraudModelArtifactError(
            "Feature schema currency codes do not match its columns"
        )

    model_digest = raw["model_sha256"]
    if not isinstance(model_digest, str) or not re.fullmatch(
        r"[0-9a-f]{64}",
        model_digest,
    ):
        raise FraudModelArtifactError(
            "Model artifact checksum in metadata is invalid"
        )
    return (
        PersistedFraudModelMetadata(
            model_name=raw["model_name"],
            model_version=raw["model_version"],
            training_timestamp=training_timestamp,
            dataset_generator_version=raw["dataset_generator_version"],
            dataset_seed=raw["dataset_seed"],
            feature_columns=columns,
            currency_codes=currencies,
            classification_threshold=float(threshold),
            synthetic_data_disclaimer=raw["synthetic_data_disclaimer"],
        ),
        model_digest,
    )


def _validate_loaded_estimator(
    model: object,
    metadata: PersistedFraudModelMetadata,
) -> Pipeline:
    if not isinstance(model, Pipeline):
        raise FraudModelArtifactError(
            "Persisted estimator is not a scikit-learn Pipeline"
        )
    classifier = model.named_steps.get("classifier")
    if not isinstance(classifier, LogisticRegression):
        raise FraudModelArtifactError(
            "Persisted pipeline does not contain the expected classifier"
        )
    if not hasattr(model, "predict_proba") or not hasattr(model, "n_features_in_"):
        raise FraudModelArtifactError("Persisted pipeline is not fitted")
    if model.n_features_in_ != len(metadata.feature_columns):
        raise FraudModelArtifactError(
            "Persisted estimator feature count does not match metadata"
        )
    if not hasattr(classifier, "classes_") or tuple(
        int(label) for label in classifier.classes_
    ) != (0, 1):
        raise FraudModelArtifactError(
            "Persisted classifier does not support both expected classes"
        )
    return model


def load_trusted_fraud_model(model_version: str) -> PersistedFraudModel:
    """Load one configured, project-generated model version by ID only.

    joblib uses pickle semantics and can execute code while loading. This
    loader must only access artifacts written by this project into the
    trusted, access-controlled artifact directory; never load user uploads or
    accept an artifact file path from a request.
    """
    model_version = _validate_model_version(model_version)
    artifact_root = _artifact_root()
    model_directory = artifact_root / MODEL_NAME
    version_directory = model_directory / model_version
    try:
        resolved_model_directory = model_directory.resolve(strict=True)
    except FileNotFoundError as error:
        raise UnknownFraudModelVersionError(
            f"Unknown fraud model version {model_version!r}"
        ) from error
    try:
        resolved_version_directory = version_directory.resolve(strict=True)
    except FileNotFoundError as error:
        raise UnknownFraudModelVersionError(
            f"Unknown fraud model version {model_version!r}"
        ) from error
    if not _path_is_within(resolved_model_directory, artifact_root) or not (
        _path_is_within(resolved_version_directory, resolved_model_directory)
    ):
        raise FraudModelArtifactError(
            "Model version resolves outside the configured artifact directory"
        )
    if not resolved_version_directory.is_dir():
        raise FraudModelArtifactError(
            "Persisted model version path is not a directory"
        )

    metadata_path = resolved_version_directory / "metadata.json"
    model_path = resolved_version_directory / "model.joblib"
    if not metadata_path.is_file() or not model_path.is_file():
        raise FraudModelArtifactError(
            "Persisted model artifact is incomplete"
        )
    resolved_metadata_path = metadata_path.resolve(strict=True)
    resolved_model_path = model_path.resolve(strict=True)
    if not _path_is_within(
        resolved_metadata_path,
        resolved_version_directory,
    ) or not _path_is_within(resolved_model_path, resolved_version_directory):
        raise FraudModelArtifactError(
            "Model files resolve outside the selected version directory"
        )

    metadata, expected_digest = _load_metadata(
        resolved_metadata_path,
        model_version,
    )
    if _sha256_file(resolved_model_path) != expected_digest:
        raise FraudModelArtifactError(
            "Persisted model checksum does not match its metadata"
        )

    # joblib deserialization is safe only for trusted project artifacts, as
    # documented above; the path and checksum checks do not make uploads safe.
    try:
        model = joblib.load(resolved_model_path)
    except (
        AttributeError,
        EOFError,
        ImportError,
        IndexError,
        KeyError,
        OSError,
        pickle.UnpicklingError,
        TypeError,
        ValueError,
    ) as error:
        raise FraudModelArtifactError(
            "Persisted model artifact could not be deserialized"
        ) from error
    return PersistedFraudModel(
        model=_validate_loaded_estimator(model, metadata),
        metadata=metadata,
    )
