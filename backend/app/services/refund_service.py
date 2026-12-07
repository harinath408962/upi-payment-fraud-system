
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.merchant import Merchant
from app.models.payment_transaction import PaymentTransaction
from app.models.refund import Refund
from app.models.merchant_recovery import MerchantRecovery
from app.models.settlement import Settlement
from app.models.settlement_item import SettlementItem

from app.services.refund_provider_simulator import (
    simulate_provider_refund_response,
)
from app.services.refund_posting_service import (
    post_successful_refund,
)
from app.services.outbox_service import create_outbox_event


MAX_AMOUNT = Decimal("9999999999.99")
ACTIVE_REFUND_STATUSES = {"REQUESTED", "PROCESSING", "SUCCESS"}
PROVIDER_OUTCOMES = {"SUCCESS", "FAILED", "TIMEOUT", "PENDING"}


class RefundServiceError(Exception):
    def __init__(self, message: str, status_code: int):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _utc_now():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _refund_event_payload(
    refund: Refund,
    refund_status: str,
) -> dict[str, int | str | None]:
    return {
        "refund_id": refund.refund_id,
        "transaction_id": refund.transaction_id,
        "amount": format(Decimal(refund.amount), ".2f"),
        "refund_status": refund_status,
        "provider_reference": refund.provider_reference,
    }


def _get_settlement_position(
    db: Session,
    transaction_id: int,
) -> str:
    """
    Return PRE_SETTLEMENT or POST_SETTLEMENT.

    Refunds are blocked while a payment belongs to a settlement
    that has not reached its final SETTLED status.
    """

    result = db.execute(
        select(Settlement)
        .join(
            SettlementItem,
            SettlementItem.settlement_id == Settlement.settlement_id,
        )
        .where(SettlementItem.transaction_id == transaction_id)
        .with_for_update()
    ).scalar_one_or_none()

    if result is None:
        return "PRE_SETTLEMENT"

    if result.settlement_status == "SETTLED":
        return "POST_SETTLEMENT"

    raise RefundServiceError(
        "Refund cannot be processed while its settlement is not finalized",
        409,
    )

def _lock_merchant(db: Session, merchant_id: int) -> Merchant:
    merchant = db.execute(
        select(Merchant)
        .where(Merchant.merchant_id == merchant_id)
        .with_for_update()
    ).scalar_one_or_none()

    if merchant is None:
        raise RefundServiceError("Merchant not found", 404)

    if merchant.status != "ACTIVE":
        raise RefundServiceError("Merchant is not active", 403)

    return merchant

def _create_recovery_if_required(
    db: Session,
    refund: Refund,
    merchant_id: int,
    settlement_position: str,
) -> None:
    """Create a merchant recovery for a refund after settlement."""

    if settlement_position != "POST_SETTLEMENT":
        return

    existing = db.execute(
        select(MerchantRecovery).where(
            MerchantRecovery.refund_id == refund.refund_id
        )
    ).scalar_one_or_none()

    if existing is not None:
        return

    recovery = MerchantRecovery(
        refund_id=refund.refund_id,
        merchant_id=merchant_id,
        recovery_amount=Decimal(refund.amount),
        recovered_amount=Decimal("0.00"),
        recovery_status="OPEN",
    )

    db.add(recovery)
    db.flush()


def _post_successful_refund(
    db: Session,
    refund: Refund,
    payment: PaymentTransaction,
    settlement_position: str,
) -> None:
    """Post refund ledger entries and any required recovery."""

    post_successful_refund(
        db,
        refund,
        payment.merchant_id,
    )

    _create_recovery_if_required(
        db,
        refund,
        payment.merchant_id,
        settlement_position,
    )


