import asyncio
import hashlib
import hmac
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app.api.routes import provider_webhooks
from app.services import provider_processing_service
from app.services.provider_webhook_receipt_service import (
    ProviderWebhookReceiptConflict,
    ProviderWebhookReceiptResult,
)


SECRET = "local-simulated-provider-webhook-secret"
ATTEMPT_REFERENCE = "ATT-0123456789ABCDEF0123456789ABCDEF"
TRANSACTION_ID = 321


def _payload(outcome="SUCCESS"):
    return {
        "provider_event_id": "evt-payment-001",
        "provider": "RAZORPAY_SIMULATOR",
        "event_type": "payment.status_updated",
        "event_timestamp": "2026-06-01T12:00:00Z",
        "data": {
            "attempt_reference": ATTEMPT_REFERENCE,
            "provider_reference": "RZP_SIM_123456789ABC",
            "outcome": outcome,
            "message": f"Payment {outcome.lower()} at simulated provider",
        },
    }


def _refund_payload(outcome="SUCCESS"):
    return {
        "provider_event_id": "evt-refund-001",
        "provider": "RAZORPAY_SIMULATOR",
        "event_type": "refund.status_updated",
        "event_timestamp": "2026-06-01T12:00:00Z",
        "data": {
            "refund_reference": "REF-001",
            "provider_reference": "RZP_SIM_REFUND_123",
            "outcome": outcome,
            "message": f"Refund {outcome.lower()} at simulated provider",
        },
    }


def _raw_body(payload=None):
    return json.dumps(
        payload if payload is not None else _payload(),
        separators=(",", ":"),
    ).encode("utf-8")


def _signed_headers(raw_body, secret=SECRET):
    timestamp = str(int(time.time()))
    message = timestamp.encode("ascii") + b"." + raw_body
    digest = hmac.new(
        secret.encode("utf-8"),
        message,
        hashlib.sha256,
    ).hexdigest()
    return {
        "X-Provider-Timestamp": timestamp,
        "X-Provider-Signature": f"sha256={digest}",
    }


class _WebhookRequest:
    def __init__(self, raw_body, collection):
        self._raw_body = raw_body
        self.app = SimpleNamespace(
            state=SimpleNamespace(
                provider_webhook_events_collection=collection,
            )
        )

    async def body(self):
        return self._raw_body


@pytest.fixture
def webhook_client(monkeypatch):
    db = Mock()
    attempt = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        attempt_reference=ATTEMPT_REFERENCE,
    )
    db.execute.return_value.scalar_one_or_none.return_value = attempt

    payment = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        transaction_status="SUCCESS",
    )
    confirm = Mock(return_value=(payment, False))
    monkeypatch.setattr(
        provider_webhooks,
        "process_provider_webhook_result",
        confirm,
    )

    receipts = {}

    def register_receipt(
        _db,
        *,
        provider,
        provider_event_id,
        body_sha256,
        **_kwargs,
    ):
        key = (provider, provider_event_id)
        existing = receipts.get(key)
        if existing is not None:
            if existing.body_sha256 != body_sha256:
                raise ProviderWebhookReceiptConflict(
                    "Provider event ID was already recorded with a different body hash"
                )
            status = (
                "DUPLICATE"
                if existing.processing_status == "PROCESSED"
                else "IN_PROGRESS"
            )
            return ProviderWebhookReceiptResult(status, existing)

        receipt = SimpleNamespace(
            body_sha256=body_sha256,
            processing_status="PROCESSING",
            aggregate_type=_kwargs.get("aggregate_type"),
            aggregate_id=_kwargs.get("aggregate_id"),
        )
        receipts[key] = receipt
        return ProviderWebhookReceiptResult("CREATED", receipt)

    def mark_processed(_db, receipt):
        receipt.processing_status = "PROCESSED"

    monkeypatch.setattr(
        provider_webhooks,
        "register_provider_webhook_receipt",
        register_receipt,
    )
    monkeypatch.setattr(
        provider_webhooks,
        "mark_provider_webhook_receipt_processed",
        mark_processed,
    )

    archive = Mock()
    monkeypatch.setattr(
        provider_webhooks,
        "archive_provider_webhook_event",
        archive,
    )
    monkeypatch.setattr(
        provider_webhooks.settings,
        "PROVIDER_WEBHOOK_SECRET",
        SECRET,
    )

    collection = object()

    def send(raw_body, headers):
        request = _WebhookRequest(raw_body, collection)
        return asyncio.run(
            provider_webhooks.receive_provider_webhook(
                request,
                headers.get("X-Provider-Timestamp"),
                headers.get("X-Provider-Signature"),
                db,
            )
        )

    yield send, db, confirm, receipts, archive


