
from decimal import Decimal
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.ledger_account import LedgerAccount
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.merchant_recovery import MerchantRecovery
from app.models.outbox_event import OutboxEvent
from app.models.refund import Refund

from app.schemas import payment
from app.services import refund_service
from app.services.outbox_service import (
    create_outbox_event as create_real_outbox_event,
)
from app.services.refund_provider_simulator import (
    simulate_provider_refund_response as simulate_real_refund_response,
)
from app.services.refund_service import (
    create_refund,
    confirm_refund,
    RefundServiceError,
)
from tests.conftest import db_session


@pytest.fixture(autouse=True)
def refund_service_mocks(monkeypatch):
    outbox_event_mock = Mock()
    monkeypatch.setattr(
        refund_service,
        "create_outbox_event",
        outbox_event_mock,
    )
    monkeypatch.setattr(
        refund_service,
        "simulate_provider_refund_response",
        lambda outcome, refund_reference: {
            "provider_reference": (
                None
                if outcome == "TIMEOUT"
                else f"provider-{outcome}-{uuid4().hex}"
            ),
            "refund_reference": refund_reference,
            "outcome": outcome,
        },
    )
    return outbox_event_mock


@pytest.mark.parametrize(
    ("outcome", "expected_provider_reference"),
    [
        ("SUCCESS", True),
        ("FAILED", True),
        ("PENDING", True),
        ("TIMEOUT", False),
    ],
)
def test_refund_simulator_echoes_reference_and_keeps_provider_reference_separate(
    outcome,
    expected_provider_reference,
):
    refund_reference = "REF-LOCAL-REFERENCE"

    response = simulate_real_refund_response(
        outcome,
        refund_reference,
    )

    assert response["refund_reference"] == refund_reference
    assert response["outcome"] == outcome
    if expected_provider_reference:
        assert response["provider_reference"].startswith("RZP_REF_")
        assert response["provider_reference"] != refund_reference
    else:
        assert response["provider_reference"] is None


def test_refund_service_passes_stable_reference_to_simulator(
    db_session,
    payment_factory,
    monkeypatch,
):
    payment = payment_factory["create_payment"]()
    simulator = Mock(wraps=simulate_real_refund_response)
    monkeypatch.setattr(
        refund_service,
        "simulate_provider_refund_response",
        simulator,
    )

    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        f"simulator-reference-{uuid4().hex}",
        "PENDING",
    )

    simulator.assert_called_once_with("PENDING", refund.refund_reference)
    assert refund.provider_response["refund_reference"] == (
        refund.refund_reference
    )

    simulator.reset_mock()
    confirmed = confirm_refund(
        db_session,
        refund.refund_id,
        "SUCCESS",
    )

    simulator.assert_called_once_with("SUCCESS", refund.refund_reference)
    assert confirmed.provider_response["refund_reference"] == (
        refund.refund_reference
    )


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
    assert refund.provider_reference is None

    assert get_refund_ledger_entries(
        db_session, refund.refund_id
    ) == []


@pytest.mark.parametrize(
    ("outcome", "expected_entry_count"),
    [
        ("SUCCESS", 2),
        ("FAILED", 0),
    ],
)
def test_timeout_refund_webhook_populates_provider_reference(
    db_session,
    payment_factory,
    monkeypatch,
    outcome,
    expected_entry_count,
):
    payment = payment_factory["create_payment"]()
    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        f"timeout-webhook-{outcome.lower()}-{uuid4().hex}",
        "TIMEOUT",
    )
    assert refund.provider_reference is None

    provider_reference = f"RZP_REF_{uuid4().hex.upper()}"
    provider_response = {
        "provider": "RAZORPAY_SIMULATOR",
        "provider_reference": provider_reference,
        "refund_reference": refund.refund_reference,
        "outcome": outcome,
        "message": "verified provider result",
    }
    commit = Mock(wraps=db_session.commit)
    rollback = Mock(wraps=db_session.rollback)
    monkeypatch.setattr(db_session, "commit", commit)
    monkeypatch.setattr(db_session, "rollback", rollback)

    confirmed = refund_service._confirm_refund_core(
        db_session,
        refund.refund_id,
        outcome,
        provider_response,
        refund_reference=refund.refund_reference,
    )

    assert confirmed.refund_status == outcome
    assert confirmed.provider_reference == provider_reference
    assert confirmed.provider_response["provider_reference"] == (
        provider_reference
    )
    assert len(
        get_refund_ledger_entries(db_session, refund.refund_id)
    ) == expected_entry_count
    commit.assert_not_called()
    rollback.assert_not_called()


