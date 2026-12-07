"""Run from the backend directory with ``python -m app.workers.outbox_worker``."""

import logging
import signal
import threading
from uuid import uuid4

from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.services.event_consumer_service import consume_event
from app.services.outbox_delivery_service import (
    MAX_ATTEMPTS,
    ClaimedOutboxEvent,
    claim_pending_events,
    mark_event_delivered,
    mark_event_failed,
    reclaim_expired_events,
)


BATCH_SIZE = 20
POLL_INTERVAL_SECONDS = 2
PROCESSING_LEASE_SECONDS = 60

logger = logging.getLogger(__name__)


def _rollback_session(db: Session, context: str) -> None:
    try:
        db.rollback()
    except Exception as error:
        logger.error(
            "Outbox worker rollback failed context=%s error_type=%s",
            context,
            type(error).__name__,
        )


def _record_delivery_failure(
    event: ClaimedOutboxEvent,
    error: Exception,
) -> None:
    db = SessionLocal()
    try:
        updated = mark_event_failed(
            db,
            event.outbox_event_id,
            event.claim_token,
            error,
        )
        if updated:
            db.commit()
            retry_status = (
                "FAILED"
                if event.retry_count >= MAX_ATTEMPTS
                else "PENDING"
            )
            logger.warning(
                "Outbox event failed event_id=%s event_type=%s "
                "retry_status=%s attempts=%s",
                event.outbox_event_id,
                event.event_type,
                retry_status,
                event.retry_count,
            )
        else:
            db.rollback()
            logger.warning(
                "Outbox failure update skipped for stale claim "
                "event_id=%s event_type=%s",
                event.outbox_event_id,
                event.event_type,
            )
    except Exception as update_error:
        _rollback_session(db, "record_failure")
        logger.error(
            "Outbox failure state update failed event_id=%s "
            "event_type=%s error_type=%s",
            event.outbox_event_id,
            event.event_type,
            type(update_error).__name__,
        )
    finally:
        db.close()


def _process_claimed_event(event: ClaimedOutboxEvent) -> None:
    db = SessionLocal()
    failure: Exception | None = None
    stale_claim = False
    delivered = False

    try:
        result = consume_event(db, event)
        if result.outcome not in {"PROCESSED", "DUPLICATE"}:
            raise ValueError("Consumer returned an unsupported result")

        delivered = mark_event_delivered(
            db,
            event.outbox_event_id,
            event.claim_token,
        )
        if delivered:
            db.commit()
        else:
            stale_claim = True
            db.rollback()
    except Exception as error:
        failure = error
        _rollback_session(db, "consume_event")
    finally:
        db.close()

    if failure is not None:
        logger.error(
            "Outbox consumer failed event_id=%s event_type=%s "
            "error_type=%s",
            event.outbox_event_id,
            event.event_type,
            type(failure).__name__,
        )
        _record_delivery_failure(event, failure)
    elif stale_claim:
        logger.warning(
            "Outbox delivery skipped for stale claim "
            "event_id=%s event_type=%s",
            event.outbox_event_id,
            event.event_type,
        )
    elif delivered:
        logger.info(
            "Outbox event delivered event_id=%s event_type=%s "
            "consumer_outcome=%s",
            event.outbox_event_id,
            event.event_type,
            result.outcome,
        )


def run_once() -> int:
    db = SessionLocal()
    try:
        reclaimed_count = reclaim_expired_events(
            db,
            lease_seconds=PROCESSING_LEASE_SECONDS,
        )
        events = claim_pending_events(
            db,
            batch_size=BATCH_SIZE,
            claim_token=str(uuid4()),
        )
        db.commit()
    except Exception as error:
        _rollback_session(db, "claim_batch")
        logger.error(
            "Outbox claim cycle failed error_type=%s",
            type(error).__name__,
        )
        raise
    finally:
        db.close()

    if reclaimed_count:
        logger.info("Outbox expired claims reclaimed count=%s", reclaimed_count)

    for event in events:
        _process_claimed_event(event)

    return len(events)


def run_forever(stop_event: threading.Event | None = None) -> None:
    stop_event = stop_event or threading.Event()
    logger.info("Outbox worker started")

    while not stop_event.is_set():
        try:
            run_once()
        except Exception as error:
            logger.error(
                "Outbox polling cycle failed error_type=%s",
                type(error).__name__,
            )

        if stop_event.wait(POLL_INTERVAL_SECONDS):
            break

    logger.info("Outbox worker stopped")


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    stop_event = threading.Event()

    def request_shutdown(signum, _frame) -> None:
        logger.info("Outbox worker shutdown requested signal=%s", signum)
        stop_event.set()

    signal.signal(signal.SIGINT, request_shutdown)
    if hasattr(signal, "SIGTERM"):
        signal.signal(signal.SIGTERM, request_shutdown)

    try:
        run_forever(stop_event)
    except KeyboardInterrupt:
        stop_event.set()
        logger.info("Outbox worker interrupted; shutting down")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