def test_valid_signature_registers_receipt_and_confirms_exact_attempt(
    webhook_client,
):
    send, db, confirm, receipts, archive = webhook_client
    raw_body = _raw_body()

    response = send(raw_body, _signed_headers(raw_body))

    assert response == {
        "status": "PROCESSED",
        "provider_event_id": "evt-payment-001",
        "transaction_id": TRANSACTION_ID,
        "payment_status": "SUCCESS",
    }
    confirm.assert_called_once()
    assert confirm.call_args.kwargs["db"] is db
    assert confirm.call_args.kwargs["transaction_id"] == TRANSACTION_ID
    assert confirm.call_args.kwargs["attempt_reference"] == ATTEMPT_REFERENCE
    assert confirm.call_args.kwargs["outcome"] == "SUCCESS"
    assert confirm.call_args.kwargs["provider_response"]["provider_reference"] == (
        "RZP_SIM_123456789ABC"
    )
    assert confirm.call_args.kwargs["provider_event_id"] == "evt-payment-001"
    assert list(receipts.values())[0].processing_status == "PROCESSED"
    db.commit.assert_called_once_with()
    db.rollback.assert_not_called()
    archive.assert_called_once()
    assert archive.call_args.kwargs["raw_body"] == raw_body
    assert archive.call_args.kwargs["signature_verified"] is True


def test_refund_webhook_correlates_refund_and_deduplicates(
    webhook_client,
    monkeypatch,
):
    send, db, payment_confirm, receipts, _archive = webhook_client
    refund_id = 654
    refund = SimpleNamespace(
        refund_id=refund_id,
        refund_status="SUCCESS",
    )
    db.execute.return_value.scalar_one_or_none.return_value = refund
    refund_confirm = Mock(return_value=refund)
    monkeypatch.setattr(
        provider_webhooks,
        "process_provider_refund_webhook_result",
        refund_confirm,
    )
    raw_body = _raw_body(_refund_payload())
    headers = _signed_headers(raw_body)

    response = send(raw_body, headers)
    duplicate = send(raw_body, headers)

    assert response == {
        "status": "PROCESSED",
        "provider_event_id": "evt-refund-001",
        "refund_id": refund_id,
        "refund_status": "SUCCESS",
    }
    assert duplicate == {
        "status": "DUPLICATE",
        "provider_event_id": "evt-refund-001",
        "refund_id": refund_id,
    }
    refund_confirm.assert_called_once()
    assert refund_confirm.call_args.kwargs["refund_id"] == refund_id
    assert refund_confirm.call_args.kwargs["refund_reference"] == "REF-001"
    assert refund_confirm.call_args.kwargs["outcome"] == "SUCCESS"
    assert refund_confirm.call_args.kwargs["provider_response"][
        "provider_reference"
    ] == "RZP_SIM_REFUND_123"
    assert list(receipts.values())[0].aggregate_type == "REFUND"
    assert list(receipts.values())[0].aggregate_id == refund_id
    assert db.commit.call_count == 1
    assert db.rollback.call_count == 1
    payment_confirm.assert_not_called()


