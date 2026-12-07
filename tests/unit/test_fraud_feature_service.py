from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.session import Base
from app.models.customer import Customer
from app.models.merchant import Merchant
from app.models.payment_attempt import PaymentAttempt
from app.models.payment_method import PaymentMethod
from app.models.payment_transaction import PaymentTransaction
from app.models.refund import Refund
from app.models.retry_attempt import RetryAttempt
from app.services.fraud_feature_service import (
    FraudFeatureError,
    get_transaction_fraud_features,
)


_REFERENCE = datetime(2026, 1, 1, 12, 0)


@pytest.fixture
def fraud_db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    tables = [
        Merchant.__table__,
        Customer.__table__,
        PaymentMethod.__table__,
        PaymentTransaction.__table__,
        PaymentAttempt.__table__,
        RetryAttempt.__table__,
        Refund.__table__,
    ]
    Base.metadata.create_all(engine, tables=tables)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _seed_feature_data(db):
    merchants = [
        Merchant(
            merchant_id=1,
            merchant_name="Merchant One",
            email="merchant1@example.test",
            phone="9000000001",
            business_type="Retail",
            status="ACTIVE",
            created_at=datetime(2025, 1, 1),
        ),
        Merchant(
            merchant_id=2,
            merchant_name="Merchant Two",
            email="merchant2@example.test",
            phone="9000000002",
            business_type="Services",
            status="ACTIVE",
            created_at=datetime(2025, 1, 1),
        ),
    ]
    customers = [
        Customer(
            customer_id=1,
            customer_name="Customer One",
            email="customer1@example.test",
            phone="9100000001",
            created_at=datetime(2025, 1, 1),
        ),
        Customer(
            customer_id=2,
            customer_name="Customer Two",
            email="customer2@example.test",
            phone="9100000002",
            created_at=datetime(2025, 1, 1),
        ),
    ]
    methods = [
        PaymentMethod(
            payment_method_id=method_id,
            customer_id=customer_id,
            method_type="UPI",
            payment_token=f"test-token-{method_id}",
            display_identifier=f"method-{method_id}",
            status="ACTIVE",
            created_at=created_at,
        )
        for method_id, customer_id, created_at in (
            (1, 1, datetime(2025, 1, 1)),
            (2, 1, datetime(2025, 2, 1)),
            (3, 1, datetime(2025, 3, 1)),
            (4, 1, datetime(2026, 1, 1, 12, 1)),
            (5, 2, datetime(2025, 1, 1)),
        )
    ]
    payment_data = [
        (100, 1, 1, 1, "1000.00", "INR", datetime(2026, 1, 1, 11, 59, 30)),
        (101, 1, 1, 1, "10.00", "INR", datetime(2026, 1, 1, 11, 58)),
        (102, 1, 2, 2, "30.00", "USD", datetime(2026, 1, 1, 11, 30)),
        (103, 2, 1, 5, "20.00", "EUR", datetime(2026, 1, 1, 11, 0)),
        (104, 1, 1, 3, "40.00", "INR", datetime(2026, 1, 1, 10, 0)),
        (105, 1, 1, 1, "999.00", "INR", datetime(2026, 1, 1, 12, 1)),
    ]
    payments = [
        PaymentTransaction(
            transaction_id=transaction_id,
            customer_id=customer_id,
            merchant_id=merchant_id,
            payment_method_id=payment_method_id,
            idempotency_key=f"feature-{transaction_id}",
            request_hash=str(transaction_id).zfill(64),
            amount=Decimal(amount),
            currency=currency,
            transaction_status=(
                "FAILED" if transaction_id % 2 else "SUCCESS"
            ),
            created_at=created_at,
            updated_at=created_at,
        )
        for (
            transaction_id,
            customer_id,
            merchant_id,
            payment_method_id,
            amount,
            currency,
            created_at,
        ) in payment_data
    ]
    db.add_all([*merchants, *customers, *methods, *payments])
    db.flush()

    def provider_response(attempt_id, outcome):
        return {
            "provider": "RAZORPAY_SIMULATOR",
            "attempt_reference": f"ATT-{attempt_id}",
            "provider_reference": f"RZP-{attempt_id}",
            "outcome": outcome,
            "message": "Simulated provider response",
            "simulated_at": "2026-01-01T11:59:00+00:00",
        }

    attempts = [
        PaymentAttempt(
            payment_attempt_id=1,
            transaction_id=101,
            attempt_number=1,
            attempt_reference="ATT-1",
            provider_reference="RZP-1",
            provider_response=provider_response(1, "FAILED"),
            attempted_at=datetime(2026, 1, 1, 11, 58),
            response_at=datetime(2026, 1, 1, 11, 59),
        ),
        PaymentAttempt(
            payment_attempt_id=2,
            transaction_id=102,
            attempt_number=1,
            attempt_reference="ATT-2",
            provider_reference="RZP-2",
            provider_response=provider_response(2, "FAILED"),
            attempted_at=datetime(2026, 1, 1, 11, 59),
            response_at=datetime(2026, 1, 1, 12, 1),
        ),
        PaymentAttempt(
            payment_attempt_id=3,
            transaction_id=103,
            attempt_number=1,
            attempt_reference="ATT-3",
            provider_reference="RZP-3",
            provider_response=provider_response(3, "FAILED"),
            attempted_at=datetime(2026, 1, 1, 11, 0),
            response_at=datetime(2026, 1, 1, 11, 1),
        ),
        PaymentAttempt(
            payment_attempt_id=4,
            transaction_id=100,
            attempt_number=1,
            attempt_reference="ATT-4",
            provider_response=provider_response(4, "PENDING"),
            attempted_at=datetime(2026, 1, 1, 11, 59, 30),
        ),
        PaymentAttempt(
            payment_attempt_id=5,
            transaction_id=105,
            attempt_number=1,
            attempt_reference="ATT-5",
            provider_response=provider_response(5, "FAILED"),
            attempted_at=datetime(2026, 1, 1, 12, 1),
            response_at=datetime(2026, 1, 1, 12, 2),
        ),
    ]
    retries = [
        RetryAttempt(
            retry_id=1,
            transaction_id=101,
            retry_number=1,
            retry_source="SYSTEM",
            retry_reason="Previous attempt failed",
            retry_status="COMPLETED",
            requested_at=datetime(2026, 1, 1, 11, 59),
        ),
        RetryAttempt(
            retry_id=2,
            transaction_id=102,
            retry_number=2,
            retry_source="SYSTEM",
            retry_reason="Previous attempt failed",
            retry_status="REQUESTED",
            requested_at=datetime(2026, 1, 1, 11, 40),
        ),
        RetryAttempt(
            retry_id=3,
            transaction_id=100,
            retry_number=1,
            retry_source="SYSTEM",
            retry_status="REQUESTED",
            requested_at=datetime(2026, 1, 1, 11, 59),
        ),
        RetryAttempt(
            retry_id=4,
            transaction_id=105,
            retry_number=1,
            retry_source="SYSTEM",
            retry_status="REQUESTED",
            requested_at=datetime(2026, 1, 1, 12, 1),
        ),
    ]
    refunds = [
        Refund(
            refund_id=1,
            transaction_id=101,
            refund_reference="REF-1",
            idempotency_key="refund-1",
            amount=Decimal("2.00"),
            refund_status="SUCCESS",
            provider_name="RAZORPAY_SIMULATOR",
            created_at=datetime(2026, 1, 1, 11, 58),
            completed_at=datetime(2026, 1, 1, 11, 59),
        ),
        Refund(
            refund_id=2,
            transaction_id=102,
            refund_reference="REF-2",
            idempotency_key="refund-2",
            amount=Decimal("5.00"),
            refund_status="PROCESSING",
            provider_name="RAZORPAY_SIMULATOR",
            created_at=datetime(2026, 1, 1, 11, 45),
        ),
        Refund(
            refund_id=3,
            transaction_id=104,
            refund_reference="REF-3",
            idempotency_key="refund-3",
            amount=Decimal("4.00"),
            refund_status="SUCCESS",
            provider_name="RAZORPAY_SIMULATOR",
            created_at=datetime(2026, 1, 1, 11, 50),
            completed_at=datetime(2026, 1, 1, 12, 1),
        ),
        Refund(
            refund_id=4,
            transaction_id=100,
            refund_reference="REF-4",
            idempotency_key="refund-4",
            amount=Decimal("1000.00"),
            refund_status="SUCCESS",
            provider_name="RAZORPAY_SIMULATOR",
            created_at=datetime(2026, 1, 1, 11, 59),
            completed_at=datetime(2026, 1, 1, 11, 59),
        ),
        Refund(
            refund_id=5,
            transaction_id=105,
            refund_reference="REF-5",
            idempotency_key="refund-5",
            amount=Decimal("999.00"),
            refund_status="SUCCESS",
            provider_name="RAZORPAY_SIMULATOR",
            created_at=datetime(2026, 1, 1, 12, 1),
            completed_at=datetime(2026, 1, 1, 12, 1),
        ),
    ]
    db.add_all([*attempts, *retries, *refunds])
    db.flush()


