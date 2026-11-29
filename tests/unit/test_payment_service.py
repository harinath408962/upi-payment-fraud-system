from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.ledger_account import LedgerAccount
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.payment_transaction import PaymentTransaction
from app.services import payment_service
from app.services.ledger_posting_service import LedgerPostingError
from app.services.payment_service import (
    PaymentServiceError,
    update_payment_status,
)
from app.services.provider_processing_service import (
    confirm_provider_payment,
    process_provider_payment,
)


def _payment_postings(db_session, payment):
    return db_session.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.transaction_id == payment.transaction_id,
            LedgerTransaction.posting_type == "PAYMENT",
        )
    ).scalars().all()


def test_manual_success_posts_balanced_payment_ledger(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"](
        Decimal("1000.00"),
        status="PENDING",
        create_ledger=False,
    )

    updated_payment = update_payment_status(
        db_session, payment.transaction_id, "SUCCESS"
    )

    postings = _payment_postings(db_session, updated_payment)
    assert updated_payment.transaction_status == "SUCCESS"
    assert len(postings) == 1

    entries = db_session.execute(
        select(LedgerEntry).where(
            LedgerEntry.ledger_transaction_id
            == postings[0].ledger_transaction_id
        )
    ).scalars().all()
    assert len(entries) == 2

    entries_by_type = {entry.entry_type: entry for entry in entries}
    debit = entries_by_type["DEBIT"]
    credit = entries_by_type["CREDIT"]
    debit_account = db_session.get(LedgerAccount, debit.account_id)
    credit_account = db_session.get(LedgerAccount, credit.account_id)

    assert debit.amount == Decimal("1000.00")
    assert debit_account.account_type == "PLATFORM"
    assert debit_account.merchant_id is None
    assert credit.amount == Decimal("1000.00")
    assert credit_account.account_type == "MERCHANT"
    assert credit_account.merchant_id == payment.merchant_id


def test_manual_success_posting_failure_rolls_back_status(
    db_session, payment_factory, monkeypatch
):
    payment = payment_factory["create_payment"](
        status="PENDING",
        create_ledger=False,
    )
    db_session.commit()

    def fail_posting(db, posting_payment):
        assert db is db_session
        assert posting_payment is payment
        assert posting_payment.transaction_status == "SUCCESS"
        raise LedgerPostingError("simulated posting failure")

    monkeypatch.setattr(
        payment_service, "post_successful_payment", fail_posting
    )

    with pytest.raises(LedgerPostingError, match="simulated posting failure"):
        update_payment_status(
            db_session, payment.transaction_id, "SUCCESS"
        )

    db_session.expire_all()
    persisted_payment = db_session.get(
        PaymentTransaction, payment.transaction_id
    )
    assert persisted_payment.transaction_status == "PENDING"
    assert _payment_postings(db_session, persisted_payment) == []


def test_repeated_manual_success_cannot_duplicate_posting(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"](
        status="PENDING",
        create_ledger=False,
    )

    update_payment_status(db_session, payment.transaction_id, "SUCCESS")

    with pytest.raises(PaymentServiceError):
        update_payment_status(db_session, payment.transaction_id, "SUCCESS")

    assert len(_payment_postings(db_session, payment)) == 1


def test_provider_immediate_success_posts_payment_ledger(
    db_session, payment_factory
):
    payment = payment_factory["create_payment"](
        status="CREATED",
        create_ledger=False,
    )

    processed_payment = process_provider_payment(
        db_session, payment.transaction_id, "SUCCESS"
    )

    assert processed_payment.transaction_status == "SUCCESS"
    assert len(_payment_postings(db_session, processed_payment)) == 1


@pytest.mark.parametrize("outcome", ["PENDING", "TIMEOUT"])
def test_provider_pending_or_timeout_confirmation_posts_once(
    db_session, payment_factory, outcome
):
    payment = payment_factory["create_payment"](
        status="CREATED",
        create_ledger=False,
    )

    pending_payment = process_provider_payment(
        db_session, payment.transaction_id, outcome
    )

    assert pending_payment.transaction_status == "PENDING"
    assert _payment_postings(db_session, pending_payment) == []

    confirmed_payment = confirm_provider_payment(
        db_session, payment.transaction_id, "SUCCESS"
    )

    assert confirmed_payment.transaction_status == "SUCCESS"
    assert len(_payment_postings(db_session, confirmed_payment)) == 1
