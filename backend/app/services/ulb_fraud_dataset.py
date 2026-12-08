"""Loader and validator for the ULB European Credit Card Fraud dataset.

This dataset contains anonymized real-world credit-card transactions (PCA
features V1-V28, Time, Amount, Class). It is NOT a UPI transaction dataset
and is used strictly as an offline real-world fraud benchmark.
"""

from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd

from app.core.config import settings


ULB_DATASET_SOURCE = "ULB European Credit Card Fraud Detection (mlg-ulb/creditcardfraud)"
ULB_PCA_FEATURES: tuple[str, ...] = tuple(f"V{index}" for index in range(1, 29))
ULB_FEATURE_COLUMNS: tuple[str, ...] = ("Time", *ULB_PCA_FEATURES, "Amount")
ULB_TARGET_COLUMN = "Class"
ULB_REQUIRED_COLUMNS: tuple[str, ...] = (*ULB_FEATURE_COLUMNS, ULB_TARGET_COLUMN)
_VALID_LABELS = {0, 1}


class ULBDatasetError(ValueError):
    """Base error for ULB fraud dataset loading and validation failures."""


class ULBDatasetNotFoundError(FileNotFoundError, ULBDatasetError):
    """Raised when the configured ULB CSV file cannot be found."""


class ULBDatasetValidationError(ULBDatasetError):
    """Raised when the ULB CSV fails schema, type, or label validation."""


@dataclass(frozen=True)
class ULBDatasetSummary:
    dataset_path: str
    dataset_source: str
    column_count: int
    raw_row_count: int
    raw_class_distribution: dict[str, int]
    raw_fraud_percentage: float
    duplicate_row_count: int
    duplicate_class_distribution: dict[str, int]
    deduplicated: bool
    final_row_count: int
    final_class_distribution: dict[str, int]
    final_fraud_percentage: float
    missing_value_count: int
    time_min: float
    time_max: float
    amount_min: float
    amount_max: float


@dataclass(frozen=True)
class ULBLoadedDataset:
    dataframe: pd.DataFrame
    feature_columns: tuple[str, ...]
    target_column: str
    summary: ULBDatasetSummary


def resolve_ulb_dataset_path(dataset_path: str | Path | None = None) -> Path:
    """Resolve the ULB CSV path relative to the repository root when relative."""
    project_root = Path(__file__).resolve().parents[3]
    configured = (
        Path(settings.ULB_FRAUD_DATASET_PATH)
        if dataset_path is None
        else Path(dataset_path)
    ).expanduser()
    if not configured.is_absolute():
        configured = project_root / configured
    return configured.resolve()


def _class_counts(series: pd.Series) -> dict[str, int]:
    counts = series.value_counts().to_dict()
    return {
        "legitimate": int(counts.get(0, 0)),
        "fraud": int(counts.get(1, 0)),
    }


def _fraud_percentage(counts: dict[str, int], total_rows: int) -> float:
    if total_rows <= 0:
        return 0.0
    return float((counts["fraud"] / total_rows) * 100.0)


