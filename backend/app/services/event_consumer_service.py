import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.inbox_event import InboxEvent
from app.models.outbox_event import OutboxEvent
from app.services.outbox_delivery_service import ClaimedOutboxEvent
from app.services.outbox_service import SUPPORTED_AGGREGATE_TYPES


@dataclass(frozen=True)
class EventConsumptionResult:
    outbox_event_id: int
    outcome: Literal["PROCESSED", "DUPLICATE"]

    @property
    def processed(self) -> bool:
        return self.outcome == "PROCESSED"


@dataclass(frozen=True)
class _ValidatedEvent:
    outbox_event_id: int
    event_type: str
    aggregate_type: str
    aggregate_id: int
    payload: dict[str, Any]


def _event_value(
    event_data: Mapping[str, Any] | OutboxEvent | ClaimedOutboxEvent,
    field_name: str,
) -> Any:
    if isinstance(event_data, Mapping):
        return event_data.get(field_name)
    return getattr(event_data, field_name, None)


def _positive_integer(field_name: str, value: Any) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value <= 0
    ):
        raise ValueError(f"{field_name} must be a positive integer")
    return value


def _validate_event_data(
    event_data: Mapping[str, Any] | OutboxEvent | ClaimedOutboxEvent,
) -> _ValidatedEvent:
    if not isinstance(
        event_data,
        (Mapping, OutboxEvent, ClaimedOutboxEvent),
    ):
        raise ValueError("event_data must be an event mapping or model")

    outbox_event_id = _positive_integer(
        "outbox_event_id",
        _event_value(event_data, "outbox_event_id"),
    )
    event_type = _event_value(event_data, "event_type")
    if (
        not isinstance(event_type, str)
        or not event_type.strip()
        or len(event_type) > 100
    ):
        raise ValueError(
            "event_type must be a non-empty string of at most 100 characters"
        )

    aggregate_type = _event_value(event_data, "aggregate_type")
    if (
        not isinstance(aggregate_type, str)
        or aggregate_type not in SUPPORTED_AGGREGATE_TYPES
    ):
        raise ValueError("Unsupported aggregate_type")

    aggregate_id = _positive_integer(
        "aggregate_id",
        _event_value(event_data, "aggregate_id"),
    )
    payload = _event_value(event_data, "payload")
    if not isinstance(payload, dict):
        raise ValueError("payload must be a dictionary")

    try:
        json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError("payload must be JSON-serializable") from error

    return _ValidatedEvent(
        outbox_event_id=outbox_event_id,
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        payload=payload,
    )


def _is_mysql_duplicate_key(error: IntegrityError) -> bool:
    original_error = error.orig
    error_args = getattr(original_error, "args", ())
    return bool(error_args) and error_args[0] == 1062


def _duplicate_result(outbox_event_id: int) -> EventConsumptionResult:
    return EventConsumptionResult(
        outbox_event_id=outbox_event_id,
        outcome="DUPLICATE",
    )


def consume_event(
    db: Session,
    event_data: Mapping[str, Any] | OutboxEvent | ClaimedOutboxEvent,
) -> EventConsumptionResult:
    if db is None:
        raise ValueError("db is required")
    event = _validate_event_data(event_data)

    existing_event = db.execute(
        select(InboxEvent).where(
            InboxEvent.outbox_event_id == event.outbox_event_id
        )
    ).scalar_one_or_none()
    if existing_event is not None:
        return _duplicate_result(event.outbox_event_id)

    inbox_event = InboxEvent(
        outbox_event_id=event.outbox_event_id,
        event_type=event.event_type,
        aggregate_type=event.aggregate_type,
        aggregate_id=event.aggregate_id,
        payload=event.payload,
    )

    # Keep a duplicate-key race local to a savepoint so the caller's
    # transaction remains usable and under caller control.
    nested_transaction = db.begin_nested()
    try:
        with nested_transaction:
            db.add(inbox_event)
            db.flush()
    except IntegrityError as error:
        if not _is_mysql_duplicate_key(error):
            raise

        concurrent_event = db.execute(
            select(InboxEvent)
            .where(InboxEvent.outbox_event_id == event.outbox_event_id)
            .with_for_update()
        ).scalar_one_or_none()
        if concurrent_event is None:
            raise
        return _duplicate_result(event.outbox_event_id)

    return EventConsumptionResult(
        outbox_event_id=event.outbox_event_id,
        outcome="PROCESSED",
    )
