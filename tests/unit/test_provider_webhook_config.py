import pytest
from pydantic import ValidationError

from app.core.config import Settings


DATABASE_URL = "mysql+pymysql://localhost/upi_fraud_system_test"


def _settings(**overrides):
    values = {"DATABASE_URL": DATABASE_URL}
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_webhook_secret_is_optional():
    configuration = _settings()

    assert configuration.PROVIDER_WEBHOOK_SECRET is None


def test_rejects_webhook_secret_shorter_than_32_characters():
    with pytest.raises(
        ValidationError,
        match="PROVIDER_WEBHOOK_SECRET must be at least 32 characters",
    ):
        _settings(PROVIDER_WEBHOOK_SECRET="x" * 31)


def test_accepts_32_character_webhook_secret():
    secret = "x" * 32

    configuration = _settings(PROVIDER_WEBHOOK_SECRET=secret)

    assert configuration.PROVIDER_WEBHOOK_SECRET == secret


def test_settings_representation_does_not_expose_webhook_secret():
    secret = "not-for-display-" + "x" * 32

    configuration = _settings(PROVIDER_WEBHOOK_SECRET=secret)

    assert secret not in repr(configuration)
