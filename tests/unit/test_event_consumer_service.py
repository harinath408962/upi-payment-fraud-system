from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import UniqueConstraint
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.inbox_event import InboxEvent
from app.services.event_consumer_service import (
    consume_event,
)


@pytest.fixture
def mock_session():
    session = MagicMock(spec=Session)
    session.execute.return_value.scalar_one_or_none.return_value = None
    session.begin_nested.return_value.__enter__.return_value = None
    session.begin_nested.return_value.__exit__.return_value = False
    return session


def _event_data(outbox_event_id=101):
    return {
        "outbox_event_id": outbox_event_id,
        "event_type": "PAYMENT_SUCCEEDED",
        "aggregate_type": "PAYMENT",
        "aggregate_id": outbox_event_id,
        "payload": {"transaction_id": outbox_event_id, "status": "SUCCESS"},
    }


def _result(value):
    result = Mock()
    result.scalar_one_or_none.return_value = value
    return result


def test_first_delivery_records_inbox_event_in_caller_session(mock_session):
    event_data = _event_data()

    result = consume_event(mock_session, event_data)

    inbox_event = mock_session.add.call_args.args[0]
    assert isinstance(inbox_event, InboxEvent)
    assert inbox_event.outbox_event_id == 101
    assert inbox_event.event_type == "PAYMENT_SUCCEEDED"
    assert inbox_event.aggregate_type == "PAYMENT"
    assert inbox_event.aggregate_id == 101
    assert inbox_event.payload == event_data["payload"]
    assert result.outcome == "PROCESSED"
    assert result.processed is True
    mock_session.flush.assert_called_once_with()
    mock_session.commit.assert_not_called()
    mock_session.rollback.assert_not_called()


def test_duplicate_delivery_returns_duplicate_without_reprocessing(
    mock_session,
):
    existing_event = InboxEvent(
        inbox_event_id=1,
        **_event_data(),
    )
    mock_session.execute.return_value.scalar_one_or_none.return_value = (
        existing_event
    )

    result = consume_event(mock_session, _event_data())

    assert result.outcome == "DUPLICATE"
    assert result.processed is False
    mock_session.add.assert_not_called()
    mock_session.begin_nested.assert_not_called()
    mock_session.flush.assert_not_called()


def test_duplicate_key_race_is_handled_within_savepoint(mock_session):
    event_data = _event_data()
    existing_event = InboxEvent(inbox_event_id=1, **event_data)
    mock_session.execute.side_effect = [
        _result(None),
        _result(existing_event),
    ]
    mock_session.flush.side_effect = IntegrityError(
        "INSERT INTO inbox_events",
        {},
        Exception(1062, "Duplicate entry"),
    )

    result = consume_event(mock_session, event_data)

    assert result.outcome == "DUPLICATE"
    assert result.processed is False
    mock_session.begin_nested.assert_called_once()
    mock_session.add.assert_called_once()
    mock_session.rollback.assert_not_called()
    assert mock_session.execute.call_count == 2
    duplicate_lookup = mock_session.execute.call_args.args[0]
    assert duplicate_lookup._for_update_arg is not None


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"outbox_event_id": None}, "outbox_event_id"),
        ({"outbox_event_id": True}, "outbox_event_id"),
        ({"event_type": ""}, "event_type"),
        ({"event_type": "x" * 101}, "event_type"),
        ({"aggregate_type": "UNKNOWN"}, "aggregate_type"),
        ({"aggregate_id": 0}, "aggregate_id"),
        ({"payload": None}, "payload"),
        ({"payload": []}, "payload"),
        ({"payload": {"bad": object()}}, "JSON-serializable"),
        ({"payload": {"bad": float("nan")}}, "JSON-serializable"),
    ],
)
def test_invalid_event_data_is_rejected(
    mock_session,
    overrides,
    error,
):
    event_data = _event_data()
    event_data.update(overrides)

    with pytest.raises(ValueError, match=error):
        consume_event(mock_session, event_data)

    mock_session.execute.assert_not_called()
    mock_session.add.assert_not_called()
    mock_session.flush.assert_not_called()


def test_different_outbox_ids_are_processed_independently(mock_session):
    mock_session.execute.side_effect = [
        _result(None),
        _result(None),
    ]
    first = consume_event(mock_session, _event_data(101))
    second = consume_event(mock_session, _event_data(102))

    assert first.outcome == "PROCESSED"
    assert second.outcome == "PROCESSED"
    assert first.outbox_event_id != second.outbox_event_id
    assert mock_session.add.call_count == 2
    assert [
        call.args[0].outbox_event_id
        for call in mock_session.add.call_args_list
    ] == [101, 102]


def test_consumer_leaves_commit_and_rollback_to_caller(mock_session):
    result = consume_event(mock_session, _event_data())

    assert result.processed is True
    mock_session.commit.assert_not_called()
    mock_session.rollback.assert_not_called()


def test_inbox_model_has_idempotency_constraint_and_aggregate_index():
    table = InboxEvent.__table__
    unique_constraints = {
        constraint.name: tuple(
            column.name for column in constraint.columns
        )
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }

    assert unique_constraints["uq_inbox_outbox_event"] == (
        "outbox_event_id",
    )
    assert table.c.outbox_event_id.nullable is False
    assert table.c.outbox_event_id.foreign_keys
    assert table.c.payload.nullable is False
    assert table.c.processed_at.nullable is False
    aggregate_index = next(
        index
        for index in table.indexes
        if index.name == "idx_inbox_aggregate"
    )
    assert [column.name for column in aggregate_index.columns] == [
        "aggregate_type",
        "aggregate_id",
    ]
