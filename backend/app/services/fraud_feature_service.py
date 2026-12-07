from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import TypedDict

from sqlalchemy import and_, case, func, select
from sqlalchemy.orm import Session

from app.models.customer import Customer
from app.models.merchant import Merchant
from app.models.payment_attempt import PaymentAttempt
from app.models.payment_method import PaymentMethod
from app.models.payment_transaction import PaymentTransaction
from app.models.refund import Refund
from app.models.retry_attempt import RetryAttempt


_ZERO = Decimal("0")
_WINDOWS = {
    "5m": timedelta(minutes=5),
    "1h": timedelta(hours=1),
    "24h": timedelta(hours=24),
}
_RECENT_WINDOW = timedelta(hours=24)
_ATTEMPT_WINDOW = timedelta(minutes=5)


class ActivityWindow(TypedDict):
    transaction_count: int
    amount_by_currency: dict[str, Decimal]


class AmountDeviation(TypedDict):
    sample_count: int
    historical_mean: Decimal | None
    signed_deviation: Decimal | None
    absolute_deviation: Decimal | None
    standard_deviation: Decimal | None
    z_score: Decimal | None


class RefundHistory(TypedDict):
    prior_payment_count: int
    prior_refund_count: int
    refunds_per_payment: Decimal
    successful_refund_amount_ratio_by_currency: dict[str, Decimal]


class EntityFraudFeatures(TypedDict):
    transaction_windows: dict[str, ActivityWindow]
    historical_amount_deviation: AmountDeviation
    recent_failed_provider_attempt_count: int
    recent_retry_count: int
    attempt_count_5m: int
    refund_history: RefundHistory


class TransactionFraudFeatures(TypedDict):
    transaction_id: int
    reference_timestamp: datetime
    currency: str
    customer: EntityFraudFeatures
    merchant: EntityFraudFeatures
    customer_distinct_payment_method_count: int
    transaction_attempt_count_5m: int


class FraudFeatureError(ValueError):
    """Raised when features cannot be computed for the supplied transaction."""


def _normalize_reference_timestamp(reference_timestamp: datetime) -> datetime:
    if not isinstance(reference_timestamp, datetime):
        raise FraudFeatureError("reference_timestamp must be a datetime")
    if reference_timestamp.utcoffset() is not None:
        return reference_timestamp.astimezone(timezone.utc).replace(tzinfo=None)
    return reference_timestamp


def _decimal(value) -> Decimal:
    if isinstance(value, Decimal):
        return value
    return Decimal(str(value))


def _activity_windows(
    db: Session,
    entity_column,
    entity_id: int,
    transaction_id: int,
    reference_timestamp: datetime,
) -> dict[str, ActivityWindow]:
    windows: dict[str, ActivityWindow] = {}
    for window_name, duration in _WINDOWS.items():
        rows = db.execute(
            select(
                PaymentTransaction.currency,
                func.count(PaymentTransaction.transaction_id),
                func.sum(PaymentTransaction.amount),
            )
            .where(
                entity_column == entity_id,
                PaymentTransaction.transaction_id != transaction_id,
                PaymentTransaction.created_at
                >= reference_timestamp - duration,
                PaymentTransaction.created_at < reference_timestamp,
            )
            .group_by(PaymentTransaction.currency)
        ).all()
        windows[window_name] = {
            "transaction_count": sum(row[1] for row in rows),
            "amount_by_currency": {
                currency: _decimal(amount or _ZERO)
                for currency, _, amount in rows
            },
        }
    return windows


def _historical_amount_deviation(
    db: Session,
    entity_column,
    entity_id: int,
    transaction_id: int,
    currency: str,
    amount: Decimal,
    reference_timestamp: datetime,
) -> AmountDeviation:
    row = db.execute(
        select(
            func.count(PaymentTransaction.transaction_id),
            func.sum(PaymentTransaction.amount),
            func.sum(PaymentTransaction.amount * PaymentTransaction.amount),
        ).where(
            entity_column == entity_id,
            PaymentTransaction.currency == currency,
            PaymentTransaction.transaction_id != transaction_id,
            PaymentTransaction.created_at < reference_timestamp,
        )
    ).one()
    sample_count = row[0]
    if sample_count == 0:
        return {
            "sample_count": 0,
            "historical_mean": None,
            "signed_deviation": None,
            "absolute_deviation": None,
            "standard_deviation": None,
            "z_score": None,
        }

    historical_mean = _decimal(row[1]) / Decimal(sample_count)
    signed_deviation = amount - historical_mean
    variance = (
        _decimal(row[2]) / Decimal(sample_count)
        - historical_mean * historical_mean
    )
    standard_deviation = max(variance, _ZERO).sqrt()
    z_score = (
        signed_deviation / standard_deviation
        if standard_deviation > _ZERO
        else None
    )
    return {
        "sample_count": sample_count,
        "historical_mean": historical_mean,
        "signed_deviation": signed_deviation,
        "absolute_deviation": abs(signed_deviation),
        "standard_deviation": standard_deviation,
        "z_score": z_score,
    }


