
from sqlalchemy import text

from app.db.session import engine


def test_database_connection_uses_isolated_test_database(db_session):
    database_name = db_session.execute(
        text("SELECT DATABASE()")
    ).scalar_one()

    assert database_name == "upi_fraud_system_test"
    assert engine.url.database == "upi_fraud_system_test"


def test_test_database_has_all_schema_tables(db_session):
    table_count = db_session.execute(
        text("""
            SELECT COUNT(*)
            FROM information_schema.tables
            WHERE table_schema = DATABASE()
              AND table_type = 'BASE TABLE'
        """)
    ).scalar_one()

    assert table_count == 19

    inbox_table_count = db_session.execute(
        text("""
            SELECT COUNT(*)
            FROM information_schema.tables
            WHERE table_schema = DATABASE()
              AND table_type = 'BASE TABLE'
              AND table_name = 'inbox_events'
        """)
    ).scalar_one()

    assert inbox_table_count == 1

    receipt_table_count = db_session.execute(
        text("""
            SELECT COUNT(*)
            FROM information_schema.tables
            WHERE table_schema = DATABASE()
              AND table_type = 'BASE TABLE'
              AND table_name = 'provider_webhook_receipts'
        """)
    ).scalar_one()

    assert receipt_table_count == 1