def test_features_use_currency_separated_as_of_windows_and_exclude_current(
    fraud_db,
):
    _seed_feature_data(fraud_db)

    result = get_transaction_fraud_features(fraud_db, 100, _REFERENCE)

    customer = result["customer"]
    merchant = result["merchant"]
    assert customer["transaction_windows"]["5m"] == {
        "transaction_count": 1,
        "amount_by_currency": {"INR": Decimal("10.00")},
    }
    assert customer["transaction_windows"]["1h"] == {
        "transaction_count": 2,
        "amount_by_currency": {
            "INR": Decimal("10.00"),
            "USD": Decimal("30.00"),
        },
    }
    assert customer["transaction_windows"]["24h"] == {
        "transaction_count": 3,
        "amount_by_currency": {
            "INR": Decimal("50.00"),
            "USD": Decimal("30.00"),
        },
    }
    assert merchant["transaction_windows"]["1h"] == {
        "transaction_count": 2,
        "amount_by_currency": {
            "EUR": Decimal("20.00"),
            "INR": Decimal("10.00"),
        },
    }
    assert customer["historical_amount_deviation"]["sample_count"] == 2
    assert customer["historical_amount_deviation"]["historical_mean"] == Decimal(
        "25.00"
    )
    assert customer["historical_amount_deviation"]["signed_deviation"] == Decimal(
        "975.00"
    )
    assert merchant["historical_amount_deviation"]["sample_count"] == 2
    assert result["reference_timestamp"] == _REFERENCE
    assert not fraud_db.new
    assert not fraud_db.dirty
    assert not fraud_db.deleted


