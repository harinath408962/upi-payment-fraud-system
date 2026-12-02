from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import random
from typing import TypeAlias

from sqlalchemy import create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from app.db.session import Base
from app.models.customer import Customer
from app.models.merchant import Merchant
from app.models.payment_attempt import PaymentAttempt
from app.models.payment_method import PaymentMethod
from app.models.payment_transaction import PaymentTransaction
from app.models.refund import Refund
from app.models.retry_attempt import RetryAttempt
from app.services.fraud_feature_service import (
    TransactionFraudFeatures,
    get_transaction_fraud_features,
)


GENERATOR_VERSION = "role3-synthetic-fraud-v1"
_CURRENCIES = ("INR", "USD")
_WINDOWS = ("5m", "1h", "24h")
_AMOUNT_DEVIATION_FIELDS = (
    "sample_count",
    "historical_mean",
    "signed_deviation",
    "absolute_deviation",
    "standard_deviation",
    "z_score",
)
_ZERO = Decimal("0")
FeatureValue: TypeAlias = str | int | Decimal | None


@dataclass(frozen=True)
class SyntheticDatasetConfig:
    seed: int = 20261202
    transaction_count: int = 300
    customer_count: int = 20
    merchant_count: int = 6
    start_at: datetime = datetime(2026, 1, 1)
    duration: timedelta = timedelta(days=60)
    currencies: tuple[str, ...] = _CURRENCIES
    fraud_rate: Decimal = Decimal("0.08")
    label_horizon: timedelta = timedelta(days=7)
    provider_failure_rate: Decimal = Decimal("0.25")
    suspicious_amount_multiplier: Decimal = Decimal("8")

    def __post_init__(self) -> None:
        if self.transaction_count < 1:
            raise ValueError("transaction_count must be positive")
        if self.customer_count < 1 or self.merchant_count < 1:
            raise ValueError("customer_count and merchant_count must be positive")
        if self.duration < timedelta(days=1):
            raise ValueError("duration must be at least one day")
        if self.label_horizon < timedelta(0):
            raise ValueError("label_horizon cannot be negative")
        if (
            not self.currencies
            or len(set(self.currencies)) != len(self.currencies)
            or any(
                len(currency) != 3 or not currency.isalpha()
                or currency != currency.upper()
                for currency in self.currencies
            )
        ):
            raise ValueError("currencies must be unique uppercase 3-letter codes")
        for name, value in (
            ("fraud_rate", self.fraud_rate),
            ("provider_failure_rate", self.provider_failure_rate),
        ):
            if not value.is_finite() or not _ZERO <= value <= Decimal("1"):
                raise ValueError(f"{name} must be between 0 and 1")
        if (
            not self.suspicious_amount_multiplier.is_finite()
            or self.suspicious_amount_multiplier < Decimal("1")
        ):
            raise ValueError("suspicious_amount_multiplier must be at least 1")
        if self.start_at.utcoffset() is not None:
            object.__setattr__(
                self,
                "start_at",
                self.start_at.astimezone(timezone.utc).replace(tzinfo=None),
            )


@dataclass(frozen=True)
class SyntheticSampleMetadata:
    transaction_id: int
    customer_id: int
    merchant_id: int
    reference_timestamp: datetime
    label_available_at: datetime


@dataclass(frozen=True)
class SyntheticDatasetMetadata:
    seed: int
    generator_version: str
    time_range_start: datetime
    time_range_end: datetime
    label_observation_end: datetime
    configuration: SyntheticDatasetConfig
    label_generation_method: str
    fraud_label_count: int
    ordinary_label_count: int


@dataclass(frozen=True)
class SyntheticFraudDataset:
    feature_rows: tuple[dict[str, FeatureValue], ...]
    labels: tuple[int, ...]
    sample_metadata: tuple[SyntheticSampleMetadata, ...]
    predictor_columns: tuple[str, ...]
    metadata: SyntheticDatasetMetadata


