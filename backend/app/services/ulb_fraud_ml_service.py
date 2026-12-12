"""Offline training, evaluation, and persistence for the ULB benchmark model.

Model B (`ulb-credit-card-fraud-classifier`) is an independent real-world
credit-card fraud benchmark trained on `data/ulb/creditcard.csv`. It does not
replace the synthetic UPI model and is not validated on UPI transactions.
"""

from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import hashlib
import json
import math
import os
from pathlib import Path
import pickle
import re
import tempfile

import joblib
import numpy as np
from sklearn.compose import ColumnTransformer
from sklearn.impute import SimpleImputer
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (
    average_precision_score,
    confusion_matrix,
    f1_score,
    precision_recall_curve,
    precision_score,
    recall_score,
    roc_auc_score,
)
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import StandardScaler

from app.core.config import settings
from app.services.ulb_fraud_dataset import (
    ULB_FEATURE_COLUMNS,
    ULB_TARGET_COLUMN,
    ULBDatasetSummary,
    ULBLoadedDataset,
    load_ulb_fraud_dataset,
)


ULB_MODEL_NAME = "ulb-credit-card-fraud-classifier"
ULB_MODEL_VERSION = "1.0.0"
ULB_ARTIFACT_FORMAT_VERSION = 1
ULB_FEATURE_SCHEMA_VERSION = 1
ULB_BENCHMARK_DISCLAIMER = (
    "Real-world Credit Card Fraud Benchmark: This model was trained and "
    "evaluated using anonymized credit-card transaction data "
    "(mlg-ulb/creditcardfraud). It has not been validated on UPI transactions."
)
_LABEL_NAMES = (0, 1)


class ULBFraudMLTrainingError(ValueError):
    """Raised when ULB dataset splitting or training fails."""


class ULBModelArtifactError(ValueError):
    """Raised when a ULB model artifact is missing, corrupt, or invalid."""


class InvalidULBModelVersionError(ULBModelArtifactError):
    """Raised when a ULB model version is not a safe semantic version."""


class UnknownULBModelVersionError(ULBModelArtifactError):
    """Raised when the requested ULB model version does not exist."""


@dataclass(frozen=True)
class ULBTrainingConfig:
    random_state: int = 20261202
    train_fraction: float = 0.60
    validation_fraction: float = 0.20
    test_fraction: float = 0.20
    max_iterations: int = 1000
    deduplicate_exact_duplicates: bool = True

    def __post_init__(self) -> None:
        if self.max_iterations < 1:
            raise ValueError("max_iterations must be positive")
        for name, frac in (
            ("train_fraction", self.train_fraction),
            ("validation_fraction", self.validation_fraction),
            ("test_fraction", self.test_fraction),
        ):
            if not math.isfinite(frac) or not 0.0 < frac < 1.0:
                raise ValueError(f"{name} must be strictly between 0 and 1")
        total = self.train_fraction + self.validation_fraction + self.test_fraction
        if not math.isclose(total, 1.0, rel_tol=0.0, abs_tol=1e-9):
            raise ValueError(
                "train_fraction + validation_fraction + test_fraction must equal 1.0"
            )


@dataclass(frozen=True)
class ULBSplitEvaluationMetrics:
    precision: float
    recall: float
    f1_score: float
    average_precision: float
    roc_auc: float
    confusion_matrix: tuple[tuple[int, int], tuple[int, int]]
    true_negatives: int
    false_positives: int
    false_negatives: int
    true_positives: int
    classification_threshold: float


@dataclass(frozen=True)
class ULBModelMetadata:
    model_name: str
    model_version: str
    dataset_source: str
    dataset_summary: ULBDatasetSummary
    feature_columns: tuple[str, ...]
    feature_schema_version: int
    training_timestamp: datetime
    evaluation_timestamp: datetime
    training_config: ULBTrainingConfig
    split_strategy: str
    split_sizes: dict[str, int]
    class_distributions: dict[str, dict[str, int]]
    classification_threshold: float
    threshold_selection_method: str
    class_imbalance_strategy: str
    train_metrics: ULBSplitEvaluationMetrics
    validation_metrics: ULBSplitEvaluationMetrics
    test_metrics: ULBSplitEvaluationMetrics
    labels_are_synthetic: bool
    is_upi_validated: bool
    disclaimer: str


@dataclass(frozen=True)
class ULBTrainingResult:
    model: Pipeline
    metadata: ULBModelMetadata