@pytest.mark.parametrize("provider_reference", [None, ""])
def test_refund_confirmation_core_rejects_missing_provider_reference(
    db_session,
    payment_factory,
    provider_reference,
):
    payment = payment_factory["create_payment"]()
    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        f"missing-provider-ref-{uuid4().hex}",
        "TIMEOUT",
    )
    provider_response = {
        "provider_reference": provider_reference,
        "refund_reference": refund.refund_reference,
        "outcome": "SUCCESS",
    }

    with pytest.raises(
        RefundServiceError,
        match="Provider refund reference is required",
    ):
        refund_service._confirm_refund_core(
            db_session,
            refund.refund_id,
            "SUCCESS",
            provider_response,
            refund_reference=refund.refund_reference,
        )

    assert refund.refund_status == "PROCESSING"
    assert refund.provider_reference is None
    assert get_refund_ledger_entries(db_session, refund.refund_id) == []


def test_refund_confirmation_core_rejects_missing_local_reference(
    db_session,
    payment_factory,
):
    payment = payment_factory["create_payment"]()
    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        f"missing-local-ref-{uuid4().hex}",
        "PENDING",
    )
    provider_response = {
        "provider_reference": refund.provider_reference,
        "refund_reference": refund.refund_reference,
        "outcome": "SUCCESS",
    }

    with pytest.raises(
        RefundServiceError,
        match="Refund reference is required",
    ):
        refund_service._confirm_refund_core(
            db_session,
            refund.refund_id,
            "SUCCESS",
            provider_response,
        )

    assert refund.refund_status == "PROCESSING"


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
    assert confirmed.provider_reference == refund.provider_reference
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
    assert confirmed.provider_reference is not None
    assert len(get_refund_ledger_entries(
        db_session, refund.refund_id
    )) == 2


@pytest.mark.parametrize(
    ("outcome", "expected_entry_count", "expected_event_type"),
    [
        ("SUCCESS", 2, "REFUND_SUCCEEDED"),
        ("FAILED", 0, "REFUND_FAILED"),
    ],
)
def test_webhook_style_refund_confirmation_core(
    db_session,
    payment_factory,
    refund_service_mocks,
    monkeypatch,
    outcome,
    expected_entry_count,
    expected_event_type,
):
    payment = payment_factory["create_payment"]()
    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        f"verified-confirm-{outcome.lower()}-{uuid4().hex}",
        "PENDING",
    )
    refund_service_mocks.reset_mock()
    provider = Mock(side_effect=AssertionError("core must not simulate"))
    monkeypatch.setattr(
        refund_service,
        "simulate_provider_refund_response",
        provider,
    )
    commit = Mock(wraps=db_session.commit)
    rollback = Mock(wraps=db_session.rollback)
    monkeypatch.setattr(db_session, "commit", commit)
    monkeypatch.setattr(db_session, "rollback", rollback)
    response = {
        "provider": "RAZORPAY_SIMULATOR",
        "provider_reference": refund.provider_reference,
        "refund_reference": refund.refund_reference,
        "outcome": outcome,
        "message": "verified provider result",
    }

    confirmed = refund_service._confirm_refund_core(
        db_session,
        refund.refund_id,
        outcome,
        response,
        refund_reference=refund.refund_reference,
    )

    assert confirmed is refund
    assert confirmed.refund_status == outcome
    assert confirmed.provider_reference == response["provider_reference"]
    assert len(
        get_refund_ledger_entries(db_session, refund.refund_id)
    ) == expected_entry_count
    provider.assert_not_called()
    refund_service_mocks.assert_called_once()
    _assert_refund_event(
        refund_service_mocks.call_args,
        db_session,
        confirmed,
        expected_event_type,
        outcome,
    )
    commit.assert_not_called()
    rollback.assert_not_called()

    with pytest.raises(RefundServiceError):
        refund_service._confirm_refund_core(
            db_session,
            refund.refund_id,
            outcome,
            response,
            refund_reference=refund.refund_reference,
        )

    assert len(
        get_refund_ledger_entries(db_session, refund.refund_id)
    ) == expected_entry_count
    refund_service_mocks.assert_called_once()
    commit.assert_not_called()
    rollback.assert_not_called()


