from copy import deepcopy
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
from app.services import fraud_risk_service
from app.services.fraud_risk_service import (
    RiskScoringThresholds,
    _risk_level,
    calculate_transaction_fraud_risk,
)


_REFERENCE = datetime(2026, 1, 1, 12, 0)


def _entity_features():
    return {
        "transaction_windows": {
            "5m": {"transaction_count": 0, "amount_by_currency": {}},
            "1h": {"transaction_count": 0, "amount_by_currency": {}},
            "24h": {"transaction_count": 10, "amount_by_currency": {}},
        },
        "historical_amount_deviation": {
            "sample_count": 5,
            "historical_mean": Decimal("100.00"),
            "signed_deviation": Decimal("0"),
            "absolute_deviation": Decimal("0"),
            "standard_deviation": Decimal("10"),
            "z_score": Decimal("0"),
        },
        "recent_failed_provider_attempt_count": 0,
        "recent_retry_count": 0,
        "attempt_count_5m": 0,
        "refund_history": {
            "prior_payment_count": 10,
            "prior_refund_count": 0,
            "refunds_per_payment": Decimal("0"),
            "successful_refund_amount_ratio_by_currency": {
                "INR": Decimal("0"),
                "USD": Decimal("0"),
            },
        },
    }


def _features():
    return {
        "transaction_id": 321,
        "reference_timestamp": _REFERENCE,
        "currency": "INR",
        "customer": _entity_features(),
        "merchant": _entity_features(),
        "customer_distinct_payment_method_count": 1,
        "transaction_attempt_count_5m": 0,
    }


def _calculate(features, monkeypatch, thresholds=RiskScoringThresholds()):
    monkeypatch.setattr(
        fraud_risk_service,
        "get_transaction_fraud_features",
        lambda db, transaction_id, reference_timestamp: deepcopy(features),
    )
    return calculate_transaction_fraud_risk(
        object(),
        features["transaction_id"],
        _REFERENCE,
        thresholds,
    )


def test_risk_levels_cover_low_medium_high_and_critical(monkeypatch):
    features = _features()
    low = _calculate(features, monkeypatch)
    assert (low["risk_score"], low["risk_level"]) == (0, "LOW")

    features["customer"]["transaction_windows"]["5m"][
        "transaction_count"
    ] = 8
    features["customer"]["recent_failed_provider_attempt_count"] = 3
    features["customer"]["recent_retry_count"] = 1
    medium = _calculate(features, monkeypatch)
    assert (medium["risk_score"], medium["risk_level"]) == (30, "MEDIUM")

    features["customer"]["recent_failed_provider_attempt_count"] = 5
    features["customer"]["recent_retry_count"] = 5
    for entity in ("customer", "merchant"):
        features[entity]["historical_amount_deviation"].update(
            {
                "signed_deviation": Decimal("40"),
                "absolute_deviation": Decimal("40"),
                "z_score": Decimal("4"),
            }
        )
    high = _calculate(features, monkeypatch)
    assert (high["risk_score"], high["risk_level"]) == (60, "HIGH")

    features["transaction_attempt_count_5m"] = 4
    features["customer"]["refund_history"]["refunds_per_payment"] = Decimal(
        "1"
    )
    critical = _calculate(features, monkeypatch)
    assert (critical["risk_score"], critical["risk_level"]) == (
        80,
        "CRITICAL",
    )


def test_each_indicator_contributes_and_total_is_capped_at_100(monkeypatch):
    features = _features()
    features["customer"]["transaction_windows"]["5m"][
        "transaction_count"
    ] = 8
    features["customer"]["historical_amount_deviation"].update(
        {
            "signed_deviation": Decimal("40"),
            "absolute_deviation": Decimal("40"),
            "z_score": Decimal("4"),
        }
    )
    features["merchant"]["historical_amount_deviation"].update(
        {
            "signed_deviation": Decimal("40"),
            "absolute_deviation": Decimal("40"),
            "z_score": Decimal("4"),
        }
    )
    features["customer"]["recent_failed_provider_attempt_count"] = 5
    features["customer"]["recent_retry_count"] = 5
    features["merchant"]["recent_failed_provider_attempt_count"] = 5
    features["merchant"]["refund_history"][
        "successful_refund_amount_ratio_by_currency"
    ]["INR"] = Decimal("0.25")
    features["customer"]["refund_history"]["refunds_per_payment"] = Decimal(
        "1"
    )
    features["customer"]["refund_history"][
        "successful_refund_amount_ratio_by_currency"
    ]["INR"] = Decimal("0.50")
    features["transaction_attempt_count_5m"] = 4

    result = _calculate(features, monkeypatch)

    expected_points = {
        "customer_transaction_velocity": 20,
        "unusual_transaction_amount": 20,
        "failed_attempts_and_retries": 20,
        "rapid_payment_attempts": 15,
        "refund_behavior": 15,
        "merchant_anomalies": 10,
    }
    contributions = result["feature_contributions"]
    assert {
        name: contribution["points"]
        for name, contribution in contributions.items()
    } == expected_points
    assert result["risk_score"] == 100
    assert result["risk_level"] == "CRITICAL"
    assert result["reasons"]
    assert all(
        "points." in reason
        for contribution in contributions.values()
        for reason in contribution["reasons"]
    )
    assert sum(
        contribution["points"] for contribution in contributions.values()
    ) == result["risk_score"]


