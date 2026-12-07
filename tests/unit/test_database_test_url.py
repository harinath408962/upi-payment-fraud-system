import pytest

from _database_test_url import (
    DEDICATED_DATABASE_NAME,
    TEST_DATABASE_NAME,
    resolve_test_database_url,
)


def test_missing_opt_in_preserves_shared_test_database_redirect():
    database_url, use_dedicated_database = resolve_test_database_url(
        None,
        f"mysql+pymysql://localhost/{DEDICATED_DATABASE_NAME}",
        "mysql+pymysql://localhost/upi_fraud_system_dev",
    )

    assert database_url.database == TEST_DATABASE_NAME
    assert use_dedicated_database is False


def test_opt_in_selects_dedicated_database_url():
    database_url, use_dedicated_database = resolve_test_database_url(
        "1",
        f"mysql+pymysql://localhost/{DEDICATED_DATABASE_NAME}",
        None,
    )

    assert database_url.database == DEDICATED_DATABASE_NAME
    assert use_dedicated_database is True


def test_opt_in_requires_dedicated_database_url():
    with pytest.raises(
        ValueError,
        match="MYSQL_INTEGRATION_TEST_DATABASE_URL must be set",
    ):
        resolve_test_database_url("1", None, None)


def test_opt_in_rejects_wrong_database_without_echoing_url():
    incorrect_url = "mysql+pymysql://unit-user:unit-secret@localhost/other_db"

    with pytest.raises(ValueError) as error:
        resolve_test_database_url("1", incorrect_url, None)

    assert "unit-secret" not in str(error.value)
    assert incorrect_url not in str(error.value)


def test_opt_in_rejects_non_mysql_url():
    with pytest.raises(ValueError, match="must target"):
        resolve_test_database_url(
            "1",
            f"postgresql://localhost/{DEDICATED_DATABASE_NAME}",
            None,
        )


def test_unrecognized_opt_in_value_fails_explicitly():
    with pytest.raises(ValueError, match="must be set to 1"):
        resolve_test_database_url(
            "true",
            f"mysql+pymysql://localhost/{DEDICATED_DATABASE_NAME}",
            None,
        )
