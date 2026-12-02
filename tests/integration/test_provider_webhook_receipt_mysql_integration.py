from concurrent.futures import ThreadPoolExecutor
import re
import threading
import time
from uuid import uuid4

import pytest
from sqlalchemy import delete, event, func, select, text

from app.db.session import SessionLocal, engine
from app.models.customer import Customer
from app.models.merchant import Merchant
from app.models.outbox_event import OutboxEvent
from app.models.payment_method import PaymentMethod
from app.models.payment_transaction import PaymentTransaction
from app.models.provider_webhook_receipt import ProviderWebhookReceipt
from app.services.outbox_service import create_outbox_event
from app.services.provider_webhook_receipt_service import (
    ProviderWebhookReceiptConflict,
    mark_provider_webhook_receipt_processed,
    register_provider_webhook_receipt,
)


TEST_DATABASE_NAME = "upi_fraud_system_test"
TEST_LOCK_NAME = "role3_provider_webhook_receipt_mysql_integration_test"
BODY_SHA256 = "a" * 64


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
                      AND TABLE_NAME IN (
                          'provider_webhook_receipts',
                          'outbox_events'
                      )
                    """
                )
            ).all()
        )
        missing_tables = {
            "provider_webhook_receipts",
            "outbox_events",
        } - table_engines.keys()
        assert not missing_tables, (
            "Required webhook receipt/Outbox tables are missing from the test "
            f"database: {sorted(missing_tables)}"
        )
        if any(engine_name != "InnoDB" for engine_name in table_engines.values()):
            pytest.skip("Provider webhook receipts and Outbox must use InnoDB.")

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
            pytest.skip(
                "Another provider webhook receipt integration run holds "
                "the lock."
            )
        yield
    finally:
        if acquired_lock:
            lock_connection.execute(
                text("SELECT RELEASE_LOCK(:lock_name)"),
                {"lock_name": TEST_LOCK_NAME},
            )
        lock_connection.close()


@pytest.fixture
def receipt_identity_factory(mysql8_innodb_test_database):
    identities: list[tuple[str, str]] = []

    def create_identity(event_id: str | None = None):
        identity = (
            "RAZORPAY_SIMULATOR",
            event_id or f"evt-{uuid4().hex}",
        )
        identities.append(identity)
        return identity

    try:
        yield create_identity
    finally:
        if identities:
            cleanup_session = SessionLocal()
            try:
                for provider, provider_event_id in identities:
                    cleanup_session.execute(
                        delete(ProviderWebhookReceipt).where(
                            ProviderWebhookReceipt.provider == provider,
                            ProviderWebhookReceipt.provider_event_id
                            == provider_event_id,
                        )
                    )
                cleanup_session.commit()
            finally:
                cleanup_session.close()


@pytest.fixture
def payment_identity_factory(mysql8_innodb_test_database):
    identities: list[tuple[int, int, int, int]] = []

    def create_payment():
        suffix = uuid4().hex
        numeric_suffix = str(int(suffix[:8], 16) % 10**9).zfill(9)
        session = SessionLocal()
        try:
            merchant = Merchant(
                merchant_name="Webhook Receipt Integration Merchant",
                email=f"merchant-{suffix}@example.test",
                phone=f"9{numeric_suffix}",
            )
            customer = Customer(
                customer_name="Webhook Receipt Integration Customer",
                email=f"customer-{suffix}@example.test",
                phone=f"8{numeric_suffix}",
            )
            session.add_all([merchant, customer])
            session.flush()

            payment_method = PaymentMethod(
                customer_id=customer.customer_id,
                method_type="UPI",
                payment_token=f"webhook-integration-{suffix}",
            )
            session.add(payment_method)
            session.flush()

            payment = PaymentTransaction(
                merchant_id=merchant.merchant_id,
                customer_id=customer.customer_id,
                payment_method_id=payment_method.payment_method_id,
                idempotency_key=f"webhook-integration-{suffix}",
                request_hash="a" * 64,
                amount="10.00",
                currency="INR",
                transaction_status="PENDING",
            )
            session.add(payment)
            session.flush()
            identities.append(
                (
                    merchant.merchant_id,
                    customer.customer_id,
                    payment_method.payment_method_id,
                    payment.transaction_id,
                )
            )
            session.commit()
            return payment.transaction_id
        finally:
            session.close()

    try:
        yield create_payment
    finally:
        if identities:
            cleanup_session = SessionLocal()
            try:
                transaction_ids = [identity[3] for identity in identities]
                customer_ids = [identity[1] for identity in identities]
                merchant_ids = [identity[0] for identity in identities]
                cleanup_session.execute(
                    delete(OutboxEvent).where(
                        OutboxEvent.transaction_id.in_(transaction_ids)
                    )
                )
                cleanup_session.execute(
                    delete(PaymentTransaction).where(
                        PaymentTransaction.transaction_id.in_(transaction_ids)
                    )
                )
                cleanup_session.execute(
                    delete(PaymentMethod).where(
                        PaymentMethod.customer_id.in_(customer_ids)
                    )
                )
                cleanup_session.execute(
                    delete(Customer).where(Customer.customer_id.in_(customer_ids))
                )
                cleanup_session.execute(
                    delete(Merchant).where(Merchant.merchant_id.in_(merchant_ids))
                )
                cleanup_session.commit()
            finally:
                cleanup_session.close()


def _register(
    db,
    provider,
    provider_event_id,
    body_sha256=BODY_SHA256,
    aggregate_id=1,
):
    return register_provider_webhook_receipt(
        db,
        provider=provider,
        provider_event_id=provider_event_id,
        body_sha256=body_sha256,
        event_type="payment.status_updated",
        aggregate_type="PAYMENT",
        aggregate_id=aggregate_id,
    )


def _count(provider, provider_event_id):
    verification_session = SessionLocal()
    try:
        return verification_session.scalar(
            select(func.count())
            .select_from(ProviderWebhookReceipt)
            .where(
                ProviderWebhookReceipt.provider == provider,
                ProviderWebhookReceipt.provider_event_id == provider_event_id,
            )
        )
    finally:
        verification_session.close()


def _wait_for_mysql_lock_wait(connection_id, timeout_seconds=5):
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        with engine.connect() as observer:
            state = observer.execute(
                text(
                    """
                    SELECT trx_state
                    FROM information_schema.innodb_trx
                    WHERE trx_mysql_thread_id = :connection_id
                    """
                ),
                {"connection_id": connection_id},
            ).scalar_one_or_none()
        if state == "LOCK WAIT":
            return True
        time.sleep(0.025)
    return False


def test_mysql_caller_rollback_removes_processing_receipt(
    receipt_identity_factory,
):
    provider, event_id = receipt_identity_factory()
    session = SessionLocal()
    try:
        receipt_result = _register(session, provider, event_id)
        assert receipt_result.outcome == "CREATED"
        assert receipt_result.receipt.processing_status == "PROCESSING"
        session.rollback()
    finally:
        session.close()

    assert _count(provider, event_id) == 0


def test_mysql_caller_commit_persists_receipt(receipt_identity_factory):
    provider, event_id = receipt_identity_factory()
    session = SessionLocal()
    try:
        receipt_result = _register(session, provider, event_id)
        mark_provider_webhook_receipt_processed(session, receipt_result.receipt)
        session.commit()
    finally:
        session.close()

    verification_session = SessionLocal()
    try:
        receipt = verification_session.execute(
            select(ProviderWebhookReceipt).where(
                ProviderWebhookReceipt.provider == provider,
                ProviderWebhookReceipt.provider_event_id == event_id,
            )
        ).scalar_one()
        assert receipt.processing_status == "PROCESSED"
        assert receipt.processed_at is not None
        assert receipt.received_at is not None
    finally:
        verification_session.close()


def test_mysql_receipt_and_reconciliation_event_commit_together(
    receipt_identity_factory,
    payment_identity_factory,
):
    provider, event_id = receipt_identity_factory()
    transaction_id = payment_identity_factory()
    session = SessionLocal()
    outbox_event_id = None
    try:
        receipt_result = _register(
            session,
            provider,
            event_id,
            aggregate_id=transaction_id,
        )
        outbox_event = create_outbox_event(
            db=session,
            aggregate_type="PAYMENT",
            aggregate_id=transaction_id,
            transaction_id=transaction_id,
            event_type="PAYMENT_LATE_SUCCESS_RECONCILIATION_REQUIRED",
            payload={
                "transaction_id": transaction_id,
                "attempt_reference": "ATT-LATE",
                "attempt_number": 1,
                "current_attempt_reference": "ATT-CURRENT",
                "provider_event_id": event_id,
                "provider_reference": "provider-late-success",
                "outcome": "SUCCESS",
            },
        )
        outbox_event.delivery_status = "FAILED"
        outbox_event_id = outbox_event.outbox_event_id
        mark_provider_webhook_receipt_processed(session, receipt_result.receipt)
        session.commit()
    finally:
        session.close()

    verification_session = SessionLocal()
    try:
        receipt = verification_session.execute(
            select(ProviderWebhookReceipt).where(
                ProviderWebhookReceipt.provider == provider,
                ProviderWebhookReceipt.provider_event_id == event_id,
            )
        ).scalar_one()
        outbox_event = verification_session.get(OutboxEvent, outbox_event_id)
        assert receipt.processing_status == "PROCESSED"
        assert outbox_event is not None
        assert outbox_event.event_type == (
            "PAYMENT_LATE_SUCCESS_RECONCILIATION_REQUIRED"
        )
        assert outbox_event.payload["provider_event_id"] == event_id
    finally:
        verification_session.close()


def test_mysql_rollback_removes_receipt_and_reconciliation_event(
    receipt_identity_factory,
    payment_identity_factory,
):
    provider, event_id = receipt_identity_factory()
    transaction_id = payment_identity_factory()
    session = SessionLocal()
    outbox_event_id = None
    try:
        receipt_result = _register(
            session,
            provider,
            event_id,
            aggregate_id=transaction_id,
        )
        outbox_event = create_outbox_event(
            db=session,
            aggregate_type="PAYMENT",
            aggregate_id=transaction_id,
            transaction_id=transaction_id,
            event_type="PAYMENT_LATE_SUCCESS_RECONCILIATION_REQUIRED",
            payload={
                "transaction_id": transaction_id,
                "attempt_reference": "ATT-LATE",
                "attempt_number": 1,
                "current_attempt_reference": "ATT-CURRENT",
                "provider_event_id": event_id,
                "provider_reference": "provider-late-success",
                "outcome": "SUCCESS",
            },
        )
        outbox_event_id = outbox_event.outbox_event_id
        mark_provider_webhook_receipt_processed(session, receipt_result.receipt)
        session.rollback()
    finally:
        session.close()

    assert _count(provider, event_id) == 0
    verification_session = SessionLocal()
    try:
        assert verification_session.get(OutboxEvent, outbox_event_id) is None
    finally:
        verification_session.close()


def test_mysql_sequential_duplicate_delivery_creates_one_receipt(
    receipt_identity_factory,
):
    provider, event_id = receipt_identity_factory()
    first_session = SessionLocal()
    try:
        first = _register(first_session, provider, event_id)
        mark_provider_webhook_receipt_processed(first_session, first.receipt)
        first_session.commit()
    finally:
        first_session.close()

    second_session = SessionLocal()
    try:
        duplicate = _register(second_session, provider, event_id)
        assert duplicate.outcome == "DUPLICATE"
    finally:
        second_session.close()

    assert _count(provider, event_id) == 1


def test_mysql_concurrent_same_event_delivery_creates_one_receipt(
    receipt_identity_factory,
):
    provider, event_id = receipt_identity_factory()
    insert_attempted = threading.Event()
    recovery_lookup_attempted = threading.Event()
    second_session_ready = threading.Event()
    second_connection_id = {}

    first_session = SessionLocal()
    first = _register(first_session, provider, event_id)
    assert first.outcome == "CREATED"
    executor = ThreadPoolExecutor(max_workers=1)
    second_future = None

    def process_second_delivery():
        session = SessionLocal()
        connection = session.connection()
        listener_installed = False
        try:
            connection.execute(
                text("SET SESSION innodb_lock_wait_timeout = 8")
            )
            second_connection_id["value"] = connection.execute(
                text("SELECT CONNECTION_ID()")
            ).scalar_one()

            def observe_receipt_sql(
                _connection,
                _cursor,
                statement,
                _parameters,
                _context,
                _executemany,
            ):
                normalized = statement.lower()
                if (
                    normalized.lstrip().startswith("insert")
                    and "provider_webhook_receipts" in normalized
                ):
                    insert_attempted.set()
                if (
                    normalized.lstrip().startswith("select")
                    and "provider_webhook_receipts" in normalized
                    and "for update" in normalized
                ):
                    recovery_lookup_attempted.set()

            event.listen(
                connection,
                "before_cursor_execute",
                observe_receipt_sql,
            )
            listener_installed = True
            second_session_ready.set()

            result = _register(session, provider, event_id)
            if result.outcome == "CREATED":
                mark_provider_webhook_receipt_processed(
                    session,
                    result.receipt,
                )
                session.commit()
            return result.outcome
        finally:
            if listener_installed:
                event.remove(
                    connection,
                    "before_cursor_execute",
                    observe_receipt_sql,
                )
            if session.in_transaction():
                session.rollback()
            session.close()

    try:
        second_future = executor.submit(process_second_delivery)
        assert second_session_ready.wait(timeout=5)
        assert insert_attempted.wait(timeout=5)
        assert _wait_for_mysql_lock_wait(
            second_connection_id["value"],
            timeout_seconds=5,
        ), "Second MySQL Session did not block on the uncommitted unique key"
        assert not second_future.done()

        mark_provider_webhook_receipt_processed(first_session, first.receipt)
        first_session.commit()

        assert second_future.result(timeout=10) == "DUPLICATE"
        assert recovery_lookup_attempted.is_set()
        assert _count(provider, event_id) == 1
    finally:
        if first_session.in_transaction():
            first_session.rollback()
        first_session.close()
        executor.shutdown(wait=True, cancel_futures=True)


def test_mysql_same_event_id_with_different_hash_conflicts(
    receipt_identity_factory,
):
    provider, event_id = receipt_identity_factory()
    first_session = SessionLocal()
    try:
        first = _register(first_session, provider, event_id)
        mark_provider_webhook_receipt_processed(first_session, first.receipt)
        first_session.commit()
    finally:
        first_session.close()

    second_session = SessionLocal()
    try:
        with pytest.raises(ProviderWebhookReceiptConflict):
            _register(second_session, provider, event_id, "b" * 64)
    finally:
        second_session.rollback()
        second_session.close()

    assert _count(provider, event_id) == 1


def test_mysql_event_identity_is_case_sensitive(receipt_identity_factory):
    provider, event_id = receipt_identity_factory()
    case_variant = event_id.swapcase()
    receipt_identity_factory(event_id=case_variant)
    identities = [event_id, case_variant]

    for variant in identities:
        session = SessionLocal()
        try:
            result = _register(session, provider, variant)
            mark_provider_webhook_receipt_processed(session, result.receipt)
            session.commit()
        finally:
            session.close()

    verification_session = SessionLocal()
    try:
        count = verification_session.scalar(
            select(func.count())
            .select_from(ProviderWebhookReceipt)
            .where(
                ProviderWebhookReceipt.provider == provider,
                ProviderWebhookReceipt.provider_event_id.in_(identities),
            )
        )
    finally:
        verification_session.close()

    assert count == 2