@dataclass(frozen=True)
class ChronologicalDatasetSplit:
    train_indices: tuple[int, ...]
    validation_indices: tuple[int, ...]
    test_indices: tuple[int, ...]
    purged_indices: tuple[int, ...]
    validation_start: datetime
    test_start: datetime
    observation_end: datetime


@dataclass(frozen=True)
class _TransactionPlan:
    transaction_id: int
    customer_id: int
    merchant_id: int
    amount: Decimal
    currency: str
    created_at: datetime
    fraud_label: int


def _derived_seed(seed: int, stream: int) -> int:
    return seed + stream * 1_000_003


def _fraud_labels(config: SyntheticDatasetConfig) -> tuple[int, ...]:
    fraud_count = int(
        (Decimal(config.transaction_count) * config.fraud_rate).to_integral_value(
            rounding=ROUND_HALF_UP,
        )
    )
    rng = random.Random(_derived_seed(config.seed, 1))
    selected = set(rng.sample(range(config.transaction_count), fraud_count))
    return tuple(
        1 if index in selected else 0
        for index in range(config.transaction_count)
    )


def _predictor_columns(currencies: tuple[str, ...]) -> tuple[str, ...]:
    columns = ["currency"]
    for entity in ("customer", "merchant"):
        for window in _WINDOWS:
            columns.append(f"{entity}_transaction_count_{window}")
            columns.extend(
                f"{entity}_transaction_amount_{window}_{currency}"
                for currency in currencies
            )
        columns.extend(
            f"{entity}_amount_{field}"
            for field in _AMOUNT_DEVIATION_FIELDS
        )
        columns.extend(
            [
                f"{entity}_recent_failed_provider_attempt_count",
                f"{entity}_recent_retry_count",
                f"{entity}_attempt_count_5m",
                f"{entity}_prior_payment_count",
                f"{entity}_prior_refund_count",
                f"{entity}_refunds_per_payment",
            ]
        )
        columns.extend(
            f"{entity}_successful_refund_amount_ratio_{currency}"
            for currency in currencies
        )
    columns.extend(
        [
            "customer_distinct_payment_method_count",
            "transaction_attempt_count_5m",
        ]
    )
    return tuple(columns)


def _flatten_features(
    features: TransactionFraudFeatures,
    currencies: tuple[str, ...],
    predictor_columns: tuple[str, ...],
) -> dict[str, FeatureValue]:
    row: dict[str, FeatureValue] = {"currency": features["currency"]}
    for entity in ("customer", "merchant"):
        entity_features = features[entity]
        for window in _WINDOWS:
            activity = entity_features["transaction_windows"][window]
            row[f"{entity}_transaction_count_{window}"] = (
                activity["transaction_count"]
            )
            for currency in currencies:
                # Missing currency keys mean there was no amount in that
                # currency during the window, not missing historical data.
                row[f"{entity}_transaction_amount_{window}_{currency}"] = (
                    activity["amount_by_currency"].get(currency, _ZERO)
                )

        deviation = entity_features["historical_amount_deviation"]
        for field in _AMOUNT_DEVIATION_FIELDS:
            row[f"{entity}_amount_{field}"] = deviation[field]

        row[f"{entity}_recent_failed_provider_attempt_count"] = (
            entity_features["recent_failed_provider_attempt_count"]
        )
        row[f"{entity}_recent_retry_count"] = entity_features[
            "recent_retry_count"
        ]
        row[f"{entity}_attempt_count_5m"] = entity_features["attempt_count_5m"]

        refund_history = entity_features["refund_history"]
        row[f"{entity}_prior_payment_count"] = refund_history[
            "prior_payment_count"
        ]
        row[f"{entity}_prior_refund_count"] = refund_history[
            "prior_refund_count"
        ]
        row[f"{entity}_refunds_per_payment"] = refund_history[
            "refunds_per_payment"
        ]
        for currency in currencies:
            row[
                f"{entity}_successful_refund_amount_ratio_{currency}"
            ] = refund_history[
                "successful_refund_amount_ratio_by_currency"
            ].get(currency)

    row["customer_distinct_payment_method_count"] = features[
        "customer_distinct_payment_method_count"
    ]
    row["transaction_attempt_count_5m"] = features[
        "transaction_attempt_count_5m"
    ]
    return {column: row[column] for column in predictor_columns}


