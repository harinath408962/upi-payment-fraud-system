from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError


TEST_DATABASE_NAME = "upi_fraud_system_test"
DEDICATED_DATABASE_NAME = "upi_fraud_system_integration_test"


def resolve_test_database_url(
    run_dedicated_unit_tests: str | None,
    dedicated_database_url: str | None,
    development_database_url: str | None,
) -> tuple[URL, bool]:
    if run_dedicated_unit_tests not in (None, "1"):
        raise ValueError(
            "RUN_DEDICATED_MYSQL_UNIT_TESTS must be set to 1 when enabled."
        )

    if run_dedicated_unit_tests == "1":
        if not dedicated_database_url:
            raise ValueError(
                "MYSQL_INTEGRATION_TEST_DATABASE_URL must be set when "
                "dedicated MySQL unit tests are enabled."
            )

        try:
            database_url = make_url(dedicated_database_url)
        except ArgumentError:
            raise ValueError(
                "MYSQL_INTEGRATION_TEST_DATABASE_URL is not a valid "
                "SQLAlchemy URL."
            ) from None

        if (
            database_url.get_backend_name() != "mysql"
            or database_url.database != DEDICATED_DATABASE_NAME
        ):
            raise ValueError(
                "Dedicated MySQL unit tests must target "
                "upi_fraud_system_integration_test."
            )

        return database_url, True

    if not development_database_url:
        raise ValueError(
            "DATABASE_URL is missing from backend/.env. "
            "Test database connection cannot be configured safely."
        )

    try:
        database_url = make_url(development_database_url)
    except ArgumentError:
        raise ValueError(
            "DATABASE_URL in backend/.env is not a valid SQLAlchemy URL."
        ) from None

    return database_url.set(database=TEST_DATABASE_NAME), False
