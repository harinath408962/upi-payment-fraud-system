from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import re
import time
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import delete, func, select, text

from app.db.session import SessionLocal, engine
from app.models.inbox_event import InboxEvent
from app.models.outbox_event import OutboxEvent
from app.services import event_consumer_service
from app.services.event_consumer_service import consume_event
from app.services.outbox_delivery_service import (
    MAX_ATTEMPTS,
    claim_pending_events,
    mark_event_delivered,
    mark_event_failed,
    reclaim_expired_events,
)
from app.workers import outbox_worker


TEST_DATABASE_NAME = "upi_fraud_system_test"
TEST_LOCK_NAME = "role3_outbox_mysql_integration_test"
LEASE_SECONDS = 60


@pytest.fixture(scope="module", autouse=True)
def mysql8_innodb_test_database():
    assert engine.url.database == TEST_DATABASE_NAME, (
        "Integration tests may only connect to upi_fraud_system_test."
    )
    if engine.dialect.name != "mysql":
        pytest.skip("Requires MySQL 8 with InnoDB.")

    with engine.connect() as connection:
        version = connection.execute(text("SELECT VERSION()")).scalar_one()
        version_match = re.match(r"^(\d+)\.", version)
        if (
            "mariadb" in version.lower()
            or version_match is None
            or int(version_match.group(1)) != 8
        ):
            pytest.skip(f"Requires MySQL 8; connected server reports {version}.")

        table_engines = dict(
            connection.execute(
                text(
                    """
                    SELECT TABLE_NAME, ENGINE
                    FROM information_schema.TABLES
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME IN ('outbox_events', 'inbox_events')
                    """
                )
            ).all()
        )
        missing_tables = {"outbox_events", "inbox_events"} - table_engines.keys()
        assert not missing_tables, (
            "Required Role 3 tables are missing from the test database: "
            f"{sorted(missing_tables)}"
        )
        if any(table_engines[name] != "InnoDB" for name in table_engines):
            pytest.skip("Role 3 outbox and inbox tables must use InnoDB.")

    # Prevent two copies of this integration suite from claiming each other's
    # rows. Any separately running outbox worker must also be stopped.
    lock_connection = engine.connect()
    acquired_lock = False
    try:
        acquired_lock = (
            lock_connection.execute(
                text("SELECT GET_LOCK(:lock_name, 0)"),
                {"lock_name": TEST_LOCK_NAME},
            ).scalar_one()
            == 1
        )
        if not acquired_lock:
            pytest.skip("Another outbox MySQL integration test run holds the lock.")
        yield
    finally:
        if acquired_lock:
            lock_connection.execute(
                text("SELECT RELEASE_LOCK(:lock_name)"),
                {"lock_name": TEST_LOCK_NAME},
            )
        lock_connection.close()


@pytest.fixture
def outbox_event_factory(mysql8_innodb_test_database):
    created_event_ids: list[int] = []

    def seed_events(specs: list[dict[str, Any]]) -> list[int]:
        session = SessionLocal()
        try:
            now = datetime.now(timezone.utc).replace(tzinfo=None)
            events = []
            for spec in specs:
                marker = uuid4().hex
                events.append(
                    OutboxEvent(
                        aggregate_type="SETTLEMENT",
                        aggregate_id=uuid4().int % (2**63 - 1) + 1,
                        event_type="OUTBOX_MYSQL_INTEGRATION_TEST",
                        payload={"integration_test_marker": marker},
                        transaction_id=None,
                        delivery_status=spec.get("delivery_status", "PENDING"),
                        retry_count=spec.get("retry_count", 0),
                        created_at=now,
                        next_retry_at=spec.get(
                            "next_retry_at",
                            now - timedelta(seconds=1),
                        ),
                        locked_at=spec.get("locked_at"),
                        claim_token=spec.get("claim_token"),
                        last_error=spec.get("last_error"),
                    )
                )

            session.add_all(events)
            session.flush()
            event_ids = [event.outbox_event_id for event in events]
            created_event_ids.extend(event_ids)
            session.commit()
            return event_ids
        finally:
            session.close()

    try:
        yield seed_events
    finally:
        if created_event_ids:
            cleanup_session = SessionLocal()
            try:
                cleanup_session.execute(
                    delete(InboxEvent).where(
                        InboxEvent.outbox_event_id.in_(created_event_ids)
                    )
                )
                cleanup_session.execute(
                    delete(OutboxEvent).where(
                        OutboxEvent.outbox_event_id.in_(created_event_ids)
                    )
                )
                cleanup_session.commit()
            finally:
                cleanup_session.close()


