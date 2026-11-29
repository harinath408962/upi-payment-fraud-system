
import os
import sys
from pathlib import Path

import pytest
from dotenv import dotenv_values
from sqlalchemy import create_engine
from sqlalchemy.engine import make_url
from sqlalchemy.orm import Session


# Locate project directories.
PROJECT_ROOT = Path(__file__).resolve().parents[1]
BACKEND_DIR = PROJECT_ROOT / "backend"

if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))


# Read the development connection privately and redirect tests
# to the isolated test database.
env_values = dotenv_values(BACKEND_DIR / ".env")
development_url = env_values.get("DATABASE_URL")

if not development_url:
    raise RuntimeError(
        "DATABASE_URL is missing from backend/.env. "
        "Test database connection cannot be configured safely."
    )

parsed_url = make_url(development_url)

TEST_DATABASE_NAME = "upi_fraud_system_test"

test_url = parsed_url.set(database=TEST_DATABASE_NAME)

if test_url.database != TEST_DATABASE_NAME:
    raise RuntimeError("Unsafe test database configuration.")

os.environ["DATABASE_URL"] = test_url.render_as_string(
    hide_password=False
)


# Import only after setting DATABASE_URL.
from app.db.session import engine


# Refuse to run if the application engine points elsewhere.
if engine.url.database != TEST_DATABASE_NAME:
    raise RuntimeError(
        "Tests refused: application engine is not connected "
        "to upi_fraud_system_test."
    )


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
