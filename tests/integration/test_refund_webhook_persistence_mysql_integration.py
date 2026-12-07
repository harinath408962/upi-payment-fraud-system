import os
import re
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, delete, event, func, select, text
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError, SQLAlchemyError
from sqlalchemy.orm import sessionmaker

from app.models.customer import Customer
from app.models.inbox_event import InboxEvent
from app.models.ledger_account import LedgerAccount
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.merchant import Merchant
from app.models.outbox_event import OutboxEvent
from app.models.payment_method import PaymentMethod
from app.models.payment_transaction import PaymentTransaction
from app.models.refund import Refund
from app.services.ledger_posting_service import post_successful_payment
from app.services.refund_service import (
    _confirm_refund_core,
    create_refund,
)


pytestmark = pytest.mark.skipif(
    os.environ.get("RUN_DEDICATED_MYSQL_INTEGRATION_TESTS") != "1",
    reason="Set RUN_DEDICATED_MYSQL_INTEGRATION_TESTS=1 to enable.",
)

DATABASE_NAME = "upi_fraud_system_integration_test"
DATABASE_USER = "integration_test_app@localhost"
LOCK_NAME = "role3_refund_webhook_persistence_integration_test"
EXPECTED_TABLES = {
    "merchants",
    "customers",
    "payment_methods",
    "payment_transactions",
    "payment_attempts",
    "retry_attempts",
    "ledger_accounts",
    "settlements",
    "ledger_transactions",
    "ledger_entries",
    "settlement_items",
    "reconciliation_runs",
    "reconciliation_exceptions",
    "outbox_events",
    "refunds",
    "merchant_recoveries",
    "settlement_recovery_allocations",
    "inbox_events",
    "provider_webhook_receipts",
}

REQUIRED_CONSTRAINTS = {
    ("payment_transactions", "fk_transaction_merchant", "FOREIGN KEY"),
    ("payment_transactions", "fk_transaction_customer", "FOREIGN KEY"),
    (
        "payment_transactions",
        "fk_transaction_payment_method",
        "FOREIGN KEY",
    ),
    ("payment_transactions", "uq_merchant_idempotency", "UNIQUE"),
    ("payment_transactions", "chk_transaction_amount", "CHECK"),
    ("payment_transactions", "chk_transaction_status", "CHECK"),
    ("refunds", "fk_refund_transaction", "FOREIGN KEY"),
    ("refunds", "uq_refund_transaction_idempotency", "UNIQUE"),
    ("refunds", "chk_refund_amount", "CHECK"),
    ("refunds", "chk_refund_status", "CHECK"),
    ("ledger_accounts", "fk_ledger_account_merchant", "FOREIGN KEY"),
    ("ledger_accounts", "chk_ledger_account_type", "CHECK"),
    ("ledger_accounts", "chk_ledger_account_status", "CHECK"),
    (
        "ledger_accounts",
        "chk_ledger_platform_merchant_null",
        "CHECK",
    ),
    (
        "ledger_accounts",
        "chk_ledger_merchant_id_required",
        "CHECK",
    ),
    ("ledger_accounts", "uq_ledger_account_scope", "UNIQUE"),
    ("ledger_transactions", "fk_ledger_transaction_payment", "FOREIGN KEY"),
    (
        "ledger_transactions",
        "fk_ledger_transaction_settlement",
        "FOREIGN KEY",
    ),
    ("ledger_transactions", "chk_ledger_source", "CHECK"),
    ("ledger_transactions", "chk_ledger_posting_type", "CHECK"),
    ("ledger_entries", "fk_ledger_entry_transaction", "FOREIGN KEY"),
    ("ledger_entries", "fk_ledger_entry_account", "FOREIGN KEY"),
    ("ledger_entries", "chk_ledger_entry_type", "CHECK"),
    ("ledger_entries", "chk_ledger_entry_amount", "CHECK"),
    ("outbox_events", "fk_outbox_transaction", "FOREIGN KEY"),
    ("outbox_events", "chk_outbox_delivery_status", "CHECK"),
    ("outbox_events", "chk_outbox_retry_count", "CHECK"),
    ("inbox_events", "fk_inbox_outbox_event", "FOREIGN KEY"),
}

REQUIRED_UNIQUE_INDEX_COLUMNS = {
    ("payment_transactions", ("merchant_id", "idempotency_key")),
    ("refunds", ("refund_reference",)),
    ("refunds", ("provider_reference",)),
    ("refunds", ("transaction_id", "idempotency_key")),
    ("ledger_accounts", ("account_scope_key",)),
    ("ledger_transactions", ("posting_reference",)),
}

