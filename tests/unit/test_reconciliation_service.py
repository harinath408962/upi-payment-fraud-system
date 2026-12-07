
from decimal import Decimal
from unittest.mock import Mock

import pytest
from sqlalchemy import select

from app.models.reconciliation_exception import ReconciliationException
from app.models.reconciliation_run import ReconciliationRun
from app.services import reconciliation_service
from app.services.settlement_service import (
    create_settlement_batch,
    start_settlement_processing,
    confirm_settlement,
)
from app.services.reconciliation_service import (
    reconcile_settlement,
    ReconciliationServiceError,
)


@pytest.fixture(autouse=True)
def outbox_event_mock(monkeypatch):
    mock = Mock()
    monkeypatch.setattr(
        reconciliation_service,
        "create_outbox_event",
        mock,
    )
    return mock


def _assert_reconciliation_event(
    outbox_event_mock,
    db_session,
    reconciliation,
    event_type,
):
    outbox_event_mock.assert_called_once()
    event = outbox_event_mock.call_args.kwargs
    assert event["db"] is db_session
    assert event["aggregate_type"] == "RECONCILIATION"
    assert event["aggregate_id"] == reconciliation.reconciliation_id
    assert event.get("transaction_id") is None
    assert event["event_type"] == event_type
    return event["payload"]


@pytest.fixture
def settled_batch(db_session, payment_factory):
    merchant = payment_factory["merchant"]

    payment_factory["create_payment"](
        Decimal("1000.00")
    )

    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    start_settlement_processing(
        db_session,
        settlement.settlement_id,
    )

    return confirm_settlement(
        db_session,
        settlement.settlement_id,
        "SUCCESS",
    )


def test_reconciliation_matches_exact_payout(
    db_session,
    settled_batch,
    outbox_event_mock,
):
    result = reconcile_settlement(
        db_session,
        settled_batch.settlement_id,
        Decimal("1000.00"),
    )

    assert result.expected_amount == Decimal("1000.00")
    assert result.actual_amount == Decimal("1000.00")
    assert result.difference_amount == Decimal("0.00")
    assert result.reconciliation_status == "MATCHED"

    payload = _assert_reconciliation_event(
        outbox_event_mock,
        db_session,
        result,
        "RECONCILIATION_MATCHED",
    )
    assert payload == {
        "reconciliation_id": result.reconciliation_id,
        "settlement_id": settled_batch.settlement_id,
        "merchant_id": settled_batch.merchant_id,
        "settlement_reference": settled_batch.settlement_reference,
        "reconciliation_status": "MATCHED",
        "expected_amount": "1000.00",
        "actual_amount": "1000.00",
        "difference_amount": "0.00",
        "executed_at": result.executed_at.isoformat(timespec="seconds"),
    }

    exception = db_session.execute(
        select(ReconciliationException).where(
            ReconciliationException.reconciliation_id
            == result.reconciliation_id
        )
    ).scalar_one_or_none()

    assert exception is None


def test_reconciliation_detects_short_payment(
    db_session,
    settled_batch,
    outbox_event_mock,
):
    result = reconcile_settlement(
        db_session,
        settled_batch.settlement_id,
        Decimal("980.00"),
    )

    assert result.expected_amount == Decimal("1000.00")
    assert result.actual_amount == Decimal("980.00")
    assert result.difference_amount == Decimal("-20.00")
    assert result.reconciliation_status == "MISMATCHED"

    exception = db_session.execute(
        select(ReconciliationException).where(
            ReconciliationException.reconciliation_id
            == result.reconciliation_id
        )
    ).scalar_one()

    assert exception.exception_type == "SETTLEMENT_AMOUNT_MISMATCH"
    assert exception.discrepancy_amount == Decimal("20.00")
    assert exception.resolution_status == "OPEN"
    payload = _assert_reconciliation_event(
        outbox_event_mock,
        db_session,
        result,
        "RECONCILIATION_MISMATCHED",
    )
    assert payload == {
        "reconciliation_id": result.reconciliation_id,
        "settlement_id": settled_batch.settlement_id,
        "merchant_id": settled_batch.merchant_id,
        "settlement_reference": settled_batch.settlement_reference,
        "reconciliation_status": "MISMATCHED",
        "expected_amount": "1000.00",
        "actual_amount": "980.00",
        "difference_amount": "-20.00",
        "executed_at": result.executed_at.isoformat(timespec="seconds"),
        "exception_type": "SETTLEMENT_AMOUNT_MISMATCH",
        "discrepancy_amount": "20.00",
        "resolution_status": "OPEN",
        "exception_id": exception.exception_id,
    }


