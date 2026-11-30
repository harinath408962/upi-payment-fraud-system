
from decimal import Decimal
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.models.merchant_recovery import MerchantRecovery
from app.models.refund import Refund
from app.models.settlement import Settlement
from app.models.settlement_item import SettlementItem
from app.models.settlement_recovery_allocation import (
    SettlementRecoveryAllocation,
)
from app.services import settlement_service
from app.services.settlement_service import create_settlement_batch


@pytest.fixture(autouse=True)
def outbox_event_mock(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(
        settlement_service,
        "create_outbox_event",
        mock,
    )
    return mock


def _assert_settlement_event(
    outbox_event_mock,
    db_session,
    settlement,
    event_type,
):
    outbox_event_mock.assert_called_once()
    event = outbox_event_mock.call_args.kwargs
    assert event["db"] is db_session
    assert event["aggregate_type"] == "SETTLEMENT"
    assert event["aggregate_id"] == settlement.settlement_id
    assert event.get("transaction_id") is None
    assert event["event_type"] == event_type
    return event["payload"]


def test_create_settlement_batch_from_successful_payments(
    db_session,
    payment_factory,
    outbox_event_mock,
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

    payload = _assert_settlement_event(
        outbox_event_mock,
        db_session,
        settlement,
        "SETTLEMENT_CREATED",
    )
    assert payload == {
        "settlement_id": settlement.settlement_id,
        "merchant_id": merchant.merchant_id,
        "settlement_reference": settlement.settlement_reference,
        "settlement_status": "CREATED",
        "gross_amount": "1500.00",
        "adjustment_amount": "0.00",
        "net_amount": "1500.00",
        "payment_transaction_ids": [
            payment1.transaction_id,
            payment2.transaction_id,
        ],
        "recovery_allocations": [],
    }


def test_settlement_created_event_includes_recovery_allocation_ids(
    db_session,
    payment_factory,
    outbox_event_mock,
):
    merchant = payment_factory["merchant"]
    source_payment = payment_factory["create_payment"](
        Decimal("300.00"),
        status="FAILED",
        create_ledger=False,
    )
    recovery_refund = Refund(
        transaction_id=source_payment.transaction_id,
        refund_reference=f"REF-{source_payment.transaction_id}",
        idempotency_key="settlement-event-recovery",
        amount=Decimal("100.00"),
        refund_status="SUCCESS",
    )
    db_session.add(recovery_refund)
    db_session.flush()

    recovery = MerchantRecovery(
        refund_id=recovery_refund.refund_id,
        merchant_id=merchant.merchant_id,
        recovery_amount=Decimal("100.00"),
        recovered_amount=Decimal("0.00"),
        recovery_status="OPEN",
    )
    db_session.add(recovery)
    db_session.flush()

    payment = payment_factory["create_payment"](Decimal("500.00"))
    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    payload = _assert_settlement_event(
        outbox_event_mock,
        db_session,
        settlement,
        "SETTLEMENT_CREATED",
    )
    allocation = db_session.execute(
        select(SettlementRecoveryAllocation).where(
            SettlementRecoveryAllocation.settlement_id
            == settlement.settlement_id
        )
    ).scalar_one()

    assert payload["payment_transaction_ids"] == [payment.transaction_id]
    assert payload["recovery_allocations"] == [
        {
            "allocation_id": allocation.allocation_id,
            "recovery_id": recovery.recovery_id,
            "allocated_amount": "100.00",
        }
    ]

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
    outbox_event_mock,
):
    merchant = payment_factory["merchant"]
    payment_factory["create_payment"](Decimal("1000.00"))

    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    outbox_event_mock.reset_mock()
    settlement = start_settlement_processing(
        db_session,
        settlement.settlement_id,
    )

    assert settlement.settlement_status == "PROCESSING"
    processing_payload = _assert_settlement_event(
        outbox_event_mock,
        db_session,
        settlement,
        "SETTLEMENT_PROCESSING_STARTED",
    )
    assert processing_payload["previous_status"] == "CREATED"
    assert processing_payload["settlement_status"] == "PROCESSING"

    outbox_event_mock.reset_mock()
    settlement = confirm_settlement(
        db_session,
        settlement.settlement_id,
        "SUCCESS",
    )

    assert settlement.settlement_status == "SETTLED"
    assert settlement.settled_at is not None
    success_payload = _assert_settlement_event(
        outbox_event_mock,
        db_session,
        settlement,
        "SETTLEMENT_SUCCEEDED",
    )
    assert success_payload["settled_at"] == settlement.settled_at.replace(
        microsecond=0
    ).isoformat()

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
    outbox_event_mock,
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

    outbox_event_mock.reset_mock()
    start_settlement_processing(
        db_session,
        settlement.settlement_id,
    )
    processing_payload = _assert_settlement_event(
        outbox_event_mock,
        db_session,
        settlement,
        "SETTLEMENT_PROCESSING_STARTED",
    )
    assert processing_payload["previous_status"] == "CREATED"

    outbox_event_mock.reset_mock()
    settlement = confirm_settlement(
        db_session,
        settlement.settlement_id,
        "FAILED",
    )

    assert settlement.settlement_status == "FAILED"
    failed_payload = _assert_settlement_event(
        outbox_event_mock,
        db_session,
        settlement,
        "SETTLEMENT_FAILED",
    )
    assert failed_payload["settlement_status"] == "FAILED"

    posting = db_session.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.settlement_id == settlement.settlement_id,
            LedgerTransaction.posting_type == "SETTLEMENT",
        )
    ).scalar_one_or_none()

    assert posting is None

    # A failed payout can be retried using the same batch.
    outbox_event_mock.reset_mock()
    settlement = start_settlement_processing(
        db_session,
        settlement.settlement_id,
    )

    assert settlement.settlement_status == "PROCESSING"
    retry_payload = _assert_settlement_event(
        outbox_event_mock,
        db_session,
        settlement,
        "SETTLEMENT_PROCESSING_STARTED",
    )
    assert retry_payload["previous_status"] == "FAILED"
    assert retry_payload["settlement_status"] == "PROCESSING"


