from dataclasses import replace
from decimal import Decimal
from unittest.mock import patch

import numpy as np
import pytest

from app.services import fraud_ml_service
from app.services.fraud_ml_service import (
    FraudMLTrainingError,
    FraudMLTrainingResult,
    FraudMLTrainingConfig,
    train_and_evaluate_synthetic_fraud_model,
)
from app.services.synthetic_fraud_dataset import (
    SyntheticDatasetConfig,
    generate_synthetic_fraud_dataset,
    split_dataset_chronologically,
)


@pytest.fixture(scope="module")
def synthetic_dataset():
    config = replace(
        SyntheticDatasetConfig(),
        transaction_count=120,
        fraud_rate=Decimal("0.30"),
    )
    return generate_synthetic_fraud_dataset(config)


@pytest.fixture(scope="module")
def dataset_snapshot(synthetic_dataset):
    return (
        tuple(dict(row) for row in synthetic_dataset.feature_rows),
        synthetic_dataset.labels,
    )


@pytest.fixture(scope="module")
def training_result(synthetic_dataset, dataset_snapshot):
    with patch.object(
        fraud_ml_service,
        "generate_synthetic_fraud_dataset",
        return_value=synthetic_dataset,
    ):
        return train_and_evaluate_synthetic_fraud_model()


def _use_dataset(monkeypatch, dataset):
    monkeypatch.setattr(
        fraud_ml_service,
        "generate_synthetic_fraud_dataset",
        lambda config: dataset,
    )


def _run_on_dataset(monkeypatch, dataset):
    _use_dataset(monkeypatch, dataset)
    return train_and_evaluate_synthetic_fraud_model()


def _training_split(dataset):
    config = FraudMLTrainingConfig()
    return split_dataset_chronologically(
        dataset,
        train_fraction=config.train_fraction,
        validation_fraction=config.validation_fraction,
        embargo=config.embargo,
    )


def test_end_to_end_training_reports_test_metrics_and_split_distributions():
    result = train_and_evaluate_synthetic_fraud_model()

    assert isinstance(result, FraudMLTrainingResult)
    assert result.dataset_size == 300
    assert result.split_sizes == {
        "train": 104,
        "validation": 43,
        "test": 67,
    }
    assert result.purged_size == 86
    assert result.class_distributions == {
        "train": {"ordinary": 96, "fraud": 8},
        "validation": {"ordinary": 35, "fraud": 8},
        "test": {"ordinary": 61, "fraud": 6},
    }

    metrics = result.metadata.evaluation_metrics
    assert 0 <= metrics.precision <= 1
    assert 0 <= metrics.recall <= 1
    assert 0 <= metrics.f1_score <= 1
    assert 0 <= metrics.average_precision <= 1
    assert 0 <= metrics.roc_auc <= 1
    assert 0 <= metrics.classification_threshold <= 1
    assert sum(sum(row) for row in metrics.confusion_matrix) == 67
    assert metrics.classification_threshold == (
        result.metadata.classification_threshold
    )
    assert result.metadata.threshold_selection_method == (
        "Maximize validation F1; choose the highest threshold on ties"
    )
    assert result.metadata.labels_are_synthetic is True
    assert result.metadata.dataset_generator_version == (
        "role3-synthetic-fraud-v1"
    )
    assert result.metadata.dataset_seed == 20261202
    assert result.metadata.training_timestamp <= (
        result.metadata.evaluation_timestamp
    )
    assert result.metadata.split_configuration == FraudMLTrainingConfig()


def test_predictors_exclude_identifiers_labels_and_rule_score(
    synthetic_dataset,
    training_result,
):
    forbidden = {
        "transaction_id",
        "customer_id",
        "merchant_id",
        "fraud_label",
        "label",
        "risk_score",
        "fraud_risk_score",
        "rule_based_risk_score",
    }
    assert forbidden.isdisjoint(training_result.metadata.feature_columns)
    assert (
        training_result.metadata.feature_columns
        == synthetic_dataset.predictor_columns
    )
    assert all(
        tuple(row) == synthetic_dataset.predictor_columns
        for row in synthetic_dataset.feature_rows
    )
    assert any(
        column.endswith("_INR")
        for column in training_result.metadata.feature_columns
    )
    assert any(
        column.endswith("_USD")
        for column in training_result.metadata.feature_columns
    )


