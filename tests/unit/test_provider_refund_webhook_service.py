from unittest.mock import Mock

import pytest

from app.services import refund_service
from app.services.refund_service import (
    RefundServiceError,
    process_provider_refund_webhook_result,
)


def test_provider_refund_webhook_uses_existing_refund_confirmation_core(
    monkeypatch,
):
    db = Mock()
    refund = Mock()
    confirm_core = Mock(return_value=refund)
    monkeypatch.setattr(refund_service, "_confirm_refund_core", confirm_core)
    provider_response = {
        "refund_reference": "REF-123",
        "provider_reference": "PROVIDER-456",
        "outcome": "SUCCESS",
    }

    result = process_provider_refund_webhook_result(
        db=db,
        refund_id=42,
        refund_reference="REF-123",
        outcome="SUCCESS",
        provider_response=provider_response,
    )

    assert result is refund
    confirm_core.assert_called_once_with(
        db,
        42,
        "SUCCESS",
        provider_response,
        refund_reference="REF-123",
    )


def test_provider_refund_webhook_rejects_blank_reference(monkeypatch):
    confirm_core = Mock()
    monkeypatch.setattr(refund_service, "_confirm_refund_core", confirm_core)

    with pytest.raises(RefundServiceError, match="Refund reference is required"):
        process_provider_refund_webhook_result(
            db=Mock(),
            refund_id=42,
            refund_reference=" ",
            outcome="SUCCESS",
            provider_response={"provider_reference": "PROVIDER-456"},
        )

    confirm_core.assert_not_called()