REFUND_AMOUNT = Decimal("125.00")


def _set_mysql_session_timezone(dbapi_connection, _connection_record):
    cursor = dbapi_connection.cursor()
    try:
        cursor.execute("SET time_zone = '+00:00'")
    finally:
        cursor.close()


def _validate_database_schema(connection):
    table_rows = connection.execute(
        text(
            """
            SELECT TABLE_NAME, ENGINE
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_TYPE = 'BASE TABLE'
            """
        )
    ).all()
    actual_tables = {row.TABLE_NAME for row in table_rows}
    if len(table_rows) != 19 or actual_tables != EXPECTED_TABLES:
        raise RuntimeError(
            "The dedicated database does not have the expected 19-table schema."
        )
    if any(row.ENGINE != "InnoDB" for row in table_rows):
        raise RuntimeError("Every dedicated database base table must use InnoDB.")

    constraint_rows = connection.execute(
        text(
            """
            SELECT TABLE_NAME, CONSTRAINT_NAME, CONSTRAINT_TYPE
            FROM information_schema.TABLE_CONSTRAINTS
            WHERE CONSTRAINT_SCHEMA = DATABASE()
            """
        )
    ).all()
    actual_constraints = {
        (row.TABLE_NAME, row.CONSTRAINT_NAME, row.CONSTRAINT_TYPE)
        for row in constraint_rows
    }
    missing_constraints = REQUIRED_CONSTRAINTS - actual_constraints
    if missing_constraints:
        raise RuntimeError(
            "The dedicated database is missing required payment, refund, "
            "ledger, or Outbox constraints."
        )

    index_rows = connection.execute(
        text(
            """
            SELECT TABLE_NAME, NON_UNIQUE, INDEX_NAME, COLUMN_NAME, SEQ_IN_INDEX
            FROM information_schema.STATISTICS
            WHERE TABLE_SCHEMA = DATABASE()
              AND TABLE_NAME IN (
                  'payment_transactions',
                  'refunds',
                  'ledger_accounts',
                  'ledger_transactions'
              )
            """
        )
    ).all()
    unique_indexes = {}
    for row in index_rows:
        if row.NON_UNIQUE == 0:
            index_key = (row.TABLE_NAME, row.INDEX_NAME)
            unique_indexes.setdefault(index_key, []).append(
                (row.SEQ_IN_INDEX, row.COLUMN_NAME)
            )
    actual_unique_columns = {
        (table_name, tuple(column for _, column in sorted(columns)))
        for (table_name, _), columns in unique_indexes.items()
    }
    if not REQUIRED_UNIQUE_INDEX_COLUMNS.issubset(actual_unique_columns):
        raise RuntimeError(
            "The dedicated database is missing required unique payment, "
            "refund, or ledger indexes."
        )


@pytest.fixture(scope="module")
def dedicated_session_factory():
    url_value = os.environ.get("MYSQL_INTEGRATION_TEST_DATABASE_URL")
    if not url_value:
        pytest.fail(
            "MYSQL_INTEGRATION_TEST_DATABASE_URL must be set when these "
            "tests are enabled.",
            pytrace=False,
        )

    try:
        database_url = make_url(url_value)
    except ArgumentError:
        pytest.fail(
            "MYSQL_INTEGRATION_TEST_DATABASE_URL is not a valid SQLAlchemy URL.",
            pytrace=False,
        )

    if (
        database_url.get_backend_name() != "mysql"
        or database_url.database != DATABASE_NAME
    ):
        pytest.fail(
            "The integration URL must target exactly "
            "upi_fraud_system_integration_test using MySQL.",
            pytrace=False,
        )

    try:
        database_engine = create_engine(
            database_url,
            pool_pre_ping=True,
        )
    except SQLAlchemyError:
        pytest.fail(
            "Could not configure the dedicated MySQL integration engine; "
            "connection details are suppressed.",
            pytrace=False,
        )
    lock_connection = None
    lock_acquired = False
    try:
        try:
            with database_engine.connect() as connection:
                actual_database, current_user, version = connection.execute(
                    text("SELECT DATABASE(), CURRENT_USER(), VERSION()")
                ).one()
                if actual_database != DATABASE_NAME:
                    raise RuntimeError(
                        "The connected database is not the dedicated "
                        "integration database."
                    )
                if current_user != DATABASE_USER:
                    raise RuntimeError(
                        "The dedicated integration account is not in use."
                    )
                version_match = re.match(r"^(\d+)\.", version)
                if (
                    "mariadb" in version.lower()
                    or version_match is None
                    or int(version_match.group(1)) != 8
                ):
                    raise RuntimeError(
                        "The dedicated integration database requires MySQL 8."
                    )
                _validate_database_schema(connection)
        except SQLAlchemyError:
            pytest.fail(
                "Dedicated database preflight failed; connection details "
                "are suppressed.",
                pytrace=False,
            )

        event.listen(
            database_engine,
            "connect",
            _set_mysql_session_timezone,
        )

        lock_connection = database_engine.connect()
        try:
            lock_acquired = (
                lock_connection.execute(
                    text("SELECT GET_LOCK(:lock_name, 0)"),
                    {"lock_name": LOCK_NAME},
                ).scalar_one()
                == 1
            )
        except SQLAlchemyError:
            pytest.fail(
                "Could not acquire the dedicated integration advisory lock; "
                "connection details are suppressed.",
                pytrace=False,
            )
        if not lock_acquired:
            pytest.skip(
                "Another run using this dedicated integration lock is active."
            )

        yield sessionmaker(
            bind=database_engine,
            autoflush=False,
            expire_on_commit=False,
        )
    finally:
        try:
            if lock_connection is not None:
                if lock_acquired:
                    released = lock_connection.execute(
                        text("SELECT RELEASE_LOCK(:lock_name)"),
                        {"lock_name": LOCK_NAME},
                    ).scalar_one()
                    if released != 1:
                        raise RuntimeError(
                            "The dedicated integration advisory lock was not "
                            "released successfully."
                        )
        except SQLAlchemyError:
            raise RuntimeError(
                "Failed to release the dedicated integration advisory lock; "
                "the lock connection will be closed."
            ) from None
        finally:
            try:
                if lock_connection is not None:
                    lock_connection.close()
            finally:
                database_engine.dispose()


