
import os
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session


# Locate project directories.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_ROOT / "backend"
TESTS_DIR = Path(__file__).resolve().parent

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

if str(TESTS_DIR) not in sys.path:
    sys.path.insert(0, str(TESTS_DIR))

from _database_test_url import (
    DEDICATED_DATABASE_NAME,
    TEST_DATABASE_NAME,
    resolve_test_database_url,
)


RUN_DEDICATED_MYSQL_UNIT_TESTS = os.environ.get(
    "RUN_DEDICATED_MYSQL_UNIT_TESTS"
)
development_url = None
if RUN_DEDICATED_MYSQL_UNIT_TESTS is None:
    env_values = dotenv_values(BACKEND_DIR / ".env")
    development_url = env_values.get("DATABASE_URL")

try:
    test_url, use_dedicated_database = resolve_test_database_url(
        RUN_DEDICATED_MYSQL_UNIT_TESTS,
        os.environ.get("MYSQL_INTEGRATION_TEST_DATABASE_URL"),
        development_url,
    )
except ValueError as exc:
    raise RuntimeError(str(exc)) from None

EXPECTED_DATABASE_NAME = (
    DEDICATED_DATABASE_NAME if use_dedicated_database else TEST_DATABASE_NAME
)

if test_url.database != EXPECTED_DATABASE_NAME:
    raise RuntimeError("Unsafe test database configuration.")

os.environ["DATABASE_URL"] = test_url.render_as_string(hide_password=False)

# Import only after setting DATABASE_URL.
from app.db.session import engine


# Refuse to run if the application engine points elsewhere.
if engine.url.database != EXPECTED_DATABASE_NAME:
    raise RuntimeError(
        "Tests refused: application engine does not target the selected "
        "test database."
    )

EXPECTED_DEDICATED_TABLES = {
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


def _validate_dedicated_database():
    if engine.dialect.name != "mysql":
        engine.dispose()
        raise RuntimeError(
            "Dedicated MySQL unit tests require a MySQL 8 database."
        )

    try:
        with engine.connect() as connection:
            actual_database, current_user, version = connection.execute(
                text("SELECT DATABASE(), CURRENT_USER(), VERSION()")
            ).one()
            if (
                actual_database != DEDICATED_DATABASE_NAME
                or current_user != "integration_test_app@localhost"
                or "mariadb" in version.lower()
                or not version.startswith("8.")
            ):
                raise RuntimeError(
                    "Dedicated MySQL unit-test connection identity "
                    "validation failed."
                )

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
            table_names = {row.TABLE_NAME for row in table_rows}
            if (
                table_names != EXPECTED_DEDICATED_TABLES
                or any(row.ENGINE != "InnoDB" for row in table_rows)
            ):
                raise RuntimeError(
                    "Dedicated MySQL unit-test schema validation failed."
                )

            attempt_reference_column = connection.execute(
                text(
                    """
                    SELECT DATA_TYPE, CHARACTER_MAXIMUM_LENGTH, IS_NULLABLE
                    FROM information_schema.COLUMNS
                    WHERE TABLE_SCHEMA = DATABASE()
                      AND TABLE_NAME = 'payment_attempts'
                      AND COLUMN_NAME = 'attempt_reference'
                    """
                )
            ).one_or_none()
            if (
                attempt_reference_column is None
                or attempt_reference_column.DATA_TYPE != "varchar"
                or attempt_reference_column.CHARACTER_MAXIMUM_LENGTH != 100
                or attempt_reference_column.IS_NULLABLE != "NO"
            ):
                raise RuntimeError(
                    "Dedicated MySQL unit-test schema is missing the "
                    "required attempt_reference column."
                )

            unique_attempt_reference_indexes = connection.execute(
                text(
                    """
                    SELECT COUNT(*)
                    FROM (
                        SELECT INDEX_NAME
                        FROM information_schema.STATISTICS
                        WHERE TABLE_SCHEMA = DATABASE()
                          AND TABLE_NAME = 'payment_attempts'
                          AND NON_UNIQUE = 0
                        GROUP BY INDEX_NAME
                        HAVING COUNT(*) = 1
                           AND MAX(COLUMN_NAME) = 'attempt_reference'
                    ) AS matching_indexes
                    """
                )
            ).scalar_one()
            if unique_attempt_reference_indexes < 1:
                raise RuntimeError(
                    "Dedicated MySQL unit-test schema is missing the "
                    "unique attempt_reference index."
                )
    except SQLAlchemyError:
        engine.dispose()
        raise RuntimeError(
            "Dedicated MySQL unit-test preflight failed; "
            "connection details are suppressed."
        ) from None
    except RuntimeError:
        engine.dispose()
        raise


if use_dedicated_database:
    _validate_dedicated_database()


@pytest.fixture(scope="session", autouse=True)
def dispose_test_engine():
    try:
        yield
    finally:
        engine.dispose()


@pytest.fixture
def db_session():
    """
    Provide a database session bound to an outer transaction.

    Service-level commits use savepoints. The outer transaction
    is rolled back after each test, isolating test data.
    """

    connection = engine.connect()
    outer_transaction = connection.begin()

    session = Session(
        bind=connection,
        autoflush=False,
        expire_on_commit=False,
        join_transaction_mode="create_savepoint",
    )

    try:
        yield session
    finally:
        session.close()

        if outer_transaction.is_active:
            outer_transaction.rollback()

        connection.close()
