import random
import re
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.outbox_event import OutboxEvent


MAX_ATTEMPTS = 5
INITIAL_RETRY_DELAY_SECONDS = 5
MAX_RETRY_DELAY_SECONDS = 300
MAX_RECLAIM_BATCH_SIZE = 100
MAX_ERROR_LENGTH = 1000

_SENSITIVE_VALUE_PATTERN = re.compile(
    r"(?i)\b(authorization)\b(\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+"
    r"|\b(password|passwd|secret|token|api[_-]?key)\b"
    r"(\s*[:=]\s*)[^\s,;]+"
)


@dataclass(frozen=True)
class ClaimedOutboxEvent:
    outbox_event_id: int
    aggregate_type: str
    aggregate_id: int
    event_type: str
    payload: dict[str, Any]
    transaction_id: int | None
    retry_count: int
    claim_token: str


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _mysql_utc_datetime(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None)


def _validate_session(db: Session) -> None:
    if db is None:
        raise ValueError("db is required")


def _validate_claim_token(claim_token: str) -> str:
    if not isinstance(claim_token, str):
        raise ValueError("claim_token must be a UUID string")

    try:
        return str(UUID(claim_token))
    except (ValueError, AttributeError) as error:
        raise ValueError("claim_token must be a valid UUID") from error


def _validate_event_id(event_id: int) -> None:
    if (
        isinstance(event_id, bool)
        or not isinstance(event_id, int)
        or event_id <= 0
    ):
        raise ValueError("event_id must be a positive integer")


def _sanitize_error(error: str | BaseException) -> str:
    if isinstance(error, BaseException):
        message = f"{type(error).__name__}: {error}"
    elif isinstance(error, str):
        message = error
    else:
        raise ValueError("error must be a string or exception")

    message = "".join(
        character if character.isprintable() else " "
        for character in message
    )
    message = _SENSITIVE_VALUE_PATTERN.sub(
        lambda match: (
            f"{match.group(1) or match.group(3)}"
            f"{match.group(2) or match.group(4)}[REDACTED]"
        ),
        message,
    )
    return " ".join(message.split())[:MAX_ERROR_LENGTH] or "Unknown error"


def _retry_delay_seconds(retry_count: int) -> float:
    exponent = min(max(retry_count - 1, 0), 16)
    base_delay = min(
        INITIAL_RETRY_DELAY_SECONDS * (2**exponent),
        MAX_RETRY_DELAY_SECONDS,
    )
    jitter_ceiling = min(base_delay * 1.2, MAX_RETRY_DELAY_SECONDS)
    return random.uniform(base_delay, jitter_ceiling)


def _claimed_event_data(
    event: OutboxEvent,
    claim_token: str,
) -> ClaimedOutboxEvent:
    return ClaimedOutboxEvent(
        outbox_event_id=event.outbox_event_id,
        aggregate_type=event.aggregate_type,
        aggregate_id=event.aggregate_id,
        event_type=event.event_type,
        payload=deepcopy(event.payload),
        transaction_id=event.transaction_id,
        retry_count=event.retry_count,
        claim_token=claim_token,
    )


def claim_pending_events(
    db: Session,
    batch_size: int,
    claim_token: str,
) -> list[ClaimedOutboxEvent]:
    _validate_session(db)
    if (
        isinstance(batch_size, bool)
        or not isinstance(batch_size, int)
        or batch_size <= 0
    ):
        raise ValueError("batch_size must be a positive integer")
    claim_token = _validate_claim_token(claim_token)

    now = _utc_now()
    database_now = _mysql_utc_datetime(now)
    statement = (
        select(OutboxEvent)
        .where(
            OutboxEvent.delivery_status == "PENDING",
            OutboxEvent.next_retry_at <= database_now,
        )
        .order_by(
            OutboxEvent.next_retry_at,
            OutboxEvent.created_at,
            OutboxEvent.outbox_event_id,
        )
        .limit(batch_size)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    events = db.execute(statement).scalars().all()

    claimed_events = []
    for event in events:
        event.delivery_status = "PROCESSING"
        event.locked_at = database_now
        event.claim_token = claim_token
        event.retry_count += 1
        claimed_events.append(_claimed_event_data(event, claim_token))

    db.flush()
    return claimed_events


def reclaim_expired_events(
    db: Session,
    lease_seconds: int,
) -> int:
    _validate_session(db)
    if (
        isinstance(lease_seconds, bool)
        or not isinstance(lease_seconds, int)
        or lease_seconds <= 0
    ):
        raise ValueError("lease_seconds must be a positive integer")

    now = _utc_now()
    database_now = _mysql_utc_datetime(now)
    expired_before = _mysql_utc_datetime(
        now - timedelta(seconds=lease_seconds)
    )
    statement = (
        select(OutboxEvent)
        .where(
            OutboxEvent.delivery_status == "PROCESSING",
            OutboxEvent.locked_at < expired_before,
        )
        .order_by(
            OutboxEvent.locked_at,
            OutboxEvent.created_at,
            OutboxEvent.outbox_event_id,
        )
        .limit(MAX_RECLAIM_BATCH_SIZE)
        .with_for_update(skip_locked=True)
        .execution_options(populate_existing=True)
    )
    events = db.execute(statement).scalars().all()

    for event in events:
        event.delivery_status = (
            "FAILED" if event.retry_count >= MAX_ATTEMPTS else "PENDING"
        )
        event.locked_at = None
        event.claim_token = None
        if event.delivery_status == "PENDING":
            event.next_retry_at = database_now

    db.flush()
    return len(events)


def _get_owned_event(
    db: Session,
    event_id: int,
    claim_token: str,
) -> OutboxEvent | None:
    statement = (
        select(OutboxEvent)
        .where(
            OutboxEvent.outbox_event_id == event_id,
            OutboxEvent.delivery_status == "PROCESSING",
            OutboxEvent.claim_token == claim_token,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return db.execute(statement).scalar_one_or_none()


def mark_event_delivered(
    db: Session,
    event_id: int,
    claim_token: str,
) -> bool:
    _validate_session(db)
    _validate_event_id(event_id)
    claim_token = _validate_claim_token(claim_token)

    event = _get_owned_event(db, event_id, claim_token)
    if event is None:
        return False

    event.delivery_status = "DELIVERED"
    event.delivered_at = _mysql_utc_datetime(_utc_now())
    event.locked_at = None
    event.claim_token = None
    event.last_error = None
    db.flush()
    return True


def mark_event_failed(
    db: Session,
    event_id: int,
    claim_token: str,
    error: str | BaseException,
) -> bool:
    _validate_session(db)
    _validate_event_id(event_id)
    claim_token = _validate_claim_token(claim_token)
    last_error = _sanitize_error(error)

    event = _get_owned_event(db, event_id, claim_token)
    if event is None:
        return False

    now = _utc_now()
    if event.retry_count >= MAX_ATTEMPTS:
        event.delivery_status = "FAILED"
    else:
        event.delivery_status = "PENDING"
        event.next_retry_at = _mysql_utc_datetime(
            now
            + timedelta(
                seconds=_retry_delay_seconds(event.retry_count)
            )
        )

    event.locked_at = None
    event.claim_token = None
    event.last_error = last_error
    db.flush()
    return True