def _record_refund_outbox_ids(session, refund_id, records):
    event_ids = session.scalars(
        select(OutboxEvent.outbox_event_id).where(
            OutboxEvent.aggregate_type == "REFUND",
            OutboxEvent.aggregate_id == refund_id,
        )
    ).all()
    records["outbox_event_ids"].update(event_ids)


def _cleanup_test_records(session_factory, records):
    if not any(
        records[key]
        for key in (
            "merchant_ids",
            "customer_ids",
            "payment_method_ids",
            "payment_ids",
            "refund_ids",
            "ledger_transaction_ids",
        )
    ):
        return

    session = session_factory()
    try:
        for payment_id, idempotency_key in records[
            "refund_idempotency_keys"
        ]:
            refund_id = session.scalar(
                select(Refund.refund_id).where(
                    Refund.transaction_id == payment_id,
                    Refund.idempotency_key == idempotency_key,
                )
            )
            if refund_id is not None:
                records["refund_ids"].add(refund_id)

        for refund_id in records["refund_ids"]:
            _record_refund_outbox_ids(
                session,
                refund_id,
                records,
            )

        if records["outbox_event_ids"]:
            session.execute(
                delete(InboxEvent).where(
                    InboxEvent.outbox_event_id.in_(
                        records["outbox_event_ids"]
                    )
                )
            )
            session.execute(
                delete(OutboxEvent).where(
                    OutboxEvent.outbox_event_id.in_(
                        records["outbox_event_ids"]
                    )
                )
            )

        posting_references = {
            *(f"PAYMENT:{payment_id}" for payment_id in records["payment_ids"]),
            *(f"REFUND:{refund_id}" for refund_id in records["refund_ids"]),
        }
        if posting_references:
            records["ledger_transaction_ids"].update(
                session.scalars(
                    select(LedgerTransaction.ledger_transaction_id).where(
                        LedgerTransaction.posting_reference.in_(
                            posting_references
                        )
                    )
                ).all()
            )
        if records["ledger_transaction_ids"]:
            session.execute(
                delete(LedgerEntry).where(
                    LedgerEntry.ledger_transaction_id.in_(
                        records["ledger_transaction_ids"]
                    )
                )
            )
            session.execute(
                delete(LedgerTransaction).where(
                    LedgerTransaction.ledger_transaction_id.in_(
                        records["ledger_transaction_ids"]
                    )
                )
            )

        if records["refund_ids"]:
            session.execute(
                delete(Refund).where(
                    Refund.refund_id.in_(records["refund_ids"])
                )
            )
        if records["payment_ids"]:
            session.execute(
                delete(PaymentTransaction).where(
                    PaymentTransaction.transaction_id.in_(
                        records["payment_ids"]
                    )
                )
            )
        if records["payment_method_ids"]:
            session.execute(
                delete(PaymentMethod).where(
                    PaymentMethod.payment_method_id.in_(
                        records["payment_method_ids"]
                    )
                )
            )
        if records["customer_ids"]:
            session.execute(
                delete(Customer).where(
                    Customer.customer_id.in_(records["customer_ids"])
                )
            )
        if records["merchant_ledger_account_ids"]:
            session.execute(
                delete(LedgerAccount).where(
                    LedgerAccount.account_id.in_(
                        records["merchant_ledger_account_ids"]
                    ),
                    LedgerAccount.account_type == "MERCHANT",
                )
            )
        if records["merchant_ids"]:
            session.execute(
                delete(Merchant).where(
                    Merchant.merchant_id.in_(records["merchant_ids"])
                )
            )
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()