def test_stale_success_receipt_is_processed_when_reconciliation_exists(
    webhook_client,
    monkeypatch,
):
    send, db, confirm, receipts, _ = webhook_client
    raw_body = _raw_body()
    stale_attempt = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        attempt_reference=ATTEMPT_REFERENCE,
        provider_reference="stored-provider-reference",
        provider_response={"outcome": "FAILED"},
        response_at=object(),
    )
    original_response = stale_attempt.provider_response
    original_response_at = stale_attempt.response_at
    payment = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        transaction_status="PENDING",
    )
    current_attempt = SimpleNamespace(
        transaction_id=TRANSACTION_ID,
        attempt_number=2,
        attempt_reference="ATT-CURRENT",
    )
    existing_event = SimpleNamespace(
        payload={
            "transaction_id": TRANSACTION_ID,
            "attempt_reference": ATTEMPT_REFERENCE,
            "outcome": "SUCCESS",
            "provider_reference": _payload()["data"]["provider_reference"],
            "provider_event_id": "evt-prior-late-success",
        }
    )

    payment_result = Mock()
    payment_result.scalar_one_or_none.return_value = payment
    stale_attempt_result = Mock()
    stale_attempt_result.scalar_one_or_none.return_value = stale_attempt
    current_attempt_result = Mock()
    current_attempt_result.scalars.return_value.first.return_value = (
        current_attempt
    )
    outbox_result = Mock()
    outbox_result.scalars.return_value.all.return_value = [existing_event]
    attempt_lookup_result = Mock()
    attempt_lookup_result.scalar_one_or_none.return_value = stale_attempt
    db.execute.side_effect = [
        attempt_lookup_result,
        payment_result,
        stale_attempt_result,
        current_attempt_result,
        outbox_result,
    ]

    create_event = Mock()
    monkeypatch.setattr(
        provider_processing_service,
        "create_outbox_event",
        create_event,
    )
    monkeypatch.setattr(
        provider_webhooks,
        "process_provider_webhook_result",
        provider_processing_service.process_provider_webhook_result,
    )

    response = send(raw_body, _signed_headers(raw_body))

    assert response["status"] == "PROCESSED"
    assert response["payment_status"] == "PENDING"
    assert len(receipts) == 1
    assert list(receipts.values())[0].processing_status == "PROCESSED"
    db.commit.assert_called_once_with()
    db.rollback.assert_not_called()
    create_event.assert_not_called()
    confirm.assert_not_called()
    assert payment.transaction_status == "PENDING"
    assert stale_attempt.provider_reference == "stored-provider-reference"
    assert stale_attempt.provider_response is original_response
    assert stale_attempt.response_at is original_response_at


def test_invalid_signature_is_rejected_before_receipt_or_confirmation(
    webhook_client,
):
    send, db, confirm, receipts, archive = webhook_client
    raw_body = _raw_body()
    headers = _signed_headers(raw_body)
    headers["X-Provider-Signature"] = f"sha256={'0' * 64}"

    with pytest.raises(HTTPException) as error:
        send(raw_body, headers)

    assert error.value.status_code == 401
    confirm.assert_not_called()
    db.execute.assert_not_called()
    db.commit.assert_not_called()
    assert receipts == {}
    archive.assert_not_called()


def test_malformed_payload_is_rejected_before_receipt_registration(
    webhook_client,
):
    send, db, confirm, receipts, archive = webhook_client
    payload = _payload()
    del payload["data"]["attempt_reference"]
    raw_body = _raw_body(payload)

    with pytest.raises(HTTPException) as error:
        send(raw_body, _signed_headers(raw_body))

    assert error.value.status_code == 422
    confirm.assert_not_called()
    db.execute.assert_not_called()
    db.commit.assert_not_called()
    assert receipts == {}
    archive.assert_not_called()


def test_duplicate_event_with_identical_body_is_idempotent(webhook_client):
    send, db, confirm, receipts, archive = webhook_client
    raw_body = _raw_body()
    headers = _signed_headers(raw_body)

    first_response = send(raw_body, headers)
    second_response = send(raw_body, headers)

    assert first_response["status"] == "PROCESSED"
    assert second_response["status"] == "DUPLICATE"
    confirm.assert_called_once()
    assert len(receipts) == 1
    assert db.commit.call_count == 1
    assert db.rollback.call_count == 1
    assert archive.call_count == 2


def test_event_id_reuse_with_different_body_is_rejected(webhook_client):
    send, db, confirm, receipts, archive = webhook_client
    first_body = _raw_body()
    first_response = send(first_body, _signed_headers(first_body))
    changed_body = _raw_body(_payload(outcome="FAILED"))

    with pytest.raises(HTTPException) as error:
        send(changed_body, _signed_headers(changed_body))

    assert first_response["status"] == "PROCESSED"
    assert error.value.status_code == 409
    confirm.assert_called_once()
    assert len(receipts) == 1
    assert db.commit.call_count == 1
    assert db.rollback.call_count == 1
    assert archive.call_count == 2


def test_webhook_secret_must_be_configured(webhook_client, monkeypatch):
    send, db, confirm, receipts, archive = webhook_client
    monkeypatch.setattr(
        provider_webhooks.settings,
        "PROVIDER_WEBHOOK_SECRET",
        None,
    )
    raw_body = _raw_body()

    with pytest.raises(HTTPException) as error:
        send(raw_body, _signed_headers(raw_body))

    assert error.value.status_code == 503
    confirm.assert_not_called()
    db.execute.assert_not_called()
    assert receipts == {}
    archive.assert_not_called()


def test_provider_webhook_router_is_registered():
    from app.main import app

    assert "/webhooks/provider/events" in app.openapi()["paths"]
