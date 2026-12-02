from datetime import datetime
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.outbox_event import OutboxEvent
from app.models.payment_attempt import PaymentAttempt
from app.models.payment_transaction import PaymentTransaction
from app.models.retry_attempt import RetryAttempt
from app.services import provider_processing_service
from app.services.payment_service import PaymentServiceError


TRANSACTION_ID = 321
ATTEMPT_REFERENCE = "ATT-0123456789ABCDEF0123456789ABCDEF"


def _scalar_result(value):
    result = Mock()
    result.scalar_one_or_none.return_value = value
    return result


def _first_result(value):
    result = Mock()
    result.scalars.return_value.first.return_value = value
    return result


def _attempt(reference=ATTEMPT_REFERENCE, provider_reference=None):
    return SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        attempt_number=1,
        attempt_reference=reference,
        provider_reference=provider_reference,
        provider_response=None,
        response_at=None,
    )


def _processing_session(
    outcome,
    previous_status="CREATED",
    previous_attempt=None,
    attempt_reference=ATTEMPT_REFERENCE,
):
    payment = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        transaction_status=previous_status,
    )
    attempt = _attempt(attempt_reference)
    execute_results = [_scalar_result(payment)]
    if previous_status == "FAILED":
        execute_results.extend(
            [
                _first_result(previous_attempt),
                _scalar_result(0),
            ]
        )
        attempt.attempt_number = (
            previous_attempt.attempt_number + 1
            if previous_attempt is not None
            else 1
        )
    else:
        execute_results.append(_scalar_result(0))

    execute_results.append(_scalar_result(attempt))
    execute_results.append(_scalar_result(payment))
    execute_results.append(_first_result(attempt))
    if outcome in {"SUCCESS", "FAILED"}:
        execute_results.append(_first_result(None))

    db = Mock(spec=Session)
    db.execute.side_effect = execute_results
    return db, payment, attempt


def _confirmation_session(with_wrapper=False):
    payment = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        transaction_status="PENDING",
    )
    attempt = _attempt(provider_reference="provider-reference")
    execute_results = []
    if with_wrapper:
        execute_results.append(_first_result(attempt))
    execute_results.extend(
        [
            _scalar_result(attempt),
            _scalar_result(payment),
            _first_result(attempt),
            _first_result(None),
        ]
    )
    db = Mock(spec=Session)
    db.execute.side_effect = execute_results
    return db, payment


def _install_provider_mocks(monkeypatch, operation_order):
    def simulate(outcome, attempt_reference):
        operation_order.append("provider")
        return {
            "attempt_reference": attempt_reference,
            "provider_reference": (
                None if outcome == "TIMEOUT" else "provider-reference"
            ),
            "outcome": outcome,
            "message": "simulated provider result",
        }

    provider = Mock(side_effect=simulate)
    def record_ledger_posting(*args):
        if len(args) != 2:
            raise AssertionError("Unexpected ledger posting arguments")
        operation_order.append("ledger")

    ledger_posting = Mock(side_effect=record_ledger_posting)
    outbox = Mock(
        side_effect=lambda **kwargs: operation_order.append(
            f"outbox:{kwargs['event_type']}"
        )
    )

    monkeypatch.setattr(
        provider_processing_service,
        "simulate_provider_response",
        provider,
    )
    monkeypatch.setattr(
        provider_processing_service,
        "post_successful_payment",
        ledger_posting,
    )
    monkeypatch.setattr(
        provider_processing_service,
        "create_outbox_event",
        outbox,
    )

    return provider, ledger_posting, outbox


@pytest.mark.parametrize(
    ("outcome", "expected_status", "expected_event"),
    [
        ("SUCCESS", "SUCCESS", "PAYMENT_SUCCEEDED"),
        ("FAILED", "FAILED", "PAYMENT_FAILED"),
        ("PENDING", "PENDING", "PAYMENT_PENDING"),
        ("TIMEOUT", "PENDING", "PAYMENT_PENDING"),
    ],
)
def test_processing_creates_one_appropriate_outbox_event(
    monkeypatch,
    outcome,
    expected_status,
    expected_event,
):
    db, payment, attempt = _processing_session(outcome)
    operation_order = []
    provider, ledger_posting, outbox = _install_provider_mocks(
        monkeypatch, operation_order
    )
    monkeypatch.setattr(
        provider_processing_service,
        "generate_attempt_reference",
        lambda: ATTEMPT_REFERENCE,
    )
    db.add.side_effect = lambda record: operation_order.append(
        "add:payment-attempt"
        if isinstance(record, PaymentAttempt)
        else "add:retry-attempt"
    )
    db.flush.side_effect = lambda: operation_order.append("flush")
    db.commit.side_effect = lambda: operation_order.append("commit")

    def simulate_after_commit(provider_outcome, attempt_reference):
        if operation_order.count("commit") != 1:
            pytest.fail("Simulator ran before phase-one commit")
        operation_order.append("provider")
        return {
            "attempt_reference": attempt_reference,
            "provider_reference": (
                None
                if provider_outcome == "TIMEOUT"
                else "provider-reference"
            ),
            "outcome": provider_outcome,
            "message": "simulated provider result",
        }

    provider.side_effect = simulate_after_commit

    result = provider_processing_service.process_provider_payment(
        db,
        TRANSACTION_ID,
        outcome,
    )

    assert result is payment
    provider.assert_called_once_with(outcome, ATTEMPT_REFERENCE)
    assert payment.transaction_status == expected_status
    assert attempt.attempt_reference == ATTEMPT_REFERENCE
    persisted_attempt = next(
        call.args[0]
        for call in db.add.call_args_list
        if isinstance(call.args[0], PaymentAttempt)
    )
    assert persisted_attempt.attempt_reference == ATTEMPT_REFERENCE
    assert [call.kwargs["event_type"] for call in outbox.call_args_list] == [
        "PAYMENT_ATTEMPT_STARTED",
        expected_event,
    ]
    assert outbox.call_args_list[0].kwargs["payload"] == {
        "transaction_id": TRANSACTION_ID,
        "status": "PENDING",
        "attempt_number": 1,
        "attempt_reference": ATTEMPT_REFERENCE,
    }
    assert outbox.call_args_list[1].kwargs["payload"]["provider_outcome"] == (
        outcome
    )
    assert ledger_posting.call_count == (1 if outcome == "SUCCESS" else 0)
    assert operation_order == (
        [
            "add:payment-attempt",
            "flush",
            "outbox:PAYMENT_ATTEMPT_STARTED",
            "commit",
            "provider",
            *(["ledger"] if outcome == "SUCCESS" else []),
            f"outbox:{expected_event}",
            *(["flush"] if outcome in {"SUCCESS", "FAILED"} else []),
            "commit",
        ]
    )
    assert db.commit.call_count == 2
    if outcome == "TIMEOUT":
        assert attempt.attempt_reference == ATTEMPT_REFERENCE
        assert attempt.provider_reference is None
        assert attempt.provider_response["outcome"] == "TIMEOUT"
        assert attempt.response_at is not None
    else:
        assert attempt.provider_response["attempt_reference"] == (
            ATTEMPT_REFERENCE
        )


@pytest.mark.parametrize(
    ("outcome", "expected_event", "expected_ledger_calls"),
    [
        ("SUCCESS", "PAYMENT_SUCCEEDED", 1),
        ("FAILED", "PAYMENT_FAILED", 0),
    ],
)
def test_confirmation_core_applies_verified_result_without_transaction_ownership(
    monkeypatch,
    outcome,
    expected_event,
    expected_ledger_calls,
):
    db, payment = _confirmation_session()
    operation_order = []
    provider, ledger_posting, outbox = _install_provider_mocks(
        monkeypatch, operation_order
    )
    provider.side_effect = AssertionError("core must not simulate a response")
    response = {
        "attempt_reference": ATTEMPT_REFERENCE,
        "provider_reference": "provider-reference",
        "outcome": outcome,
        "message": "verified provider result",
    }

    result = provider_processing_service._confirm_provider_payment_core(
        db,
        ATTEMPT_REFERENCE,
        outcome,
        response,
    )

    assert result is payment
    assert payment.transaction_status == outcome
    provider.assert_not_called()
    assert ledger_posting.call_count == expected_ledger_calls
    outbox.assert_called_once()
    assert outbox.call_args.kwargs["event_type"] == expected_event
    assert outbox.call_args.kwargs["payload"] == {
        "transaction_id": TRANSACTION_ID,
        "status": outcome,
        "provider_outcome": outcome,
        "attempt_number": 1,
        "attempt_reference": ATTEMPT_REFERENCE,
        "provider_reference": "provider-reference",
    }
    db.flush.assert_called_once()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()
    assert operation_order == (
        ["ledger", f"outbox:{expected_event}"]
        if outcome == "SUCCESS"
        else [f"outbox:{expected_event}"]
    )


def test_confirmation_core_rejects_mismatched_stale_provider_reference(
    monkeypatch,
):
    db, payment = _confirmation_session()
    provider, ledger_posting, outbox = _install_provider_mocks(
        monkeypatch, []
    )
    provider.side_effect = AssertionError("core must not simulate a response")

    with pytest.raises(
        PaymentServiceError,
        match="does not match the current payment attempt",
    ):
        provider_processing_service._confirm_provider_payment_core(
            db,
            ATTEMPT_REFERENCE,
            "SUCCESS",
            {
                "attempt_reference": ATTEMPT_REFERENCE,
                "provider_reference": "stale-provider-reference",
                "outcome": "SUCCESS",
            },
        )

    assert payment.transaction_status == "PENDING"
    provider.assert_not_called()
    ledger_posting.assert_not_called()
    outbox.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_confirmation_core_rejects_stale_attempt_reference(monkeypatch):
    db, payment = _confirmation_session()
    _, ledger_posting, outbox = _install_provider_mocks(monkeypatch, [])

    with pytest.raises(
        PaymentServiceError,
        match="does not match the current payment attempt",
    ):
        provider_processing_service._confirm_provider_payment_core(
            db,
            "ATT-STALE",
            "SUCCESS",
            {
                "attempt_reference": "ATT-STALE",
                "provider_reference": "provider-reference",
                "outcome": "SUCCESS",
            },
        )

    assert payment.transaction_status == "PENDING"
    ledger_posting.assert_not_called()
    outbox.assert_not_called()
    db.commit.assert_not_called()


def test_confirmation_core_rejects_response_outcome_mismatch(monkeypatch):
    db, payment = _confirmation_session()
    _, ledger_posting, outbox = _install_provider_mocks(monkeypatch, [])

    with pytest.raises(PaymentServiceError, match="Provider outcome"):
        provider_processing_service._confirm_provider_payment_core(
            db,
            ATTEMPT_REFERENCE,
            "SUCCESS",
            {
                "attempt_reference": ATTEMPT_REFERENCE,
                "provider_reference": "provider-reference",
                "outcome": "FAILED",
            },
        )

    assert payment.transaction_status == "PENDING"
    ledger_posting.assert_not_called()
    outbox.assert_not_called()
    db.commit.assert_not_called()


def test_confirmation_core_rejects_already_resolved_attempt(monkeypatch):
    db, payment = _confirmation_session()
    attempt = _attempt(provider_reference="provider-reference")
    attempt.provider_response = {
        "attempt_reference": ATTEMPT_REFERENCE,
        "provider_reference": "provider-reference",
        "outcome": "FAILED",
    }
    attempt.response_at = object()
    db.execute.side_effect = [
        _scalar_result(attempt),
        _scalar_result(payment),
        _first_result(attempt),
    ]
    _, ledger_posting, outbox = _install_provider_mocks(monkeypatch, [])

    with pytest.raises(
        PaymentServiceError,
        match="already has a terminal result",
    ):
        provider_processing_service._confirm_provider_payment_core(
            db,
            ATTEMPT_REFERENCE,
            "SUCCESS",
            {
                "attempt_reference": ATTEMPT_REFERENCE,
                "provider_reference": "provider-reference",
                "outcome": "SUCCESS",
            },
        )

    assert payment.transaction_status == "PENDING"
    ledger_posting.assert_not_called()
    outbox.assert_not_called()
    db.commit.assert_not_called()


@pytest.mark.parametrize(
    ("stored_outcome", "stored_reference"),
    [
        ("FAILED", "stored-failure-reference"),
        ("SUCCESS", "stored-success-reference"),
    ],
)
def test_late_stale_success_records_reconciliation_without_overwriting_attempt(
    monkeypatch,
    stored_outcome,
    stored_reference,
):
    payment = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        transaction_status="PENDING",
    )
    stale_attempt_reference = f"ATT-{uuid4().hex.upper()}"
    stale_attempt = PaymentAttempt(
        transaction_id=TRANSACTION_ID,
        attempt_number=1,
        attempt_reference=stale_attempt_reference,
        provider_reference=stored_reference,
        provider_response={
            "attempt_reference": stale_attempt_reference,
            "provider_reference": stored_reference,
            "outcome": stored_outcome,
        },
        response_at=datetime(2026, 1, 1),
    )
    current_attempt = PaymentAttempt(
        transaction_id=TRANSACTION_ID,
        attempt_number=2,
        attempt_reference=f"ATT-{uuid4().hex.upper()}",
    )
    db = Mock(spec=Session)
    db.execute.side_effect = [
        _scalar_result(payment),
        _scalar_result(stale_attempt),
        _first_result(current_attempt),
    ]
    original_response = dict(stale_attempt.provider_response)
    _, ledger_posting, outbox = _install_provider_mocks(monkeypatch, [])

    result, was_stale = provider_processing_service.process_provider_webhook_result(
        db=db,
        transaction_id=payment.transaction_id,
        attempt_reference=stale_attempt.attempt_reference,
        outcome="SUCCESS",
        provider_response={
            "attempt_reference": stale_attempt.attempt_reference,
            "provider_reference": "new-late-success-reference",
            "outcome": "SUCCESS",
        },
        provider_event_id="evt-late-success",
    )

    statements = [call.args[0] for call in db.execute.call_args_list]
    assert str(statements[0]).startswith("SELECT")
    assert "payment_transactions" in str(statements[0])
    assert "payment_attempts" in str(statements[1])
    assert "payment_attempts" in str(statements[2])
    assert all(statement._for_update_arg is not None for statement in statements)
    assert result is payment
    assert was_stale is True
    assert payment.transaction_status == "PENDING"
    assert stale_attempt.provider_reference == stored_reference
    assert stale_attempt.provider_response == original_response
    assert stale_attempt.response_at == datetime(2026, 1, 1)
    outbox.assert_called_once()
    assert outbox.call_args.kwargs["event_type"] == (
        "PAYMENT_LATE_SUCCESS_RECONCILIATION_REQUIRED"
    )
    assert outbox.call_args.kwargs["payload"] == {
        "transaction_id": payment.transaction_id,
        "attempt_reference": stale_attempt.attempt_reference,
        "attempt_number": 1,
        "current_attempt_reference": current_attempt.attempt_reference,
        "provider_event_id": "evt-late-success",
        "provider_reference": "new-late-success-reference",
        "outcome": "SUCCESS",
    }
    ledger_posting.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_current_webhook_result_uses_existing_confirmation_core(monkeypatch):
    db, payment = _confirmation_session()
    attempt = _attempt()
    db.execute.side_effect = [
        _scalar_result(payment),
        _scalar_result(attempt),
        _first_result(attempt),
    ]
    confirmation = Mock(return_value=payment)
    monkeypatch.setattr(
        provider_processing_service,
        "_confirm_provider_payment_core",
        confirmation,
    )
    provider_response = {
        "attempt_reference": ATTEMPT_REFERENCE,
        "provider_reference": "provider-reference",
        "outcome": "SUCCESS",
    }

    result, was_stale = provider_processing_service.process_provider_webhook_result(
        db=db,
        transaction_id=TRANSACTION_ID,
        attempt_reference=ATTEMPT_REFERENCE,
        outcome="SUCCESS",
        provider_response=provider_response,
        provider_event_id="evt-current",
    )

    assert result is payment
    assert was_stale is False
    confirmation.assert_called_once_with(
        db,
        ATTEMPT_REFERENCE,
        "SUCCESS",
        provider_response,
    )
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


@pytest.mark.parametrize(
    "previous_response",
    [None, {"outcome": "TIMEOUT"}],
)
def test_unresolved_failed_attempt_cannot_be_retried(
    monkeypatch,
    previous_response,
):
    previous_attempt = _attempt("ATT-OLD")
    previous_attempt.provider_response = previous_response
    previous_attempt.response_at = None
    db, _, _ = _processing_session(
        "PENDING",
        previous_status="FAILED",
        previous_attempt=previous_attempt,
    )
    provider, _, outbox = _install_provider_mocks(monkeypatch, [])
    monkeypatch.setattr(
        provider_processing_service,
        "generate_attempt_reference",
        lambda: "ATT-NEW",
    )

    with pytest.raises(PaymentServiceError, match="no definitive failure"):
        provider_processing_service.process_provider_payment(
            db,
            TRANSACTION_ID,
            "PENDING",
        )

    provider.assert_not_called()
    outbox.assert_not_called()
    db.add.assert_not_called()
    db.commit.assert_not_called()
    db.rollback.assert_called_once()


def test_definitive_failure_retry_uses_a_new_attempt_reference(monkeypatch):
    previous_attempt = _attempt("ATT-OLD", "old-provider-reference")
    previous_attempt.provider_response = {"outcome": "FAILED"}
    previous_attempt.response_at = object()
    db, payment, current_attempt = _processing_session(
        "PENDING",
        previous_status="FAILED",
        previous_attempt=previous_attempt,
        attempt_reference="ATT-NEW",
    )
    operation_order = []
    provider, _, outbox = _install_provider_mocks(monkeypatch, operation_order)
    monkeypatch.setattr(
        provider_processing_service,
        "generate_attempt_reference",
        lambda: "ATT-NEW",
    )
    db.commit.side_effect = lambda: operation_order.append("commit")

    result = provider_processing_service.process_provider_payment(
        db,
        TRANSACTION_ID,
        "PENDING",
    )

    assert result is payment
    provider.assert_called_once_with("PENDING", "ATT-NEW")
    created_attempt = next(
        item
        for item in (call.args[0] for call in db.add.call_args_list)
        if isinstance(item, PaymentAttempt)
    )
    retry_record = next(
        item
        for item in (call.args[0] for call in db.add.call_args_list)
        if isinstance(item, RetryAttempt)
    )
    assert created_attempt.attempt_number == 2
    assert created_attempt.attempt_reference == "ATT-NEW"
    assert retry_record.retry_status == "REQUESTED"
    assert current_attempt.attempt_reference == "ATT-NEW"
    assert current_attempt.provider_response["attempt_reference"] == "ATT-NEW"
    assert db.commit.call_count == 2
    assert [call.kwargs["event_type"] for call in outbox.call_args_list] == [
        "PAYMENT_ATTEMPT_STARTED",
        "PAYMENT_PENDING",
    ]


def test_phase_two_failure_preserves_committed_pending_attempt(monkeypatch):
    db, payment, attempt = _processing_session("PENDING")
    operation_order = []
    provider, _, outbox = _install_provider_mocks(monkeypatch, operation_order)
    monkeypatch.setattr(
        provider_processing_service,
        "generate_attempt_reference",
        lambda: ATTEMPT_REFERENCE,
    )
    db.commit.side_effect = lambda: operation_order.append("commit")

    def fail_on_pending_event(**kwargs):
        operation_order.append(f"outbox:{kwargs['event_type']}")
        if kwargs["event_type"] == "PAYMENT_PENDING":
            raise RuntimeError("phase-two Outbox failure")

    outbox.side_effect = fail_on_pending_event

    with pytest.raises(RuntimeError, match="phase-two Outbox failure"):
        provider_processing_service.process_provider_payment(
            db,
            TRANSACTION_ID,
            "PENDING",
        )

    assert operation_order == [
        "outbox:PAYMENT_ATTEMPT_STARTED",
        "commit",
        "provider",
        "outbox:PAYMENT_PENDING",
    ]
    assert payment.transaction_status == "PENDING"
    assert attempt.attempt_reference == ATTEMPT_REFERENCE
    assert db.commit.call_count == 1
    db.rollback.assert_called_once()
    provider.assert_called_once_with("PENDING", ATTEMPT_REFERENCE)


def test_webhook_style_success_posts_payment_ledger_once(
    db_session,
    payment_factory,
    monkeypatch,
):
    payment = payment_factory["create_payment"](
        status="PENDING",
        create_ledger=False,
    )
    db_session.add(
        PaymentAttempt(
            transaction_id=payment.transaction_id,
            attempt_number=1,
            provider_reference="verified-payment-reference",
        )
    )
    db_session.flush()
    attempt = db_session.execute(
        select(PaymentAttempt).where(
            PaymentAttempt.transaction_id == payment.transaction_id
        )
    ).scalar_one()
    provider = Mock(side_effect=AssertionError("core must not simulate"))
    monkeypatch.setattr(
        provider_processing_service,
        "simulate_provider_response",
        provider,
    )
    commit = Mock(wraps=db_session.commit)
    rollback = Mock(wraps=db_session.rollback)
    monkeypatch.setattr(db_session, "commit", commit)
    monkeypatch.setattr(db_session, "rollback", rollback)
    response = {
        "attempt_reference": attempt.attempt_reference,
        "provider_reference": "verified-payment-reference",
        "outcome": "SUCCESS",
        "message": "verified provider result",
    }

    result = provider_processing_service._confirm_provider_payment_core(
        db_session,
        attempt.attempt_reference,
        "SUCCESS",
        response,
    )

    postings = db_session.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.posting_reference
            == f"PAYMENT:{payment.transaction_id}"
        )
    ).scalars().all()
    assert result is payment
    assert result.transaction_status == "SUCCESS"
    assert len(postings) == 1
    provider.assert_not_called()

    with pytest.raises(PaymentServiceError):
        provider_processing_service._confirm_provider_payment_core(
            db_session,
            attempt.attempt_reference,
            "SUCCESS",
            response,
        )

    assert db_session.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.posting_reference
            == f"PAYMENT:{payment.transaction_id}"
        )
    ).scalars().all() == postings
    assert len(postings) == 1
    commit.assert_not_called()
    rollback.assert_not_called()


def test_payment_confirmation_core_failure_rolls_back_all_changes(
    db_session,
    payment_factory,
    monkeypatch,
):
    payment = payment_factory["create_payment"](
        status="PENDING",
        create_ledger=False,
    )
    attempt = PaymentAttempt(
        transaction_id=payment.transaction_id,
        attempt_number=1,
        provider_reference="rollback-payment-reference",
    )
    db_session.add(attempt)
    db_session.flush()
    response = {
        "attempt_reference": attempt.attempt_reference,
        "provider_reference": attempt.provider_reference,
        "outcome": "SUCCESS",
        "message": "verified provider result",
    }

    # Keep setup data in the fixture's outer transaction, separate from the
    # confirmation savepoint that the caller will roll back.
    db_session.commit()
    connection = db_session.connection()

    def fail_after_ledger_posting(**kwargs):
        assert kwargs["db"] is db_session
        assert kwargs["event_type"] == "PAYMENT_SUCCEEDED"
        posting = db_session.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.posting_reference
                == f"PAYMENT:{payment.transaction_id}"
            )
        ).scalar_one()
        entries = db_session.execute(
            select(LedgerEntry).where(
                LedgerEntry.ledger_transaction_id
                == posting.ledger_transaction_id
            )
        ).scalars().all()
        assert len(entries) == 2
        raise RuntimeError("injected Outbox failure")

    outbox_failure = Mock(side_effect=fail_after_ledger_posting)
    monkeypatch.setattr(
        provider_processing_service,
        "create_outbox_event",
        outbox_failure,
    )

    attempt_reference = attempt.attempt_reference
    assert isinstance(attempt_reference, str)
    with pytest.raises(RuntimeError, match="injected Outbox failure"):
        provider_processing_service._confirm_provider_payment_core(
            db_session,
            attempt_reference,
            "SUCCESS",
            response,
        )

    outbox_failure.assert_called_once()
    assert payment.transaction_status == "SUCCESS"
    assert attempt.provider_response["outcome"] == "SUCCESS"
    assert attempt.response_at is not None
    assert db_session.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.posting_reference
            == f"PAYMENT:{payment.transaction_id}"
        )
    ).scalar_one_or_none() is not None

    db_session.rollback()

    verification_session = Session(
        bind=connection,
        autoflush=False,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )
    try:
        persisted_payment = verification_session.get(
            PaymentTransaction,
            payment.transaction_id,
        )
        persisted_attempt = verification_session.execute(
            select(PaymentAttempt).where(
                PaymentAttempt.transaction_id == payment.transaction_id
            )
        ).scalar_one()
        payment_posting_reference = f"PAYMENT:{payment.transaction_id}"
        persisted_posting = verification_session.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.posting_reference
                == payment_posting_reference
            )
        ).scalar_one_or_none()
        persisted_entries = verification_session.execute(
            select(LedgerEntry)
            .join(
                LedgerTransaction,
                LedgerEntry.ledger_transaction_id
                == LedgerTransaction.ledger_transaction_id,
            )
            .where(
                LedgerTransaction.posting_reference
                == payment_posting_reference
            )
        ).scalars().all()
        persisted_outbox_events = verification_session.execute(
            select(OutboxEvent).where(
                OutboxEvent.aggregate_type == "PAYMENT",
                OutboxEvent.aggregate_id == payment.transaction_id,
            )
        ).scalars().all()

        assert persisted_payment.transaction_status == "PENDING"
        assert persisted_attempt.provider_reference == (
            "rollback-payment-reference"
        )
        assert persisted_attempt.provider_response is None
        assert persisted_attempt.response_at is None
        assert persisted_posting is None
        assert persisted_entries == []
        assert persisted_outbox_events == []
    finally:
        verification_session.close()


