from unittest.mock import Mock

import pytest
from sqlalchemy.orm import Session

from app.models.outbox_event import OutboxEvent
from app.services.outbox_service import create_outbox_event


@pytest.fixture
def mock_session():
    session = Mock(spec=Session)
    added_events = []
    session.add.side_effect = added_events.append
    session.flush.side_effect = (
        lambda: setattr(added_events[-1], "outbox_event_id", 42)
    )
    return session


def test_create_outbox_event_flushes_and_returns_event(mock_session):
    outbox_event = create_outbox_event(
        db=mock_session,
        aggregate_type="PAYMENT",
        aggregate_id=42,
        event_type="payment.created",
        payload={"transaction_id": 42},
        transaction_id=42,
    )

    assert isinstance(outbox_event, OutboxEvent)
    assert outbox_event.outbox_event_id == 42
    assert outbox_event.aggregate_type == "PAYMENT"
    assert outbox_event.aggregate_id == 42
    assert outbox_event.event_type == "payment.created"
    assert outbox_event.payload == {"transaction_id": 42}
    mock_session.add.assert_called_once_with(outbox_event)
    mock_session.flush.assert_called_once_with()


def test_payment_aggregate_id_must_match_transaction_id(mock_session):
    with pytest.raises(ValueError, match="aggregate_id must match transaction_id"):
        create_outbox_event(
            db=mock_session,
            aggregate_type="PAYMENT",
            aggregate_id=43,
            event_type="payment.created",
            payload={"transaction_id": 42},
            transaction_id=42,
        )


@pytest.mark.parametrize(
    "aggregate_type",
    ["", "payment", "UNKNOWN", None],
)
def test_create_outbox_event_rejects_unsupported_aggregate_type(
    mock_session,
    aggregate_type,
):
    with pytest.raises(ValueError, match="aggregate_type"):
        create_outbox_event(
            db=mock_session,
            aggregate_type=aggregate_type,
            aggregate_id=1,
            event_type="payment.created",
            payload={},
            transaction_id=1,
        )


def test_create_outbox_event_requires_session():
    with pytest.raises(ValueError, match="db"):
        create_outbox_event(
            db=None,
            aggregate_type="PAYMENT",
            aggregate_id=1,
            event_type="payment.created",
            payload={},
            transaction_id=1,
        )


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"aggregate_id": None}, "aggregate_id"),
        ({"aggregate_id": 0}, "aggregate_id"),
        ({"aggregate_id": True}, "aggregate_id"),
        ({"event_type": ""}, "event_type"),
        ({"event_type": " "}, "event_type"),
        ({"event_type": "x" * 101}, "event_type"),
        ({"payload": None}, "payload"),
        ({"payload": []}, "payload"),
        ({"payload": {"invalid": object()}}, "JSON-serializable"),
        ({"payload": {"invalid": float("nan")}}, "JSON-serializable"),
        ({"transaction_id": 0}, "transaction_id"),
        ({"transaction_id": True}, "transaction_id"),
        ({"transaction_id": None}, "transaction_id"),
    ],
)
def test_create_outbox_event_rejects_invalid_values(
    mock_session,
    overrides,
    error,
):
    values = {
        "aggregate_type": "PAYMENT",
        "aggregate_id": 1,
        "event_type": "payment.created",
        "payload": {},
        "transaction_id": 1,
    }
    values.update(overrides)

    with pytest.raises(ValueError, match=error):
        create_outbox_event(db=mock_session, **values)


@pytest.mark.parametrize(
    "aggregate_type",
    ["REFUND", "SETTLEMENT", "RECONCILIATION"],
)
def test_non_payment_aggregate_does_not_require_transaction_id(
    mock_session,
    aggregate_type,
):
    outbox_event = create_outbox_event(
        db=mock_session,
        aggregate_type=aggregate_type,
        aggregate_id=27,
        event_type="aggregate.created",
        payload={"reconciliation_id": 27},
    )

    assert outbox_event.outbox_event_id == 42
    assert outbox_event.transaction_id is None


def test_create_outbox_event_does_not_commit_or_rollback(mock_session):
    create_outbox_event(
        db=mock_session,
        aggregate_type="SETTLEMENT",
        aggregate_id=12,
        event_type="settlement.created",
        payload={"settlement_id": 12},
    )

    mock_session.commit.assert_not_called()
    mock_session.rollback.assert_not_called()


def test_outbox_event_model_supports_worker_claim_metadata():
    claim_token = OutboxEvent.__table__.c.claim_token

    assert claim_token.type.length == 36
    assert claim_token.nullable is True

    processing_lease_index = next(
        index
        for index in OutboxEvent.__table__.indexes
        if index.name == "idx_outbox_processing_lease"
    )
    assert [column.name for column in processing_lease_index.columns] == [
        "delivery_status",
        "locked_at",
    ]
