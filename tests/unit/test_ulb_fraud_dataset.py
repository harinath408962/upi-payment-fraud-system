from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from app.core.config import settings
from app.services.ulb_fraud_dataset import (
    ULB_FEATURE_COLUMNS,
    ULB_TARGET_COLUMN,
    ULBDatasetNotFoundError,
    ULBDatasetValidationError,
    load_ulb_fraud_dataset,
)
from app.services.ulb_fraud_ml_service import (
    ULB_MODEL_NAME,
    ULBModelArtifactError,
    ULBTrainingConfig,
    UnknownULBModelVersionError,
    load_trusted_ulb_fraud_model,
    persist_ulb_fraud_model,
    split_ulb_dataset_stratified,
    train_and_evaluate_ulb_fraud_model,
)


def _make_synthetic_ulb_frame(
    rows: int = 100,
    fraud_count: int = 15,
    *,
    include_duplicates: bool = False,
) -> pd.DataFrame:
    rng = np.random.default_rng(42)
    data: dict[str, np.ndarray] = {
        "Time": np.linspace(0.0, 10000.0, rows),
        "Amount": rng.uniform(1.0, 500.0, size=rows),
    }
    labels = np.zeros(rows, dtype=int)
    labels[:fraud_count] = 1
    rng.shuffle(labels)

    for index in range(1, 29):
        col = f"V{index}"
        values = rng.normal(0.0, 1.0, size=rows)
        if index in (1, 2, 3):
            values = values + labels * 3.0
        data[col] = values

    data[ULB_TARGET_COLUMN] = labels
    df = pd.DataFrame(data)
    if include_duplicates:
        df = pd.concat([df, df.iloc[[0, 1]]], ignore_index=True)
    return df


def _write_csv(tmp_path: Path, df: pd.DataFrame, name: str = "creditcard.csv") -> Path:
    csv_path = tmp_path / name
    df.to_csv(csv_path, index=False)
    return csv_path


def test_load_ulb_dataset_validates_and_deduplicates(tmp_path):
    df = _make_synthetic_ulb_frame(rows=60, fraud_count=10, include_duplicates=True)
    csv_path = _write_csv(tmp_path, df)

    loaded = load_ulb_fraud_dataset(csv_path, deduplicate_exact_duplicates=True)

    assert loaded.feature_columns == ULB_FEATURE_COLUMNS
    assert loaded.target_column == ULB_TARGET_COLUMN
    assert loaded.summary.raw_row_count == 62
    assert loaded.summary.duplicate_row_count == 2
    assert loaded.summary.final_row_count == 60
    assert loaded.summary.missing_value_count == 0
    assert loaded.summary.raw_class_distribution["fraud"] >= 10
    assert loaded.summary.final_class_distribution == {"legitimate": 50, "fraud": 10}
    assert loaded.summary.final_fraud_percentage == pytest.approx(10 / 60 * 100)


def test_load_ulb_dataset_missing_file_raises_actionable_error(tmp_path):
    missing_path = tmp_path / "does_not_exist.csv"
    with pytest.raises(ULBDatasetNotFoundError, match="not found"):
        load_ulb_fraud_dataset(missing_path)


def test_load_ulb_dataset_missing_required_column_raises(tmp_path):
    df = _make_synthetic_ulb_frame(rows=20, fraud_count=5).drop(columns=["V28"])
    csv_path = _write_csv(tmp_path, df)

    with pytest.raises(ULBDatasetValidationError, match="missing required columns"):
        load_ulb_fraud_dataset(csv_path)


def test_load_ulb_dataset_invalid_labels_raises(tmp_path):
    df = _make_synthetic_ulb_frame(rows=20, fraud_count=5)
    df.loc[0, "Class"] = 2
    csv_path = _write_csv(tmp_path, df)

    with pytest.raises(ULBDatasetValidationError, match="invalid labels"):
        load_ulb_fraud_dataset(csv_path)


