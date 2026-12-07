from datetime import datetime, timezone
from typing import Literal

from sqlalchemy import select, func
from sqlalchemy.orm import Session

from app.models.outbox_event import OutboxEvent
from app.models.payment_attempt import (
    PaymentAttempt,
    generate_attempt_reference,
)
from app.models.payment_transaction import PaymentTransaction
from app.models.retry_attempt import RetryAttempt

from app.services.provider_simulator import (
    ProviderOutcome,
    simulate_provider_response,
)
from app.services.payment_service import PaymentServiceError
from app.services.ledger_posting_service import post_successful_payment
from app.services.outbox_service import create_outbox_event


ALLOWED_PAYMENT_TRANSITIONS = {
    "CREATED": {"PENDING", "CANCELLED"},
    "PENDING": {"SUCCESS", "FAILED", "CANCELLED"},
    "FAILED": {"PENDING"},
    "SUCCESS": set(),
    "CANCELLED": set()
}


def transition_payment(payment, new_status):
    current_status = payment.transaction_status

    if new_status not in ALLOWED_PAYMENT_TRANSITIONS.get(
        current_status, set()
    ):
        raise PaymentServiceError(
            f"Invalid payment transition: {current_status} -> {new_status}",
            409
        )

    payment.transaction_status = new_status
    payment.updated_at = func.now()


def process_provider_payment(
    db: Session,
    transaction_id: int,
    outcome: ProviderOutcome,
) -> PaymentTransaction:

    allowed_outcomes = {"SUCCESS", "FAILED", "TIMEOUT", "PENDING"}

    if outcome not in allowed_outcomes:
        raise PaymentServiceError("Invalid provider outcome", 400)

    try:
        payment = db.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.transaction_id == transaction_id)
            .with_for_update()
        ).scalar_one_or_none()

        if payment is None:
            raise PaymentServiceError("Payment not found", 404)

        previous_status = payment.transaction_status

        if previous_status not in {"CREATED", "FAILED"}:
            raise PaymentServiceError(
                f"Cannot process provider payment from status: {previous_status}",
                409
            )

        retry_record = None
        if previous_status == "FAILED":
            previous_attempt = db.execute(
                select(PaymentAttempt)
                .where(PaymentAttempt.transaction_id == transaction_id)
                .order_by(PaymentAttempt.attempt_number.desc())
                .limit(1)
                .with_for_update()
            ).scalars().first()
            previous_response = (
                previous_attempt.provider_response
                if previous_attempt is not None
                else None
            )
            if (
                not isinstance(previous_response, dict)
                or previous_response.get("outcome") != "FAILED"
                or previous_attempt.response_at is None
                or not previous_attempt.provider_reference
            ):
                raise PaymentServiceError(
                    "The previous provider attempt has no definitive failure",
                    409,
                )

            attempt_number = previous_attempt.attempt_number + 1
            previous_retry_count = db.execute(
                select(func.max(RetryAttempt.retry_number))
                .where(RetryAttempt.transaction_id == transaction_id)
            ).scalar_one_or_none()

            retry_record = RetryAttempt(
                transaction_id=transaction_id,
                retry_number=(previous_retry_count or 0) + 1,
                retry_source="SYSTEM",
                retry_reason="Retry after previous provider failure",
                retry_status="REQUESTED"
            )

            db.add(retry_record)
        else:
            previous_attempt_count = db.execute(
                select(func.max(PaymentAttempt.attempt_number))
                .where(PaymentAttempt.transaction_id == transaction_id)
            ).scalar_one_or_none()
            attempt_number = (previous_attempt_count or 0) + 1

        attempt_reference = generate_attempt_reference()
        attempt = PaymentAttempt(
            transaction_id=transaction_id,
            attempt_number=attempt_number,
            attempt_reference=attempt_reference,
        )
        db.add(attempt)
        transition_payment(payment, "PENDING")
        db.flush()

        create_outbox_event(
            db=db,
            aggregate_type="PAYMENT",
            aggregate_id=transaction_id,
            transaction_id=transaction_id,
            event_type="PAYMENT_ATTEMPT_STARTED",
            payload={
                "transaction_id": transaction_id,
                "status": payment.transaction_status,
                "attempt_number": attempt_number,
                "attempt_reference": attempt_reference,
            },
        )
        db.commit()
    except PaymentServiceError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise

    try:
        # A crash after the phase-one commit leaves this attempt pending for
        # explicit resolution; it must not be replaced with a new attempt.
        provider_result = simulate_provider_response(
            outcome,
            attempt_reference,
        )
        if provider_result.get("attempt_reference") != attempt_reference:
            raise PaymentServiceError(
                "Simulator returned a mismatched attempt reference",
                502,
            )

        if outcome in {"SUCCESS", "FAILED"}:
            payment = _confirm_provider_payment_core(
                db,
                attempt_reference,
                outcome,
                provider_result,
            )
            db.commit()
            db.refresh(payment)
            return payment

        return _record_pending_provider_result(
            db,
            attempt_reference,
            outcome,
            provider_result,
        )
    except PaymentServiceError:
        db.rollback()
        raise
    except Exception:
        db.rollback()
        raise


