
from datetime import datetime
from decimal import Decimal
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class SettlementCreate(BaseModel):
    merchant_id: int = Field(gt=0)


class SettlementResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    settlement_id: int
    merchant_id: int
    settlement_reference: str
    gross_amount: Decimal
    adjustment_amount: Decimal
    net_amount: Decimal
    settlement_status: str
    created_at: datetime
    settled_at: datetime | None


class SettlementConfirmationRequest(BaseModel):
    outcome: Literal["SUCCESS", "FAILED"]


class ReconciliationCreate(BaseModel):
    actual_amount: Decimal = Field(
        ge=0,
        max_digits=12,
        decimal_places=2,
    )


class ReconciliationResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    reconciliation_id: int
    settlement_id: int
    expected_amount: Decimal
    actual_amount: Decimal
    difference_amount: Decimal
    reconciliation_status: str
    executed_at: datetime