@dataclass(frozen=True)
class PersistedULBModelMetadata:
    model_name: str
    model_version: str
    dataset_source: str
    training_timestamp: datetime
    feature_columns: tuple[str, ...]
    feature_schema_version: int
    classification_threshold: float
    raw_row_count: int
    final_row_count: int
    class_distributions: dict[str, dict[str, int]]
    test_metrics: dict[str, object]
    labels_are_synthetic: bool
    is_upi_validated: bool
    disclaimer: str


@dataclass(frozen=True)
class PersistedULBModel:
    model: Pipeline
    metadata: PersistedULBModelMetadata


def _validate_model_version(model_version: str) -> str:
    if not isinstance(model_version, str) or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+(?:-[0-9A-Za-z][0-9A-Za-z.-]*)?",
        model_version,
    ):
        raise InvalidULBModelVersionError(
            "Model version must be a semantic version such as '1.0.0'"
        )
    return model_version


def _artifact_root() -> Path:
    project_root = Path(__file__).resolve().parents[3]
    configured_root = Path(settings.FRAUD_MODEL_ARTIFACT_DIR).expanduser()
    if not configured_root.is_absolute():
        configured_root = project_root / configured_root
    return configured_root.resolve()


def _path_is_within(path: Path, parent: Path) -> bool:
    return path == parent or parent in path.parents


