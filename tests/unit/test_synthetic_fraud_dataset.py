from dataclasses import replace
from datetime import datetime, timedelta
from decimal import Decimal

import pytest

from app.services.synthetic_fraud_dataset import (
    SyntheticDatasetConfig,
    generate_synthetic_fraud_dataset,
    split_dataset_chronologically,
)


def _small_config(**overrides):
    config = SyntheticDatasetConfig(
        seed=417,
        transaction_count=24,
        customer_count=6,
        merchant_count=3,
        start_at=datetime(2026, 1, 1),
        duration=timedelta(days=30),
        currencies=("INR", "USD"),
        fraud_rate=Decimal("0.25"),
        label_horizon=timedelta(days=7),
    )
    return replace(config, **overrides)


def test_same_seed_and_configuration_produce_identical_datasets():
    config = _small_config()

    first = generate_synthetic_fraud_dataset(config)
    second = generate_synthetic_fraud_dataset(config)

    assert first == second
    assert len(first.feature_rows) == config.transaction_count
    assert sum(first.labels) == first.metadata.fraud_label_count


def test_labels_are_independent_of_outcomes_and_feature_values():
    baseline_config = _small_config(
        transaction_count=40,
        duration=timedelta(days=2),
        provider_failure_rate=Decimal("0"),
        suspicious_amount_multiplier=Decimal("2"),
    )
    changed_config = replace(
        baseline_config,
        provider_failure_rate=Decimal("1"),
        suspicious_amount_multiplier=Decimal("20"),
    )

    baseline = generate_synthetic_fraud_dataset(baseline_config)
    changed = generate_synthetic_fraud_dataset(changed_config)

    assert baseline.labels == changed.labels
    assert baseline.feature_rows != changed.feature_rows
    assert all(
        "fraud_label" not in row
        and "risk_score" not in row
        and "transaction_id" not in row
        and "customer_id" not in row
        and "merchant_id" not in row
        for row in baseline.feature_rows
    )


def test_point_in_time_rows_exclude_current_and_future_activity():
    dataset = generate_synthetic_fraud_dataset(_small_config())
    first = dataset.feature_rows[0]
    first_metadata = dataset.sample_metadata[0]

    assert first_metadata.reference_timestamp == min(
        item.reference_timestamp for item in dataset.sample_metadata
    )
    assert first["customer_transaction_count_5m"] == 0
    assert first["customer_transaction_count_24h"] == 0
    assert first["merchant_transaction_count_24h"] == 0
    assert first["transaction_attempt_count_5m"] == 0
    assert first_metadata.label_available_at == (
        first_metadata.reference_timestamp
        + dataset.metadata.configuration.label_horizon
    )


def test_flattening_preserves_missing_values_and_currency_columns():
    dataset = generate_synthetic_fraud_dataset(
        _small_config(
            transaction_count=1,
            customer_count=1,
            merchant_count=1,
            fraud_rate=Decimal("0"),
        )
    )
    row = dataset.feature_rows[0]

    assert row["customer_amount_sample_count"] == 0
    assert row["customer_amount_historical_mean"] is None
    assert row["customer_amount_z_score"] is None
    assert row["customer_successful_refund_amount_ratio_INR"] is None
    assert row["customer_transaction_amount_5m_INR"] == Decimal("0")
    assert "customer_transaction_amount_24h_INR" in dataset.predictor_columns
    assert "customer_transaction_amount_24h_USD" in dataset.predictor_columns
    assert "customer_transaction_amount_24h" not in dataset.predictor_columns
    assert all(tuple(row) == dataset.predictor_columns for row in dataset.feature_rows)


def test_dataset_metadata_and_default_size_are_reproducible():
    dataset = generate_synthetic_fraud_dataset()

    assert len(dataset.feature_rows) == 300
    assert len(dataset.labels) == 300
    assert dataset.metadata.fraud_label_count == 24
    assert dataset.metadata.ordinary_label_count == 276
    assert len(dataset.predictor_columns) == 49
    assert dataset.metadata.seed == 20261202
    assert dataset.metadata.generator_version == "role3-synthetic-fraud-v1"
    assert dataset.metadata.time_range_start == datetime(2026, 1, 1)
    assert dataset.metadata.time_range_end == datetime(2026, 3, 2)
    assert dataset.metadata.label_observation_end == datetime(2026, 3, 9)
    assert "independent seeded latent-scenario" in (
        dataset.metadata.label_generation_method.lower()
    )


def test_chronological_split_purges_labels_that_cross_boundaries():
    dataset = generate_synthetic_fraud_dataset(
        _small_config(
            transaction_count=60,
            customer_count=10,
            merchant_count=4,
            duration=timedelta(days=60),
        )
    )
    embargo = timedelta(days=1)
    split = split_dataset_chronologically(
        dataset,
        train_fraction=0.60,
        validation_fraction=0.20,
        embargo=embargo,
    )

    train = set(split.train_indices)
    validation = set(split.validation_indices)
    test = set(split.test_indices)
    purged = set(split.purged_indices)
    assert not train & validation
    assert not train & test
    assert not validation & test
    assert train | validation | test | purged == set(
        range(len(dataset.feature_rows))
    )
    assert purged
    assert all(
        dataset.sample_metadata[index].label_available_at + embargo
        <= split.validation_start
        for index in split.train_indices
    )
    assert all(
        dataset.sample_metadata[index].label_available_at + embargo
        <= split.test_start
        for index in split.validation_indices
    )
    assert all(
        dataset.sample_metadata[index].label_available_at + embargo
        <= split.observation_end
        for index in split.test_indices
    )
    assert all(
        dataset.sample_metadata[index].reference_timestamp
        < dataset.sample_metadata[next_index].reference_timestamp
        for partition in (split.train_indices, split.validation_indices, split.test_indices)
        for index, next_index in zip(partition, partition[1:])
    )


@pytest.mark.parametrize(
    "config",
    [
        {"transaction_count": 0},
        {"customer_count": 0},
        {"fraud_rate": Decimal("1.1")},
        {"currencies": ("INR", "INR")},
        {"label_horizon": timedelta(days=-1)},
    ],
)
def test_invalid_dataset_configuration_is_rejected(config):
    with pytest.raises(ValueError):
        _small_config(**config)