def _lock_current_attempt(
    db: Session,
    attempt_reference: str,
) -> tuple[PaymentTransaction, PaymentAttempt]:
    if (
        not isinstance(attempt_reference, str)
        or not attempt_reference.strip()
    ):
        raise PaymentServiceError("Attempt reference is required", 400)

    initial_attempt = db.execute(
        select(PaymentAttempt).where(
            PaymentAttempt.attempt_reference == attempt_reference
        )
    ).scalar_one_or_none()
    if initial_attempt is None:
        raise PaymentServiceError("Payment attempt not found", 404)

    payment = db.execute(
        select(PaymentTransaction)
        .where(
            PaymentTransaction.transaction_id
            == initial_attempt.transaction_id
        )
        .with_for_update()
    ).scalar_one_or_none()
    if payment is None:
        raise PaymentServiceError("Payment not found", 404)

    current_attempt = db.execute(
        select(PaymentAttempt)
        .where(
            PaymentAttempt.transaction_id == payment.transaction_id
        )
        .order_by(PaymentAttempt.attempt_number.desc())
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalars().first()
    if current_attempt is None:
        raise PaymentServiceError("No provider attempt found for this payment", 409)
    if current_attempt.attempt_reference != attempt_reference:
        raise PaymentServiceError(
            "Provider callback does not match the current payment attempt",
            409,
        )

    return payment, current_attempt


def process_provider_webhook_result(
    db: Session,
    transaction_id: int,
    attempt_reference: str,
    outcome: str,
    provider_response: dict,
    provider_event_id: str,
) -> tuple[PaymentTransaction, bool]:
    if outcome not in {"SUCCESS", "FAILED"}:
        raise PaymentServiceError("Invalid confirmation outcome", 400)
    if not isinstance(provider_response, dict):
        raise PaymentServiceError("Invalid provider response", 400)
    if provider_response.get("attempt_reference") != attempt_reference:
        raise PaymentServiceError("Attempt reference does not match", 409)
    if provider_response.get("outcome") != outcome:
        raise PaymentServiceError("Provider outcome does not match", 409)

    provider_reference = provider_response.get("provider_reference")
    if not isinstance(provider_reference, str) or not provider_reference.strip():
        raise PaymentServiceError("Provider reference is required", 400)

    payment = db.execute(
        select(PaymentTransaction)
        .where(PaymentTransaction.transaction_id == transaction_id)
        .with_for_update()
    ).scalar_one_or_none()
    if payment is None:
        raise PaymentServiceError("Payment not found", 404)

    attempt = db.execute(
        select(PaymentAttempt)
        .where(
            PaymentAttempt.transaction_id == transaction_id,
            PaymentAttempt.attempt_reference == attempt_reference,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalar_one_or_none()
    if attempt is None:
        raise PaymentServiceError("Payment attempt not found", 404)

    current_attempt = db.execute(
        select(PaymentAttempt)
        .where(PaymentAttempt.transaction_id == transaction_id)
        .order_by(PaymentAttempt.attempt_number.desc())
        .limit(1)
        .with_for_update()
        .execution_options(populate_existing=True)
    ).scalars().first()
    if current_attempt is None:
        raise PaymentServiceError(
            "No provider attempt found for this payment",
            409,
        )

    if current_attempt.attempt_reference != attempt_reference:
        if outcome != "SUCCESS":
            raise PaymentServiceError(
                "Provider callback does not match the current payment attempt",
                409,
            )

        event_type = "PAYMENT_LATE_SUCCESS_RECONCILIATION_REQUIRED"
        # The payment lock serializes equivalent reconciliation checks.
        existing_events = db.execute(
            select(OutboxEvent).where(
                OutboxEvent.transaction_id == payment.transaction_id,
                OutboxEvent.event_type == event_type,
            ).with_for_update()
        ).scalars().all()
        duplicate = any(
            isinstance(event.payload, dict)
            and event.payload.get("transaction_id") == payment.transaction_id
            and event.payload.get("attempt_reference") == attempt.attempt_reference
            and event.payload.get("outcome") == outcome
            and event.payload.get("provider_reference") == provider_reference
            for event in existing_events
        )
        if not duplicate:
            create_outbox_event(
                db=db,
                aggregate_type="PAYMENT",
                aggregate_id=payment.transaction_id,
                transaction_id=payment.transaction_id,
                event_type=event_type,
                payload={
                    "transaction_id": payment.transaction_id,
                    "attempt_reference": attempt.attempt_reference,
                    "attempt_number": attempt.attempt_number,
                    "current_attempt_reference": current_attempt.attempt_reference,
                    "provider_event_id": provider_event_id,
                    "provider_reference": provider_reference,
                    "outcome": outcome,
                },
            )
        return payment, True

    return (
        _confirm_provider_payment_core(
            db,
            attempt_reference,
            outcome,
            provider_response,
        ),
        False,
    )


def _record_pending_provider_result(
    db: Session,
    attempt_reference: str,
    outcome: Literal["PENDING", "TIMEOUT"],
    provider_response: dict,
) -> PaymentTransaction:
    if outcome not in {"PENDING", "TIMEOUT"}:
        raise PaymentServiceError("Invalid pending provider outcome", 400)
    if provider_response.get("attempt_reference") != attempt_reference:
        raise PaymentServiceError("Attempt reference does not match", 409)
    if provider_response.get("outcome") != outcome:
        raise PaymentServiceError("Provider outcome does not match", 409)

    provider_reference = provider_response.get("provider_reference")
    if outcome == "TIMEOUT":
        if provider_reference is not None:
            raise PaymentServiceError(
                "A timed-out provider attempt cannot have a provider reference",
                409,
            )
    elif (
        not isinstance(provider_reference, str)
        or not provider_reference.strip()
    ):
        raise PaymentServiceError("Provider reference is required", 400)

    payment, attempt = _lock_current_attempt(db, attempt_reference)
    if payment.transaction_status in {"SUCCESS", "FAILED"}:
        event_type = "PAYMENT_PROVIDER_RESULT_AFTER_TERMINAL"
        # The payment lock serializes duplicate checks for this transaction.
        existing_events = db.execute(
            select(OutboxEvent).where(
                OutboxEvent.transaction_id == payment.transaction_id,
                OutboxEvent.event_type == event_type,
            )
        ).scalars().all()
        duplicate = any(
            isinstance(event.payload, dict)
            and event.payload.get("attempt_reference")
            == attempt.attempt_reference
            and event.payload.get("provider_outcome") == outcome
            and event.payload.get("provider_reference") == provider_reference
            for event in existing_events
        )
        if not duplicate:
            create_outbox_event(
                db=db,
                aggregate_type="PAYMENT",
                aggregate_id=payment.transaction_id,
                transaction_id=payment.transaction_id,
                event_type=event_type,
                payload={
                    "transaction_id": payment.transaction_id,
                    "attempt_reference": attempt.attempt_reference,
                    "status": payment.transaction_status,
                    "provider_outcome": outcome,
                    "provider_reference": provider_reference,
                    "provider_response": provider_response,
                },
            )
        db.commit()
        db.refresh(payment)
        return payment
    if payment.transaction_status != "PENDING":
        raise PaymentServiceError(
            f"Cannot record provider result from status: "
            f"{payment.transaction_status}",
            409,
        )

    if (
        attempt.provider_reference is not None
        and attempt.provider_reference != provider_reference
    ):
        raise PaymentServiceError(
            "Provider reference does not match the current payment attempt",
            409,
        )

    attempt.provider_reference = provider_reference
    attempt.provider_response = provider_response
    attempt.response_at = datetime.now(timezone.utc).replace(tzinfo=None)

    create_outbox_event(
        db=db,
        aggregate_type="PAYMENT",
        aggregate_id=payment.transaction_id,
        transaction_id=payment.transaction_id,
        event_type="PAYMENT_PENDING",
        payload={
            "transaction_id": payment.transaction_id,
            "status": payment.transaction_status,
            "provider_outcome": outcome,
            "attempt_number": attempt.attempt_number,
            "attempt_reference": attempt.attempt_reference,
            "provider_reference": attempt.provider_reference,
        },
    )
    db.commit()
    db.refresh(payment)
    return payment


def _confirm_provider_payment_core(
    db: Session,
    attempt_reference: str,
    outcome: str,
    provider_response: dict,
) -> PaymentTransaction:
    """Apply a confirmed provider result without owning the transaction."""
    if outcome not in {"SUCCESS", "FAILED"}:
        raise PaymentServiceError("Invalid confirmation outcome", 400)

    if not isinstance(provider_response, dict):
        raise PaymentServiceError("Invalid provider response", 400)

    if (
        not isinstance(attempt_reference, str)
        or not attempt_reference.strip()
    ):
        raise PaymentServiceError("Attempt reference is required", 400)
    if provider_response.get("attempt_reference") != attempt_reference:
        raise PaymentServiceError("Attempt reference does not match", 409)
    if provider_response.get("outcome") != outcome:
        raise PaymentServiceError("Provider outcome does not match", 409)

    provider_reference = provider_response.get("provider_reference")
    if not isinstance(provider_reference, str) or not provider_reference.strip():
        raise PaymentServiceError("Provider reference is required", 400)

    payment, attempt = _lock_current_attempt(db, attempt_reference)

    if payment.transaction_status != "PENDING":
        raise PaymentServiceError(
            f"Cannot confirm payment from status: {payment.transaction_status}",
            409,
        )

    existing_response = attempt.provider_response
    existing_outcome = (
        existing_response.get("outcome")
        if isinstance(existing_response, dict)
        else None
    )
    if (
        isinstance(existing_outcome, str)
        and existing_outcome in {"SUCCESS", "FAILED"}
    ):
        raise PaymentServiceError(
            "Provider attempt already has a terminal result",
            409,
        )

    if attempt.provider_reference is None:
        attempt.provider_reference = provider_reference
    elif attempt.provider_reference != provider_reference:
        raise PaymentServiceError(
            "Provider reference does not match the current payment attempt",
            409,
        )

    confirmation = dict(provider_response)
    confirmation["provider_reference"] = provider_reference
    attempt.provider_response = confirmation
    attempt.response_at = datetime.now(timezone.utc).replace(tzinfo=None)

    transition_payment(payment, outcome)

    retry_record = db.execute(
        select(RetryAttempt)
        .where(
            RetryAttempt.transaction_id == payment.transaction_id,
            RetryAttempt.retry_status == "REQUESTED"
        )
        .order_by(RetryAttempt.retry_number.desc())
        .with_for_update()
    ).scalars().first()

    if retry_record is not None:
        retry_record.retry_status = (
            "COMPLETED" if outcome == "SUCCESS" else "FAILED"
        )

    # Ledger posting is part of this same database transaction.
    if outcome == "SUCCESS":
        post_successful_payment(db, payment)

    create_outbox_event(
        db=db,
        aggregate_type="PAYMENT",
        aggregate_id=payment.transaction_id,
        transaction_id=payment.transaction_id,
        event_type=(
            "PAYMENT_SUCCEEDED"
            if outcome == "SUCCESS"
            else "PAYMENT_FAILED"
        ),
        payload={
            "transaction_id": payment.transaction_id,
            "status": payment.transaction_status,
            "provider_outcome": outcome,
            "attempt_number": attempt.attempt_number,
            "attempt_reference": attempt.attempt_reference,
            "provider_reference": attempt.provider_reference,
        },
    )
    db.flush()

    return payment


def confirm_provider_payment(
    db: Session,
    transaction_id: int,
    outcome: Literal["SUCCESS", "FAILED"],
) -> PaymentTransaction:
    if outcome not in {"SUCCESS", "FAILED"}:
        raise PaymentServiceError("Invalid confirmation outcome", 400)

    try:
        attempt = db.execute(
            select(PaymentAttempt)
            .where(PaymentAttempt.transaction_id == transaction_id)
            .order_by(PaymentAttempt.attempt_number.desc())
            .limit(1)
        ).scalars().first()
        if attempt is None:
            raise PaymentServiceError(
                "No provider attempt found for this payment",
                409,
            )

        attempt_reference = attempt.attempt_reference
        if (
            not isinstance(attempt_reference, str)
            or not attempt_reference.strip()
        ):
            raise PaymentServiceError(
                "Payment attempt reference is invalid",
                409,
            )

        confirmation = simulate_provider_response(
            outcome,
            attempt_reference,
        )
        if attempt.provider_reference is not None:
            confirmation["provider_reference"] = attempt.provider_reference
        payment = _confirm_provider_payment_core(
            db,
            attempt_reference,
            outcome,
            confirmation,
        )
        db.commit()
        db.refresh(payment)

        return payment

    except PaymentServiceError:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise
