from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from app.services import provider_processing_service


TRANSACTION_ID = 321


def _scalar_result(value):
    result = Mock()
    result.scalar_one_or_none.return_value = value
    return result


def _first_result(value):
    result = Mock()
    result.scalars.return_value.first.return_value = value
    return result


def _processing_session():
    payment = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        transaction_status="CREATED",
    )
    db = Mock(spec=Session)
    db.execute.side_effect = [
        _scalar_result(payment),
        _scalar_result(0),
    ]
    return db, payment


def _confirmation_session():
    payment = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        transaction_status="PENDING",
    )
    attempt = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        attempt_number=1,
        provider_reference="provider-reference",
        provider_response=None,
        response_at=None,
    )
    db = Mock(spec=Session)
    db.execute.side_effect = [
        _scalar_result(payment),
        _first_result(attempt),
        _first_result(None),
    ]
    return db, payment


def _install_provider_mocks(monkeypatch, operation_order):
    provider = Mock(
        return_value={"provider_reference": "provider-reference"}
    )
    ledger_posting = Mock(
        side_effect=lambda *_args: operation_order.append("ledger")
    )
    outbox = Mock(
        side_effect=lambda **_kwargs: operation_order.append("outbox")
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
    db, payment = _processing_session()
    operation_order = []
    _, ledger_posting, outbox = _install_provider_mocks(
        monkeypatch, operation_order
    )
    db.commit.side_effect = lambda: operation_order.append("commit")

    result = provider_processing_service.process_provider_payment(
        db,
        TRANSACTION_ID,
        outcome,
    )

    assert result is payment
    assert payment.transaction_status == expected_status
    outbox.assert_called_once()
    assert outbox.call_args.kwargs["event_type"] == expected_event
    assert outbox.call_args.kwargs["payload"]["provider_outcome"] == outcome
    assert ledger_posting.call_count == (1 if outcome == "SUCCESS" else 0)
    assert operation_order == (
        ["ledger", "outbox", "commit"]
        if outcome == "SUCCESS"
        else ["outbox", "commit"]
    )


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
    db, payment = _confirmation_session()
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
        ["ledger", "outbox", "commit"]
        if outcome == "SUCCESS"
        else ["outbox", "commit"]
    )


@pytest.mark.parametrize("operation", ["process", "confirm"])
def test_outbox_creation_failure_rolls_back_transaction(
    monkeypatch,
    operation,
):
    if operation == "process":
        db, _ = _processing_session()
        call = lambda: provider_processing_service.process_provider_payment(
            db,
            TRANSACTION_ID,
            "PENDING",
        )
    else:
        db, _ = _confirmation_session()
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