@pytest.mark.parametrize("operation", ["create", "process", "confirm"])
def test_outbox_failure_rolls_back_settlement_operation(
    db_session,
    payment_factory,
    outbox_event_mock,
    monkeypatch,
    operation,
):
    merchant = payment_factory["merchant"]
    payment_factory["create_payment"](Decimal("900.00"))

    if operation == "create":
        db_session.commit()
        call = lambda: create_settlement_batch(
            db_session,
            merchant.merchant_id,
        )
        expected_status = None
    else:
        settlement = create_settlement_batch(
            db_session,
            merchant.merchant_id,
        )

        if operation == "process":
            db_session.commit()
            call = lambda: start_settlement_processing(
                db_session,
                settlement.settlement_id,
            )
            expected_status = "CREATED"
        else:
            start_settlement_processing(
                db_session,
                settlement.settlement_id,
            )
            db_session.commit()
            call = lambda: confirm_settlement(
                db_session,
                settlement.settlement_id,
                "SUCCESS",
            )
            expected_status = "PROCESSING"

        outbox_event_mock.reset_mock()

    rollback = Mock(wraps=db_session.rollback)
    monkeypatch.setattr(db_session, "rollback", rollback)
    outbox_event_mock.side_effect = RuntimeError("outbox failure")

    with pytest.raises(RuntimeError, match="outbox failure"):
        call()

    outbox_event_mock.assert_called_once()
    rollback.assert_called_once()

    if operation == "create":
        assert db_session.execute(
            select(Settlement).where(
                Settlement.merchant_id == merchant.merchant_id
            )
        ).scalars().all() == []
    else:
        db_session.expire_all()
        persisted_settlement = db_session.get(
            Settlement,
            settlement.settlement_id,
        )
        assert persisted_settlement.settlement_status == expected_status

        if operation == "confirm":
            posting = db_session.execute(
                select(LedgerTransaction).where(
                    LedgerTransaction.settlement_id
                    == settlement.settlement_id,
                    LedgerTransaction.posting_type == "SETTLEMENT",
                )
            ).scalar_one_or_none()
            assert posting is None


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
