
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4


RefundProviderOutcome = Literal[
    "SUCCESS",
    "FAILED",
    "TIMEOUT",
    "PENDING",
]


def simulate_provider_refund_response(
    outcome: RefundProviderOutcome,
    refund_reference: str,
) -> dict:
    """Simulate a refund response without contacting a real provider."""

    responses = {
        "SUCCESS": "Refund processed successfully",
        "FAILED": "Refund failed at simulated provider",
        "TIMEOUT": "Provider refund response timed out",
        "PENDING": "Refund is awaiting provider confirmation",
    }

    if outcome not in responses:
        raise ValueError("Invalid refund provider outcome")

    provider_reference = (
        None
        if outcome == "TIMEOUT"
        else f"RZP_REF_{uuid4().hex[:12].upper()}"
    )

    return {
        "provider": "RAZORPAY_SIMULATOR",
        "refund_reference": refund_reference,
        "provider_reference": provider_reference,
        "outcome": outcome,
        "message": responses[outcome],
        "simulated_at": datetime.now(timezone.utc).isoformat(),
    }