def _create_entities(
    db: Session,
    config: SyntheticDatasetConfig,
    profile_rng: random.Random,
) -> dict[int, list[int]]:
    start_at = config.start_at
    customers = [
        Customer(
            customer_id=customer_id,
            customer_name=f"Synthetic Customer {customer_id}",
            email=f"customer-{customer_id}@synthetic.test",
            phone=f"910{customer_id:08d}",
            created_at=start_at - timedelta(days=30 + profile_rng.randrange(90)),
        )
        for customer_id in range(1, config.customer_count + 1)
    ]
    merchants = [
        Merchant(
            merchant_id=merchant_id,
            merchant_name=f"Synthetic Merchant {merchant_id}",
            email=f"merchant-{merchant_id}@synthetic.test",
            phone=f"920{merchant_id:08d}",
            business_type=("Retail", "Services", "Food")[
                (merchant_id - 1) % 3
            ],
            status="ACTIVE",
            created_at=start_at - timedelta(days=90 + profile_rng.randrange(180)),
        )
        for merchant_id in range(1, config.merchant_count + 1)
    ]

    methods_by_customer: dict[int, list[int]] = {}
    payment_methods = []
    payment_method_id = 1
    for customer in customers:
        method_count = 1 + profile_rng.randrange(3)
        customer_method_ids = []
        for _ in range(method_count):
            method_id = payment_method_id
            customer_method_ids.append(method_id)
            payment_methods.append(
                PaymentMethod(
                    payment_method_id=method_id,
                    customer_id=customer.customer_id,
                    method_type=("UPI", "BANK_ACCOUNT", "WALLET")[
                        profile_rng.randrange(3)
                    ],
                    payment_token=f"SYNTHETIC-TOKEN-{method_id}",
                    display_identifier=f"SYNTHETIC-METHOD-{method_id}",
                    status="ACTIVE",
                    created_at=start_at
                    - timedelta(days=1 + profile_rng.randrange(120)),
                )
            )
            payment_method_id += 1
        methods_by_customer[customer.customer_id] = customer_method_ids

    db.add_all([*customers, *merchants, *payment_methods])
    db.flush()
    return methods_by_customer


def _transaction_plans(
    config: SyntheticDatasetConfig,
    labels: tuple[int, ...],
    behavior_rng: random.Random,
) -> list[_TransactionPlan]:
    start_at = config.start_at
    duration_seconds = int(config.duration.total_seconds())
    fraud_count = sum(labels)
    episode_count = min(3, fraud_count)
    fraud_rank = 0
    plans = []

    for index, fraud_label in enumerate(labels):
        transaction_id = index + 1
        if fraud_label:
            episode = fraud_rank % episode_count
            fraud_rank += 1
            center_seconds = (
                duration_seconds * (episode + 1) // (episode_count + 1)
            )
            offset_seconds = behavior_rng.randrange(300)
            created_at = start_at + timedelta(
                seconds=center_seconds + offset_seconds,
                microseconds=index,
            )
            customer_id = 1 + episode % config.customer_count
            merchant_id = 1 + episode % config.merchant_count
        else:
            created_at = start_at + timedelta(
                seconds=behavior_rng.randrange(duration_seconds),
                microseconds=index,
            )
            customer_id = 1 + behavior_rng.randrange(config.customer_count)
            merchant_id = 1 + behavior_rng.randrange(config.merchant_count)

        currency = config.currencies[behavior_rng.randrange(len(config.currencies))]
        amount = Decimal(behavior_rng.randrange(100, 100_001)) / Decimal("100")
        if fraud_label:
            amount *= config.suspicious_amount_multiplier
        amount = amount.quantize(Decimal("0.01"))

        plans.append(
            _TransactionPlan(
                transaction_id=transaction_id,
                customer_id=customer_id,
                merchant_id=merchant_id,
                amount=amount,
                currency=currency,
                created_at=created_at,
                fraud_label=fraud_label,
            )
        )
    return plans


