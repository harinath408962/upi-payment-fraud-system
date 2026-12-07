import hashlib
import hmac
import re
import time
from datetime import datetime


SIGNATURE_TOLERANCE_SECONDS = 300
_TIMESTAMP_PATTERN = re.compile(r"[0-9]{1,12}\Z")
_SIGNATURE_PATTERN = re.compile(r"sha256=([0-9a-f]{64})\Z")


class ProviderWebhookVerificationError(ValueError):
    pass


def verify_provider_webhook_signature(
    raw_body: bytes,
    timestamp_header: str | None,
    signature_header: str | None,
    secret: str | None,
    *,
    now: datetime | None = None,
) -> None:
    if not isinstance(raw_body, bytes):
        raise ProviderWebhookVerificationError("raw body must be bytes")
    if not isinstance(secret, str) or not secret.strip():
        raise ProviderWebhookVerificationError("webhook secret is required")
    if not isinstance(timestamp_header, str) or not timestamp_header:
        raise ProviderWebhookVerificationError(
            "X-Provider-Timestamp header is required"
        )
    if not _TIMESTAMP_PATTERN.fullmatch(timestamp_header):
        raise ProviderWebhookVerificationError(
            "X-Provider-Timestamp header is malformed"
        )
    if not isinstance(signature_header, str) or not signature_header:
        raise ProviderWebhookVerificationError(
            "X-Provider-Signature header is required"
        )

    signature_match = _SIGNATURE_PATTERN.fullmatch(signature_header)
    if signature_match is None:
        raise ProviderWebhookVerificationError(
            "X-Provider-Signature header is malformed"
        )

    timestamp = int(timestamp_header)
    if now is None:
        current_time = time.time()
    elif (
        not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() is None
    ):
        raise ProviderWebhookVerificationError(
            "verification time must be timezone-aware"
        )
    else:
        current_time = now.timestamp()
    if abs(current_time - timestamp) > SIGNATURE_TOLERANCE_SECONDS:
        raise ProviderWebhookVerificationError(
            "provider webhook timestamp is outside the allowed tolerance"
        )

    signed_message = timestamp_header.encode("ascii") + b"." + raw_body
    expected_signature = hmac.new(
        secret.encode("utf-8"),
        signed_message,
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(signature_match.group(1), expected_signature):
        raise ProviderWebhookVerificationError(
            "provider webhook signature is invalid"
        )