@pytest.fixture
def timeout_refund_case(dedicated_session_factory):
    records = {
        "merchant_ids": set(),
        "customer_ids": set(),
        "payment_method_ids": set(),
        "payment_ids": set(),
        "refund_ids": set(),
        "refund_idempotency_keys": set(),
        "outbox_event_ids": set(),
        "ledger_transaction_ids": set(),
        "merchant_ledger_account_ids": set(),
    }
    suffix = uuid4().hex
    session = None
    try:
        session = dedicated_session_factory()
        try:
            merchant = Merchant(
                merchant_name=f"Webhook Integration Merchant {suffix[:12]}",
                email=f"merchant-{suffix}@example.test",
                phone=str(int(suffix[:12], 16) % (10**15)).zfill(15),
                status="ACTIVE",
            )
            customer = Customer(
                customer_name=f"Webhook Integration Customer {suffix[:12]}",
                email=f"customer-{suffix}@example.test",
                phone=str(int(suffix[12:24], 16) % (10**15)).zfill(15),
            )
            session.add_all([merchant, customer])
            session.flush()
            records["merchant_ids"].add(merchant.merchant_id)
            records["customer_ids"].add(customer.customer_id)

            payment_method = PaymentMethod(
                customer_id=customer.customer_id,
                method_type="UPI",
                payment_token=f"integration-token-{suffix}",
                status="ACTIVE",
            )
            session.add(payment_method)
            session.flush()
            records["payment_method_ids"].add(
                payment_method.payment_method_id
            )

            payment = PaymentTransaction(
                merchant_id=merchant.merchant_id,
                customer_id=customer.customer_id,
                payment_method_id=payment_method.payment_method_id,
                idempotency_key=f"refund-webhook-{suffix}",
                request_hash="a" * 64,
                amount=Decimal("1000.00"),
                currency="INR",
                transaction_status="SUCCESS",
            )
            session.add(payment)
            session.flush()
            records["payment_ids"].add(payment.transaction_id)

            payment_posting = post_successful_payment(session, payment)
            records["ledger_transaction_ids"].add(
                payment_posting.ledger_transaction_id
            )
            merchant_account_id = session.scalar(
                select(LedgerAccount.account_id).where(
                    LedgerAccount.account_type == "MERCHANT",
                    LedgerAccount.merchant_id == merchant.merchant_id,
                )
            )
            if merchant_account_id is None:
                raise RuntimeError(
                    "Payment posting did not create its merchant ledger account."
                )
            records["merchant_ledger_account_ids"].add(merchant_account_id)
            session.commit()

            refund_idempotency_key = f"refund-webhook-{suffix}"
            records["refund_idempotency_keys"].add(
                (payment.transaction_id, refund_idempotency_key)
            )
            refund = create_refund(
                session,
                payment.transaction_id,
                REFUND_AMOUNT,
                refund_idempotency_key,
                "TIMEOUT",
            )
            records["refund_ids"].add(refund.refund_id)
            _record_refund_outbox_ids(session, refund.refund_id, records)

            provider_reference = f"RZP_WEBHOOK_REF_{suffix}"
            case = {
                "payment_id": payment.transaction_id,
                "refund_id": refund.refund_id,
                "refund_reference": refund.refund_reference,
                "provider_reference": provider_reference,
                "records": records,
            }
        finally:
            if session.in_transaction():
                session.rollback()
            session.close()

        yield case
    finally:
        _cleanup_test_records(dedicated_session_factory, records)


def _confirm_timeout_refund(
    session_factory,
    case,
    outcome,
):
    session = session_factory()
    try:
        refund = _confirm_refund_core(
            session,
            case["refund_id"],
            outcome,
            {
                "refund_reference": case["refund_reference"],
                "provider_reference": case["provider_reference"],
                "outcome": outcome,
            },
            refund_reference=case["refund_reference"],
        )
        _record_refund_outbox_ids(session, refund.refund_id, case["records"])
        if outcome == "SUCCESS":
            refund_posting = session.scalar(
                select(LedgerTransaction).where(
                    LedgerTransaction.posting_reference
                    == f"REFUND:{refund.refund_id}"
                )
            )
            if refund_posting is not None:
                case["records"]["ledger_transaction_ids"].add(
                    refund_posting.ledger_transaction_id
                )
        session.commit()
    finally:
        if session.in_transaction():
            session.rollback()
        session.close()


