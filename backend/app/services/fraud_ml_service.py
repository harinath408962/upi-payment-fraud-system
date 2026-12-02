from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import math
from typing import TypeAlias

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

from app.services.synthetic_fraud_dataset import (
    SyntheticDatasetConfig,
    SyntheticFraudDataset,
    generate_synthetic_fraud_dataset,
    split_dataset_chronologically,
)


MODEL_NAME = "synthetic-fraud-logistic-regression"
MODEL_VERSION = "1.0.0"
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


class FraudMLTrainingError(ValueError):
    """Raised when the synthetic dataset cannot support valid ML evaluation."""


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
    forbidden = _FORBIDDEN_PREDICTOR_NAMES.intersection(columns)
    if forbidden:
        names = ", ".join(sorted(forbidden))
        raise FraudMLTrainingError(
            f"Forbidden identifier or label columns in predictors: {names}"
        )
    if len(set(columns)) != len(columns):
        raise FraudMLTrainingError("Predictor column names must be unique")
    if "currency" not in columns:
        raise FraudMLTrainingError(
            "The currency categorical predictor is required"
        )
    for row_index, row in enumerate(dataset.feature_rows):
        if set(row) != set(columns):
            raise FraudMLTrainingError(
                f"Feature row {row_index} does not match predictor columns"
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

    if any(label not in _LABEL_NAMES for label in dataset.labels):
        raise FraudMLTrainingError("Labels must be binary values 0 or 1")
    return columns


def _feature_matrix(
    dataset: SyntheticFraudDataset,
    columns: tuple[str, ...],
) -> np.ndarray:
    rows: list[list[MLFeatureValue | float]] = []
    for row_index, row in enumerate(dataset.feature_rows):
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