def test_phase_two_failure_preserves_committed_attempt_and_start_event(
    db_session,
    payment_factory,
    monkeypatch,
):
    payment = payment_factory["create_payment"](
        status="CREATED",
        create_ledger=False,
    )
    db_session.commit()
    attempt_reference = f"ATT-{uuid4().hex.upper()}"
    monkeypatch.setattr(
        provider_processing_service,
        "generate_attempt_reference",
        lambda: attempt_reference,
    )
    monkeypatch.setattr(
        provider_processing_service,
        "simulate_provider_response",
        lambda outcome, reference: {
            "attempt_reference": reference,
            "provider_reference": "provider-phase-two-rollback",
            "outcome": outcome,
            "message": "simulated pending response",
        },
    )
    create_event = provider_processing_service.create_outbox_event

    def fail_pending_event(**kwargs):
        if kwargs["event_type"] == "PAYMENT_PENDING":
            raise RuntimeError("phase-two Outbox failure")
        return create_event(**kwargs)

    monkeypatch.setattr(
        provider_processing_service,
        "create_outbox_event",
        fail_pending_event,
    )

    with pytest.raises(RuntimeError, match="phase-two Outbox failure"):
        provider_processing_service.process_provider_payment(
            db_session,
            payment.transaction_id,
            "PENDING",
        )

    db_session.expire_all()
    persisted_payment = db_session.get(
        PaymentTransaction,
        payment.transaction_id,
    )
    persisted_attempt = db_session.execute(
        select(PaymentAttempt).where(
            PaymentAttempt.transaction_id == payment.transaction_id
        )
    ).scalar_one()
    persisted_events = db_session.execute(
        select(OutboxEvent).where(
            OutboxEvent.aggregate_type == "PAYMENT",
            OutboxEvent.aggregate_id == payment.transaction_id,
        )
    ).scalars().all()

    assert persisted_payment.transaction_status == "PENDING"
    assert persisted_attempt.attempt_reference == attempt_reference
    assert persisted_attempt.provider_reference is None
    assert persisted_attempt.provider_response is None
    assert persisted_attempt.response_at is None
    assert [event.event_type for event in persisted_events] == [
        "PAYMENT_ATTEMPT_STARTED"
    ]


@pytest.mark.parametrize(
    ("outcome", "expected_event"),
    [
        ("SUCCESS", "PAYMENT_SUCCEEDED"),
        ("FAILED", "PAYMENT_FAILED"),
    ],
)
def test_confirmation_creates_one_appropriate_outbox_event(
    monkeypatch,
    outcome,
    expected_event,
):
    db, payment = _confirmation_session(with_wrapper=True)
    operation_order = []
    _, ledger_posting, outbox = _install_provider_mocks(
        monkeypatch, operation_order
    )
    db.commit.side_effect = lambda: operation_order.append("commit")

    result = provider_processing_service.confirm_provider_payment(
        db,
        TRANSACTION_ID,
        outcome,
    )

    assert result is payment
    assert payment.transaction_status == outcome
    outbox.assert_called_once()
    assert outbox.call_args.kwargs["event_type"] == expected_event
    assert outbox.call_args.kwargs["payload"]["provider_outcome"] == outcome
    assert ledger_posting.call_count == (1 if outcome == "SUCCESS" else 0)
    assert operation_order == (
        [
            "provider",
            *(["ledger"] if outcome == "SUCCESS" else []),
            f"outbox:{expected_event}",
            "commit",
        ]
    )


@pytest.mark.parametrize("operation", ["process", "confirm"])
def test_outbox_creation_failure_rolls_back_transaction(
    monkeypatch,
    operation,
):
    if operation == "process":
        db, _, _ = _processing_session("PENDING")
        call = lambda: provider_processing_service.process_provider_payment(
            db,
            TRANSACTION_ID,
            "PENDING",
        )
    else:
        db, _ = _confirmation_session(with_wrapper=True)
        call = lambda: provider_processing_service.confirm_provider_payment(
            db,
            TRANSACTION_ID,
            "FAILED",
        )

    _, _, outbox = _install_provider_mocks(monkeypatch, [])
    outbox.side_effect = RuntimeError("outbox insertion failed")

    with pytest.raises(RuntimeError, match="outbox insertion failed"):
        call()

    outbox.assert_called_once()
    db.rollback.assert_called_once()
    db.commit.assert_not_called()