def _count_attempts(
    db: Session,
    *,
    reference_timestamp: datetime,
    start_timestamp: datetime,
    entity_column=None,
    entity_id: int | None = None,
    transaction_id: int | None = None,
    exclude_transaction_id: int | None = None,
) -> int:
    query = (
        select(func.count(PaymentAttempt.payment_attempt_id))
        .join(
            PaymentTransaction,
            PaymentTransaction.transaction_id
            == PaymentAttempt.transaction_id,
        )
        .where(
            PaymentAttempt.attempted_at >= start_timestamp,
            PaymentAttempt.attempted_at < reference_timestamp,
            PaymentTransaction.created_at < reference_timestamp,
        )
    )
    if entity_column is not None and entity_id is not None:
        query = query.where(entity_column == entity_id)
    if transaction_id is not None:
        query = query.where(PaymentTransaction.transaction_id == transaction_id)
    if exclude_transaction_id is not None:
        query = query.where(
            PaymentTransaction.transaction_id != exclude_transaction_id
        )
    return db.execute(query).scalar_one()


def _recent_failed_attempt_count(
    db: Session,
    entity_column,
    entity_id: int,
    transaction_id: int,
    reference_timestamp: datetime,
) -> int:
    return db.execute(
        select(func.count(PaymentAttempt.payment_attempt_id))
        .join(
            PaymentTransaction,
            PaymentTransaction.transaction_id
            == PaymentAttempt.transaction_id,
        )
        .where(
            entity_column == entity_id,
            PaymentTransaction.transaction_id != transaction_id,
            PaymentTransaction.created_at < reference_timestamp,
            PaymentAttempt.attempted_at
            >= reference_timestamp - _RECENT_WINDOW,
            PaymentAttempt.attempted_at < reference_timestamp,
            PaymentAttempt.response_at <= reference_timestamp,
            PaymentAttempt.provider_response["outcome"].as_string() == "FAILED",
        )
    ).scalar_one()


def _recent_retry_count(
    db: Session,
    entity_column,
    entity_id: int,
    transaction_id: int,
    reference_timestamp: datetime,
) -> int:
    return db.execute(
        select(func.count(RetryAttempt.retry_id))
        .join(
            PaymentTransaction,
            PaymentTransaction.transaction_id == RetryAttempt.transaction_id,
        )
        .where(
            entity_column == entity_id,
            PaymentTransaction.transaction_id != transaction_id,
            PaymentTransaction.created_at < reference_timestamp,
            RetryAttempt.requested_at
            >= reference_timestamp - _RECENT_WINDOW,
            RetryAttempt.requested_at < reference_timestamp,
        )
    ).scalar_one()


def _refund_history(
    db: Session,
    entity_column,
    entity_id: int,
    transaction_id: int,
    reference_timestamp: datetime,
) -> RefundHistory:
    payment_rows = db.execute(
        select(
            PaymentTransaction.currency,
            func.count(PaymentTransaction.transaction_id),
            func.sum(PaymentTransaction.amount),
        )
        .where(
            entity_column == entity_id,
            PaymentTransaction.transaction_id != transaction_id,
            PaymentTransaction.created_at < reference_timestamp,
        )
        .group_by(PaymentTransaction.currency)
    ).all()
    payment_count = sum(row[1] for row in payment_rows)
    payment_amounts = {
        currency: _decimal(total or _ZERO)
        for currency, _, total in payment_rows
    }

    successful_refund = and_(
        Refund.refund_status == "SUCCESS",
        Refund.completed_at.is_not(None),
        Refund.completed_at <= reference_timestamp,
    )
    refund_rows = db.execute(
        select(
            PaymentTransaction.currency,
            func.count(Refund.refund_id),
            func.sum(
                case(
                    (successful_refund, Refund.amount),
                    else_=_ZERO,
                )
            ),
        )
        .select_from(Refund)
        .join(
            PaymentTransaction,
            PaymentTransaction.transaction_id == Refund.transaction_id,
        )
        .where(
            entity_column == entity_id,
            PaymentTransaction.transaction_id != transaction_id,
            PaymentTransaction.created_at < reference_timestamp,
            Refund.created_at < reference_timestamp,
        )
        .group_by(PaymentTransaction.currency)
    ).all()
    refund_count = sum(row[1] for row in refund_rows)
    successful_refunds = {
        currency: _decimal(amount or _ZERO)
        for currency, _, amount in refund_rows
    }
    amount_ratios = {
        currency: (
            successful_refunds.get(currency, _ZERO) / payment_amount
            if payment_amount != _ZERO
            else _ZERO
        )
        for currency, payment_amount in payment_amounts.items()
    }

    return {
        "prior_payment_count": payment_count,
        "prior_refund_count": refund_count,
        "refunds_per_payment": (
            Decimal(refund_count) / Decimal(payment_count)
            if payment_count
            else _ZERO
        ),
        "successful_refund_amount_ratio_by_currency": amount_ratios,
    }