def test_attempt_and_retry_features_observe_only_known_prior_records(fraud_db):
    _seed_feature_data(fraud_db)

    result = get_transaction_fraud_features(fraud_db, 100, _REFERENCE)

    assert result["customer"]["recent_failed_provider_attempt_count"] == 1
    assert result["merchant"]["recent_failed_provider_attempt_count"] == 2
    assert result["customer"]["recent_retry_count"] == 2
    assert result["merchant"]["recent_retry_count"] == 1
    assert result["customer"]["attempt_count_5m"] == 2
    assert result["merchant"]["attempt_count_5m"] == 1
    assert result["transaction_attempt_count_5m"] == 1


def test_refund_history_and_method_count_exclude_current_and_future_data(
    fraud_db,
):
    _seed_feature_data(fraud_db)

    result = get_transaction_fraud_features(fraud_db, 100, _REFERENCE)

    assert result["customer"]["refund_history"] == {
        "prior_payment_count": 3,
        "prior_refund_count": 3,
        "refunds_per_payment": Decimal("1"),
        "successful_refund_amount_ratio_by_currency": {
            "INR": Decimal("0.04"),
            "USD": Decimal("0"),
        },
    }
    assert result["merchant"]["refund_history"] == {
        "prior_payment_count": 3,
        "prior_refund_count": 2,
        "refunds_per_payment": Decimal("0.6666666666666666666666666667"),
        "successful_refund_amount_ratio_by_currency": {
            "EUR": Decimal("0"),
            "INR": Decimal("0.04"),
        },
    }
    assert result["customer_distinct_payment_method_count"] == 3


def test_insufficient_history_and_invalid_reference_are_safe(fraud_db):
    _seed_feature_data(fraud_db)
    new_merchant = Merchant(
        merchant_id=3,
        merchant_name="New Merchant",
        email="merchant3@example.test",
        phone="9000000003",
        created_at=datetime(2026, 1, 1),
    )
    new_customer = Customer(
        customer_id=3,
        customer_name="New Customer",
        email="customer3@example.test",
        phone="9100000003",
        created_at=datetime(2026, 1, 1),
    )
    new_method = PaymentMethod(
        payment_method_id=6,
        customer_id=3,
        method_type="UPI",
        payment_token="test-token-6",
        created_at=datetime(2026, 1, 1),
    )
    new_payment = PaymentTransaction(
        transaction_id=200,
        merchant_id=3,
        customer_id=3,
        payment_method_id=6,
        idempotency_key="feature-200",
        request_hash="2".zfill(64),
        amount=Decimal("25.00"),
        currency="INR",
        transaction_status="CREATED",
        created_at=_REFERENCE,
        updated_at=_REFERENCE,
    )
    fraud_db.add_all([new_merchant, new_customer, new_method, new_payment])
    fraud_db.flush()

    result = get_transaction_fraud_features(
        fraud_db,
        200,
        _REFERENCE,
    )
    empty_customer_baseline = result["customer"]["historical_amount_deviation"]
    assert empty_customer_baseline["sample_count"] == 0
    assert empty_customer_baseline["z_score"] is None

    with pytest.raises(FraudFeatureError, match="precedes"):
        get_transaction_fraud_features(
            fraud_db,
            100,
            datetime(2026, 1, 1, 11, 59, 29),
        )
    with pytest.raises(FraudFeatureError, match="not found"):
        get_transaction_fraud_features(fraud_db, 999, _REFERENCE)