def load_ulb_fraud_dataset(
    dataset_path: str | Path | None = None,
    *,
    deduplicate_exact_duplicates: bool = True,
) -> ULBLoadedDataset:
    """Load and validate the ULB credit-card fraud CSV without modifying disk."""
    resolved_path = resolve_ulb_dataset_path(dataset_path)
    if not resolved_path.is_file():
        raise ULBDatasetNotFoundError(
            f"ULB dataset CSV not found at {resolved_path}. "
            "Place creditcard.csv there or set ULB_FRAUD_DATASET_PATH."
        )

    try:
        df = pd.read_csv(resolved_path)
    except (OSError, pd.errors.EmptyDataError, pd.errors.ParserError) as error:
        raise ULBDatasetValidationError(
            f"Failed to read ULB dataset CSV at {resolved_path}: {error}"
        ) from error

    if df.empty:
        raise ULBDatasetValidationError("ULB dataset CSV contains no rows")

    missing_columns = [
        column for column in ULB_REQUIRED_COLUMNS if column not in df.columns
    ]
    if missing_columns:
        raise ULBDatasetValidationError(
            f"ULB dataset is missing required columns: {missing_columns}"
        )

    # Keep only canonical columns in deterministic order.
    df = df.loc[:, list(ULB_REQUIRED_COLUMNS)].copy()

    missing_value_count = int(df.isna().sum().sum())
    if missing_value_count > 0:
        raise ULBDatasetValidationError(
            f"ULB dataset contains {missing_value_count} missing values"
        )

    for column in ULB_FEATURE_COLUMNS:
        if not pd.api.types.is_numeric_dtype(df[column]):
            raise ULBDatasetValidationError(
                f"Feature column {column!r} must be numeric"
            )
        values = df[column].to_numpy(dtype=float, copy=False)
        if not np.isfinite(values).all():
            raise ULBDatasetValidationError(
                f"Feature column {column!r} contains non-finite values"
            )

    if not pd.api.types.is_numeric_dtype(df[ULB_TARGET_COLUMN]):
        raise ULBDatasetValidationError("Target column 'Class' must be numeric")

    target_float = df[ULB_TARGET_COLUMN].to_numpy(dtype=float, copy=False)
    if not np.isfinite(target_float).all() or not np.all(
        np.floor(target_float) == target_float
    ):
        raise ULBDatasetValidationError(
            "Target column 'Class' must contain integer labels 0 or 1"
        )

    df[ULB_TARGET_COLUMN] = df[ULB_TARGET_COLUMN].astype(int)
    observed_labels = set(df[ULB_TARGET_COLUMN].unique().tolist())
    if not observed_labels.issubset(_VALID_LABELS):
        raise ULBDatasetValidationError(
            f"Target column 'Class' contains invalid labels: {sorted(observed_labels)}"
        )
    if observed_labels != _VALID_LABELS:
        raise ULBDatasetValidationError(
            "ULB dataset must contain both legitimate (0) and fraud (1) labels"
        )

    raw_row_count = int(len(df))
    raw_class_distribution = _class_counts(df[ULB_TARGET_COLUMN])
    raw_fraud_percentage = _fraud_percentage(raw_class_distribution, raw_row_count)

    duplicate_mask = df.duplicated(keep="first")
    duplicate_row_count = int(duplicate_mask.sum())
    duplicate_class_distribution = _class_counts(
        df.loc[duplicate_mask, ULB_TARGET_COLUMN]
    )

    if deduplicate_exact_duplicates and duplicate_row_count > 0:
        df = df.drop_duplicates(keep="first").reset_index(drop=True)
    else:
        df = df.reset_index(drop=True)

    final_row_count = int(len(df))
    final_class_distribution = _class_counts(df[ULB_TARGET_COLUMN])
    final_fraud_percentage = _fraud_percentage(
        final_class_distribution,
        final_row_count,
    )

    summary = ULBDatasetSummary(
        dataset_path=str(resolved_path),
        dataset_source=ULB_DATASET_SOURCE,
        column_count=int(df.shape[1]),
        raw_row_count=raw_row_count,
        raw_class_distribution=raw_class_distribution,
        raw_fraud_percentage=raw_fraud_percentage,
        duplicate_row_count=duplicate_row_count,
        duplicate_class_distribution=duplicate_class_distribution,
        deduplicated=deduplicate_exact_duplicates,
        final_row_count=final_row_count,
        final_class_distribution=final_class_distribution,
        final_fraud_percentage=final_fraud_percentage,
        missing_value_count=missing_value_count,
        time_min=float(df["Time"].min()),
        time_max=float(df["Time"].max()),
        amount_min=float(df["Amount"].min()),
        amount_max=float(df["Amount"].max()),
    )

    return ULBLoadedDataset(
        dataframe=df,
        feature_columns=ULB_FEATURE_COLUMNS,
        target_column=ULB_TARGET_COLUMN,
        summary=summary,
    )