def _require_isolated_pending_queue() -> None:
    session = SessionLocal()
    try:
        due_pending_count = session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(
                OutboxEvent.delivery_status == "PENDING",
                OutboxEvent.next_retry_at <= func.utc_timestamp(),
            )
        )
        if due_pending_count:
            pytest.skip(
                "The test database already has due PENDING outbox events; "
                "the global claim queue is not isolated."
            )

        pending_count = session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.delivery_status == "PENDING")
        )
        if pending_count:
            pytest.skip(
                "The test database has PENDING outbox events; "
                "the global claim queue is not isolated."
            )

        processing_count = session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(OutboxEvent.delivery_status == "PROCESSING")
        )
        if processing_count:
            pytest.skip(
                "The test database has PROCESSING outbox events; "
                "an outbox worker may be active or a claim may be stale."
            )
    finally:
        session.close()


def _require_no_expired_processing_events(lease_seconds: int) -> None:
    session = SessionLocal()
    try:
        expired_count = session.execute(
            text(
                """
                SELECT COUNT(*)
                FROM outbox_events
                WHERE delivery_status = 'PROCESSING'
                  AND locked_at < UTC_TIMESTAMP() - INTERVAL :lease_seconds SECOND
                """
            ),
            {"lease_seconds": lease_seconds},
        ).scalar_one()
        if expired_count:
            pytest.skip(
                "The test database already has expired PROCESSING events; "
                "global lease recovery is not isolated."
            )
    finally:
        session.close()


def _claim_one_event(event_id: int):
    claim_token = str(uuid4())
    session = SessionLocal()
    try:
        claimed_events = claim_pending_events(
            session,
            batch_size=1,
            claim_token=claim_token,
        )
        assert len(claimed_events) == 1
        assert claimed_events[0].outbox_event_id == event_id
        session.commit()
        return claimed_events[0]
    finally:
        session.close()


def _read_events(event_ids: list[int]) -> list[OutboxEvent]:
    session = SessionLocal()
    try:
        return list(
            session.execute(
                select(OutboxEvent)
                .where(OutboxEvent.outbox_event_id.in_(event_ids))
                .order_by(OutboxEvent.outbox_event_id)
            ).scalars()
        )
    finally:
        session.close()


def test_mysql_concurrent_claims_skip_locked_rows(outbox_event_factory):
    _require_isolated_pending_queue()
    event_ids = outbox_event_factory([{}, {}])
    claim_token_a = str(uuid4())
    claim_token_b = str(uuid4())
    session_a = SessionLocal()

    try:
        claimed_a = claim_pending_events(
            session_a,
            batch_size=1,
            claim_token=claim_token_a,
        )
        assert len(claimed_a) == 1

        def claim_with_second_session():
            session_b = SessionLocal()
            original_wait_seconds = None
            try:
                original_wait_seconds = session_b.execute(
                    text("SELECT @@innodb_lock_wait_timeout")
                ).scalar_one()
                session_b.execute(
                    text("SET SESSION innodb_lock_wait_timeout = 2")
                )
                claimed_b = claim_pending_events(
                    session_b,
                    batch_size=1,
                    claim_token=claim_token_b,
                )
                session_b.commit()
                return claimed_b
            finally:
                if session_b.in_transaction():
                    session_b.rollback()
                if original_wait_seconds is not None:
                    session_b.execute(
                        text(
                            "SET SESSION innodb_lock_wait_timeout = "
                            f"{int(original_wait_seconds)}"
                        )
                    )
                session_b.close()

        with ThreadPoolExecutor(max_workers=1) as executor:
            claimed_b = executor.submit(claim_with_second_session).result(
                timeout=6
            )

        assert len(claimed_b) == 1
        assert claimed_a[0].outbox_event_id != claimed_b[0].outbox_event_id
        assert {
            claimed_a[0].outbox_event_id,
            claimed_b[0].outbox_event_id,
        } == set(event_ids)
        session_a.commit()
    finally:
        session_a.close()

    persisted_events = _read_events(event_ids)
    persisted_by_id = {
        event.outbox_event_id: event for event in persisted_events
    }
    assert all(event.delivery_status == "PROCESSING" for event in persisted_events)
    assert persisted_by_id[claimed_a[0].outbox_event_id].claim_token == claim_token_a
    assert persisted_by_id[claimed_b[0].outbox_event_id].claim_token == claim_token_b