@pytest.mark.parametrize(
    ("provider_reference", "refund_reference"),
    [
        ("wrong-provider-reference", None),
        (None, "wrong-refund-reference"),
    ],
)
def test_refund_confirmation_core_rejects_mismatched_references(
    db_session,
    payment_factory,
    refund_service_mocks,
    monkeypatch,
    provider_reference,
    refund_reference,
):
    payment = payment_factory["create_payment"]()
    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        f"verified-mismatch-{uuid4().hex}",
        "PENDING",
    )
    stored_provider_reference = refund.provider_reference
    refund_service_mocks.reset_mock()
    provider = Mock(side_effect=AssertionError("core must not simulate"))
    monkeypatch.setattr(
        refund_service,
        "simulate_provider_refund_response",
        provider,
    )
    response_provider_reference = (
        provider_reference or refund.provider_reference
    )
    response_refund_reference = (
        refund_reference or refund.refund_reference
    )
    response = {
        "provider_reference": response_provider_reference,
        "refund_reference": response_refund_reference,
        "outcome": "SUCCESS",
    }

    with pytest.raises(
        RefundServiceError,
        match="does not match the refund",
    ):
        refund_service._confirm_refund_core(
            db_session,
            refund.refund_id,
            "SUCCESS",
            response,
            refund_reference=refund_reference or refund.refund_reference,
        )

    assert refund.refund_status == "PROCESSING"
    assert refund.provider_reference == stored_provider_reference
    assert get_refund_ledger_entries(db_session, refund.refund_id) == []
    provider.assert_not_called()
    refund_service_mocks.assert_not_called()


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


def _assert_refund_event(
    event_call,
    db_session,
    refund,
    event_type,
    refund_status,
):
    assert event_call.kwargs["db"] is db_session
    assert event_call.kwargs["aggregate_type"] == "REFUND"
    assert event_call.kwargs["aggregate_id"] == refund.refund_id
    assert event_call.kwargs["transaction_id"] == refund.transaction_id
    assert event_call.kwargs["event_type"] == event_type
    assert event_call.kwargs["payload"] == {
        "refund_id": refund.refund_id,
        "transaction_id": refund.transaction_id,
        "amount": format(Decimal(refund.amount), ".2f"),
        "refund_status": refund_status,
        "provider_reference": refund.provider_reference,
    }


@pytest.mark.parametrize(
    ("outcome", "expected_event_types", "final_status"),
    [
        ("SUCCESS", ["REFUND_REQUESTED", "REFUND_SUCCEEDED"], "SUCCESS"),
        ("FAILED", ["REFUND_REQUESTED", "REFUND_FAILED"], "FAILED"),
        ("PENDING", ["REFUND_REQUESTED"], "PROCESSING"),
        ("TIMEOUT", ["REFUND_REQUESTED"], "PROCESSING"),
    ],
)
def test_create_refund_emits_request_and_terminal_events(
    db_session,
    payment_factory,
    refund_service_mocks,
    outcome,
    expected_event_types,
    final_status,
):
    payment = payment_factory["create_payment"]()

    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        f"outbox-create-{outcome.lower()}",
        outcome,
    )

    outbox_event_mock = refund_service_mocks
    assert [
        call.kwargs["event_type"]
        for call in outbox_event_mock.call_args_list
    ] == expected_event_types
    _assert_refund_event(
        outbox_event_mock.call_args_list[0],
        db_session,
        refund,
        "REFUND_REQUESTED",
        "PROCESSING",
    )

    if outcome in {"SUCCESS", "FAILED"}:
        _assert_refund_event(
            outbox_event_mock.call_args_list[1],
            db_session,
            refund,
            expected_event_types[1],
            final_status,
        )

    assert refund.refund_status == final_status