def test_preprocessing_is_fitted_only_on_training_rows(
    synthetic_dataset,
    monkeypatch,
):
    split = _training_split(synthetic_dataset)
    rows = [dict(row) for row in synthetic_dataset.feature_rows]
    target_column = "customer_transaction_count_5m"
    for index in split.train_indices:
        rows[index][target_column] = Decimal("0")
    training_indices = set(split.train_indices)
    for index in range(len(rows)):
        if index not in training_indices:
            rows[index][target_column] = Decimal("1000000")
    modified_dataset = replace(synthetic_dataset, feature_rows=tuple(rows))

    result = _run_on_dataset(monkeypatch, modified_dataset)
    numeric = result.model.named_steps["preprocessor"].named_transformers_[
        "numeric"
    ]
    imputer = numeric.named_steps["imputer"]
    numeric_columns = [
        column
        for column in modified_dataset.predictor_columns
        if column != "currency"
    ]
    target_index = numeric_columns.index(target_column)
    all_row_values = [
        float(row[target_column]) for row in modified_dataset.feature_rows
    ]

    assert imputer.statistics_[target_index] == 0
    assert np.median(all_row_values) == 1_000_000
    assert imputer.statistics_[target_index] != np.median(all_row_values)


def test_missing_numeric_and_unseen_categorical_values_are_supported(
    synthetic_dataset,
    monkeypatch,
):
    split = _training_split(synthetic_dataset)
    rows = [dict(row) for row in synthetic_dataset.feature_rows]
    rows[split.train_indices[0]]["customer_amount_z_score"] = None
    rows[split.train_indices[1]]["currency"] = None
    rows[split.test_indices[0]]["currency"] = "JPY"
    modified_dataset = replace(synthetic_dataset, feature_rows=tuple(rows))

    result = _run_on_dataset(monkeypatch, modified_dataset)
    predictions = result.model.predict_proba(
        fraud_ml_service._feature_matrix(
            modified_dataset,
            result.metadata.feature_columns,
        )[list(split.test_indices)]
    )

    assert np.isfinite(predictions).all()
    assert result.metadata.feature_columns[0] == "currency"


def test_class_imbalance_uses_training_only_balanced_weights(
    training_result,
):
    assert (
        training_result.model.named_steps["classifier"].class_weight
        == "balanced"
    )
    assert "training labels only" in (
        training_result.metadata.class_imbalance_strategy
    )
    assert (
        training_result.class_distributions["train"]["ordinary"]
        > training_result.class_distributions["train"]["fraud"]
    )


def test_threshold_selection_is_unaffected_by_final_test_labels(
    synthetic_dataset,
    monkeypatch,
):
    split = _training_split(synthetic_dataset)
    baseline = _run_on_dataset(monkeypatch, synthetic_dataset)
    changed_labels = list(synthetic_dataset.labels)
    for index in split.test_indices:
        changed_labels[index] = 1 - changed_labels[index]
    changed_dataset = replace(
        synthetic_dataset,
        labels=tuple(changed_labels),
    )
    changed = _run_on_dataset(monkeypatch, changed_dataset)

    assert baseline.metadata.classification_threshold == (
        changed.metadata.classification_threshold
    )
    assert baseline.metadata.evaluation_metrics.validation_f1_at_threshold == (
        changed.metadata.evaluation_metrics.validation_f1_at_threshold
    )


def test_one_class_split_fails_with_split_name(
    synthetic_dataset,
    monkeypatch,
):
    split = _training_split(synthetic_dataset)
    labels = list(synthetic_dataset.labels)
    for index in split.validation_indices:
        labels[index] = 0
    one_class_dataset = replace(synthetic_dataset, labels=tuple(labels))
    _use_dataset(monkeypatch, one_class_dataset)

    with pytest.raises(
        FraudMLTrainingError,
        match="validation split must contain both ordinary and fraud labels",
    ):
        train_and_evaluate_synthetic_fraud_model()


def test_repeated_training_is_deterministic(
    synthetic_dataset,
    training_result,
    monkeypatch,
):
    second = _run_on_dataset(monkeypatch, synthetic_dataset)

    assert training_result.metadata.evaluation_metrics == (
        second.metadata.evaluation_metrics
    )
    assert training_result.model.named_steps["classifier"].coef_.tolist() == (
        second.model.named_steps["classifier"].coef_.tolist()
    )
    assert training_result.model.named_steps["classifier"].intercept_.tolist() == (
        second.model.named_steps["classifier"].intercept_.tolist()
    )


def test_training_does_not_mutate_dataset_rows_or_labels(
    synthetic_dataset,
    dataset_snapshot,
    training_result,
):
    original_rows, original_labels = dataset_snapshot

    assert synthetic_dataset.feature_rows == original_rows
    assert synthetic_dataset.labels == original_labels