def create_refund(
    db: Session,
    transaction_id: int,
    amount: Decimal,
    idempotency_key: str,
    outcome: str,
) -> Refund:
    """
    Create and simulate a refund request.

    SUCCESS:
        Mark successful, post compensating ledger entries,
        and create recovery if the payment was already settled.

    FAILED:
        Mark failed without ledger entries.

    TIMEOUT/PENDING:
        Keep PROCESSING for later provider confirmation.
    """

    if outcome not in PROVIDER_OUTCOMES:
        raise RefundServiceError("Invalid provider refund outcome", 400)

    if not idempotency_key or not idempotency_key.strip():
        raise RefundServiceError("Idempotency-Key is required", 400)

    try:
        amount = Decimal(str(amount))
    except Exception as exc:
        raise RefundServiceError("Invalid refund amount", 422) from exc

    if (
        not amount.is_finite()
        or amount <= Decimal("0.00")
        or amount > MAX_AMOUNT
    ):
        raise RefundServiceError(
            "Refund amount is outside the supported range",
            422,
        )

    try:
        initial_payment = db.execute(
            select(PaymentTransaction).where(
                PaymentTransaction.transaction_id == transaction_id
            )
        ).scalar_one_or_none()

        if initial_payment is None:
            raise RefundServiceError("Payment not found", 404)

        _lock_merchant(db, initial_payment.merchant_id)

        payment = db.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.transaction_id == transaction_id)
            .with_for_update()
        ).scalar_one_or_none()

        if payment is None:
            raise RefundServiceError("Payment not found", 404)

        existing_refund = db.execute(
            select(Refund).where(
                Refund.transaction_id == transaction_id,
                Refund.idempotency_key == idempotency_key,
            )
        ).scalar_one_or_none()

        if existing_refund is not None:
            if Decimal(existing_refund.amount) != amount:
                raise RefundServiceError(
                    "Idempotency key was already used with a different amount",
                    409,
                )

            return existing_refund

        if payment.transaction_status != "SUCCESS":
            raise RefundServiceError(
                "Only successful payments can be refunded",
                409,
            )

        settlement_position = _get_settlement_position(
            db,
            transaction_id,
        )

        previous_refunds = db.execute(
            select(Refund).where(
                Refund.transaction_id == transaction_id,
                Refund.refund_status.in_(ACTIVE_REFUND_STATUSES),
            )
        ).scalars().all()

        already_refunded_or_reserved = sum(
            (Decimal(item.amount) for item in previous_refunds),
            Decimal("0.00"),
        )

        remaining_amount = (
            Decimal(payment.amount) - already_refunded_or_reserved
        )

        if amount > remaining_amount:
            raise RefundServiceError(
                f"Refund exceeds remaining refundable amount: "
                f"{remaining_amount}",
                422,
            )

        refund = Refund(
            transaction_id=transaction_id,
            refund_reference=f"REF-{__import__('uuid').uuid4().hex.upper()}",
            idempotency_key=idempotency_key,
            amount=amount,
            refund_status="PROCESSING",
            provider_name="RAZORPAY_SIMULATOR",
        )

        db.add(refund)
        db.flush()

        provider_result = simulate_provider_refund_response(
            outcome,
            refund.refund_reference,
        )

        refund.provider_reference = provider_result["provider_reference"]

        # A timeout means there was no provider acknowledgement.
        refund.provider_response = (
            None if outcome == "TIMEOUT" else provider_result
        )

        if outcome == "SUCCESS":
            refund.refund_status = "SUCCESS"
            refund.completed_at = _utc_now()

            _post_successful_refund(
                db,
                refund,
                payment,
                settlement_position,
            )

        elif outcome == "FAILED":
            refund.refund_status = "FAILED"
            refund.completed_at = _utc_now()

        create_outbox_event(
            db=db,
            aggregate_type="REFUND",
            aggregate_id=refund.refund_id,
            transaction_id=refund.transaction_id,
            event_type="REFUND_REQUESTED",
            payload=_refund_event_payload(refund, "PROCESSING"),
        )

        if outcome == "SUCCESS":
            terminal_event_type = "REFUND_SUCCEEDED"
        elif outcome == "FAILED":
            terminal_event_type = "REFUND_FAILED"
        else:
            terminal_event_type = None

        if terminal_event_type is not None:
            create_outbox_event(
                db=db,
                aggregate_type="REFUND",
                aggregate_id=refund.refund_id,
                transaction_id=refund.transaction_id,
                event_type=terminal_event_type,
                payload=_refund_event_payload(
                    refund,
                    refund.refund_status,
                ),
            )

        db.commit()
        db.refresh(refund)

        return refund

    except RefundServiceError:
        db.rollback()
        raise

    except IntegrityError as exc:
        db.rollback()
        raise RefundServiceError(
            "Refund conflicts with an existing database record",
            409,
        ) from exc

    except Exception:
        db.rollback()
        raise