@pytest.mark.parametrize(
    ("outcome", "expected_event_type"),
    [
        ("SUCCESS", "REFUND_SUCCEEDED"),
        ("FAILED", "REFUND_FAILED"),
    ],
)
def test_confirm_refund_emits_one_terminal_event(
    db_session,
    payment_factory,
    refund_service_mocks,
    outcome,
    expected_event_type,
):
    payment = payment_factory["create_payment"]()
    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        f"outbox-confirm-{outcome.lower()}",
        "PENDING",
    )
    refund_service_mocks.reset_mock()

    confirmed_refund = confirm_refund(
        db_session,
        refund.refund_id,
        outcome,
    )

    refund_service_mocks.assert_called_once()
    _assert_refund_event(
        refund_service_mocks.call_args,
        db_session,
        confirmed_refund,
        expected_event_type,
        outcome,
    )


def test_idempotent_refund_replay_does_not_create_another_event(
    db_session,
    payment_factory,
    refund_service_mocks,
):
    payment = payment_factory["create_payment"]()
    request = {
        "db": db_session,
        "transaction_id": payment.transaction_id,
        "amount": Decimal("300.00"),
        "idempotency_key": "outbox-idempotent-replay",
        "outcome": "PENDING",
    }

    first_refund = create_refund(**request)
    replayed_refund = create_refund(**request)

    assert replayed_refund.refund_id == first_refund.refund_id
    refund_service_mocks.assert_called_once()
    _assert_refund_event(
        refund_service_mocks.call_args,
        db_session,
        first_refund,
        "REFUND_REQUESTED",
        "PROCESSING",
    )


def test_create_refund_outbox_failure_rolls_back(
    db_session,
    payment_factory,
    refund_service_mocks,
    monkeypatch,
):
    payment = payment_factory["create_payment"]()
    db_session.commit()
    rollback = Mock(wraps=db_session.rollback)
    monkeypatch.setattr(db_session, "rollback", rollback)
    refund_service_mocks.side_effect = RuntimeError("outbox failure")

    with pytest.raises(RuntimeError, match="outbox failure"):
        create_refund(
            db_session,
            payment.transaction_id,
            Decimal("300.00"),
            "outbox-create-rollback",
            "PENDING",
        )

    refund_service_mocks.assert_called_once()
    rollback.assert_called_once()
    assert db_session.query(Refund).filter_by(
        transaction_id=payment.transaction_id,
        idempotency_key="outbox-create-rollback",
    ).one_or_none() is None


def test_confirm_refund_outbox_failure_rolls_back(
    db_session,
    payment_factory,
    refund_service_mocks,
    monkeypatch,
):
    payment = payment_factory["create_payment"]()
    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        "outbox-confirm-rollback",
        "PENDING",
    )
    db_session.commit()
    refund_service_mocks.reset_mock()
    rollback = Mock(wraps=db_session.rollback)
    monkeypatch.setattr(db_session, "rollback", rollback)
    refund_service_mocks.side_effect = RuntimeError("outbox failure")

    with pytest.raises(RuntimeError, match="outbox failure"):
        confirm_refund(
            db_session,
            refund.refund_id,
            "FAILED",
        )

    refund_service_mocks.assert_called_once()
    rollback.assert_called_once()
    db_session.expire_all()
    persisted_refund = db_session.get(Refund, refund.refund_id)
    assert persisted_refund.refund_status == "PROCESSING"


