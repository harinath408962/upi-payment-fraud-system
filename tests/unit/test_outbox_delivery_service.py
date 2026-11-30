from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import mysql
from sqlalchemy.orm import Session

from app.models.outbox_event import OutboxEvent
from app.services import outbox_delivery_service
from app.services.outbox_delivery_service import (
    MAX_ATTEMPTS,
    MAX_RECLAIM_BATCH_SIZE,
    ClaimedOutboxEvent,
    claim_pending_events,
    mark_event_delivered,
    mark_event_failed,
    reclaim_expired_events,
)


@pytest.fixture
def mock_session():
    session = Mock(spec=Session)
    session.execute.return_value.scalars.return_value.all.return_value = []
    session.execute.return_value.scalar_one_or_none.return_value = None
    return session


def _event(
    event_id=1,
    *,
    delivery_status="PENDING",
    retry_count=0,
    claim_token=None,
    locked_at=None,
):
    return OutboxEvent(
        outbox_event_id=event_id,
        aggregate_type="PAYMENT",
        aggregate_id=event_id,
        transaction_id=event_id,
        event_type="PAYMENT_SUCCEEDED",
        payload={"transaction_id": event_id},
        delivery_status=delivery_status,
        retry_count=retry_count,
        created_at=datetime(2026, 12, 1, 0, 0, 0),
        next_retry_at=datetime(2026, 12, 1, 0, 0, 0),
        locked_at=locked_at,
        claim_token=claim_token,
    )


def _statement_for(mock_session):
    return mock_session.execute.call_args.args[0]


def test_claim_pending_events_selects_due_events_in_stable_order(
    mock_session,
    monkeypatch,
):
    now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(outbox_delivery_service, "_utc_now", lambda: now)
    events = [_event(2), _event(7)]
    mock_session.execute.return_value.scalars.return_value.all.return_value = (
        events
    )
    claim_token = str(uuid4())

    claimed = claim_pending_events(
        mock_session,
        batch_size=2,
        claim_token=claim_token,
    )

    statement = _statement_for(mock_session)
    compiled = str(statement.compile(dialect=mysql.dialect()))
    assert "delivery_status = %s" in compiled
    assert "next_retry_at <= %s" in compiled
    assert [
        column.name for column in statement._order_by_clauses
    ] == ["next_retry_at", "created_at", "outbox_event_id"]
    assert statement._limit_clause.value == 2
    assert [event.outbox_event_id for event in claimed] == [2, 7]
    assert all(isinstance(event, ClaimedOutboxEvent) for event in claimed)
    assert [event.retry_count for event in claimed] == [1, 1]
    assert all(event.claim_token == claim_token for event in claimed)
    assert all(event.delivery_status == "PROCESSING" for event in events)
    assert all(event.locked_at == datetime(2026, 12, 1, 0, 0) for event in events)
    mock_session.flush.assert_called_once_with()


def test_claim_pending_events_uses_mysql_skip_locked(mock_session):
    claim_pending_events(
        mock_session,
        batch_size=3,
        claim_token=str(uuid4()),
    )

    statement = _statement_for(mock_session)
    assert statement._for_update_arg.skip_locked is True
    assert "FOR UPDATE SKIP LOCKED" in str(
        statement.compile(dialect=mysql.dialect())
    )


@pytest.mark.parametrize(
    ("batch_size", "claim_token"),
    [
        (0, str(uuid4())),
        (-1, str(uuid4())),
        (True, str(uuid4())),
        (1.5, str(uuid4())),
        (1, "not-a-uuid"),
    ],
)
def test_claim_pending_events_rejects_invalid_arguments(
    mock_session,
    batch_size,
    claim_token,
):
    with pytest.raises(ValueError):
        claim_pending_events(mock_session, batch_size, claim_token)

    mock_session.execute.assert_not_called()
    mock_session.flush.assert_not_called()


def test_reclaim_expired_events_requeues_and_fails_at_attempt_limit(
    mock_session,
    monkeypatch,
):
    now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    old_lock = datetime(2026, 11, 30, 23, 58)
    monkeypatch.setattr(outbox_delivery_service, "_utc_now", lambda: now)
    pending_event = _event(
        1,
        delivery_status="PROCESSING",
        retry_count=MAX_ATTEMPTS - 1,
        claim_token=str(uuid4()),
        locked_at=old_lock,
    )
    failed_event = _event(
        2,
        delivery_status="PROCESSING",
        retry_count=MAX_ATTEMPTS,
        claim_token=str(uuid4()),
        locked_at=old_lock,
    )
    pending_event.last_error = "previous delivery error"
    mock_session.execute.return_value.scalars.return_value.all.return_value = [
        pending_event,
        failed_event,
    ]

    count = reclaim_expired_events(mock_session, lease_seconds=60)

    statement = _statement_for(mock_session)
    compiled = str(statement.compile(dialect=mysql.dialect()))
    assert "delivery_status = %s" in compiled
    assert "locked_at < %s" in compiled
    assert statement._for_update_arg.skip_locked is True
    assert statement._limit_clause.value == MAX_RECLAIM_BATCH_SIZE
    assert count == 2
    assert pending_event.delivery_status == "PENDING"
    assert pending_event.next_retry_at == datetime(2026, 12, 1, 0, 0)
    assert pending_event.last_error == "previous delivery error"
    assert failed_event.delivery_status == "FAILED"
    assert pending_event.locked_at is None
    assert pending_event.claim_token is None
    assert failed_event.locked_at is None
    assert failed_event.claim_token is None
    mock_session.flush.assert_called_once_with()