def _materialize_dataset(
    config: SyntheticDatasetConfig,
    labels: tuple[int, ...],
    predictor_columns: tuple[str, ...],
) -> tuple[
    tuple[dict[str, FeatureValue], ...],
    tuple[int, ...],
    tuple[SyntheticSampleMetadata, ...],
]:
    engine = create_engine(
        "sqlite+pysqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    tables = [
        Merchant.__table__,
        Customer.__table__,
        PaymentMethod.__table__,
        PaymentTransaction.__table__,
        PaymentAttempt.__table__,
        RetryAttempt.__table__,
        Refund.__table__,
    ]
    try:
        Base.metadata.create_all(engine, tables=tables)
        with Session(engine) as db:
            profile_rng = random.Random(_derived_seed(config.seed, 2))
            behavior_rng = random.Random(_derived_seed(config.seed, 3))
            outcome_rng = random.Random(_derived_seed(config.seed, 4))
            operations_rng = random.Random(_derived_seed(config.seed, 5))
            methods_by_customer = _create_entities(
                db,
                config,
                profile_rng,
            )
            plans = _transaction_plans(config, labels, behavior_rng)

            transactions = []
            attempts = []
            retries = []
            refunds = []
            attempt_id = 1
            retry_id = 1
            refund_id = 1

            for plan in plans:
                payment_method_ids = methods_by_customer[plan.customer_id]
                payment_method_id = payment_method_ids[
                    behavior_rng.randrange(len(payment_method_ids))
                ]

                if plan.fraud_label:
                    attempt_limit = (
                        3 if behavior_rng.random() < 0.75 else 2
                    )
                else:
                    attempt_limit = (
                        2 if behavior_rng.random() < 0.08 else 1
                    )

                attempt_outcomes = []
                attempted_at_values = []
                for attempt_number in range(1, attempt_limit + 1):
                    attempted_at = plan.created_at + timedelta(
                        seconds=1 + (attempt_number - 1) * 120,
                    )
                    outcome = (
                        "FAILED"
                        if outcome_rng.random() < config.provider_failure_rate
                        else "SUCCESS"
                    )
                    attempt_outcomes.append(outcome)
                    attempted_at_values.append(attempted_at)
                    if attempt_number < attempt_limit and outcome == "SUCCESS":
                        break

                transaction_status = (
                    "SUCCESS"
                    if attempt_outcomes[-1] == "SUCCESS"
                    else "FAILED"
                )
                payment = PaymentTransaction(
                    transaction_id=plan.transaction_id,
                    merchant_id=plan.merchant_id,
                    customer_id=plan.customer_id,
                    payment_method_id=payment_method_id,
                    idempotency_key=f"SYNTHETIC-{plan.transaction_id}",
                    request_hash=f"{plan.transaction_id:064d}",
                    amount=plan.amount,
                    currency=plan.currency,
                    transaction_status=transaction_status,
                    created_at=plan.created_at,
                    updated_at=plan.created_at,
                )
                transactions.append(payment)

                for attempt_number, outcome in enumerate(
                    attempt_outcomes,
                    start=1,
                ):
                    attempt_reference = (
                        f"SYN-ATT-{plan.transaction_id}-{attempt_number}"
                    )
                    provider_reference = (
                        f"SYN-PROV-{plan.transaction_id}-{attempt_number}"
                    )
                    attempted_at = attempted_at_values[attempt_number - 1]
                    response_at = attempted_at + timedelta(seconds=5)
                    attempts.append(
                        PaymentAttempt(
                            payment_attempt_id=attempt_id,
                            transaction_id=plan.transaction_id,
                            attempt_number=attempt_number,
                            attempt_reference=attempt_reference,
                            provider_reference=provider_reference,
                            provider_response={
                                "provider": "SYNTHETIC_PROVIDER",
                                "attempt_reference": attempt_reference,
                                "provider_reference": provider_reference,
                                "outcome": outcome,
                                "message": f"Synthetic provider {outcome.lower()}",
                                "simulated_at": (
                                    response_at.isoformat(timespec="seconds")
                                    + "Z"
                                ),
                            },
                            attempted_at=attempted_at,
                            response_at=response_at,
                        )
                    )
                    attempt_id += 1

                    if attempt_number > 1:
                        retries.append(
                            RetryAttempt(
                                retry_id=retry_id,
                                transaction_id=plan.transaction_id,
                                retry_number=attempt_number - 1,
                                retry_source="SYSTEM",
                                retry_reason="Synthetic retry after provider failure",
                                retry_status=(
                                    "COMPLETED"
                                    if outcome == "SUCCESS"
                                    else "FAILED"
                                ),
                                requested_at=attempted_at,
                            )
                        )
                        retry_id += 1

                refund_probability = 0.30 if plan.fraud_label else 0.04
                if (
                    transaction_status == "SUCCESS"
                    and behavior_rng.random() < refund_probability
                ):
                    created_at = plan.created_at + timedelta(
                        days=1 + behavior_rng.randrange(10),
                    )
                    refund_status = (
                        "SUCCESS"
                        if operations_rng.random() < 0.8
                        else "PROCESSING"
                    )
                    refund_fraction = (
                        Decimal("0.50")
                        + Decimal(behavior_rng.randrange(40)) / Decimal("100")
                        if plan.fraud_label
                        else Decimal("0.05")
                        + Decimal(behavior_rng.randrange(20)) / Decimal("100")
                    )
                    refund_amount = min(
                        plan.amount,
                        (plan.amount * refund_fraction).quantize(
                            Decimal("0.01"),
                        ),
                    )
                    completed_at = (
                        created_at + timedelta(hours=2)
                        if refund_status == "SUCCESS"
                        else None
                    )
                    refunds.append(
                        Refund(
                            refund_id=refund_id,
                            transaction_id=plan.transaction_id,
                            refund_reference=f"SYN-REF-{refund_id}",
                            idempotency_key=f"SYN-REFUND-{refund_id}",
                            amount=refund_amount,
                            refund_status=refund_status,
                            provider_name="SYNTHETIC_PROVIDER",
                            provider_reference=(
                                f"SYN-REF-PROV-{refund_id}"
                                if refund_status == "SUCCESS"
                                else None
                            ),
                            provider_response={
                                "provider": "SYNTHETIC_PROVIDER",
                                "outcome": refund_status,
                            },
                            created_at=created_at,
                            completed_at=completed_at,
                        )
                    )
                    refund_id += 1

            db.add_all(transactions)
            db.flush()
            db.add_all([*attempts, *retries, *refunds])
            db.flush()

            ordered_transactions = sorted(
                transactions,
                key=lambda transaction: (
                    transaction.created_at,
                    transaction.transaction_id,
                ),
            )
            feature_rows = []
            ordered_labels = []
            sample_metadata = []
            for transaction in ordered_transactions:
                features = get_transaction_fraud_features(
                    db,
                    transaction.transaction_id,
                    transaction.created_at,
                )
                feature_rows.append(
                    _flatten_features(
                        features,
                        config.currencies,
                        predictor_columns,
                    )
                )
                ordered_labels.append(labels[transaction.transaction_id - 1])
                sample_metadata.append(
                    SyntheticSampleMetadata(
                        transaction_id=transaction.transaction_id,
                        customer_id=transaction.customer_id,
                        merchant_id=transaction.merchant_id,
                        reference_timestamp=transaction.created_at,
                        label_available_at=(
                            transaction.created_at + config.label_horizon
                        ),
                    )
                )
            return (
                tuple(feature_rows),
                tuple(ordered_labels),
                tuple(sample_metadata),
            )
    finally:
        engine.dispose()