def test_refund_confirmation_core_failure_rolls_back_all_changes(
    db_session,
    payment_factory,
    monkeypatch,
):
    merchant = payment_factory["merchant"]
    payment = payment_factory["create_payment"]()
    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )
    start_settlement_processing(db_session, settlement.settlement_id)
    confirm_settlement(db_session, settlement.settlement_id, "SUCCESS")

    monkeypatch.setattr(
        refund_service,
        "simulate_provider_refund_response",
        simulate_real_refund_response,
    )
    monkeypatch.setattr(
        refund_service,
        "create_outbox_event",
        create_real_outbox_event,
    )
    refund = create_refund(
        db_session,
        payment.transaction_id,
        Decimal("300.00"),
        f"rollback-refund-{uuid4().hex}",
        "PENDING",
    )
    original_provider_response = dict(refund.provider_response)
    connection = db_session.connection()
    response = {
        "provider": "RAZORPAY_SIMULATOR",
        "provider_reference": refund.provider_reference,
        "refund_reference": refund.refund_reference,
        "outcome": "SUCCESS",
        "message": "verified provider result",
    }

    def fail_after_ledger_posting(**kwargs):
        assert kwargs["db"] is db_session
        assert kwargs["event_type"] == "REFUND_SUCCEEDED"
        posting = db_session.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.posting_reference
                == f"REFUND:{refund.refund_id}"
            )
        ).scalar_one()
        entries = db_session.execute(
            select(LedgerEntry).where(
                LedgerEntry.ledger_transaction_id
                == posting.ledger_transaction_id
            )
        ).scalars().all()
        recovery = db_session.execute(
            select(MerchantRecovery).where(
                MerchantRecovery.refund_id == refund.refund_id
            )
        ).scalar_one()
        assert len(entries) == 2
        assert recovery.recovery_status == "OPEN"
        raise RuntimeError("injected Outbox failure")

    outbox_failure = Mock(side_effect=fail_after_ledger_posting)
    monkeypatch.setattr(
        refund_service,
        "create_outbox_event",
        outbox_failure,
    )

    with pytest.raises(RuntimeError, match="injected Outbox failure"):
        refund_service._confirm_refund_core(
            db_session,
            refund.refund_id,
            "SUCCESS",
            response,
            refund_reference=refund.refund_reference,
        )

    outbox_failure.assert_called_once()
    assert refund.refund_status == "SUCCESS"
    assert get_refund_ledger_entries(db_session, refund.refund_id)
    assert db_session.execute(
        select(MerchantRecovery).where(
            MerchantRecovery.refund_id == refund.refund_id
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
        persisted_refund = verification_session.get(
            Refund,
            refund.refund_id,
        )
        refund_posting_reference = f"REFUND:{refund.refund_id}"
        persisted_posting = verification_session.execute(
            select(LedgerTransaction).where(
                LedgerTransaction.posting_reference
                == refund_posting_reference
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
                == refund_posting_reference
            )
        ).scalars().all()
        persisted_recovery = verification_session.execute(
            select(MerchantRecovery).where(
                MerchantRecovery.refund_id == refund.refund_id
            )
        ).scalar_one_or_none()
        persisted_outbox_events = verification_session.execute(
            select(OutboxEvent).where(
                OutboxEvent.aggregate_type == "REFUND",
                OutboxEvent.aggregate_id == refund.refund_id,
                OutboxEvent.event_type == "REFUND_SUCCEEDED",
            )
        ).scalars().all()
        persisted_request_events = verification_session.execute(
            select(OutboxEvent).where(
                OutboxEvent.aggregate_type == "REFUND",
                OutboxEvent.aggregate_id == refund.refund_id,
                OutboxEvent.event_type == "REFUND_REQUESTED",
            )
        ).scalars().all()

        assert persisted_refund.refund_status == "PROCESSING"
        assert persisted_refund.provider_reference == (
            refund.provider_reference
        )
        assert persisted_refund.provider_response == original_provider_response
        assert persisted_refund.completed_at is None
        assert persisted_posting is None
        assert persisted_entries == []
        assert persisted_recovery is None
        assert persisted_outbox_events == []
        assert len(persisted_request_events) == 1
    finally:
        verification_session.close()