def _load_refund(session, refund_id):
    return session.execute(
        select(Refund).where(Refund.refund_id == refund_id)
    ).scalar_one()


def test_timeout_refund_webhook_success_persists_provider_reference_and_ledger(
    dedicated_session_factory,
    timeout_refund_case,
):
    initial_session = dedicated_session_factory()
    try:
        initial_refund = _load_refund(
            initial_session,
            timeout_refund_case["refund_id"],
        )
        assert initial_refund.refund_status == "PROCESSING"
        assert initial_refund.provider_reference is None
    finally:
        initial_session.close()

    _confirm_timeout_refund(
        dedicated_session_factory,
        timeout_refund_case,
        "SUCCESS",
    )

    verification_session = dedicated_session_factory()
    try:
        refund = _load_refund(
            verification_session,
            timeout_refund_case["refund_id"],
        )
        assert refund.refund_status == "SUCCESS"
        assert refund.provider_reference == (
            timeout_refund_case["provider_reference"]
        )
        assert refund.completed_at is not None

        postings = verification_session.scalars(
            select(LedgerTransaction).where(
                LedgerTransaction.posting_reference
                == f"REFUND:{timeout_refund_case['refund_id']}"
            )
        ).all()
        assert len(postings) == 1
        posting = postings[0]
        assert posting.posting_type == "REFUND"
        assert posting.transaction_id == timeout_refund_case["payment_id"]

        entries = verification_session.execute(
            select(LedgerEntry, LedgerAccount.account_type)
            .join(
                LedgerAccount,
                LedgerAccount.account_id == LedgerEntry.account_id,
            )
            .where(
                LedgerEntry.ledger_transaction_id
                == posting.ledger_transaction_id
            )
        ).all()
        assert len(entries) == 2
        assert {
            (entry.entry_type, account_type, entry.amount)
            for entry, account_type in entries
        } == {
            ("DEBIT", "MERCHANT", REFUND_AMOUNT),
            ("CREDIT", "PLATFORM", REFUND_AMOUNT),
        }

        succeeded_count = verification_session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(
                OutboxEvent.aggregate_type == "REFUND",
                OutboxEvent.aggregate_id == timeout_refund_case["refund_id"],
                OutboxEvent.event_type == "REFUND_SUCCEEDED",
            )
        )
        assert succeeded_count == 1
    finally:
        verification_session.close()


def test_timeout_refund_webhook_failed_persists_provider_reference_without_ledger(
    dedicated_session_factory,
    timeout_refund_case,
):
    initial_session = dedicated_session_factory()
    try:
        initial_refund = _load_refund(
            initial_session,
            timeout_refund_case["refund_id"],
        )
        assert initial_refund.refund_status == "PROCESSING"
        assert initial_refund.provider_reference is None
    finally:
        initial_session.close()

    _confirm_timeout_refund(
        dedicated_session_factory,
        timeout_refund_case,
        "FAILED",
    )

    verification_session = dedicated_session_factory()
    try:
        refund = _load_refund(
            verification_session,
            timeout_refund_case["refund_id"],
        )
        assert refund.refund_status == "FAILED"
        assert refund.provider_reference == (
            timeout_refund_case["provider_reference"]
        )
        assert refund.completed_at is not None

        refund_posting_count = verification_session.scalar(
            select(func.count())
            .select_from(LedgerTransaction)
            .where(
                LedgerTransaction.posting_reference
                == f"REFUND:{timeout_refund_case['refund_id']}"
            )
        )
        assert refund_posting_count == 0

        refund_entry_count = verification_session.scalar(
            select(func.count())
            .select_from(LedgerEntry)
            .join(
                LedgerTransaction,
                LedgerTransaction.ledger_transaction_id
                == LedgerEntry.ledger_transaction_id,
            )
            .where(
                LedgerTransaction.posting_reference
                == f"REFUND:{timeout_refund_case['refund_id']}"
            )
        )
        assert refund_entry_count == 0

        failed_count = verification_session.scalar(
            select(func.count())
            .select_from(OutboxEvent)
            .where(
                OutboxEvent.aggregate_type == "REFUND",
                OutboxEvent.aggregate_id == timeout_refund_case["refund_id"],
                OutboxEvent.event_type == "REFUND_FAILED",
            )
        )
        assert failed_count == 1
    finally:
        verification_session.close()