def test_mysql_consumer_and_delivered_status_commit_together(
    outbox_event_factory,
):
    _require_isolated_pending_queue()
    event_id = outbox_event_factory([{}])[0]
    claimed_event = _claim_one_event(event_id)

    session = SessionLocal()
    try:
        result = consume_event(session, claimed_event)
        assert result.outcome == "PROCESSED"
        assert mark_event_delivered(
            session,
            event_id,
            claimed_event.claim_token,
        )
        session.commit()
    finally:
        session.close()

    verification_session = SessionLocal()
    try:
        inbox_count = verification_session.scalar(
            select(func.count())
            .select_from(InboxEvent)
            .where(InboxEvent.outbox_event_id == event_id)
        )
        outbox_event = verification_session.get(OutboxEvent, event_id)
        assert inbox_count == 1
        assert outbox_event.delivery_status == "DELIVERED"
    finally:
        verification_session.close()


def test_mysql_rollback_discards_inbox_insert_and_keeps_claim(
    outbox_event_factory,
):
    _require_isolated_pending_queue()
    event_id = outbox_event_factory([{}])[0]
    claimed_event = _claim_one_event(event_id)
    session = SessionLocal()

    try:
        with pytest.raises(RuntimeError, match="forced transaction failure"):
            consume_event(session, claimed_event)
            raise RuntimeError("forced transaction failure")
    finally:
        session.rollback()
        session.close()

    verification_session = SessionLocal()
    try:
        inbox_count = verification_session.scalar(
            select(func.count())
            .select_from(InboxEvent)
            .where(InboxEvent.outbox_event_id == event_id)
        )
        outbox_event = verification_session.get(OutboxEvent, event_id)
        assert inbox_count == 0
        assert outbox_event.delivery_status == "PROCESSING"
        assert outbox_event.claim_token == claimed_event.claim_token
    finally:
        verification_session.close()


def test_mysql_failed_delivery_schedules_retry(
    monkeypatch,
    outbox_event_factory,
):
    _require_isolated_pending_queue()
    event_id = outbox_event_factory([{}])[0]
    claimed_event = _claim_one_event(event_id)
    consumer_error = RuntimeError("simulated consumer failure")

    def fail_consumer(*args, **kwargs):
        raise consumer_error

    monkeypatch.setattr(event_consumer_service, "consume_event", fail_consumer)
    consumer_session = SessionLocal()
    try:
        with pytest.raises(RuntimeError, match="simulated consumer failure"):
            event_consumer_service.consume_event(
                consumer_session,
                claimed_event,
            )
        consumer_session.rollback()
    finally:
        consumer_session.close()

    before_failure_update = datetime.now(timezone.utc).replace(tzinfo=None)
    failure_session = SessionLocal()
    try:
        assert mark_event_failed(
            failure_session,
            event_id,
            claimed_event.claim_token,
            consumer_error,
        )
        failure_session.commit()
    finally:
        failure_session.close()
    after_failure_update = datetime.now(timezone.utc).replace(tzinfo=None)

    failed_event = _read_events([event_id])[0]
    assert failed_event.delivery_status == "PENDING"
    assert failed_event.retry_count == 1
    assert failed_event.locked_at is None
    assert failed_event.claim_token is None
    assert failed_event.last_error == "RuntimeError: simulated consumer failure"
    assert failed_event.next_retry_at is not None
    assert failed_event.next_retry_at >= before_failure_update + timedelta(seconds=4)
    assert failed_event.next_retry_at <= after_failure_update + timedelta(seconds=7)


