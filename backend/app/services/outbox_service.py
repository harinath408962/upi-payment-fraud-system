import json
from typing import Any

from sqlalchemy.orm import Session

from app.models.outbox_event import OutboxEvent


SUPPORTED_AGGREGATE_TYPES = frozenset(
    {"PAYMENT", "REFUND", "SETTLEMENT", "RECONCILIATION"}
)


def create_outbox_event(
    db: Session,
    aggregate_type: str,
    aggregate_id: int,
    event_type: str,
    payload: dict[str, Any],
    transaction_id: int | None = None,
) -> OutboxEvent:
    if db is None:
        raise ValueError("db is required")

    if (
        not isinstance(aggregate_type, str)
        or aggregate_type not in SUPPORTED_AGGREGATE_TYPES
    ):
        raise ValueError("Unsupported aggregate_type")

    if (
        isinstance(aggregate_id, bool)
        or not isinstance(aggregate_id, int)
        or aggregate_id <= 0
    ):
        raise ValueError("aggregate_id must be a positive integer")

    if (
        not isinstance(event_type, str)
        or not event_type.strip()
        or len(event_type) > 100
    ):
        raise ValueError(
            "event_type must be a non-empty string of at most 100 characters"
        )

    if not isinstance(payload, dict):
        raise ValueError("payload must be a dictionary")

    try:
        json.dumps(payload, allow_nan=False)
    except (TypeError, ValueError) as error:
        raise ValueError("payload must be JSON-serializable") from error

    if transaction_id is not None and (
        isinstance(transaction_id, bool)
        or not isinstance(transaction_id, int)
        or transaction_id <= 0
    ):
        raise ValueError("transaction_id must be a positive integer")

    if aggregate_type == "PAYMENT":
        if transaction_id is None:
            raise ValueError("transaction_id is required for PAYMENT aggregates")
        if aggregate_id != transaction_id:
            raise ValueError(
                "aggregate_id must match transaction_id for PAYMENT aggregates"
            )

    outbox_event = OutboxEvent(
        transaction_id=transaction_id,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        event_type=event_type,
        payload=payload,
    )
    db.add(outbox_event)
    db.flush()

    return outbox_event
