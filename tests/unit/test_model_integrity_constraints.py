from app.db.session import Base
from app.models import (  # noqa: F401 - imports register tables with Base.metadata
    ledger_account,
    ledger_entry,
    ledger_transaction,
    merchant,
    merchant_recovery,
    payment_attempt,
    payment_method,
    payment_transaction,
    reconciliation_exception,
    reconciliation_run,
    refund,
    retry_attempt,
    settlement,
    settlement_item,
    settlement_recovery_allocation,
)


def _constraint_names(table_name):
    return {
        constraint.name
        for constraint in Base.metadata.tables[table_name].constraints
        if constraint.name
    }


def test_models_declare_financial_integrity_checks_from_mysql_schema():
    expected = {
        "payment_transactions": {
            "chk_transaction_amount",
            "chk_transaction_status",
        },
        "ledger_transactions": {
            "chk_ledger_source",
            "chk_ledger_posting_type",
        },
        "ledger_entries": {
            "chk_ledger_entry_type",
            "chk_ledger_entry_amount",
        },
        "settlements": {
            "chk_settlement_amounts",
            "chk_settlement_status",
        },
        "reconciliation_runs": {
            "chk_reconciliation_amounts",
            "chk_reconciliation_status",
        },
        "merchant_recoveries": {
            "chk_recovery_amounts",
            "chk_recovery_status",
        },
    }

    for table_name, expected_names in expected.items():
        assert expected_names <= _constraint_names(table_name)


def test_models_declare_idempotency_and_allocation_unique_constraints():
    expected = {
        "payment_transactions": "uq_merchant_idempotency",
        "payment_attempts": "uq_transaction_attempt",
        "retry_attempts": "uq_transaction_retry",
        "settlement_items": "uq_settlement_item_transaction",
        "refunds": "uq_refund_transaction_idempotency",
        "merchant_recoveries": "uq_recovery_refund",
        "settlement_recovery_allocations": "uq_settlement_recovery",
    }

    for table_name, constraint_name in expected.items():
        assert constraint_name in _constraint_names(table_name)