def test_mysql_expired_leases_are_reclaimed_or_failed_at_attempt_limit(
    outbox_event_factory,
):
    _require_no_expired_processing_events(LEASE_SECONDS)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    old_lock = now - timedelta(seconds=LEASE_SECONDS + 30)
    retryable_token = str(uuid4())
    terminal_token = str(uuid4())
    retryable_id, terminal_id = outbox_event_factory(
        [
            {
                "delivery_status": "PROCESSING",
                "retry_count": MAX_ATTEMPTS - 1,
                "locked_at": old_lock,
                "claim_token": retryable_token,
                "last_error": "previous error",
            },
            {
                "delivery_status": "PROCESSING",
                "retry_count": MAX_ATTEMPTS,
                "locked_at": old_lock,
                "claim_token": terminal_token,
            },
        ]
    )

    reclaim_session = SessionLocal()
    try:
        assert reclaim_expired_events(reclaim_session, LEASE_SECONDS) == 2
        reclaim_session.commit()
    finally:
        reclaim_session.close()

    retryable_event, terminal_event = _read_events(
        [retryable_id, terminal_id]
    )
    assert retryable_event.delivery_status == "PENDING"
    assert retryable_event.claim_token is None
    assert retryable_event.locked_at is None
    assert retryable_event.last_error == "previous error"
    assert terminal_event.delivery_status == "FAILED"
    assert terminal_event.claim_token is None
    assert terminal_event.locked_at is None


def test_mysql_duplicate_delivery_creates_only_one_inbox_row(
    outbox_event_factory,
):
    event_id = outbox_event_factory([{}])[0]
    event_session = SessionLocal()
    try:
        outbox_event = event_session.get(OutboxEvent, event_id)
        event_data = {
            "outbox_event_id": outbox_event.outbox_event_id,
            "event_type": outbox_event.event_type,
            "aggregate_type": outbox_event.aggregate_type,
            "aggregate_id": outbox_event.aggregate_id,
            "payload": outbox_event.payload,
        }
    finally:
        event_session.close()

    first_session = SessionLocal()
    try:
        first_result = consume_event(first_session, event_data)
        first_session.commit()
    finally:
        first_session.close()

    second_session = SessionLocal()
    try:
        second_result = consume_event(second_session, event_data)
        second_session.commit()
    finally:
        second_session.close()

    verification_session = SessionLocal()
    try:
        inbox_count = verification_session.scalar(
            select(func.count())
            .select_from(InboxEvent)
            .where(InboxEvent.outbox_event_id == event_id)
        )
        assert first_result.outcome == "PROCESSED"
        assert second_result.outcome == "DUPLICATE"
        assert inbox_count == 1
    finally:
        verification_session.close()


def test_mysql_worker_run_once_delivers_event(
    outbox_event_factory,
):
    _require_isolated_pending_queue()
    event_id = outbox_event_factory([{}])[0]

    assert outbox_worker.run_once() == 1

    verification_session = SessionLocal()
    try:
        inbox_count = verification_session.scalar(
            select(func.count())
            .select_from(InboxEvent)
            .where(InboxEvent.outbox_event_id == event_id)
        )
        outbox_event = verification_session.get(OutboxEvent, event_id)
        assert outbox_event.delivery_status == "DELIVERED"
        assert inbox_count == 1
    finally:
        verification_session.close()


def test_mysql_worker_run_once_rolls_back_consumer_failure(
    monkeypatch,
    outbox_event_factory,
):
    _require_isolated_pending_queue()
    event_id = outbox_event_factory([{}])[0]

    def fail_consumer(*args, **kwargs):
        raise RuntimeError("injected worker consumer failure")

    monkeypatch.setattr(outbox_worker, "consume_event", fail_consumer)

    assert outbox_worker.run_once() == 1

    verification_session = SessionLocal()
    try:
        inbox_count = verification_session.scalar(
            select(func.count())
            .select_from(InboxEvent)
            .where(InboxEvent.outbox_event_id == event_id)
        )
        outbox_event = verification_session.get(OutboxEvent, event_id)
        now = datetime.now(timezone.utc).replace(tzinfo=None)
        assert inbox_count == 0
        assert outbox_event.delivery_status == "PENDING"
        assert outbox_event.retry_count == 1
        assert outbox_event.locked_at is None
        assert outbox_event.claim_token is None
        assert outbox_event.last_error == (
            "RuntimeError: injected worker consumer failure"
        )
        assert outbox_event.next_retry_at > now
    finally:
        verification_session.close()


@pytest.mark.parametrize("consumer_fails", [False, True])
def test_mysql_worker_run_once_rejects_obsolete_ownership(
    monkeypatch,
    outbox_event_factory,
    consumer_fails,
):
    _require_isolated_pending_queue()
    event_id = outbox_event_factory([{}])[0]
    new_claim_token = str(uuid4())
    actual_consumer = outbox_worker.consume_event
    takeover_errors = []

    def take_over_claim(db, event_data):
        takeover_session = SessionLocal()
        try:
            try:
                event = takeover_session.get(OutboxEvent, event_id)
                assert event.delivery_status == "PROCESSING"
                event.locked_at = (
                    datetime.now(timezone.utc).replace(tzinfo=None)
                    - timedelta(
                        seconds=outbox_worker.PROCESSING_LEASE_SECONDS + 5
                    )
                )
                takeover_session.commit()

                reclaimed_count = reclaim_expired_events(
                    takeover_session,
                    outbox_worker.PROCESSING_LEASE_SECONDS,
                )
                assert reclaimed_count == 1, (
                    f"Expected one reclaimed row; got {reclaimed_count}"
                )
                takeover_session.commit()

                claim_deadline = time.monotonic() + 2
                new_claim = []
                while not new_claim and time.monotonic() < claim_deadline:
                    new_claim = claim_pending_events(
                        takeover_session,
                        batch_size=1,
                        claim_token=new_claim_token,
                    )
                    if not new_claim:
                        takeover_session.rollback()
                        time.sleep(0.02)
                assert len(new_claim) == 1
                assert new_claim[0].outbox_event_id == event_id
                takeover_session.commit()
            except Exception as error:
                takeover_errors.append(
                    f"{type(error).__name__}: {error}"
                )
                raise
        finally:
            takeover_session.close()

        if consumer_fails:
            raise RuntimeError("injected stale worker failure")
        return actual_consumer(db, event_data)

    monkeypatch.setattr(outbox_worker, "consume_event", take_over_claim)

    assert outbox_worker.run_once() == 1
    assert not takeover_errors, takeover_errors

    verification_session = SessionLocal()
    try:
        inbox_count = verification_session.scalar(
            select(func.count())
            .select_from(InboxEvent)
            .where(InboxEvent.outbox_event_id == event_id)
        )
        outbox_event = verification_session.get(OutboxEvent, event_id)
        assert outbox_event.delivery_status == "PROCESSING"
        assert outbox_event.claim_token == new_claim_token
        assert outbox_event.retry_count == 2
        assert inbox_count == 0
    finally:
        verification_session.close()


def test_mysql_worker_run_once_delivers_previously_consumed_duplicate(
    outbox_event_factory,
):
    _require_isolated_pending_queue()
    event_id = outbox_event_factory([{}])[0]
    event_session = SessionLocal()
    try:
        outbox_event = event_session.get(OutboxEvent, event_id)
        event_data = {
            "outbox_event_id": outbox_event.outbox_event_id,
            "event_type": outbox_event.event_type,
            "aggregate_type": outbox_event.aggregate_type,
            "aggregate_id": outbox_event.aggregate_id,
            "payload": outbox_event.payload,
        }
        assert consume_event(event_session, event_data).outcome == "PROCESSED"
        event_session.commit()
    finally:
        event_session.close()

    assert outbox_worker.run_once() == 1

    verification_session = SessionLocal()
    try:
        inbox_count = verification_session.scalar(
            select(func.count())
            .select_from(InboxEvent)
            .where(InboxEvent.outbox_event_id == event_id)
        )
        outbox_event = verification_session.get(OutboxEvent, event_id)
        assert outbox_event.delivery_status == "DELIVERED"
        assert inbox_count == 1
    finally:
        verification_session.close()
