from typing import Literal

from pydantic import (
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)


ProviderWebhookEventType = Literal[
    "payment.status_updated",
    "refund.status_updated",
]
ProviderWebhookOutcome = Literal["SUCCESS", "FAILED"]


class _WebhookEventData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_reference: str = Field(min_length=1, max_length=100)
    outcome: ProviderWebhookOutcome
    message: str = Field(min_length=1, max_length=255)

    @field_validator("provider_reference", "message")
    @classmethod
    def reject_blank_or_surrounding_whitespace(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError("value must not be blank or padded with whitespace")
        return value


class PaymentWebhookEventData(_WebhookEventData):
    attempt_reference: str = Field(min_length=1, max_length=100)

    @field_validator("attempt_reference")
    @classmethod
    def reject_blank_or_surrounding_whitespace(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError(
                "attempt_reference must not be blank or padded with whitespace"
            )
        return value


class RefundWebhookEventData(_WebhookEventData):
    refund_reference: str = Field(min_length=1, max_length=100)

    @field_validator("refund_reference")
    @classmethod
    def reject_blank_or_surrounding_whitespace(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError(
                "refund_reference must not be blank or padded with whitespace"
            )
        return value


class ProviderWebhookEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider_event_id: str = Field(min_length=1, max_length=256)
    provider: Literal["RAZORPAY_SIMULATOR"]
    event_type: ProviderWebhookEventType
    event_timestamp: AwareDatetime
    data: PaymentWebhookEventData | RefundWebhookEventData

    @field_validator("provider_event_id")
    @classmethod
    def reject_blank_or_surrounding_whitespace(cls, value: str) -> str:
        if not value.strip() or value != value.strip():
            raise ValueError(
                "provider_event_id must not be blank or padded with whitespace"
            )
        return value

    @model_validator(mode="after")
    def validate_event_data_type(self):
        expected_data_type = (
            PaymentWebhookEventData
            if self.event_type == "payment.status_updated"
            else RefundWebhookEventData
        )
        if not isinstance(self.data, expected_data_type):
            raise ValueError("data does not match event_type")
        return self
