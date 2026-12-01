import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, object_session

from app.models.provider_webhook_receipt import ProviderWebhookReceipt


_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_AGGREGATE_TYPES = frozenset({"PAYMENT", "REFUND"})


class ProviderWebhookReceiptConflict(ValueError):
    pass


class ProviderWebhookReceiptSessionError(ValueError):
    pass


@dataclass(frozen=True)
class ProviderWebhookReceiptResult:
    outcome: Literal["CREATED", "DUPLICATE", "IN_PROGRESS"]
    receipt: ProviderWebhookReceipt


def _validate_text(value: str, field_name: str, max_length: int) -> str:
    if (
        not isinstance(value, str)
        or not value.strip()
        or value != value.strip()
        or len(value) > max_length
    ):
        raise ValueError(
            f"{field_name} must be a non-empty string of "
            f"at most {max_length} characters without surrounding whitespace"
        )
    return value


def _validate_receipt_data(
    *,
    provider: str,
    provider_event_id: str,
    body_sha256: str,
    event_type: str,
    aggregate_type: str,
    aggregate_id: int,
) -> None:
    _validate_text(provider, "provider", 50)
    _validate_text(provider_event_id, "provider_event_id", 256)
    _validate_text(event_type, "event_type", 100)

    if not isinstance(body_sha256, str) or not _SHA256_PATTERN.fullmatch(
        body_sha256
    ):
        raise ValueError("body_sha256 must be a lowercase SHA-256 hex digest")
    if (
        not isinstance(aggregate_type, str)
        or aggregate_type not in _AGGREGATE_TYPES
    ):
        raise ValueError("aggregate_type must be PAYMENT or REFUND")
    if (
        isinstance(aggregate_id, bool)
        or not isinstance(aggregate_id, int)
        or aggregate_id <= 0
    ):
        raise ValueError("aggregate_id must be a positive integer")


def _is_mysql_duplicate_key(error: IntegrityError) -> bool:
    error_args = getattr(error.orig, "args", ())
    return bool(error_args) and error_args[0] == 1062


def _classify_existing_receipt(
    receipt: ProviderWebhookReceipt,
    body_sha256: str,
) -> ProviderWebhookReceiptResult:
    if receipt.body_sha256 != body_sha256:
        raise ProviderWebhookReceiptConflict(
            "Provider event ID was already recorded with a different body hash"
        )
    if receipt.processing_status == "PROCESSED":
        return ProviderWebhookReceiptResult("DUPLICATE", receipt)
    if receipt.processing_status == "PROCESSING":
        return ProviderWebhookReceiptResult("IN_PROGRESS", receipt)
    raise ValueError("Existing provider webhook receipt has an invalid status")


def register_provider_webhook_receipt(
    db: Session,
    *,
    provider: str,
    provider_event_id: str,
    body_sha256: str,
    event_type: str,
    aggregate_type: str,
    aggregate_id: int,
) -> ProviderWebhookReceiptResult:
    """Register a receipt in the caller's transaction.

    Call this before staging financial mutations. The caller must perform the
    financial changes and Outbox writes, mark the receipt processed, and
    commit all of them in this same Session transaction. The caller owns
    commit and rollback; failures must roll back the whole transaction.
    """
    if db is None:
        raise ValueError("db is required")
    _validate_receipt_data(
        provider=provider,
        provider_event_id=provider_event_id,
        body_sha256=body_sha256,
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
    )

    identity = (
        ProviderWebhookReceipt.provider == provider,
        ProviderWebhookReceipt.provider_event_id == provider_event_id,
    )
    existing = db.execute(
        select(ProviderWebhookReceipt).where(*identity)
    ).scalar_one_or_none()
    if existing is not None:
        return _classify_existing_receipt(existing, body_sha256)

    receipt = ProviderWebhookReceipt(
        provider=provider,
        provider_event_id=provider_event_id,
        body_sha256=body_sha256,
        event_type=event_type,
        aggregate_type=aggregate_type,
        aggregate_id=aggregate_id,
        processing_status="PROCESSING",
    )

    # Call before staging financial mutations: begin_nested() flushes any
    # pending session changes before establishing its savepoint.
    try:
        with db.begin_nested():
            db.add(receipt)
            db.flush()
    except IntegrityError as error:
        if not _is_mysql_duplicate_key(error):
            raise

        concurrent_receipt = db.execute(
            select(ProviderWebhookReceipt)
            .where(*identity)
            .with_for_update()
        ).scalar_one_or_none()
        if concurrent_receipt is None:
            raise
        return _classify_existing_receipt(
            concurrent_receipt,
            body_sha256,
        )

    return ProviderWebhookReceiptResult("CREATED", receipt)


def mark_provider_webhook_receipt_processed(
    db: Session,
    receipt: ProviderWebhookReceipt,
) -> None:
    if db is None:
        raise ValueError("db is required")
    if not isinstance(receipt, ProviderWebhookReceipt):
        raise ValueError("receipt must be a ProviderWebhookReceipt")
    if object_session(receipt) is not db:
        raise ProviderWebhookReceiptSessionError(
            "receipt must belong to the supplied SQLAlchemy Session"
        )
    if (
        receipt.processing_status != "PROCESSING"
        or receipt.processed_at is not None
    ):
        raise ValueError("only an unprocessed receipt can be marked processed")

    receipt.processing_status = "PROCESSED"
    receipt.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)
    db.flush()