def test_insufficient_history_is_reported_without_arbitrary_points(monkeypatch):
    features = _features()
    features["customer"]["historical_amount_deviation"]["sample_count"] = 1
    features["merchant"]["historical_amount_deviation"]["sample_count"] = 0
    features["customer"]["refund_history"]["prior_payment_count"] = 1
    features["merchant"]["refund_history"]["prior_payment_count"] = 0
    features["merchant"]["transaction_windows"]["24h"][
        "transaction_count"
    ] = 1

    result = _calculate(features, monkeypatch)

    assert result["risk_score"] == 0
    assert result["feature_contributions"]["unusual_transaction_amount"][
        "points"
    ] == 0
    assert result["feature_contributions"]["refund_behavior"]["points"] == 0
    assert any("amount deviation" in item for item in result["unavailable_features"])
    assert any("refund frequency" in item for item in result["unavailable_features"])
    assert any("merchant recent failure rate" in item for item in result["unavailable_features"])


def test_refund_ratio_requires_sufficient_history_in_current_currency(
    monkeypatch,
):
    features = _features()
    features["customer"]["historical_amount_deviation"]["sample_count"] = 1
    features["customer"]["refund_history"]["prior_payment_count"] = 10
    features["customer"]["refund_history"]["refunds_per_payment"] = Decimal(
        "0.5"
    )
    features["customer"]["refund_history"][
        "successful_refund_amount_ratio_by_currency"
    ]["INR"] = Decimal("0.90")

    result = _calculate(features, monkeypatch)

    assert result["feature_contributions"]["refund_behavior"]["points"] == 3
    assert any(
        "requires 5 prior INR payments" in item
        for item in result["unavailable_features"]
    )


def test_refund_scoring_uses_only_the_transaction_currency(monkeypatch):
    features = _features()
    customer_ratios = features["customer"]["refund_history"][
        "successful_refund_amount_ratio_by_currency"
    ]
    customer_ratios["INR"] = Decimal("0.10")
    customer_ratios["USD"] = Decimal("0.99")
    first = _calculate(features, monkeypatch)

    customer_ratios["USD"] = Decimal("0")
    second = _calculate(features, monkeypatch)

    assert first["feature_contributions"]["refund_behavior"]["points"] == 4
    assert (
        first["feature_contributions"]["refund_behavior"]["points"]
        == second["feature_contributions"]["refund_behavior"]["points"]
    )
    assert first["risk_score"] == second["risk_score"]


def test_repeated_scoring_is_deterministic(monkeypatch):
    features = _features()
    features["customer"]["transaction_windows"]["1h"][
        "transaction_count"
    ] = 20

    first = _calculate(features, monkeypatch)
    second = _calculate(features, monkeypatch)

    assert first == second
    assert first["scoring_reference_timestamp"] == _REFERENCE


@pytest.mark.parametrize(
    ("score", "expected_level"),
    [
        (0, "LOW"),
        (29, "LOW"),
        (30, "MEDIUM"),
        (59, "MEDIUM"),
        (60, "HIGH"),
        (79, "HIGH"),
        (80, "CRITICAL"),
        (100, "CRITICAL"),
    ],
)
def test_risk_level_boundaries(score, expected_level):
    assert _risk_level(score) == expected_level


def test_custom_thresholds_are_validated():
    with pytest.raises(ValueError, match="strictly increasing"):
        RiskScoringThresholds(customer_velocity_5m=(5, 3, 8))
    with pytest.raises(ValueError, match="must be positive"):
        RiskScoringThresholds(minimum_amount_history=0)


@pytest.fixture
def risk_db():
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
        db.add_all(
            [
                Merchant(
                    merchant_id=1,
                    merchant_name="Merchant",
                    email="risk-merchant@example.test",
                    phone="9000000011",
                    created_at=datetime(2025, 1, 1),
                ),
                Customer(
                    customer_id=1,
                    customer_name="Customer",
                    email="risk-customer@example.test",
                    phone="9100000011",
                    created_at=datetime(2025, 1, 1),
                ),
                PaymentMethod(
                    payment_method_id=1,
                    customer_id=1,
                    method_type="UPI",
                    payment_token="risk-test-token",
                    created_at=datetime(2025, 1, 1),
                ),
            ]
        )
        db.flush()
        payment = PaymentTransaction(
            transaction_id=1,
            merchant_id=1,
            customer_id=1,
            payment_method_id=1,
            idempotency_key="risk-test-payment",
            request_hash="a" * 64,
            amount=Decimal("100.00"),
            currency="INR",
            transaction_status="CREATED",
            created_at=_REFERENCE,
            updated_at=_REFERENCE,
        )
        db.add(payment)
        db.flush()
        yield db, payment
    engine.dispose()


def test_risk_calculation_does_not_mutate_financial_records(risk_db):
    db, payment = risk_db
    initial_amount = payment.amount
    initial_status = payment.transaction_status

    result = calculate_transaction_fraud_risk(db, 1, _REFERENCE)

    assert result["risk_score"] == 0
    assert result["risk_level"] == "LOW"
    assert payment.amount == initial_amount
    assert payment.transaction_status == initial_status
    assert db.query(PaymentAttempt).count() == 0
    assert db.query(RetryAttempt).count() == 0
    assert db.query(Refund).count() == 0
    assert not db.new
    assert not db.dirty
    assert not db.deleted
