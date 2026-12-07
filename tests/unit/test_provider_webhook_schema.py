from datetime import datetime

import pytest
from pydantic import ValidationError

from app.schemas.provider_webhook import (
    PaymentWebhookEventData,
    ProviderWebhookEnvelope,
    RefundWebhookEventData,
)


def _payment_event(**overrides):
    event = {
        "provider_event_id": "evt-payment-001",
        "provider": "RAZORPAY_SIMULATOR",
        "event_type": "payment.status_updated",
        "event_timestamp": "2026-06-01T12:00:00Z",
        "data": {
            "attempt_reference": "ATT-0123456789ABCDEF0123456789ABCDEF",
            "provider_reference": "RZP_SIM_123456789ABC",
            "outcome": "SUCCESS",
            "message": "Payment completed successfully",
        },
    }
    event.update(overrides)
    return event


def test_validates_payment_status_event():
    event = ProviderWebhookEnvelope.model_validate(_payment_event())

    assert event.provider_event_id == "evt-payment-001"
    assert event.provider == "RAZORPAY_SIMULATOR"
    assert event.event_type == "payment.status_updated"
    assert isinstance(event.event_timestamp, datetime)
    assert isinstance(event.data, PaymentWebhookEventData)
    assert (
        event.data.attempt_reference
        == "ATT-0123456789ABCDEF0123456789ABCDEF"
    )
    assert event.data.provider_reference == "RZP_SIM_123456789ABC"
    assert event.data.outcome == "SUCCESS"


def test_validates_refund_status_event():
    payload = _payment_event(
        provider_event_id="evt-refund-001",
        event_type="refund.status_updated",
        data={
            "provider_reference": "RZP_REF_123456789ABC",
            "refund_reference": "REF-123456789ABC",
            "outcome": "FAILED",
            "message": "Refund failed at simulated provider",
        },
    )

    event = ProviderWebhookEnvelope.model_validate(payload)

    assert isinstance(event.data, RefundWebhookEventData)
    assert event.data.refund_reference == "REF-123456789ABC"
    assert event.data.outcome == "FAILED"


@pytest.mark.parametrize(
    "overrides",
    [
        {"provider_event_id": ""},
        {"provider_event_id": "   "},
        {"provider": "ANOTHER_PROVIDER"},
        {"event_type": "payment.created"},
        {"event_timestamp": "2026-06-01T12:00:00"},
        {
            "data": {
                "attempt_reference": "",
                "provider_reference": "",
                "outcome": "SUCCESS",
                "message": "Payment completed successfully",
            }
        },
        {
            "data": {
                "provider_reference": "RZP_SIM_123456789ABC",
                "outcome": "PENDING",
                "message": "Payment is awaiting provider confirmation",
            }
        },
        {
            "data": {
                "provider_reference": "RZP_SIM_123456789ABC",
                "transaction_id": 321,
                "outcome": "SUCCESS",
                "message": "Payment completed successfully",
            }
        },
        {
            "event_type": "refund.status_updated",
            "data": {
                "provider_reference": "RZP_REF_123456789ABC",
                "outcome": "SUCCESS",
                "message": "Refund processed successfully",
            },
        },
        {
            "event_type": "payment.status_updated",
            "data": {
                "provider_reference": "RZP_REF_123456789ABC",
                "refund_reference": "REF-123456789ABC",
                "outcome": "SUCCESS",
                "message": "Refund processed successfully",
            },
        },
    ],
)
def test_rejects_malformed_or_unsupported_events(overrides):
    with pytest.raises(ValidationError):
        ProviderWebhookEnvelope.model_validate(_payment_event(**overrides))


def test_configuration_secret_is_optional():
    from app.core.config import Settings

    configuration = Settings(
        _env_file=None,
        DATABASE_URL="mysql+pymysql://localhost/upi_fraud_system_test",
    )

    assert configuration.PROVIDER_WEBHOOK_SECRET is None
