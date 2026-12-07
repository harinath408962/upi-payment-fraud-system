from datetime import datetime
from decimal import Decimal

import pytest
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from app.db.session import Base
from app.models import (
    Customer,
    LedgerAccount,
    LedgerEntry,
    LedgerTransaction,
    Merchant,
    MerchantRecovery,
    PaymentMethod,
    PaymentTransaction,
    ReconciliationException,
    ReconciliationRun,
    Refund,
    Settlement,
    SettlementItem,
    SettlementRecoveryAllocation,
)
from app.services.analytics_service import (
    AnalyticsCurrencyError,
    get_role3_analytics,
)


_JANUARY = datetime(2026, 1, 1)
_FEBRUARY = datetime(2026, 2, 1)
_MARCH = datetime(2026, 3, 1)


@pytest.fixture
def analytics_db():
    engine = create_engine("sqlite+pysqlite:///:memory:")
    tables = [
        Merchant.__table__,
        Customer.__table__,
        PaymentMethod.__table__,
        PaymentTransaction.__table__,
        Refund.__table__,
        MerchantRecovery.__table__,
        Settlement.__table__,
        SettlementItem.__table__,
        SettlementRecoveryAllocation.__table__,
        LedgerAccount.__table__,
        LedgerTransaction.__table__,
        LedgerEntry.__table__,
        ReconciliationRun.__table__,
        ReconciliationException.__table__,
    ]
    Base.metadata.create_all(engine, tables=tables)
    with Session(engine) as db:
        yield db
    engine.dispose()


