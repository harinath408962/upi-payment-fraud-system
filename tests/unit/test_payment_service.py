from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.ledger_account import LedgerAccount
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.outbox_event import OutboxEvent
from app.models.payment_attempt import PaymentAttempt
from app.models.payment_transaction import PaymentTransaction
from app.services import payment_service, provider_processing_service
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


def _payment_events(db_session, payment):
    return db_session.execute(
        select(OutboxEvent)
        .where(
            OutboxEvent.aggregate_type == "PAYMENT",
            OutboxEvent.aggregate_id == payment.transaction_id,
        )
        .order_by(OutboxEvent.outbox_event_id)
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
    terminal_events = [
        event
        for event in _payment_events(db_session, payment)
        if event.event_type in {"PAYMENT_SUCCEEDED", "PAYMENT_FAILED"}
    ]
    assert [event.event_type for event in terminal_events] == [
        "PAYMENT_SUCCEEDED"
    ]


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


def test_manual_success_outbox_failure_rolls_back_status_and_ledger(
    db_session,
    payment_factory,
    monkeypatch,
):
    payment = payment_factory["create_payment"](
        status="PENDING",
        create_ledger=False,
    )
    db_session.commit()

    def fail_outbox(**kwargs):
        assert kwargs["event_type"] == "PAYMENT_SUCCEEDED"
        raise RuntimeError("simulated Outbox failure")

    monkeypatch.setattr(payment_service, "create_outbox_event", fail_outbox)

    with pytest.raises(RuntimeError, match="simulated Outbox failure"):
        update_payment_status(
            db_session,
            payment.transaction_id,
            "SUCCESS",
        )

    db_session.expire_all()
    persisted_payment = db_session.get(
        PaymentTransaction,
        payment.transaction_id,
    )
    assert persisted_payment.transaction_status == "PENDING"
    assert _payment_postings(db_session, persisted_payment) == []
    assert [
        event.event_type
        for event in _payment_events(db_session, persisted_payment)
        if event.event_type in {"PAYMENT_SUCCEEDED", "PAYMENT_FAILED"}
    ] == []


@pytest.mark.parametrize(
    ("outcome", "expected_event", "expected_posting_count"),
    [
        ("SUCCESS", "PAYMENT_SUCCEEDED", 1),
        ("FAILED", "PAYMENT_FAILED", 0),
    ],
)
def test_repeated_manual_terminal_update_does_not_duplicate_financial_events(
    db_session,
    payment_factory,
    outcome,
    expected_event,
    expected_posting_count,
):
    payment = payment_factory["create_payment"](
        status="PENDING",
        create_ledger=False,
    )

    update_payment_status(db_session, payment.transaction_id, outcome)

    with pytest.raises(PaymentServiceError):
        update_payment_status(db_session, payment.transaction_id, outcome)

    assert len(_payment_postings(db_session, payment)) == expected_posting_count
    terminal_events = [
        event
        for event in _payment_events(db_session, payment)
        if event.event_type in {"PAYMENT_SUCCEEDED", "PAYMENT_FAILED"}
    ]
    assert [event.event_type for event in terminal_events] == [
        expected_event
    ]


@pytest.mark.parametrize("initial_status", ["CREATED", "FAILED"])
def test_manual_status_update_cannot_start_provider_processing(
    db_session,
    payment_factory,
    initial_status,
):
    payment = payment_factory["create_payment"](
        status=initial_status,
        create_ledger=False,
    )
    posting_ids_before = [
        posting.ledger_transaction_id
        for posting in _payment_postings(db_session, payment)
    ]
    ledger_entry_ids_before = db_session.execute(
        select(LedgerEntry.ledger_entry_id)
        .join(
            LedgerTransaction,
            LedgerEntry.ledger_transaction_id
            == LedgerTransaction.ledger_transaction_id,
        )
        .where(
            LedgerTransaction.transaction_id == payment.transaction_id,
            LedgerTransaction.posting_type == "PAYMENT",
        )
        .order_by(LedgerEntry.ledger_entry_id)
    ).scalars().all()
    events_before = [
        (event.outbox_event_id, event.event_type, event.payload)
        for event in _payment_events(db_session, payment)
    ]

    with pytest.raises(PaymentServiceError, match="Invalid payment transition"):
        update_payment_status(
            db_session,
            payment.transaction_id,
            "PENDING",
        )

    db_session.expire_all()
    persisted_payment = db_session.get(
        PaymentTransaction,
        payment.transaction_id,
    )
    assert persisted_payment.transaction_status == initial_status
    assert [
        posting.ledger_transaction_id
        for posting in _payment_postings(db_session, persisted_payment)
    ] == posting_ids_before
    assert db_session.execute(
        select(LedgerEntry.ledger_entry_id)
        .join(
            LedgerTransaction,
            LedgerEntry.ledger_transaction_id
            == LedgerTransaction.ledger_transaction_id,
        )
        .where(
            LedgerTransaction.transaction_id == payment.transaction_id,
            LedgerTransaction.posting_type == "PAYMENT",
        )
        .order_by(LedgerEntry.ledger_entry_id)
    ).scalars().all() == ledger_entry_ids_before
    assert [
        (event.outbox_event_id, event.event_type, event.payload)
        for event in _payment_events(db_session, persisted_payment)
    ] == events_before


def test_manual_failed_status_emits_event_without_payment_posting(
    db_session,
    payment_factory,
):
    payment = payment_factory["create_payment"](
        status="PENDING",
        create_ledger=False,
    )

    updated_payment = update_payment_status(
        db_session,
        payment.transaction_id,
        "FAILED",
    )

    assert updated_payment.transaction_status == "FAILED"
    assert _payment_postings(db_session, payment) == []
    terminal_events = [
        event
        for event in _payment_events(db_session, payment)
        if event.event_type in {"PAYMENT_SUCCEEDED", "PAYMENT_FAILED"}
    ]
    assert [event.event_type for event in terminal_events] == [
        "PAYMENT_FAILED"
    ]


@pytest.mark.parametrize("new_status", ["SUCCESS", "FAILED", "CANCELLED"])
@pytest.mark.parametrize("attempt_state", ["unrecorded", "timeout"])
def test_manual_status_update_rejected_for_unresolved_provider_attempt(
    db_session,
    payment_factory,
    monkeypatch,
    new_status,
    attempt_state,
):
    payment = payment_factory["create_payment"](
        status="CREATED",
        create_ledger=False,
    )

    if attempt_state == "unrecorded":
        def interrupt_simulator(outcome, attempt_reference):
            assert outcome == "SUCCESS"
            assert isinstance(attempt_reference, str)
            raise RuntimeError("simulator interrupted")

        monkeypatch.setattr(
            provider_processing_service,
            "simulate_provider_response",
            interrupt_simulator,
        )
        with pytest.raises(RuntimeError, match="simulator interrupted"):
            process_provider_payment(
                db_session,
                payment.transaction_id,
                "SUCCESS",
            )
    else:
        pending_payment = process_provider_payment(
            db_session,
            payment.transaction_id,
            "TIMEOUT",
        )
        assert pending_payment.transaction_status == "PENDING"

    db_session.expire_all()
    persisted_payment = db_session.get(
        PaymentTransaction,
        payment.transaction_id,
    )
    attempt = db_session.execute(
        select(PaymentAttempt)
        .where(PaymentAttempt.transaction_id == payment.transaction_id)
        .order_by(PaymentAttempt.attempt_number.desc())
        .limit(1)
    ).scalar_one()
    event_state_before = [
        (event.outbox_event_id, event.event_type, event.payload)
        for event in _payment_events(db_session, persisted_payment)
    ]
    posting_ids_before = [
        posting.ledger_transaction_id
        for posting in _payment_postings(db_session, persisted_payment)
    ]
    attempt_state_before = (
        attempt.attempt_reference,
        attempt.provider_reference,
        attempt.provider_response,
        attempt.response_at,
    )

    with pytest.raises(
        PaymentServiceError,
        match="provider attempt is unresolved",
    ):
        update_payment_status(
            db_session,
            payment.transaction_id,
            new_status,
        )

    db_session.expire_all()
    persisted_payment = db_session.get(
        PaymentTransaction,
        payment.transaction_id,
    )
    attempt = db_session.execute(
        select(PaymentAttempt)
        .where(PaymentAttempt.transaction_id == payment.transaction_id)
        .order_by(PaymentAttempt.attempt_number.desc())
        .limit(1)
    ).scalar_one()
    assert persisted_payment.transaction_status == "PENDING"
    assert (
        attempt.attempt_reference,
        attempt.provider_reference,
        attempt.provider_response,
        attempt.response_at,
    ) == attempt_state_before
    assert [
        (event.outbox_event_id, event.event_type, event.payload)
        for event in _payment_events(db_session, persisted_payment)
    ] == event_state_before
    assert [
        posting.ledger_transaction_id
        for posting in _payment_postings(db_session, persisted_payment)
    ] == posting_ids_before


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
