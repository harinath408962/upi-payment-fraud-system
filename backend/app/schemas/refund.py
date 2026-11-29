
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class RefundCreate(BaseModel):
    transaction_id: int = Field(gt=0)
    outcome: Literal[
    "SUCCESS",
    "FAILED",
    "TIMEOUT",
    "PENDING",
]
    amount: Decimal = Field(
        gt=0,
        max_digits=12,
        decimal_places=2,
    )


class RefundResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    refund_id: int
    transaction_id: int
    refund_reference: str
    amount: Decimal
    refund_status: str
    provider_name: str
    provider_reference: str | None
    created_at: datetime
    completed_at: datetime | None


class RefundConfirmationRequest(BaseModel):
    outcome: Literal["SUCCESS", "FAILED"]
