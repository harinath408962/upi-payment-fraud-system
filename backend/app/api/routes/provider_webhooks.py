import logging
from datetime import datetime, timezone
from hashlib import sha256

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.db.session import get_db
from app.models.payment_attempt import PaymentAttempt
from app.schemas.provider_webhook import (
    PaymentWebhookEventData,
    ProviderWebhookEnvelope,
)
from app.services.payment_service import PaymentServiceError
from app.services.provider_processing_service import (
    process_provider_webhook_result,
)
from app.services.provider_webhook_event_store import (
    archive_provider_webhook_event,
)
from app.services.provider_webhook_receipt_service import (
    ProviderWebhookReceiptConflict,
    mark_provider_webhook_receipt_processed,
    register_provider_webhook_receipt,
)
from app.services.provider_webhook_verification import (
    ProviderWebhookVerificationError,
    verify_provider_webhook_signature,
)


logger = logging.getLogger(__name__)
router = APIRouter(
    prefix="/webhooks/provider",
    tags=["Provider Webhooks"],
)


def _archive_raw_event(
    request: Request,
    *,
    envelope: ProviderWebhookEnvelope,
    raw_body: bytes,
) -> None:
    collection = getattr(
        request.app.state,
        "provider_webhook_events_collection",
        None,
    )
    if collection is None:
        return

    try:
        archive_provider_webhook_event(
            collection,
            provider=envelope.provider,
            event_type=envelope.event_type,
            raw_body=raw_body,
            received_at=datetime.now(timezone.utc),
            signature_verified=True,
            provider_event_id=envelope.provider_event_id,
            provider_occurred_at=envelope.event_timestamp,
        )
    except Exception as error:
        logger.warning(
            "Provider webhook raw-event archival failed "
            "provider_event_id=%s error_type=%s",
            envelope.provider_event_id,
            type(error).__name__,
        )


@router.post("/events")
async def receive_provider_webhook(
    request: Request,
    x_provider_timestamp: str | None = Header(
        default=None,
        alias="X-Provider-Timestamp",
    ),
    x_provider_signature: str | None = Header(
        default=None,
        alias="X-Provider-Signature",
    ),
    db: Session = Depends(get_db),
):
    raw_body = await request.body()
    secret = settings.PROVIDER_WEBHOOK_SECRET
    if not isinstance(secret, str) or not secret.strip():
        raise HTTPException(
            status_code=503,
            detail="Provider webhook verification is not configured",
        )

    try:
        verify_provider_webhook_signature(
            raw_body,
            x_provider_timestamp,
            x_provider_signature,
            secret,
        )
    except ProviderWebhookVerificationError as error:
        raise HTTPException(
            status_code=401,
            detail="Provider webhook signature or timestamp is invalid",
        ) from error

    try:
        envelope = ProviderWebhookEnvelope.model_validate_json(raw_body)
    except ValidationError as error:
        raise HTTPException(
            status_code=422,
            detail="Provider webhook payload is invalid",
        ) from error

    if (
        envelope.event_type != "payment.status_updated"
        or not isinstance(envelope.data, PaymentWebhookEventData)
    ):
        raise HTTPException(
            status_code=422,
            detail="Only payment status webhooks are supported",
        )

    _archive_raw_event(
        request,
        envelope=envelope,
        raw_body=raw_body,
    )

    attempt = db.execute(
        select(PaymentAttempt).where(
            PaymentAttempt.attempt_reference
            == envelope.data.attempt_reference
        )
    ).scalar_one_or_none()
    if attempt is None:
        db.rollback()
        raise HTTPException(
            status_code=404,
            detail="Payment attempt not found",
        )
    transaction_id = attempt.transaction_id

    body_sha256 = sha256(raw_body).hexdigest()
    try:
        receipt_result = register_provider_webhook_receipt(
            db,
            provider=envelope.provider,
            provider_event_id=envelope.provider_event_id,
            body_sha256=body_sha256,
            event_type=envelope.event_type,
            aggregate_type="PAYMENT",
            aggregate_id=transaction_id,
        )

        if receipt_result.outcome == "DUPLICATE":
            db.rollback()
            return {
                "status": "DUPLICATE",
                "provider_event_id": envelope.provider_event_id,
                "transaction_id": transaction_id,
            }

        if receipt_result.outcome == "IN_PROGRESS":
            db.rollback()
            return JSONResponse(
                status_code=202,
                content={
                    "status": "IN_PROGRESS",
                    "provider_event_id": envelope.provider_event_id,
                },
            )

        provider_response = {
            "provider": envelope.provider,
            "provider_event_id": envelope.provider_event_id,
            "event_type": envelope.event_type,
            "event_timestamp": envelope.event_timestamp.isoformat(),
            "attempt_reference": envelope.data.attempt_reference,
            "provider_reference": envelope.data.provider_reference,
            "outcome": envelope.data.outcome,
            "message": envelope.data.message,
        }
        payment, _is_stale = process_provider_webhook_result(
            db=db,
            transaction_id=transaction_id,
            attempt_reference=envelope.data.attempt_reference,
            outcome=envelope.data.outcome,
            provider_response=provider_response,
            provider_event_id=envelope.provider_event_id,
        )
        mark_provider_webhook_receipt_processed(
            db,
            receipt_result.receipt,
        )
        payment_status = payment.transaction_status
        payment_transaction_id = payment.transaction_id
        db.commit()
    except ProviderWebhookReceiptConflict as error:
        db.rollback()
        raise HTTPException(
            status_code=409,
            detail="Provider event ID was already used with a different body",
        ) from error
    except PaymentServiceError as error:
        db.rollback()
        raise HTTPException(
            status_code=error.status_code,
            detail=error.message,
        ) from error
    except Exception:
        db.rollback()
        raise

    return {
        "status": "PROCESSED",
        "provider_event_id": envelope.provider_event_id,
        "transaction_id": payment_transaction_id,
        "payment_status": payment_status,
    }