def _seed_analytics_data(db):
    merchant = Merchant(
        merchant_id=1,
        merchant_name="Analytics Merchant",
        email="analytics@example.test",
        phone="9000000001",
        business_type="Retail",
        status="ACTIVE",
    )
    customer = Customer(
        customer_id=1,
        customer_name="Analytics Customer",
        email="customer@example.test",
        phone="9000000002",
    )
    method = PaymentMethod(
        payment_method_id=1,
        customer_id=1,
        method_type="UPI",
        payment_token="analytics-payment-token",
        display_identifier="customer@upi",
        status="ACTIVE",
    )
    payments = [
        PaymentTransaction(
            transaction_id=101,
            merchant_id=1,
            customer_id=1,
            payment_method_id=1,
            idempotency_key="analytics-inr",
            request_hash="a" * 64,
            amount=Decimal("100.00"),
            currency="INR",
            transaction_status="SUCCESS",
            created_at=datetime(2026, 1, 10),
            updated_at=datetime(2026, 1, 10),
        ),
        PaymentTransaction(
            transaction_id=102,
            merchant_id=1,
            customer_id=1,
            payment_method_id=1,
            idempotency_key="analytics-usd",
            request_hash="b" * 64,
            amount=Decimal("50.00"),
            currency="USD",
            transaction_status="FAILED",
            created_at=datetime(2026, 2, 10),
            updated_at=datetime(2026, 2, 10),
        ),
    ]
    refunds = [
        Refund(
            refund_id=201,
            transaction_id=101,
            refund_reference="REF-ANALYTICS-INR",
            idempotency_key="refund-analytics-inr",
            amount=Decimal("10.00"),
            refund_status="SUCCESS",
            provider_name="RAZORPAY_SIMULATOR",
            created_at=datetime(2026, 1, 12),
            completed_at=datetime(2026, 1, 12),
        ),
        Refund(
            refund_id=202,
            transaction_id=102,
            refund_reference="REF-ANALYTICS-USD",
            idempotency_key="refund-analytics-usd",
            amount=Decimal("2.00"),
            refund_status="PROCESSING",
            provider_name="RAZORPAY_SIMULATOR",
            created_at=datetime(2026, 2, 12),
        ),
    ]
    settlements = [
        Settlement(
            settlement_id=301,
            merchant_id=1,
            settlement_reference="SET-ANALYTICS-INR",
            gross_amount=Decimal("90.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("90.00"),
            settlement_status="SETTLED",
            created_at=datetime(2026, 1, 20),
            settled_at=datetime(2026, 1, 21),
        ),
        Settlement(
            settlement_id=302,
            merchant_id=1,
            settlement_reference="SET-ANALYTICS-USD",
            gross_amount=Decimal("48.00"),
            adjustment_amount=Decimal("0.00"),
            net_amount=Decimal("48.00"),
            settlement_status="FAILED",
            created_at=datetime(2026, 2, 20),
        ),
    ]
    settlement_items = [
        SettlementItem(
            settlement_item_id=501,
            settlement_id=301,
            transaction_id=101,
            allocated_amount=Decimal("90.00"),
            created_at=datetime(2026, 1, 20),
        ),
        SettlementItem(
            settlement_item_id=502,
            settlement_id=302,
            transaction_id=102,
            allocated_amount=Decimal("48.00"),
            created_at=datetime(2026, 2, 20),
        ),
    ]
    ledger_accounts = [
        LedgerAccount(
            account_id=1,
            merchant_id=None,
            account_name="Platform",
            account_type="PLATFORM",
            status="ACTIVE",
        ),
        LedgerAccount(
            account_id=2,
            merchant_id=1,
            account_name="Merchant",
            account_type="MERCHANT",
            status="ACTIVE",
        ),
    ]
    ledger_transactions = [
        LedgerTransaction(
            ledger_transaction_id=601,
            transaction_id=101,
            settlement_id=None,
            posting_type="PAYMENT",
            posting_reference="PAYMENT:101",
            posted_at=datetime(2026, 1, 10),
        ),
        LedgerTransaction(
            ledger_transaction_id=602,
            transaction_id=101,
            settlement_id=None,
            posting_type="REFUND",
            posting_reference="REFUND:201",
            posted_at=datetime(2026, 1, 12),
        ),
        LedgerTransaction(
            ledger_transaction_id=603,
            transaction_id=None,
            settlement_id=301,
            posting_type="SETTLEMENT",
            posting_reference="SETTLEMENT:301",
            posted_at=datetime(2026, 1, 21),
        ),
        LedgerTransaction(
            ledger_transaction_id=604,
            transaction_id=102,
            settlement_id=None,
            posting_type="PAYMENT",
            posting_reference="PAYMENT:102",
            posted_at=datetime(2026, 2, 10),
        ),
        LedgerTransaction(
            ledger_transaction_id=605,
            transaction_id=None,
            settlement_id=302,
            posting_type="SETTLEMENT",
            posting_reference="SETTLEMENT:302",
            posted_at=datetime(2026, 2, 21),
        ),
    ]
    ledger_entries = []
    for ledger_transaction, amount in zip(
        ledger_transactions,
        (
            Decimal("100.00"),
            Decimal("10.00"),
            Decimal("90.00"),
            Decimal("50.00"),
            Decimal("48.00"),
        ),
    ):
        ledger_entries.extend(
            [
                LedgerEntry(
                    ledger_entry_id=ledger_transaction.ledger_transaction_id * 10,
                    ledger_transaction_id=ledger_transaction.ledger_transaction_id,
                    account_id=1,
                    entry_type="DEBIT",
                    amount=amount,
                    created_at=ledger_transaction.posted_at,
                ),
                LedgerEntry(
                    ledger_entry_id=ledger_transaction.ledger_transaction_id
                    * 10
                    + 1,
                    ledger_transaction_id=ledger_transaction.ledger_transaction_id,
                    account_id=2,
                    entry_type="CREDIT",
                    amount=amount,
                    created_at=ledger_transaction.posted_at,
                ),
            ]
        )

    reconciliation_runs = [
        ReconciliationRun(
            reconciliation_id=401,
            settlement_id=301,
            expected_amount=Decimal("90.00"),
            actual_amount=Decimal("90.00"),
            difference_amount=Decimal("0.00"),
            reconciliation_status="MATCHED",
            executed_at=datetime(2026, 1, 22),
        ),
        ReconciliationRun(
            reconciliation_id=402,
            settlement_id=302,
            expected_amount=Decimal("48.00"),
            actual_amount=Decimal("47.00"),
            difference_amount=Decimal("-1.00"),
            reconciliation_status="MISMATCHED",
            executed_at=datetime(2026, 2, 22),
        ),
    ]
    exceptions = [
        ReconciliationException(
            exception_id=701,
            reconciliation_id=402,
            transaction_id=102,
            exception_type="SETTLEMENT_AMOUNT_MISMATCH",
            discrepancy_amount=Decimal("1.00"),
            resolution_status="OPEN",
            created_at=datetime(2026, 2, 22),
        )
    ]
    db.add_all(
        [
            merchant,
            customer,
            method,
            *payments,
            *refunds,
            *settlements,
            *settlement_items,
            *ledger_accounts,
            *ledger_transactions,
            *ledger_entries,
            *reconciliation_runs,
            *exceptions,
        ]
    )
    db.flush()
    return payments


def test_role3_analytics_aggregates_by_currency(analytics_db):
    _seed_analytics_data(analytics_db)

    result = get_role3_analytics(analytics_db)

    assert result["payments"] == {
        "total_count": 2,
        "total_amount_by_currency": {
            "INR": Decimal("100.00"),
            "USD": Decimal("50.00"),
        },
        "counts_by_status": {
            "CREATED": 0,
            "PENDING": 0,
            "SUCCESS": 1,
            "FAILED": 1,
            "CANCELLED": 0,
        },
        "success_rate": Decimal("50.00"),
    }
    assert result["refunds"] == {
        "total_count": 2,
        "total_amount_by_currency": {
            "INR": Decimal("10.00"),
            "USD": Decimal("2.00"),
        },
        "counts_by_status": {
            "REQUESTED": 0,
            "PROCESSING": 1,
            "SUCCESS": 1,
            "FAILED": 0,
        },
    }
    assert result["settlements"] == {
        "total_count": 2,
        "gross_amount_by_currency": {
            "INR": Decimal("90.00"),
            "USD": Decimal("48.00"),
        },
        "net_amount_by_currency": {
            "INR": Decimal("90.00"),
            "USD": Decimal("48.00"),
        },
        "counts_by_status": {
            "CREATED": 0,
            "PROCESSING": 0,
            "SETTLED": 1,
            "FAILED": 1,
        },
    }
    assert result["reconciliation"] == {
        "matched_runs": 1,
        "mismatched_runs": 1,
        "open_exceptions": 1,
    }
    assert result["ledger"] == {
        "INR": {
            "debit_total": Decimal("200.00"),
            "credit_total": Decimal("200.00"),
        },
        "USD": {
            "debit_total": Decimal("98.00"),
            "credit_total": Decimal("98.00"),
        },
    }
    assert not analytics_db.new
    assert not analytics_db.dirty
    assert not analytics_db.deleted


def test_role3_analytics_filters_by_each_metric_timestamp(analytics_db):
    _seed_analytics_data(analytics_db)

    result = get_role3_analytics(
        analytics_db,
        start_at=_JANUARY,
        end_at=_FEBRUARY,
    )

    assert result["payments"]["total_count"] == 1
    assert result["payments"]["total_amount_by_currency"] == {
        "INR": Decimal("100.00"),
    }
    assert result["refunds"]["total_amount_by_currency"] == {
        "INR": Decimal("10.00"),
    }
    assert result["settlements"]["gross_amount_by_currency"] == {
        "INR": Decimal("90.00"),
    }
    assert result["reconciliation"] == {
        "matched_runs": 1,
        "mismatched_runs": 0,
        "open_exceptions": 0,
    }
    assert result["ledger"] == {
        "INR": {
            "debit_total": Decimal("200.00"),
            "credit_total": Decimal("200.00"),
        },
    }


def test_role3_analytics_handles_empty_data(analytics_db):
    result = get_role3_analytics(analytics_db)

    assert result["payments"]["total_count"] == 0
    assert result["payments"]["total_amount_by_currency"] == {}
    assert result["payments"]["success_rate"] == Decimal("0.00")
    assert result["refunds"]["total_count"] == 0
    assert result["refunds"]["total_amount_by_currency"] == {}
    assert result["settlements"]["total_count"] == 0
    assert result["settlements"]["gross_amount_by_currency"] == {}
    assert result["reconciliation"] == {
        "matched_runs": 0,
        "mismatched_runs": 0,
        "open_exceptions": 0,
    }
    assert result["ledger"] == {}


def test_role3_analytics_rejects_mixed_currency_settlement(analytics_db):
    _seed_analytics_data(analytics_db)
    mixed_payment = PaymentTransaction(
        transaction_id=103,
        merchant_id=1,
        customer_id=1,
        payment_method_id=1,
        idempotency_key="analytics-mixed",
        request_hash="c" * 64,
        amount=Decimal("20.00"),
        currency="EUR",
        transaction_status="SUCCESS",
        created_at=datetime(2026, 1, 15),
        updated_at=datetime(2026, 1, 15),
    )
    mixed_item = SettlementItem(
        settlement_item_id=503,
        settlement_id=301,
        transaction_id=103,
        allocated_amount=Decimal("20.00"),
        created_at=datetime(2026, 1, 20),
    )
    analytics_db.add_all([mixed_payment, mixed_item])
    analytics_db.flush()

    with pytest.raises(AnalyticsCurrencyError, match="exactly one"):
        get_role3_analytics(analytics_db)


def test_role3_analytics_rejects_mixed_currency_recovery_allocation(
    analytics_db,
):
    _seed_analytics_data(analytics_db)
    recovery = MerchantRecovery(
        recovery_id=801,
        refund_id=202,
        merchant_id=1,
        recovery_amount=Decimal("2.00"),
        recovered_amount=Decimal("0.00"),
        recovery_status="OPEN",
        created_at=datetime(2026, 2, 13),
        updated_at=datetime(2026, 2, 13),
    )
    allocation = SettlementRecoveryAllocation(
        allocation_id=901,
        settlement_id=301,
        recovery_id=801,
        allocated_amount=Decimal("2.00"),
        created_at=datetime(2026, 2, 20),
    )
    analytics_db.add_all([recovery, allocation])
    analytics_db.flush()

    with pytest.raises(AnalyticsCurrencyError, match="exactly one"):
        get_role3_analytics(analytics_db)


def test_role3_analytics_requires_a_nonempty_date_range(analytics_db):
    with pytest.raises(ValueError, match="start_at"):
        get_role3_analytics(
            analytics_db,
            start_at=_MARCH,
            end_at=_MARCH,
        )