def test_load_ulb_dataset_missing_values_raises(tmp_path):
    df = _make_synthetic_ulb_frame(rows=20, fraud_count=5)
    df.loc[0, "Amount"] = np.nan
    csv_path = _write_csv(tmp_path, df)

    with pytest.raises(ULBDatasetValidationError, match="missing values"):
        load_ulb_fraud_dataset(csv_path)


def test_stratified_split_prevents_leakage_and_preserves_shapes(tmp_path):
    df = _make_synthetic_ulb_frame(rows=100, fraud_count=20)
    csv_path = _write_csv(tmp_path, df)
    loaded = load_ulb_fraud_dataset(csv_path)
    config = ULBTrainingConfig(
        random_state=123,
        train_fraction=0.6,
        validation_fraction=0.2,
        test_fraction=0.2,
    )

    x_train, x_val, x_test, y_train, y_val, y_test = split_ulb_dataset_stratified(
        loaded, config
    )

    assert x_train.shape == (60, 30)
    assert x_val.shape == (20, 30)
    assert x_test.shape == (20, 30)
    assert int(y_train.sum()) == 12
    assert int(y_val.sum()) == 4
    assert int(y_test.sum()) == 4


def test_training_is_reproducible_and_computes_all_metrics(tmp_path):
    df = _make_synthetic_ulb_frame(rows=150, fraud_count=25)
    csv_path = _write_csv(tmp_path, df)
    config = ULBTrainingConfig(random_state=99, max_iterations=500)

    first = train_and_evaluate_ulb_fraud_model(csv_path, config, model_version="1.0.0")
    second = train_and_evaluate_ulb_fraud_model(csv_path, config, model_version="1.0.0")

    assert first.metadata.model_name == ULB_MODEL_NAME
    assert first.metadata.labels_are_synthetic is False
    assert first.metadata.is_upi_validated is False
    assert first.metadata.classification_threshold == pytest.approx(
        second.metadata.classification_threshold
    )
    assert first.metadata.test_metrics.f1_score == pytest.approx(
        second.metadata.test_metrics.f1_score
    )
    assert first.metadata.test_metrics.average_precision == pytest.approx(
        second.metadata.test_metrics.average_precision
    )
    assert first.metadata.test_metrics.roc_auc == pytest.approx(
        second.metadata.test_metrics.roc_auc
    )
    cm = first.metadata.test_metrics.confusion_matrix
    assert (
        cm[0][0] + cm[0][1] + cm[1][0] + cm[1][1]
        == first.metadata.split_sizes["test"]
    )


def test_persist_and_load_ulb_model_roundtrip_and_checksum(tmp_path, monkeypatch):
    df = _make_synthetic_ulb_frame(rows=120, fraud_count=20)
    csv_path = _write_csv(tmp_path, df)
    artifact_dir = tmp_path / "artifacts"
    monkeypatch.setattr(settings, "FRAUD_MODEL_ARTIFACT_DIR", artifact_dir)

    result = train_and_evaluate_ulb_fraud_model(csv_path, model_version="1.0.0")
    saved_dir = persist_ulb_fraud_model(result)

    assert saved_dir == (artifact_dir / ULB_MODEL_NAME / "1.0.0").resolve()
    loaded = load_trusted_ulb_fraud_model("1.0.0")
    assert loaded.metadata.model_name == ULB_MODEL_NAME
    assert loaded.metadata.model_version == "1.0.0"
    assert loaded.metadata.labels_are_synthetic is False
    assert loaded.metadata.is_upi_validated is False
    assert loaded.metadata.feature_columns == ULB_FEATURE_COLUMNS

    # Tamper with model.joblib and confirm checksum verification rejects it.
    (saved_dir / "model.joblib").write_bytes(b"corrupted")
    with pytest.raises(ULBModelArtifactError, match="checksum"):
        load_trusted_ulb_fraud_model("1.0.0")


def test_load_unknown_ulb_model_version_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "FRAUD_MODEL_ARTIFACT_DIR", tmp_path / "empty")
    with pytest.raises(UnknownULBModelVersionError):
        load_trusted_ulb_fraud_model("9.9.9")