def generate_synthetic_fraud_dataset(
    config: SyntheticDatasetConfig = SyntheticDatasetConfig(),
) -> SyntheticFraudDataset:
    """Generate a deterministic feature dataset using only in-memory SQLite."""
    labels = _fraud_labels(config)
    predictor_columns = _predictor_columns(config.currencies)
    feature_rows, ordered_labels, sample_metadata = _materialize_dataset(
        config,
        labels,
        predictor_columns,
    )
    time_range_end = config.start_at + config.duration
    metadata = SyntheticDatasetMetadata(
        seed=config.seed,
        generator_version=GENERATOR_VERSION,
        time_range_start=config.start_at,
        time_range_end=time_range_end,
        label_observation_end=time_range_end + config.label_horizon,
        configuration=config,
        label_generation_method=(
            "Independent seeded latent-scenario assignment before feature "
            "calculation; labels do not use payment status, provider outcome, "
            "feature values, or a rule-based score."
        ),
        fraud_label_count=sum(ordered_labels),
        ordinary_label_count=len(ordered_labels) - sum(ordered_labels),
    )
    return SyntheticFraudDataset(
        feature_rows=feature_rows,
        labels=ordered_labels,
        sample_metadata=sample_metadata,
        predictor_columns=predictor_columns,
        metadata=metadata,
    )


