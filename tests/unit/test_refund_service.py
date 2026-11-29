
from decimal import Decimal

import pytest

from app.models.ledger_account import LedgerAccount
from app.models.refund import Refund
from app.models.ledger_transaction import LedgerTransaction
from app.models.ledger_entry import LedgerEntry
from app.models.merchant_recovery import MerchantRecovery

from app.schemas import payment
from app.services.refund_service import (
    create_refund,
    confirm_refund,
    RefundServiceError,
)
from tests.conftest import db_session


def get_refund_ledger_entries(db_session, refund_id):
    posting = db_session.query(LedgerTransaction).filter_by(
        posting_reference=f"REFUND:{refund_id}"
    ).one_or_none()

    if posting is None:
        return []

    return db_session.query(LedgerEntry).filter_by(
        ledger_transaction_id=posting.ledger_transaction_id
    ).all()

def test_full_refund_posts_compensating_ledger(db_session, payment_factory):
    payment = payment_factory["create_payment"](
        Decimal("1000.00")
    )

    refund = create_refund(
        db=db_session,
        transaction_id=payment.transaction_id,
        amount=Decimal("1000.00"),
        idempotency_key="full-refund-001",
        outcome="SUCCESS",
    )

    assert refund.refund_status == "SUCCESS"
    assert refund.amount == Decimal("1000.00")
    assert refund.completed_at is not None

    entries = get_refund_ledger_entries(
        db_session, refund.refund_id
    )

    assert len(entries) == 2

    debit = next(
        entry for entry in entries
        if entry.entry_type == "DEBIT"
    )

    credit = next(
        entry for entry in entries
        if entry.entry_type == "CREDIT"
    )

    debit_account = db_session.get(
        LedgerAccount, debit.account_id
    )

    credit_account = db_session.get(
        LedgerAccount, credit.account_id
    )

    assert debit.amount == Decimal("1000.00")
    assert credit.amount == Decimal("1000.00")

    assert debit_account.account_type == "MERCHANT"
    assert debit_account.merchant_id == payment.merchant_id

    assert credit_account.account_type == "PLATFORM"
    assert credit_account.merchant_id is None

def test_partial_refund_posts_correct_amount(db_session, payment_factory):
    payment = payment_factory["create_payment"](
        Decimal("1000.00")
    )

    refund = create_refund(
        db=db_session,
        transaction_id=payment.transaction_id,
        amount=Decimal("300.00"),
        idempotency_key="partial-refund-001",
        outcome="SUCCESS",
    )

    assert refund.refund_status == "SUCCESS"
    assert refund.amount == Decimal("300.00")

    entries = get_refund_ledger_entries(
        db_session, refund.refund_id
    )

    assert len(entries) == 2
    assert sum(
        (entry.amount for entry in entries),
        Decimal("0.00"),
    ) == Decimal("600.00")


def test_multiple_partial_refunds_cannot_exceed_payment(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"](
        Decimal("1000.00")
    )

    first = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        "partial-001",
        "SUCCESS",
    )

    second = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("400.00"),
        "partial-002",
        "SUCCESS",
    )

    assert first.refund_status == "SUCCESS"
    assert second.refund_status == "SUCCESS"

    with pytest.raises(RefundServiceError) as exc:
        create_refund(
            db_session,
            payment.transaction_id,
            Decimal("400.00"),
            "partial-003",
            "SUCCESS",
        )

    assert exc.value.status_code == 422