@pytest.mark.parametrize("lease_seconds", [0, -1, True, 1.5])
def test_reclaim_expired_events_rejects_invalid_lease(
    mock_session,
    lease_seconds,
):
    with pytest.raises(ValueError, match="lease_seconds"):
        reclaim_expired_events(mock_session, lease_seconds)

    mock_session.execute.assert_not_called()


def test_mark_event_delivered_clears_ownership(mock_session, monkeypatch):
    now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(outbox_delivery_service, "_utc_now", lambda: now)
    claim_token = str(uuid4())
    event = _event(
        delivery_status="PROCESSING",
        retry_count=1,
        claim_token=claim_token,
        locked_at=datetime(2026, 12, 1, 0, 0),
    )
    event.last_error = "old error"
    mock_session.execute.return_value.scalar_one_or_none.return_value = event

    result = mark_event_delivered(mock_session, 1, claim_token)

    statement = _statement_for(mock_session)
    compiled = str(statement.compile(dialect=mysql.dialect()))
    assert "delivery_status = %s" in compiled
    assert "claim_token = %s" in compiled
    assert "FOR UPDATE" in compiled
    assert result is True
    assert event.delivery_status == "DELIVERED"
    assert event.delivered_at == datetime(2026, 12, 1, 0, 0)
    assert event.locked_at is None
    assert event.claim_token is None
    assert event.last_error is None


def test_mark_event_failed_schedules_capped_exponential_retry(
    mock_session,
    monkeypatch,
):
    now = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(outbox_delivery_service, "_utc_now", lambda: now)
    monkeypatch.setattr(
        outbox_delivery_service.random,
        "uniform",
        lambda lower, upper: 5.5,
    )
    claim_token = str(uuid4())
    event = _event(
        delivery_status="PROCESSING",
        retry_count=1,
        claim_token=claim_token,
        locked_at=datetime(2026, 12, 1, 0, 0),
    )
    mock_session.execute.return_value.scalar_one_or_none.return_value = event

    result = mark_event_failed(
        mock_session,
        1,
        claim_token,
        "temporary network error",
    )

    assert result is True
    assert event.delivery_status == "PENDING"
    assert event.next_retry_at == datetime(2026, 12, 1, 0, 0, 5, 500000)
    assert event.last_error == "temporary network error"
    assert event.locked_at is None
    assert event.claim_token is None


def test_retry_backoff_never_exceeds_maximum_delay(monkeypatch):
    observed_bounds = []

    def max_jitter(lower, upper):
        observed_bounds.append((lower, upper))
        return upper

    monkeypatch.setattr(
        outbox_delivery_service.random,
        "uniform",
        max_jitter,
    )

    delay = outbox_delivery_service._retry_delay_seconds(100)

    assert delay == 300
    assert observed_bounds == [(300, 300)]


def test_mark_event_failed_terminally_fails_and_sanitizes_error(
    mock_session,
):
    claim_token = str(uuid4())
    event = _event(
        delivery_status="PROCESSING",
        retry_count=MAX_ATTEMPTS,
        claim_token=claim_token,
        locked_at=datetime(2026, 12, 1, 0, 0),
    )
    mock_session.execute.return_value.scalar_one_or_none.return_value = event

    result = mark_event_failed(
        mock_session,
        1,
        claim_token,
        "Authorization: Bearer secret-value\nsecret=hidden\x00",
    )

    assert result is True
    assert event.delivery_status == "FAILED"
    assert event.last_error == (
        "Authorization: [REDACTED] secret=[REDACTED]"
    )
    assert event.locked_at is None
    assert event.claim_token is None


def test_mark_event_failed_bounds_last_error(mock_session):
    claim_token = str(uuid4())
    event = _event(
        delivery_status="PROCESSING",
        retry_count=1,
        claim_token=claim_token,
        locked_at=datetime(2026, 12, 1, 0, 0),
    )
    mock_session.execute.return_value.scalar_one_or_none.return_value = event

    result = mark_event_failed(
        mock_session,
        1,
        claim_token,
        "x" * 2000,
    )

    assert result is True
    assert len(event.last_error) == 1000


@pytest.mark.parametrize("operation", ["delivered", "failed"])
def test_finalizers_reject_stale_claim_tokens_without_mutation(
    mock_session,
    operation,
):
    stale_event = _event(
        delivery_status="PROCESSING",
        retry_count=1,
        claim_token=str(uuid4()),
        locked_at=datetime(2026, 12, 1, 0, 0),
    )
    mock_session.execute.return_value.scalar_one_or_none.return_value = None

    if operation == "delivered":
        result = mark_event_delivered(
            mock_session,
            stale_event.outbox_event_id,
            str(uuid4()),
        )
    else:
        result = mark_event_failed(
            mock_session,
            stale_event.outbox_event_id,
            str(uuid4()),
            "network failure",
        )

    assert result is False
    assert stale_event.delivery_status == "PROCESSING"
    assert stale_event.claim_token is not None
    mock_session.flush.assert_not_called()


def test_finalizers_reject_invalid_ownership_before_query(mock_session):
    with pytest.raises(ValueError, match="claim_token"):
        mark_event_delivered(mock_session, 1, "invalid")

    with pytest.raises(ValueError, match="event_id"):
        mark_event_failed(mock_session, True, str(uuid4()), "error")

    mock_session.execute.assert_not_called()
    mock_session.flush.assert_not_called()


def test_state_operations_leave_transaction_control_to_caller(mock_session):
    claim_pending_events(mock_session, 1, str(uuid4()))
    reclaim_expired_events(mock_session, 30)
    mark_event_delivered(mock_session, 1, str(uuid4()))
    mark_event_failed(mock_session, 1, str(uuid4()), "error")

    mock_session.commit.assert_not_called()
    mock_session.rollback.assert_not_called()
