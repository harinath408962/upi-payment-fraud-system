import hashlib
import hmac
from datetime import datetime, timedelta, timezone

import pytest

from app.services.provider_webhook_verification import (
    ProviderWebhookVerificationError,
    verify_provider_webhook_signature,
)


SECRET = "local-webhook-test-secret"
RAW_BODY = b'{"event":"payment.status_updated"}'
NOW = datetime(2026, 6, 1, 12, 0, 0, tzinfo=timezone.utc)
TIMESTAMP = str(int(NOW.timestamp()))


def _signature(raw_body=RAW_BODY, timestamp=TIMESTAMP, secret=SECRET):
    message = timestamp.encode("ascii") + b"." + raw_body
    digest = hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()
    return f"sha256={digest}"


def _verify(
    *,
    raw_body=RAW_BODY,
    timestamp=TIMESTAMP,
    signature=None,
    secret=SECRET,
    now=NOW,
):
    verify_provider_webhook_signature(
        raw_body,
        timestamp,
        signature if signature is not None else _signature(
            raw_body=raw_body,
            timestamp=timestamp,
            secret=secret if isinstance(secret, str) else SECRET,
        ),
        secret,
        now=now,
    )


def test_accepts_valid_signature_over_exact_raw_body():
    _verify()


@pytest.mark.parametrize("offset_seconds", [-300, 300])
def test_accepts_timestamp_at_tolerance_boundary(offset_seconds):
    timestamp = str(int((NOW + timedelta(seconds=offset_seconds)).timestamp()))

    _verify(timestamp=timestamp)


def test_rejects_invalid_signature():
    with pytest.raises(ProviderWebhookVerificationError, match="invalid"):
        _verify(signature=f"sha256={'0' * 64}")


def test_rejects_body_altered_after_signing():
    signed_body = RAW_BODY
    altered_body = b'{"event":"refund.status_updated"}'

    with pytest.raises(ProviderWebhookVerificationError, match="invalid"):
        _verify(
            raw_body=altered_body,
            signature=_signature(raw_body=signed_body),
        )


@pytest.mark.parametrize(
    "offset_seconds",
    [-301, 301],
)
def test_rejects_stale_and_future_timestamps(offset_seconds):
    timestamp = str(int((NOW + timedelta(seconds=offset_seconds)).timestamp()))

    with pytest.raises(ProviderWebhookVerificationError, match="tolerance"):
        _verify(timestamp=timestamp)


@pytest.mark.parametrize(
    ("timestamp", "signature"),
    [
        (None, None),
        ("", None),
        (" 123", None),
        ("123.0", None),
        ("1" * 13, None),
        (TIMESTAMP, ""),
        (TIMESTAMP, "sha512=" + "0" * 64),
        (TIMESTAMP, "sha256=not-hex"),
        (TIMESTAMP, "sha256=" + "0" * 63),
    ],
)
def test_rejects_missing_or_malformed_headers(timestamp, signature):
    with pytest.raises(ProviderWebhookVerificationError):
        verify_provider_webhook_signature(
            RAW_BODY,
            timestamp,
            signature,
            SECRET,
            now=NOW,
        )


@pytest.mark.parametrize("secret", [None, "", "   "])
def test_rejects_missing_or_blank_secret(secret):
    with pytest.raises(ProviderWebhookVerificationError, match="secret"):
        verify_provider_webhook_signature(
            RAW_BODY,
            TIMESTAMP,
            _signature(),
            secret,
            now=NOW,
        )


def test_rejects_naive_verification_time():
    with pytest.raises(ProviderWebhookVerificationError, match="timezone-aware"):
        _verify(now=datetime(2026, 6, 1, 12, 0, 0))