def test_duplicate_refund_request_returns_existing_refund(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"]()

    first = create_refund(
        db_session, payment.transaction_id,
        Decimal("300.00"), "duplicate-key-001", "SUCCESS"
    )

    second = create_refund(
        db_session, payment.transaction_id,
        Decimal("300.00"), "duplicate-key-001", "SUCCESS"
    )

    assert first.refund_id == second.refund_id

    refund_count = db_session.query(Refund).filter_by(
        transaction_id=payment.transaction_id
    ).count()

    assert refund_count == 1

def test_duplicate_key_with_different_amount_is_rejected(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"]()

    create_refund(
        db_session, payment.transaction_id,
        Decimal("300.00"), "duplicate-key-002", "SUCCESS"
    )

    with pytest.raises(RefundServiceError) as exc:
        create_refund(
            db_session, payment.transaction_id,
            Decimal("400.00"), "duplicate-key-002", "SUCCESS"
        )

    assert exc.value.status_code == 409

def test_failed_refund_does_not_post_ledger(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"]()

    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        "failed-refund-001",
        "FAILED",
    )

    assert refund.refund_status == "FAILED"

    assert get_refund_ledger_entries(
        db_session, refund.refund_id
    ) == []

def test_pending_refund_waits_for_confirmation(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"]()

    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        "pending-refund-001",
        "PENDING",
    )

    assert refund.refund_status == "PROCESSING"
    assert refund.completed_at is None

    assert get_refund_ledger_entries(
        db_session, refund.refund_id
    ) == []

def test_timeout_refund_waits_for_confirmation(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"]()

    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        "timeout-refund-001",
        "TIMEOUT",
    )

    assert refund.refund_status == "PROCESSING"
    assert refund.completed_at is None
    assert refund.provider_response is None

    assert get_refund_ledger_entries(
        db_session, refund.refund_id
    ) == []


def test_pending_refund_can_be_confirmed_successfully(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"]()

    refund = create_refund(
        db_session, payment.transaction_id,
        Decimal("300.00"), "confirm-success-001", "PENDING"
    )

    confirmed = confirm_refund(
        db_session, refund.refund_id, "SUCCESS"
    )

    assert confirmed.refund_status == "SUCCESS"
    assert confirmed.completed_at is not None

    entries = get_refund_ledger_entries(
        db_session, refund.refund_id
    )
    assert len(entries) == 2


def test_refund_cannot_be_confirmed_twice(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"]()

    refund = create_refund(
        db_session, payment.transaction_id,
        Decimal("300.00"), "confirm-twice-001", "PENDING"
    )

    confirm_refund(db_session, refund.refund_id, "SUCCESS")

    with pytest.raises(RefundServiceError) as exc:
        confirm_refund(db_session, refund.refund_id, "SUCCESS")

    assert exc.value.status_code == 409


def test_pending_refund_can_be_confirmed_failed(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"]()

    refund = create_refund(
        db_session, payment.transaction_id,
        Decimal("300.00"), "confirm-failed-001", "PENDING"
    )

    confirmed = confirm_refund(
        db_session, refund.refund_id, "FAILED"
    )

    assert confirmed.refund_status == "FAILED"
    assert confirmed.completed_at is not None

    assert get_refund_ledger_entries(
        db_session, refund.refund_id
    ) == []


def test_timeout_refund_can_be_confirmed_successfully(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"]()

    refund = create_refund(
        db_session, payment.transaction_id,
        Decimal("300.00"), "confirm-timeout-001", "TIMEOUT"
    )

    confirmed = confirm_refund(
        db_session, refund.refund_id, "SUCCESS"
    )

    assert confirmed.refund_status == "SUCCESS"
    assert len(get_refund_ledger_entries(
        db_session, refund.refund_id
    )) == 2


from app.models.merchant_recovery import MerchantRecovery
from app.services.settlement_service import (
    create_settlement_batch,
    start_settlement_processing,
    confirm_settlement,
)


def test_post_settlement_refund_creates_merchant_recovery(
    db_session, payment_factory
):
    merchant = payment_factory["merchant"]

    payment = payment_factory["create_payment"](
        Decimal("1000.00")
    )

    settlement = create_settlement_batch(
        db_session, merchant.merchant_id
    )

    start_settlement_processing(
        db_session, settlement.settlement_id
    )

    confirm_settlement(
        db_session, settlement.settlement_id, "SUCCESS"
    )

    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        "post-settlement-refund-001",
        "SUCCESS",
    )

    recovery = db_session.query(MerchantRecovery).filter_by(
        refund_id=refund.refund_id
    ).one()

    assert recovery.merchant_id == merchant.merchant_id
    assert recovery.recovery_amount == Decimal("300.00")
    assert recovery.recovered_amount == Decimal("0.00")
    assert recovery.recovery_status == "OPEN"


from app.models.settlement_recovery_allocation import (
    SettlementRecoveryAllocation,
)


def test_next_settlement_deducts_outstanding_recovery(
    db_session, payment_factory
):
    merchant = payment_factory["merchant"]

    first_payment = payment_factory["create_payment"](
        Decimal("1000.00")
    )

    first_batch = create_settlement_batch(
        db_session, merchant.merchant_id
    )
    start_settlement_processing(
        db_session, first_batch.settlement_id
    )
    confirm_settlement(
        db_session, first_batch.settlement_id, "SUCCESS"
    )

    refund = create_refund(
        db_session,
        first_payment.transaction_id,
        Decimal("300.00"),
        "recovery-deduction-001",
        "SUCCESS",
    )

    second_payment = payment_factory["create_payment"](
        Decimal("500.00")
    )

    second_batch = create_settlement_batch(
        db_session, merchant.merchant_id
    )

    assert second_batch.gross_amount == Decimal("500.00")
    assert second_batch.adjustment_amount == Decimal("-300.00")
    assert second_batch.net_amount == Decimal("200.00")

    allocation = db_session.query(
        SettlementRecoveryAllocation
    ).filter_by(
        settlement_id=second_batch.settlement_id
    ).one()

    assert allocation.allocated_amount == Decimal("300.00")

def test_failed_settlement_does_not_finalize_recovery(
    db_session, payment_factory
):
    merchant = payment_factory["merchant"]

    payment = payment_factory["create_payment"](
        Decimal("1000.00")
    )

    first = create_settlement_batch(
        db_session, merchant.merchant_id
    )
    start_settlement_processing(db_session, first.settlement_id)
    confirm_settlement(db_session, first.settlement_id, "SUCCESS")

    refund = create_refund(
        db_session, payment.transaction_id,
        Decimal("300.00"), "recovery-failed-001", "SUCCESS"
    )

    payment_factory["create_payment"](Decimal("500.00"))

    batch = create_settlement_batch(
        db_session, merchant.merchant_id
    )

    start_settlement_processing(db_session, batch.settlement_id)
    confirm_settlement(db_session, batch.settlement_id, "FAILED")

    recovery = db_session.query(MerchantRecovery).filter_by(
        refund_id=refund.refund_id
    ).one()

    assert recovery.recovered_amount == Decimal("0.00")
    assert recovery.recovery_status == "OPEN"

def test_successful_settlement_finalizes_recovery(
    db_session, payment_factory
):
    merchant = payment_factory["merchant"]

    payment = payment_factory["create_payment"](
        Decimal("1000.00")
    )

    first = create_settlement_batch(
        db_session, merchant.merchant_id
    )
    start_settlement_processing(db_session, first.settlement_id)
    confirm_settlement(db_session, first.settlement_id, "SUCCESS")

    refund = create_refund(
        db_session, payment.transaction_id,
        Decimal("300.00"), "recovery-success-001", "SUCCESS"
    )

    payment_factory["create_payment"](Decimal("500.00"))

    batch = create_settlement_batch(
        db_session, merchant.merchant_id
    )
    start_settlement_processing(db_session, batch.settlement_id)
    confirm_settlement(db_session, batch.settlement_id, "SUCCESS")

    recovery = db_session.query(MerchantRecovery).filter_by(
        refund_id=refund.refund_id
    ).one()

    assert recovery.recovered_amount == Decimal("300.00")
    assert recovery.recovery_status == "RECOVERED"