def _build_ulb_pipeline(
    feature_columns: tuple[str, ...],
    random_state: int,
    max_iterations: int,
) -> Pipeline:
    numeric_transformer = Pipeline(
        steps=[
            ("imputer", SimpleImputer(strategy="median")),
            ("scaler", StandardScaler()),
        ]
    )
    preprocessor = ColumnTransformer(
        transformers=[
            ("numeric", numeric_transformer, list(range(len(feature_columns)))),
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


def _split_class_distribution(labels: np.ndarray, split_name: str) -> dict[str, int]:
    legitimate = int(np.count_nonzero(labels == 0))
    fraud = int(np.count_nonzero(labels == 1))
    if legitimate == 0 or fraud == 0:
        raise ULBFraudMLTrainingError(
            f"The {split_name} split must contain both legitimate and fraud labels; "
            f"found legitimate={legitimate}, fraud={fraud}"
        )
    return {"legitimate": legitimate, "fraud": fraud}


def _select_validation_threshold(
    labels: np.ndarray,
    fraud_probabilities: np.ndarray,
) -> float:
    if len(labels) != len(fraud_probabilities) or len(labels) == 0:
        raise ULBFraudMLTrainingError(
            "Validation labels and probability predictions must be non-empty"
        )
    if not np.isfinite(fraud_probabilities).all():
        raise ULBFraudMLTrainingError(
            "Validation produced non-finite probability predictions"
        )

    precisions, recalls, thresholds = precision_recall_curve(
        labels,
        fraud_probabilities,
    )
    if len(thresholds) == 0:
        raise ULBFraudMLTrainingError(
            "Unable to select a classification threshold from validation data"
        )

    # precision_recall_curve returns N+1 precisions/recalls for N thresholds.
    p = precisions[:-1]
    r = recalls[:-1]
    denom = p + r
    f1_scores = np.where(denom > 0, (2.0 * p * r) / denom, 0.0)
    best_f1 = float(np.max(f1_scores))
    best_indices = np.flatnonzero(np.isclose(f1_scores, best_f1, rtol=0.0, atol=1e-12))
    # Choose the highest threshold on F1 ties for precision conservatism.
    chosen_index = int(best_indices[np.argmax(thresholds[best_indices])])
    return float(thresholds[chosen_index])


def _compute_split_metrics(
    labels: np.ndarray,
    probabilities: np.ndarray,
    threshold: float,
) -> ULBSplitEvaluationMetrics:
    if not np.isfinite(probabilities).all():
        raise ULBFraudMLTrainingError(
            "Model produced non-finite probability predictions"
        )
    predictions = (probabilities >= threshold).astype(int)
    matrix = confusion_matrix(labels, predictions, labels=list(_LABEL_NAMES))
    tn, fp, fn, tp = (
        int(matrix[0, 0]),
        int(matrix[0, 1]),
        int(matrix[1, 0]),
        int(matrix[1, 1]),
    )
    return ULBSplitEvaluationMetrics(
        precision=float(precision_score(labels, predictions, zero_division=0)),
        recall=float(recall_score(labels, predictions, zero_division=0)),
        f1_score=float(f1_score(labels, predictions, zero_division=0)),
        average_precision=float(average_precision_score(labels, probabilities)),
        roc_auc=float(roc_auc_score(labels, probabilities)),
        confusion_matrix=((tn, fp), (fn, tp)),
        true_negatives=tn,
        false_positives=fp,
        false_negatives=fn,
        true_positives=tp,
        classification_threshold=float(threshold),
    )


def split_ulb_dataset_stratified(
    loaded: ULBLoadedDataset,
    config: ULBTrainingConfig = ULBTrainingConfig(),
) -> tuple[
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
    np.ndarray,
]:
    """Perform a reproducible stratified train/validation/test split."""
    if ULB_TARGET_COLUMN in loaded.feature_columns:
        raise ULBFraudMLTrainingError(
            "Target column 'Class' must never appear in feature columns"
        )

    features = loaded.dataframe.loc[:, list(loaded.feature_columns)].to_numpy(
        dtype=float
    )
    labels = loaded.dataframe[loaded.target_column].to_numpy(dtype=int)

    try:
        x_train_val, x_test, y_train_val, y_test = train_test_split(
            features,
            labels,
            test_size=config.test_fraction,
            stratify=labels,
            random_state=config.random_state,
        )
        relative_val_fraction = config.validation_fraction / (
            config.train_fraction + config.validation_fraction
        )
        x_train, x_val, y_train, y_val = train_test_split(
            x_train_val,
            y_train_val,
            test_size=relative_val_fraction,
            stratify=y_train_val,
            random_state=config.random_state,
        )
    except ValueError as error:
        raise ULBFraudMLTrainingError(
            f"Stratified split failed: {error}"
        ) from error

    return x_train, x_val, x_test, y_train, y_val, y_test


def train_and_evaluate_ulb_fraud_model(
    dataset_path: str | Path | None = None,
    training_config: ULBTrainingConfig = ULBTrainingConfig(),
    model_version: str = ULB_MODEL_VERSION,
) -> ULBTrainingResult:
    """Load ULB data, fit strictly on train, tune on val, evaluate once on test."""
    _validate_model_version(model_version)
    loaded = load_ulb_fraud_dataset(
        dataset_path,
        deduplicate_exact_duplicates=training_config.deduplicate_exact_duplicates,
    )
    x_train, x_val, x_test, y_train, y_val, y_test = split_ulb_dataset_stratified(
        loaded,
        training_config,
    )

    class_distributions = {
        "train": _split_class_distribution(y_train, "train"),
        "validation": _split_class_distribution(y_val, "validation"),
        "test": _split_class_distribution(y_test, "test"),
    }
    split_sizes = {
        "train": int(len(y_train)),
        "validation": int(len(y_val)),
        "test": int(len(y_test)),
    }

    training_timestamp = datetime.now(timezone.utc)
    pipeline = _build_ulb_pipeline(
        loaded.feature_columns,
        training_config.random_state,
        training_config.max_iterations,
    )
    pipeline.fit(x_train, y_train)

    val_probs = pipeline.predict_proba(x_val)[:, 1]
    threshold = _select_validation_threshold(y_val, val_probs)

    train_probs = pipeline.predict_proba(x_train)[:, 1]
    test_probs = pipeline.predict_proba(x_test)[:, 1]

    train_metrics = _compute_split_metrics(y_train, train_probs, threshold)
    validation_metrics = _compute_split_metrics(y_val, val_probs, threshold)
    test_metrics = _compute_split_metrics(y_test, test_probs, threshold)
    evaluation_timestamp = datetime.now(timezone.utc)

    metadata = ULBModelMetadata(
        model_name=ULB_MODEL_NAME,
        model_version=model_version,
        dataset_source=loaded.summary.dataset_source,
        dataset_summary=loaded.summary,
        feature_columns=loaded.feature_columns,
        feature_schema_version=ULB_FEATURE_SCHEMA_VERSION,
        training_timestamp=training_timestamp,
        evaluation_timestamp=evaluation_timestamp,
        training_config=training_config,
        split_strategy=(
            "Stratified train/validation/test split on deduplicated ULB rows "
            "(2-day credit-card benchmark; not a temporal deployment simulation)"
        ),
        split_sizes=split_sizes,
        class_distributions=class_distributions,
        classification_threshold=threshold,
        threshold_selection_method=(
            "Maximize validation F1 using precision-recall curve; highest threshold on ties"
        ),
        class_imbalance_strategy=(
            "LogisticRegression(class_weight='balanced') fitted on training split only"
        ),
        train_metrics=train_metrics,
        validation_metrics=validation_metrics,
        test_metrics=test_metrics,
        labels_are_synthetic=False,
        is_upi_validated=False,
        disclaimer=ULB_BENCHMARK_DISCLAIMER,
    )
    return ULBTrainingResult(model=pipeline, metadata=metadata)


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


def _validate_trained_result(result: ULBTrainingResult) -> None:
    metadata = result.metadata
    if metadata.model_name != ULB_MODEL_NAME:
        raise ULBModelArtifactError("Unexpected ULB model name")
    _validate_model_version(metadata.model_version)
    if metadata.labels_are_synthetic or metadata.is_upi_validated:
        raise ULBModelArtifactError(
            "ULB benchmark metadata flags are inconsistent with real credit-card data"
        )
    if not isinstance(result.model, Pipeline) or not hasattr(
        result.model, "n_features_in_"
    ):
        raise ULBModelArtifactError("Trained ULB estimator must be a fitted Pipeline")
    classifier = result.model.named_steps.get("classifier")
    if (
        not isinstance(classifier, LogisticRegression)
        or not hasattr(classifier, "classes_")
        or tuple(int(label) for label in classifier.classes_) != (0, 1)
    ):
        raise ULBModelArtifactError(
            "Trained ULB pipeline does not contain a fitted binary classifier"
        )
    if tuple(metadata.feature_columns) != ULB_FEATURE_COLUMNS:
        raise ULBModelArtifactError("ULB feature schema does not match expected columns")
    if result.model.n_features_in_ != len(ULB_FEATURE_COLUMNS):
        raise ULBModelArtifactError(
            "Trained ULB estimator feature count does not match schema"
        )
    if not math.isfinite(metadata.classification_threshold) or not (
        0.0 <= metadata.classification_threshold <= 1.0
    ):
        raise ULBModelArtifactError("Invalid ULB classification threshold")


def persist_ulb_fraud_model(result: ULBTrainingResult) -> Path:
    """Atomically persist the ULB model and metadata under its version directory."""
    _validate_trained_result(result)
    metadata = result.metadata
    model_version = _validate_model_version(metadata.model_version)

    artifact_root = _artifact_root()
    artifact_root.mkdir(parents=True, exist_ok=True)
    model_directory = artifact_root / ULB_MODEL_NAME
    model_directory.mkdir(parents=True, exist_ok=True)
    resolved_model_directory = model_directory.resolve()
    if not _path_is_within(resolved_model_directory, artifact_root):
        raise ULBModelArtifactError(
            "Configured ULB model directory resolves outside the artifact root"
        )

    target_directory = resolved_model_directory / model_version
    if target_directory.exists() or target_directory.is_symlink():
        raise ULBModelArtifactError(
            f"ULB model version {model_version!r} is already persisted"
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
            "artifact_format_version": ULB_ARTIFACT_FORMAT_VERSION,
            "model_name": metadata.model_name,
            "model_version": model_version,
            "dataset_source": metadata.dataset_source,
            "dataset_summary": asdict(metadata.dataset_summary),
            "feature_schema": {
                "version": metadata.feature_schema_version,
                "columns": list(metadata.feature_columns),
            },
            "training_timestamp": metadata.training_timestamp.isoformat(),
            "evaluation_timestamp": metadata.evaluation_timestamp.isoformat(),
            "training_config": asdict(metadata.training_config),
            "split_strategy": metadata.split_strategy,
            "split_sizes": metadata.split_sizes,
            "class_distributions": metadata.class_distributions,
            "classification_threshold": metadata.classification_threshold,
            "threshold_selection_method": metadata.threshold_selection_method,
            "class_imbalance_strategy": metadata.class_imbalance_strategy,
            "train_metrics": asdict(metadata.train_metrics),
            "validation_metrics": asdict(metadata.validation_metrics),
            "test_metrics": asdict(metadata.test_metrics),
            "labels_are_synthetic": metadata.labels_are_synthetic,
            "is_upi_validated": metadata.is_upi_validated,
            "disclaimer": metadata.disclaimer,
            "model_sha256": model_digest,
        }
        _write_synced_json(staging_directory / "metadata.json", sidecar)
        try:
            staging_directory.rename(target_directory)
        except FileExistsError as error:
            raise ULBModelArtifactError(
                f"ULB model version {model_version!r} is already persisted"
            ) from error
    return target_directory


def load_trusted_ulb_fraud_model(
    model_version: str = ULB_MODEL_VERSION,
) -> PersistedULBModel:
    """Load one persisted ULB benchmark model version with checksum verification."""
    model_version = _validate_model_version(model_version)
    artifact_root = _artifact_root()
    model_directory = artifact_root / ULB_MODEL_NAME
    version_directory = model_directory / model_version
    try:
        resolved_model_directory = model_directory.resolve(strict=True)
        resolved_version_directory = version_directory.resolve(strict=True)
    except FileNotFoundError as error:
        raise UnknownULBModelVersionError(
            f"Unknown ULB model version {model_version!r}"
        ) from error

    if not _path_is_within(resolved_model_directory, artifact_root) or not (
        _path_is_within(resolved_version_directory, resolved_model_directory)
    ):
        raise ULBModelArtifactError(
            "ULB model version resolves outside the configured artifact directory"
        )

    metadata_path = resolved_version_directory / "metadata.json"
    model_path = resolved_version_directory / "model.joblib"
    if not metadata_path.is_file() or not model_path.is_file():
        raise ULBModelArtifactError("Persisted ULB model artifact is incomplete")

    try:
        raw = json.loads(metadata_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as error:
        raise ULBModelArtifactError(
            "ULB model metadata sidecar is missing or invalid JSON"
        ) from error

    required_keys = {
        "artifact_format_version",
        "model_name",
        "model_version",
        "dataset_source",
        "dataset_summary",
        "feature_schema",
        "training_timestamp",
        "classification_threshold",
        "class_distributions",
        "test_metrics",
        "labels_are_synthetic",
        "is_upi_validated",
        "disclaimer",
        "model_sha256",
    }
    if not isinstance(raw, dict) or not required_keys.issubset(raw):
        raise ULBModelArtifactError(
            "ULB model metadata sidecar has missing fields"
        )
    if raw["artifact_format_version"] != ULB_ARTIFACT_FORMAT_VERSION:
        raise ULBModelArtifactError("Unsupported ULB artifact format version")
    if raw["model_name"] != ULB_MODEL_NAME or raw["model_version"] != model_version:
        raise ULBModelArtifactError("ULB metadata name or version mismatch")
    if raw["labels_are_synthetic"] is not False or raw["is_upi_validated"] is not False:
        raise ULBModelArtifactError("Invalid ULB provenance flags in metadata")

    schema = raw["feature_schema"]
    if (
        not isinstance(schema, dict)
        or schema.get("version") != ULB_FEATURE_SCHEMA_VERSION
        or tuple(schema.get("columns", ())) != ULB_FEATURE_COLUMNS
    ):
        raise ULBModelArtifactError("ULB feature schema mismatch in metadata")

    model_digest = raw["model_sha256"]
    if not isinstance(model_digest, str) or not re.fullmatch(
        r"[0-9a-f]{64}", model_digest
    ):
        raise ULBModelArtifactError("Invalid ULB model checksum in metadata")
    if _sha256_file(model_path) != model_digest:
        raise ULBModelArtifactError(
            "Persisted ULB model checksum does not match its metadata"
        )

    try:
        training_timestamp = datetime.fromisoformat(raw["training_timestamp"])
    except (TypeError, ValueError) as error:
        raise ULBModelArtifactError(
            "Invalid training_timestamp in ULB metadata"
        ) from error

    try:
        model = joblib.load(model_path)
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
        raise ULBModelArtifactError(
            "Persisted ULB model artifact could not be deserialized"
        ) from error

    if (
        not isinstance(model, Pipeline)
        or not hasattr(model, "n_features_in_")
        or model.n_features_in_ != len(ULB_FEATURE_COLUMNS)
    ):
        raise ULBModelArtifactError(
            "Persisted ULB estimator does not match expected pipeline/feature count"
        )

    metadata = PersistedULBModelMetadata(
        model_name=raw["model_name"],
        model_version=raw["model_version"],
        dataset_source=raw["dataset_source"],
        training_timestamp=training_timestamp,
        feature_columns=tuple(schema["columns"]),
        feature_schema_version=schema["version"],
        classification_threshold=float(raw["classification_threshold"]),
        raw_row_count=int(raw["dataset_summary"]["raw_row_count"]),
        final_row_count=int(raw["dataset_summary"]["final_row_count"]),
        class_distributions=raw["class_distributions"],
        test_metrics=raw["test_metrics"],
        labels_are_synthetic=raw["labels_are_synthetic"],
        is_upi_validated=raw["is_upi_validated"],
        disclaimer=raw["disclaimer"],
    )
    return PersistedULBModel(model=model, metadata=metadata)