def test_reconciliation_detects_excess_payment(
    db_session,
    settled_batch,
):
    result = reconcile_settlement(
        db_session,
        settled_batch.settlement_id,
        Decimal("1020.00"),
    )

    assert result.difference_amount == Decimal("20.00")
    assert result.reconciliation_status == "MISMATCHED"

    exception = db_session.execute(
        select(ReconciliationException).where(
            ReconciliationException.reconciliation_id
            == result.reconciliation_id
        )
    ).scalar_one()

    assert exception.discrepancy_amount == Decimal("20.00")


def test_unsettled_batch_cannot_be_reconciled(
    db_session,
    payment_factory,
):
    merchant = payment_factory["merchant"]

    payment_factory["create_payment"](
        Decimal("1000.00")
    )

    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    with pytest.raises(ReconciliationServiceError) as exc_info:
        reconcile_settlement(
            db_session,
            settlement.settlement_id,
            Decimal("1000.00"),
        )

    assert exc_info.value.status_code == 409

    runs = db_session.execute(
        select(ReconciliationRun).where(
            ReconciliationRun.settlement_id
            == settlement.settlement_id
        )
    ).scalars().all()

    assert runs == []


def test_negative_actual_amount_is_rejected(
    db_session,
    settled_batch,
):
    with pytest.raises(ReconciliationServiceError) as exc_info:
        reconcile_settlement(
            db_session,
            settled_batch.settlement_id,
            Decimal("-10.00"),
        )

    assert exc_info.value.status_code == 422


def test_outbox_failure_rolls_back_reconciliation_and_exception(
    db_session,
    settled_batch,
    outbox_event_mock,
):
    outbox_event_mock.side_effect = RuntimeError("outbox failure")

    with pytest.raises(RuntimeError, match="outbox failure"):
        reconcile_settlement(
            db_session,
            settled_batch.settlement_id,
            Decimal("980.00"),
        )

    outbox_event_mock.assert_called_once()
    runs = db_session.execute(
        select(ReconciliationRun).where(
            ReconciliationRun.settlement_id == settled_batch.settlement_id
        )
    ).scalars().all()
    exceptions = db_session.execute(
        select(ReconciliationException)
        .join(ReconciliationRun)
        .where(
            ReconciliationRun.settlement_id == settled_batch.settlement_id
        )
    ).scalars().all()

    assert runs == []
    assert exceptions == []


def test_repeated_reconciliation_creates_separate_runs_and_events(
    db_session,
    settled_batch,
    outbox_event_mock,
):
    first = reconcile_settlement(
        db_session,
        settled_batch.settlement_id,
        Decimal("1000.00"),
    )
    second = reconcile_settlement(
        db_session,
        settled_batch.settlement_id,
        Decimal("1000.00"),
    )

    assert first.reconciliation_id != second.reconciliation_id
    assert outbox_event_mock.call_count == 2
    assert [
        call.kwargs["event_type"]
        for call in outbox_event_mock.call_args_list
    ] == ["RECONCILIATION_MATCHED", "RECONCILIATION_MATCHED"]
    assert [
        call.kwargs["aggregate_id"]
        for call in outbox_event_mock.call_args_list
    ] == [first.reconciliation_id, second.reconciliation_id]

    runs = db_session.execute(
        select(ReconciliationRun).where(
            ReconciliationRun.settlement_id == settled_batch.settlement_id
        )
    ).scalars().all()
    assert {run.reconciliation_id for run in runs} == {
        first.reconciliation_id,
        second.reconciliation_id,
    }