def _confirm_refund_core(
    db: Session,
    refund_id: int,
    outcome: str,
    provider_response: dict,
    *,
    refund_reference: str | None = None,
    allow_simulator_reference: bool = False,
) -> Refund:
    """Apply a confirmed provider result without owning the transaction."""
    if outcome not in {"SUCCESS", "FAILED"}:
        raise RefundServiceError(
            "Refund confirmation must be SUCCESS or FAILED",
            400,
        )

    if not isinstance(provider_response, dict):
        raise RefundServiceError("Invalid provider refund response", 400)

    if not allow_simulator_reference and (
        not isinstance(refund_reference, str)
        or not refund_reference.strip()
    ):
        raise RefundServiceError("Refund reference is required", 400)

    provider_reference = provider_response.get("provider_reference")
    if not isinstance(provider_reference, str) or not provider_reference.strip():
        raise RefundServiceError("Provider refund reference is required", 400)

    initial_refund = db.execute(
        select(Refund).where(Refund.refund_id == refund_id)
    ).scalar_one_or_none()

    if initial_refund is None:
        raise RefundServiceError("Refund not found", 404)

    initial_refund_reference = initial_refund.refund_reference
    initial_payment = db.execute(
        select(PaymentTransaction).where(
            PaymentTransaction.transaction_id == initial_refund.transaction_id
        )
    ).scalar_one_or_none()

    if initial_payment is None:
        raise RefundServiceError("Original payment not found", 404)

    _lock_merchant(db, initial_payment.merchant_id)

    payment = db.execute(
        select(PaymentTransaction)
        .where(
            PaymentTransaction.transaction_id
            == initial_refund.transaction_id
        )
        .with_for_update()
    ).scalar_one_or_none()

    if payment is None:
        raise RefundServiceError("Original payment not found", 404)

    refund = db.execute(
        select(Refund)
        .where(Refund.refund_id == refund_id)
        .with_for_update()
    ).scalar_one_or_none()

    if refund is None:
        raise RefundServiceError("Refund not found", 404)

    if (
        refund.transaction_id != initial_refund.transaction_id
        or refund.refund_reference != initial_refund_reference
    ):
        raise RefundServiceError(
            "Refund reference changed during confirmation",
            409,
        )

    response_refund_reference = provider_response.get("refund_reference")
    if (
        refund_reference is not None
        and response_refund_reference is not None
        and refund_reference != response_refund_reference
    ):
        raise RefundServiceError(
            "Provider refund reference does not match the refund",
            409,
        )
    expected_refund_reference = (
        refund_reference
        if refund_reference is not None
        else response_refund_reference
    )
    if (
        expected_refund_reference is not None
        and refund.refund_reference != expected_refund_reference
    ):
        raise RefundServiceError(
            "Provider refund reference does not match the refund",
            409,
        )

    if refund.refund_status != "PROCESSING":
        raise RefundServiceError(
            f"Cannot confirm refund from status: {refund.refund_status}",
            409,
        )

    settlement_position = _get_settlement_position(
        db,
        payment.transaction_id,
    )

    if refund.provider_reference is None:
        refund.provider_reference = provider_reference
    elif refund.provider_reference != provider_reference:
        if not allow_simulator_reference:
            raise RefundServiceError(
                "Provider reference does not match the refund",
                409,
            )
        provider_reference = refund.provider_reference

    provider_result = dict(provider_response)
    provider_result["provider_reference"] = provider_reference
    refund.provider_response = provider_result

    refund.refund_status = outcome
    refund.completed_at = _utc_now()

    if outcome == "SUCCESS":
        _post_successful_refund(
            db,
            refund,
            payment,
            settlement_position,
        )

    create_outbox_event(
        db=db,
        aggregate_type="REFUND",
        aggregate_id=refund.refund_id,
        transaction_id=refund.transaction_id,
        event_type=(
            "REFUND_SUCCEEDED"
            if outcome == "SUCCESS"
            else "REFUND_FAILED"
        ),
        payload=_refund_event_payload(
            refund,
            refund.refund_status,
        ),
    )
    db.flush()

    return refund


def process_provider_refund_webhook_result(
    db: Session,
    refund_id: int,
    refund_reference: str,
    outcome: str,
    provider_response: dict,
) -> Refund:
    """Apply a verified provider refund result inside the caller's transaction."""
    if not isinstance(refund_reference, str) or not refund_reference.strip():
        raise RefundServiceError("Refund reference is required", 400)

    try:
        return _confirm_refund_core(
            db,
            refund_id,
            outcome,
            provider_response,
            refund_reference=refund_reference,
        )
    except IntegrityError as error:
        raise RefundServiceError(
            "Provider refund result conflicts with an existing record",
            409,
        ) from error


def confirm_refund(
    db: Session,
    refund_id: int,
    outcome: str,
) -> Refund:
    """Confirm a pending or timed-out refund with a final outcome."""

    if outcome not in {"SUCCESS", "FAILED"}:
        raise RefundServiceError(
            "Refund confirmation must be SUCCESS or FAILED",
            400,
        )

    try:
        refund_reference = db.execute(
            select(Refund.refund_reference).where(
                Refund.refund_id == refund_id
            )
        ).scalar_one_or_none()
        if refund_reference is None:
            raise RefundServiceError("Refund not found", 404)

        provider_result = simulate_provider_refund_response(
            outcome,
            refund_reference,
        )
        refund = _confirm_refund_core(
            db,
            refund_id,
            outcome,
            provider_result,
            allow_simulator_reference=True,
        )
        db.commit()
        db.refresh(refund)

        return refund

    except RefundServiceError:
        db.rollback()
        raise

    except IntegrityError as exc:
        db.rollback()
        raise RefundServiceError(
            "Refund confirmation conflicts with an existing record",
            409,
        ) from exc

    except Exception:
        db.rollback()
        raise
