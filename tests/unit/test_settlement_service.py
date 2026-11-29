
from decimal import Decimal

from sqlalchemy import select

from app.models.settlement import Settlement
from app.models.settlement_item import SettlementItem
from app.services.settlement_service import create_settlement_batch


def test_create_settlement_batch_from_successful_payments(
    db_session,
    payment_factory,
):
    create_payment = payment_factory["create_payment"]
    merchant = payment_factory["merchant"]

    payment1 = create_payment(Decimal("1000.00"))
    payment2 = create_payment(Decimal("500.00"))

    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    assert settlement.merchant_id == merchant.merchant_id
    assert settlement.settlement_status == "CREATED"

    assert settlement.gross_amount == Decimal("1500.00")
    assert settlement.adjustment_amount == Decimal("0.00")
    assert settlement.net_amount == Decimal("1500.00")

    items = db_session.execute(
        select(SettlementItem).where(
            SettlementItem.settlement_id == settlement.settlement_id
        )
    ).scalars().all()

    assert len(items) == 2

    allocated_transactions = {
        item.transaction_id for item in items
    }

    assert allocated_transactions == {
        payment1.transaction_id,
        payment2.transaction_id,
    }

    assert sum(
        (Decimal(item.allocated_amount) for item in items),
        Decimal("0.00"),
    ) == settlement.gross_amount


def test_settlement_batch_rejects_when_no_eligible_payments(
    db_session,
    payment_factory,
):
    from app.services.settlement_service import (
        SettlementServiceError,
    )

    create_payment = payment_factory["create_payment"]
    merchant = payment_factory["merchant"]

    create_payment(
        Decimal("500.00"),
        status="FAILED",
        create_ledger=False,
    )

    try:
        create_settlement_batch(db_session, merchant.merchant_id)
        assert False, "Expected SettlementServiceError"
    except SettlementServiceError as exc:
        assert exc.status_code == 409
        assert "No eligible" in exc.message


from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.services.settlement_service import (
    start_settlement_processing,
    confirm_settlement,
)


def test_successful_settlement_posts_balanced_ledger_entries(
    db_session,
    payment_factory,
):
    merchant = payment_factory["merchant"]
    payment_factory["create_payment"](Decimal("1000.00"))

    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    settlement = start_settlement_processing(
        db_session,
        settlement.settlement_id,
    )

    assert settlement.settlement_status == "PROCESSING"

    settlement = confirm_settlement(
        db_session,
        settlement.settlement_id,
        "SUCCESS",
    )

    assert settlement.settlement_status == "SETTLED"
    assert settlement.settled_at is not None

    posting = db_session.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.settlement_id == settlement.settlement_id,
            LedgerTransaction.posting_type == "SETTLEMENT",
        )
    ).scalar_one()

    entries = db_session.execute(
        select(LedgerEntry).where(
            LedgerEntry.ledger_transaction_id
            == posting.ledger_transaction_id
        )
    ).scalars().all()

    assert len(entries) == 2

    debit_entries = [
        entry for entry in entries
        if entry.entry_type == "DEBIT"
    ]
    credit_entries = [
        entry for entry in entries
        if entry.entry_type == "CREDIT"
    ]

    assert len(debit_entries) == 1
    assert len(credit_entries) == 1

    assert debit_entries[0].amount == Decimal("1000.00")
    assert credit_entries[0].amount == Decimal("1000.00")

    assert debit_entries[0].account_id != credit_entries[0].account_id


def test_failed_settlement_does_not_create_ledger_posting(
    db_session,
    payment_factory,
):
    from app.services.settlement_service import (
        SettlementServiceError,
    )

    merchant = payment_factory["merchant"]
    payment_factory["create_payment"](Decimal("750.00"))

    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    start_settlement_processing(
        db_session,
        settlement.settlement_id,
    )

    settlement = confirm_settlement(
        db_session,
        settlement.settlement_id,
        "FAILED",
    )

    assert settlement.settlement_status == "FAILED"

    posting = db_session.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.settlement_id == settlement.settlement_id,
            LedgerTransaction.posting_type == "SETTLEMENT",
        )
    ).scalar_one_or_none()

    assert posting is None

    # A failed payout can be retried using the same batch.
    settlement = start_settlement_processing(
        db_session,
        settlement.settlement_id,
    )

    assert settlement.settlement_status == "PROCESSING"


def test_settlement_posting_failure_rolls_back_status(
    db_session,
    payment_factory,
    monkeypatch,
):
    import app.services.settlement_service as service

    merchant = payment_factory["merchant"]
    payment_factory["create_payment"](Decimal("900.00"))

    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    start_settlement_processing(
        db_session,
        settlement.settlement_id,
    )

    def fail_posting(db, settlement):
        raise RuntimeError("Simulated ledger posting failure")

    monkeypatch.setattr(
        service,
        "post_successful_settlement",
        fail_posting,
    )

    try:
        confirm_settlement(
            db_session,
            settlement.settlement_id,
            "SUCCESS",
        )
        assert False, "Expected posting failure"
    except RuntimeError as exc:
        assert "Simulated ledger posting failure" in str(exc)

    # The settlement must remain PROCESSING because the transaction
    # containing SETTLED status and ledger posting was rolled back.
    current_status = db_session.execute(
        select(Settlement).where(
            Settlement.settlement_id == settlement.settlement_id
        )
    ).scalar_one().settlement_status

    assert current_status == "PROCESSING"

    posting = db_session.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.settlement_id == settlement.settlement_id,
            LedgerTransaction.posting_type == "SETTLEMENT",
        )
    ).scalar_one_or_none()

    assert posting is None


def test_payment_cannot_be_allocated_to_two_settlement_batches(
    db_session,
    payment_factory,
):
    from app.services.settlement_service import (
        SettlementServiceError,
    )

    merchant = payment_factory["merchant"]
    payment_factory["create_payment"](Decimal("1200.00"))

    first_settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    assert first_settlement.settlement_status == "CREATED"

    try:
        create_settlement_batch(
            db_session,
            merchant.merchant_id,
        )
        assert False, "Expected duplicate settlement rejection"
    except SettlementServiceError as exc:
        assert exc.status_code == 409
        assert "No eligible" in exc.message
