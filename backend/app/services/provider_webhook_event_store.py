import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from typing import Any, Literal


_ALLOWED_METADATA_PATTERNS = {
    "content_type": re.compile(
        r"application/json"
        r"(?:\s*;\s*charset=(?:utf-8|utf8|us-ascii|ascii))?",
        re.IGNORECASE,
    ),
    "provider_api_version": re.compile(
        r"(?:v?\d+(?:\.\d+){0,3}|20\d{2}-\d{2}-\d{2})",
        re.IGNORECASE,
    ),
}
_DUPLICATE_KEY_ERROR_CODES = {11000, 11001}


class ProviderWebhookEventConflict(ValueError):
    pass


@dataclass(frozen=True)
class ProviderWebhookArchiveResult:
    status: Literal["ARCHIVED", "DUPLICATE"]
    document_id: Any
    body_sha256: str


def ensure_provider_webhook_event_indexes(collection: Any) -> None:
    collection.create_index(
        [("provider", 1), ("provider_event_id", 1)],
        name="uq_provider_event_id",
        unique=True,
        partialFilterExpression={
            "provider_event_id": {
                "$type": "string",
                "$gt": "",
            }
        },
    )
    collection.create_index(
        [("received_at", -1)],
        name="idx_provider_webhook_received_at",
    )


def _validate_text(value: str, field_name: str, max_length: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or len(value) > max_length
    ):
        raise ValueError(
            f"{field_name} must be a non-empty string of "
            f"at most {max_length} characters"
        )
    return value


def _as_utc(value: datetime, field_name: str) -> datetime:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise ValueError(f"{field_name} must be a timezone-aware datetime")
    return value.astimezone(timezone.utc)


def _safe_metadata(
    metadata: Mapping[str, Any] | None,
) -> dict[str, str]:
    if metadata is None:
        return {}
    if not isinstance(metadata, Mapping):
        raise ValueError("metadata must be a mapping")

    safe_metadata = {}
    for key, pattern in _ALLOWED_METADATA_PATTERNS.items():
        value = metadata.get(key)
        if (
            isinstance(value, str)
            and len(value) <= 128
            and pattern.fullmatch(value)
        ):
            safe_metadata[key] = value
    return safe_metadata


def _is_duplicate_key_error(error: Exception) -> bool:
    return getattr(error, "code", None) in _DUPLICATE_KEY_ERROR_CODES


def archive_provider_webhook_event(
    collection: Any,
    *,
    provider: str,
    event_type: str,
    raw_body: bytes,
    received_at: datetime,
    signature_verified: bool,
    provider_event_id: str | None = None,
    provider_occurred_at: datetime | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> ProviderWebhookArchiveResult:
    if collection is None:
        raise ValueError("collection is required")
    provider = _validate_text(provider, "provider", 100)
    event_type = _validate_text(event_type, "event_type", 100)
    if not isinstance(raw_body, bytes):
        raise ValueError("raw_body must be bytes")
    if not isinstance(signature_verified, bool):
        raise ValueError("signature_verified must be a boolean")
    if provider_event_id is not None:
        _validate_text(provider_event_id, "provider_event_id", 256)

    document = {
        "provider": provider,
        "event_type": event_type,
        "raw_body": raw_body,
        "body_sha256": sha256(raw_body).hexdigest(),
        "received_at": _as_utc(received_at, "received_at"),
        "signature_verified": signature_verified,
    }
    if provider_event_id is not None:
        document["provider_event_id"] = provider_event_id
    if provider_occurred_at is not None:
        document["provider_occurred_at"] = _as_utc(
            provider_occurred_at,
            "provider_occurred_at",
        )

    safe_metadata = _safe_metadata(metadata)
    if safe_metadata:
        document["metadata"] = safe_metadata

    try:
        result = collection.insert_one(document)
    except Exception as error:
        if (
            provider_event_id is None
            or not _is_duplicate_key_error(error)
        ):
            raise

        existing = collection.find_one(
            {
                "provider": provider,
                "provider_event_id": provider_event_id,
            },
            {"_id": 1, "body_sha256": 1},
        )
        if existing is None:
            raise
        if existing.get("body_sha256") != document["body_sha256"]:
            raise ProviderWebhookEventConflict(
                "Provider event ID was already archived with a different body"
            ) from error

        return ProviderWebhookArchiveResult(
            status="DUPLICATE",
            document_id=existing["_id"],
            body_sha256=document["body_sha256"],
        )

    return ProviderWebhookArchiveResult(
        status="ARCHIVED",
        document_id=result.inserted_id,
        body_sha256=document["body_sha256"],
    )