def split_dataset_chronologically(
    dataset: SyntheticFraudDataset,
    *,
    train_fraction: float = 0.70,
    validation_fraction: float = 0.15,
    embargo: timedelta = timedelta(0),
) -> ChronologicalDatasetSplit:
    """Split rows chronologically and purge labels unavailable at each cutoff."""
    if not 0 < train_fraction < 1:
        raise ValueError("train_fraction must be between 0 and 1")
    if not 0 < validation_fraction < 1:
        raise ValueError("validation_fraction must be between 0 and 1")
    if train_fraction + validation_fraction >= 1:
        raise ValueError("train and validation fractions must sum to less than 1")
    if embargo < timedelta(0):
        raise ValueError("embargo cannot be negative")

    count = len(dataset.feature_rows)
    unique_timestamps = sorted(
        {sample.reference_timestamp for sample in dataset.sample_metadata}
    )
    if count < 3 or len(unique_timestamps) < 3:
        raise ValueError("at least three samples at distinct times are required")

    train_cut = max(
        1,
        min(
            len(unique_timestamps) - 2,
            int(len(unique_timestamps) * train_fraction),
        ),
    )
    validation_cut = max(
        train_cut + 1,
        min(
            len(unique_timestamps) - 1,
            int(
                len(unique_timestamps)
                * (train_fraction + validation_fraction)
            ),
        ),
    )
    validation_start = unique_timestamps[train_cut]
    test_start = unique_timestamps[validation_cut]

    train_candidates = []
    validation_candidates = []
    test_candidates = []
    for index, sample in enumerate(dataset.sample_metadata):
        if sample.reference_timestamp < validation_start:
            train_candidates.append(index)
        elif sample.reference_timestamp < test_start:
            validation_candidates.append(index)
        else:
            test_candidates.append(index)

    purged = []

    def keep_matured(
        candidates: list[int],
        boundary: datetime,
    ) -> tuple[int, ...]:
        retained = []
        for index in candidates:
            sample = dataset.sample_metadata[index]
            if sample.label_available_at + embargo <= boundary:
                retained.append(index)
            else:
                purged.append(index)
        return tuple(retained)

    train_indices = keep_matured(train_candidates, validation_start)
    validation_indices = keep_matured(validation_candidates, test_start)
    test_indices = keep_matured(
        test_candidates,
        dataset.metadata.label_observation_end,
    )
    return ChronologicalDatasetSplit(
        train_indices=train_indices,
        validation_indices=validation_indices,
        test_indices=test_indices,
        purged_indices=tuple(sorted(purged)),
        validation_start=validation_start,
        test_start=test_start,
        observation_end=dataset.metadata.label_observation_end,
    )