def _entity_features(
    db: Session,
    entity_column,
    entity_id: int,
    transaction_id: int,
    currency: str,
    amount: Decimal,
    reference_timestamp: datetime,
) -> EntityFraudFeatures:
    return {
        "transaction_windows": _activity_windows(
            db,
            entity_column,
            entity_id,
            transaction_id,
            reference_timestamp,
        ),
        "historical_amount_deviation": _historical_amount_deviation(
            db,
            entity_column,
            entity_id,
            transaction_id,
            currency,
            amount,
            reference_timestamp,
        ),
        "recent_failed_provider_attempt_count": (
            _recent_failed_attempt_count(
                db,
                entity_column,
                entity_id,
                transaction_id,
                reference_timestamp,
            )
        ),
        "recent_retry_count": _recent_retry_count(
            db,
            entity_column,
            entity_id,
            transaction_id,
            reference_timestamp,
        ),
        "attempt_count_5m": _count_attempts(
            db,
            reference_timestamp=reference_timestamp,
            start_timestamp=reference_timestamp - _ATTEMPT_WINDOW,
            entity_column=entity_column,
            entity_id=entity_id,
            exclude_transaction_id=transaction_id,
        ),
        "refund_history": _refund_history(
            db,
            entity_column,
            entity_id,
            transaction_id,
            reference_timestamp,
        ),
    }


def get_transaction_fraud_features(
    db: Session,
    transaction_id: int,
    reference_timestamp: datetime,
) -> TransactionFraudFeatures:
    """Calculate read-only, as-of features for one persisted payment."""
    if db is None:
        raise FraudFeatureError("db is required")
    reference_at = _normalize_reference_timestamp(reference_timestamp)
    payment = db.execute(
        select(PaymentTransaction)
        .join(
            Customer,
            Customer.customer_id == PaymentTransaction.customer_id,
        )
        .join(
            Merchant,
            Merchant.merchant_id == PaymentTransaction.merchant_id,
        )
        .where(PaymentTransaction.transaction_id == transaction_id)
    ).scalar_one_or_none()
    if payment is None:
        raise FraudFeatureError("Payment transaction not found")
    if payment.created_at > reference_at:
        raise FraudFeatureError(
            "reference_timestamp precedes the payment transaction"
        )

    customer_features = _entity_features(
        db,
        PaymentTransaction.customer_id,
        payment.customer_id,
        payment.transaction_id,
        payment.currency,
        _decimal(payment.amount),
        reference_at,
    )
    merchant_features = _entity_features(
        db,
        PaymentTransaction.merchant_id,
        payment.merchant_id,
        payment.transaction_id,
        payment.currency,
        _decimal(payment.amount),
        reference_at,
    )
    return {
        "transaction_id": payment.transaction_id,
        "reference_timestamp": reference_at,
        "currency": payment.currency,
        "customer": customer_features,
        "merchant": merchant_features,
        "customer_distinct_payment_method_count": db.execute(
            select(func.count(func.distinct(PaymentMethod.payment_method_id))).where(
                PaymentMethod.customer_id == payment.customer_id,
                PaymentMethod.created_at < reference_at,
            )
        ).scalar_one(),
        "transaction_attempt_count_5m": _count_attempts(
            db,
            reference_timestamp=reference_at,
            start_timestamp=reference_at - _ATTEMPT_WINDOW,
            transaction_id=payment.transaction_id,
        ),
    }
