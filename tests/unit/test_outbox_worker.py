from threading import Event
from unittest.mock import Mock
from uuid import UUID, uuid4

from app.services.event_consumer_service import EventConsumptionResult
from app.services.outbox_delivery_service import ClaimedOutboxEvent
from app.workers import outbox_worker


def _event(event_id=1):
    return ClaimedOutboxEvent(
        outbox_event_id=event_id,
        aggregate_type="PAYMENT",
        aggregate_id=event_id,
        event_type="PAYMENT_SUCCEEDED",
        payload={"transaction_id": event_id},
        transaction_id=event_id,
        retry_count=1,
        claim_token=str(uuid4()),
    )


def _session():
    return Mock()


def _install_claim_mocks(monkeypatch, events):
    reclaim = Mock(return_value=0)
    claim = Mock(return_value=events)
    monkeypatch.setattr(outbox_worker, "reclaim_expired_events", reclaim)
    monkeypatch.setattr(outbox_worker, "claim_pending_events", claim)
    return reclaim, claim


def test_run_once_empty_queue_commits_and_closes_claim_session(monkeypatch):
    claim_session = _session()
    monkeypatch.setattr(
        outbox_worker,
        "SessionLocal",
        Mock(return_value=claim_session),
    )
    reclaim, claim = _install_claim_mocks(
        monkeypatch,
        [],
    )

    processed_count = outbox_worker.run_once()

    assert processed_count == 0
    reclaim.assert_called_once_with(
        claim_session,
        lease_seconds=60,
    )
    claim.assert_called_once()
    assert claim.call_args.kwargs["batch_size"] == 20
    UUID(claim.call_args.kwargs["claim_token"])
    claim_session.commit.assert_called_once_with()
    claim_session.close.assert_called_once_with()


def test_successful_delivery_commits_claim_before_consumer_and_atomically(
    monkeypatch,
):
    claim_session = _session()
    event_session = _session()
    event = _event()
    operation_order = []
    monkeypatch.setattr(
        outbox_worker,
        "SessionLocal",
        Mock(side_effect=[claim_session, event_session]),
    )
    _install_claim_mocks(monkeypatch, [event])

    def commit_claim():
        operation_order.append("claim_commit")

    claim_session.commit.side_effect = commit_claim
    claim_session.close.side_effect = lambda: operation_order.append(
        "claim_close"
    )

    def consume(db, event_data):
        assert db is event_session
        assert event_data is event
        assert claim_session.commit.called
        assert claim_session.close.called
        operation_order.append("consume")
        return EventConsumptionResult(
            outbox_event_id=event.outbox_event_id,
            outcome="PROCESSED",
        )

    consumer = Mock(side_effect=consume)
    mark_delivered = Mock(
        side_effect=lambda db, event_id, claim_token: (
            operation_order.append("mark_delivered") or True
        )
    )
    monkeypatch.setattr(outbox_worker, "consume_event", consumer)
    monkeypatch.setattr(
        outbox_worker,
        "mark_event_delivered",
        mark_delivered,
    )
    event_session.commit.side_effect = lambda: operation_order.append(
        "event_commit"
    )

    assert outbox_worker.run_once() == 1

    consumer.assert_called_once_with(event_session, event)
    mark_delivered.assert_called_once_with(
        event_session,
        event.outbox_event_id,
        event.claim_token,
    )
    assert event_session.commit.call_count == 1
    assert event_session.close.call_count == 1
    assert operation_order == [
        "claim_commit",
        "claim_close",
        "consume",
        "mark_delivered",
        "event_commit",
    ]


def test_duplicate_consumer_result_still_marks_delivery_complete(
    monkeypatch,
):
    claim_session = _session()
    event_session = _session()
    event = _event()
    monkeypatch.setattr(
        outbox_worker,
        "SessionLocal",
        Mock(side_effect=[claim_session, event_session]),
    )
    _install_claim_mocks(monkeypatch, [event])
    consumer = Mock(
        return_value=EventConsumptionResult(
            outbox_event_id=event.outbox_event_id,
            outcome="DUPLICATE",
        )
    )
    mark_delivered = Mock(return_value=True)
    monkeypatch.setattr(outbox_worker, "consume_event", consumer)
    monkeypatch.setattr(
        outbox_worker,
        "mark_event_delivered",
        mark_delivered,
    )

    assert outbox_worker.run_once() == 1

    consumer.assert_called_once_with(event_session, event)
    mark_delivered.assert_called_once_with(
        event_session,
        event.outbox_event_id,
        event.claim_token,
    )
    event_session.commit.assert_called_once_with()
    event_session.close.assert_called_once_with()


def test_consumer_failure_rolls_back_then_records_retry_in_new_session(
    monkeypatch,
):
    claim_session = _session()
    consumer_session = _session()
    failure_session = _session()
    event = _event()
    sessions = [claim_session, consumer_session, failure_session]
    monkeypatch.setattr(
        outbox_worker,
        "SessionLocal",
        Mock(side_effect=lambda: sessions.pop(0)),
    )
    _install_claim_mocks(monkeypatch, [event])
    error = RuntimeError("consumer processing failed")
    consumer = Mock(side_effect=error)
    mark_delivered = Mock()
    mark_failed = Mock(return_value=True)
    monkeypatch.setattr(outbox_worker, "consume_event", consumer)
    monkeypatch.setattr(
        outbox_worker,
        "mark_event_delivered",
        mark_delivered,
    )
    monkeypatch.setattr(
        outbox_worker,
        "mark_event_failed",
        mark_failed,
    )

    assert outbox_worker.run_once() == 1

    consumer.assert_called_once_with(consumer_session, event)
    consumer_session.rollback.assert_called_once_with()
    consumer_session.close.assert_called_once_with()
    mark_delivered.assert_not_called()
    mark_failed.assert_called_once_with(
        failure_session,
        event.outbox_event_id,
        event.claim_token,
        error,
    )
    failure_session.commit.assert_called_once_with()
    failure_session.close.assert_called_once_with()


def test_stale_claim_does_not_finalize_or_schedule_failure(monkeypatch):
    claim_session = _session()
    event_session = _session()
    event = _event()
    monkeypatch.setattr(
        outbox_worker,
        "SessionLocal",
        Mock(side_effect=[claim_session, event_session]),
    )
    _install_claim_mocks(monkeypatch, [event])
    monkeypatch.setattr(
        outbox_worker,
        "consume_event",
        Mock(
            return_value=EventConsumptionResult(
                outbox_event_id=event.outbox_event_id,
                outcome="PROCESSED",
            )
        ),
    )
    monkeypatch.setattr(
        outbox_worker,
        "mark_event_delivered",
        Mock(return_value=False),
    )
    mark_failed = Mock()
    monkeypatch.setattr(
        outbox_worker,
        "mark_event_failed",
        mark_failed,
    )

    assert outbox_worker.run_once() == 1

    event_session.rollback.assert_called_once_with()
    event_session.commit.assert_not_called()
    event_session.close.assert_called_once_with()
    mark_failed.assert_not_called()


def test_run_forever_stops_gracefully_when_stop_event_is_set(monkeypatch):
    stop_event = Event()
    run_once = Mock(side_effect=stop_event.set)
    monkeypatch.setattr(outbox_worker, "run_once", run_once)

    outbox_worker.run_forever(stop_event)

    run_once.assert_called_once_with()
    assert stop_event.is_set()
