
from datetime import datetime, timezone
from decimal import Decimal
from uuid import uuid4

from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.merchant import Merchant
from app.models.payment_transaction import PaymentTransaction
from app.models.ledger_transaction import LedgerTransaction
from app.models.settlement import Settlement
from app.models.settlement_item import SettlementItem
from app.models.refund import Refund
from app.models.merchant_recovery import MerchantRecovery
from app.models.settlement_recovery_allocation import (
    SettlementRecoveryAllocation,
)

from app.services.settlement_posting_service import (
    post_successful_settlement,
)
from app.services.outbox_service import create_outbox_event

MAX_AMOUNT = Decimal("9999999999.99")
ZERO = Decimal("0.00")
ACTIVE_REFUND_STATUSES = {"REQUESTED", "PROCESSING"}


class SettlementServiceError(Exception):
    def __init__(self, message: str, status_code: int):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _settlement_event_payload(settlement: Settlement) -> dict:
    return {
        "settlement_id": settlement.settlement_id,
        "merchant_id": settlement.merchant_id,
        "settlement_reference": settlement.settlement_reference,
        "settlement_status": settlement.settlement_status,
        "gross_amount": format(Decimal(settlement.gross_amount), ".2f"),
        "adjustment_amount": format(
            Decimal(settlement.adjustment_amount),
            ".2f",
        ),
        "net_amount": format(Decimal(settlement.net_amount), ".2f"),
    }


def _lock_merchant(db: Session, merchant_id: int) -> Merchant:
    merchant = db.execute(
        select(Merchant)
        .where(Merchant.merchant_id == merchant_id)
        .with_for_update()
    ).scalar_one_or_none()

    if merchant is None:
        raise SettlementServiceError("Merchant not found", 404)

    if merchant.status != "ACTIVE":
        raise SettlementServiceError("Merchant is not active", 403)

    return merchant


def _successful_refund_total(
    db: Session,
    transaction_id: int,
) -> Decimal:
    refunds = db.execute(
        select(Refund.amount).where(
            Refund.transaction_id == transaction_id,
            Refund.refund_status == "SUCCESS",
        )
    ).scalars().all()

    return sum((Decimal(amount) for amount in refunds), ZERO)


def _has_active_refund(
    db: Session,
    transaction_id: int,
) -> bool:
    active_refund = db.execute(
        select(Refund.refund_id).where(
            Refund.transaction_id == transaction_id,
            Refund.refund_status.in_(ACTIVE_REFUND_STATUSES),
        ).limit(1)
    ).scalar_one_or_none()

    return active_refund is not None


def _validate_settlement_items(
    db: Session,
    settlement: Settlement,
) -> None:
    """Validate payment allocations and recovery deductions before payout."""

    rows = db.execute(
        select(SettlementItem, PaymentTransaction)
        .join(
            PaymentTransaction,
            PaymentTransaction.transaction_id
            == SettlementItem.transaction_id,
        )
        .where(
            SettlementItem.settlement_id == settlement.settlement_id
        )
    ).all()

    if not rows:
        raise SettlementServiceError(
            "Settlement has no allocated payment items",
            409,
        )

    allocated_total = ZERO

    for item, payment in rows:
        if payment.merchant_id != settlement.merchant_id:
            raise SettlementServiceError(
                "Settlement contains a payment from another merchant",
                409,
            )

        if payment.transaction_status != "SUCCESS":
            raise SettlementServiceError(
                "Settlement contains a payment that is not successful",
                409,
            )

        if _has_active_refund(db, payment.transaction_id):
            raise SettlementServiceError(
                "Settlement contains a payment with a pending refund",
                409,
            )

        successful_refunds = _successful_refund_total(
            db,
            payment.transaction_id,
        )
        expected_allocation = Decimal(payment.amount) - successful_refunds
        allocated_amount = Decimal(item.allocated_amount)

        if (
            not allocated_amount.is_finite()
            or allocated_amount <= ZERO
            or allocated_amount != expected_allocation
        ):
            raise SettlementServiceError(
                "Settlement item allocation does not match the "
                "payment amount after successful refunds",
                409,
            )

        allocated_total += allocated_amount

        has_payment_posting = db.execute(
            select(LedgerTransaction.ledger_transaction_id).where(
                LedgerTransaction.transaction_id == payment.transaction_id,
                LedgerTransaction.posting_type == "PAYMENT",
                LedgerTransaction.settlement_id.is_(None),
            )
        ).scalar_one_or_none()

        if has_payment_posting is None:
            raise SettlementServiceError(
                "Settlement contains a payment without a ledger posting",
                409,
            )

    allocation_rows = db.execute(
        select(
            SettlementRecoveryAllocation,
            MerchantRecovery,
        )
        .join(
            MerchantRecovery,
            MerchantRecovery.recovery_id
            == SettlementRecoveryAllocation.recovery_id,
        )
        .where(
            SettlementRecoveryAllocation.settlement_id
            == settlement.settlement_id
        )
        .with_for_update()
    ).all()

    recovery_total = ZERO

    for allocation, recovery in allocation_rows:
        allocated_recovery = Decimal(allocation.allocated_amount)
        outstanding = (
            Decimal(recovery.recovery_amount)
            - Decimal(recovery.recovered_amount)
        )

        if recovery.merchant_id != settlement.merchant_id:
            raise SettlementServiceError(
                "Settlement contains a recovery from another merchant",
                409,
            )

        if (
            not allocated_recovery.is_finite()
            or allocated_recovery <= ZERO
            or allocated_recovery > outstanding
        ):
            raise SettlementServiceError(
                "Settlement recovery allocation is invalid",
                409,
            )

        recovery_total += allocated_recovery

    gross_amount = Decimal(settlement.gross_amount)
    adjustment_amount = Decimal(settlement.adjustment_amount)
    net_amount = Decimal(settlement.net_amount)

    if (
        not gross_amount.is_finite()
        or not adjustment_amount.is_finite()
        or not net_amount.is_finite()
        or allocated_total != gross_amount
        or adjustment_amount != -recovery_total
        or gross_amount + adjustment_amount != net_amount
        or net_amount <= ZERO
        or net_amount > MAX_AMOUNT
    ):
        raise SettlementServiceError(
            "Settlement financial totals failed validation",
            409,
        )


def _get_available_recoveries(
    db: Session,
    merchant_id: int,
) -> list[MerchantRecovery]:
    """
    Return outstanding recoveries not already reserved by an unfinished
    settlement. Settled allocations may be followed by another allocation
    for the remaining outstanding amount.
    """

    reserved_in_another_batch = exists(
        select(SettlementRecoveryAllocation.allocation_id)
        .join(
            Settlement,
            Settlement.settlement_id
            == SettlementRecoveryAllocation.settlement_id,
        )
        .where(
            SettlementRecoveryAllocation.recovery_id
            == MerchantRecovery.recovery_id,
            Settlement.settlement_status.in_(
                {"CREATED", "PROCESSING", "FAILED"}
            ),
        )
    )

    return db.execute(
        select(MerchantRecovery)
        .where(
            MerchantRecovery.merchant_id == merchant_id,
            MerchantRecovery.recovery_status.in_(
                {"OPEN", "PARTIALLY_RECOVERED"}
            ),
            ~reserved_in_another_batch,
        )
        .order_by(MerchantRecovery.recovery_id)
        .with_for_update()
    ).scalars().all()


def create_settlement_batch(
    db: Session,
    merchant_id: int,
) -> Settlement:
    """
    Create one settlement batch containing eligible successful payments.

    Successful pre-settlement refunds reduce payment allocations.
    Pending refunds temporarily exclude their payment from this batch.
    Outstanding post-settlement refunds reduce the future payout through
    recovery allocations.
    """

    try:
        # Merchant lock serializes settlement creation with refund operations.
        _lock_merchant(db, merchant_id)

        has_payment_posting = exists(
            select(LedgerTransaction.ledger_transaction_id).where(
                LedgerTransaction.transaction_id
                == PaymentTransaction.transaction_id,
                LedgerTransaction.posting_type == "PAYMENT",
                LedgerTransaction.settlement_id.is_(None),
            )
        )

        already_settled = exists(
            select(SettlementItem.settlement_item_id).where(
                SettlementItem.transaction_id
                == PaymentTransaction.transaction_id
            )
        )

        eligible_payments = db.execute(
            select(PaymentTransaction)
            .where(
                PaymentTransaction.merchant_id == merchant_id,
                PaymentTransaction.transaction_status == "SUCCESS",
                has_payment_posting,
                ~already_settled,
            )
            .order_by(PaymentTransaction.transaction_id)
            .with_for_update()
        ).scalars().all()

        payment_allocations = []

        for payment in eligible_payments:
            # A payment with an unresolved refund must wait until that
            # refund is confirmed or failed.
            if _has_active_refund(db, payment.transaction_id):
                continue

            successful_refunds = _successful_refund_total(
                db,
                payment.transaction_id,
            )

            allocation_amount = Decimal(payment.amount) - successful_refunds

            if allocation_amount < ZERO:
                raise SettlementServiceError(
                    "Successful refunds exceed the original payment amount",
                    409,
                )

            if allocation_amount > ZERO:
                payment_allocations.append(
                    (payment, allocation_amount)
                )

        if not payment_allocations:
            raise SettlementServiceError(
                "No eligible successful payment amounts available "
                "for settlement",
                409,
            )

        gross_amount = sum(
            (amount for _, amount in payment_allocations),
            ZERO,
        )

        if (
            not gross_amount.is_finite()
            or gross_amount <= ZERO
            or gross_amount > MAX_AMOUNT
        ):
            raise SettlementServiceError(
                "Settlement amount is outside the supported range",
                422,
            )

        # Reserve outstanding recoveries against this settlement.
        recoveries = _get_available_recoveries(db, merchant_id)

        remaining_gross = gross_amount
        recovery_allocations = []

        for recovery in recoveries:
            outstanding = (
                Decimal(recovery.recovery_amount)
                - Decimal(recovery.recovered_amount)
            )

            if outstanding <= ZERO:
                continue

            amount_to_allocate = min(outstanding, remaining_gross)

            if amount_to_allocate > ZERO:
                recovery_allocations.append(
                    (recovery, amount_to_allocate)
                )
                remaining_gross -= amount_to_allocate

            if remaining_gross == ZERO:
                break

        total_recovery = sum(
            (amount for _, amount in recovery_allocations),
            ZERO,
        )

        adjustment_amount = -total_recovery
        net_amount = gross_amount + adjustment_amount

        # Do not create a zero-payout batch. Leave payments unallocated
        # and recoveries outstanding for a future batch.
        if net_amount <= ZERO:
            raise SettlementServiceError(
                "Outstanding merchant recoveries currently absorb "
                "the entire eligible settlement amount",
                409,
            )

        if net_amount > MAX_AMOUNT:
            raise SettlementServiceError(
                "Net settlement amount is outside the supported range",
                422,
            )

        settlement = Settlement(
            merchant_id=merchant_id,
            settlement_reference=f"SET-{uuid4().hex.upper()}",
            gross_amount=gross_amount,
            adjustment_amount=adjustment_amount,
            net_amount=net_amount,
            settlement_status="CREATED",
        )

        db.add(settlement)
        db.flush()

        settlement_items = [
            SettlementItem(
                settlement_id=settlement.settlement_id,
                transaction_id=payment.transaction_id,
                allocated_amount=amount,
            )
            for payment, amount in payment_allocations
        ]

        db.add_all(settlement_items)

        recovery_records = [
            SettlementRecoveryAllocation(
                settlement_id=settlement.settlement_id,
                recovery_id=recovery.recovery_id,
                allocated_amount=amount,
            )
            for recovery, amount in recovery_allocations
        ]

        db.add_all(recovery_records)
        db.flush()

        payload = _settlement_event_payload(settlement)
        payload["payment_transaction_ids"] = [
            payment.transaction_id
            for payment, _ in payment_allocations
        ]
        payload["recovery_allocations"] = [
            {
                "allocation_id": allocation.allocation_id,
                "recovery_id": allocation.recovery_id,
                "allocated_amount": format(
                    Decimal(allocation.allocated_amount),
                    ".2f",
                ),
            }
            for allocation in recovery_records
        ]

        create_outbox_event(
            db=db,
            aggregate_type="SETTLEMENT",
            aggregate_id=settlement.settlement_id,
            event_type="SETTLEMENT_CREATED",
            payload=payload,
        )

        db.commit()
        db.refresh(settlement)

        return settlement

    except SettlementServiceError:
        db.rollback()
        raise

    except IntegrityError as exc:
        db.rollback()

        if "uq_settlement_item_transaction" in str(exc.orig):
            raise SettlementServiceError(
                "One or more payments have already been allocated "
                "to a settlement",
                409,
            ) from exc

        raise

    except Exception:
        db.rollback()
        raise


def start_settlement_processing(
    db: Session,
    settlement_id: int,
) -> Settlement:
    """Start a payout or retry a previously failed payout."""

    try:
        initial = db.execute(
            select(Settlement).where(
                Settlement.settlement_id == settlement_id
            )
        ).scalar_one_or_none()

        if initial is None:
            raise SettlementServiceError("Settlement not found", 404)

        _lock_merchant(db, initial.merchant_id)

        settlement = db.execute(
            select(Settlement)
            .where(Settlement.settlement_id == settlement_id)
            .with_for_update()
        ).scalar_one_or_none()

        if settlement is None:
            raise SettlementServiceError("Settlement not found", 404)

        if settlement.settlement_status not in {"CREATED", "FAILED"}:
            raise SettlementServiceError(
                f"Cannot process settlement from status: "
                f"{settlement.settlement_status}",
                409,
            )

        previous_status = settlement.settlement_status
        settlement.settlement_status = "PROCESSING"

        payload = _settlement_event_payload(settlement)
        payload["previous_status"] = previous_status

        create_outbox_event(
            db=db,
            aggregate_type="SETTLEMENT",
            aggregate_id=settlement.settlement_id,
            event_type="SETTLEMENT_PROCESSING_STARTED",
            payload=payload,
        )

        db.commit()
        db.refresh(settlement)

        return settlement

    except SettlementServiceError:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise


def _finalize_recovery_allocations(
    db: Session,
    settlement: Settlement,
) -> None:
    """Apply recovery amounts only after the payout succeeds."""

    allocations = db.execute(
        select(
            SettlementRecoveryAllocation,
            MerchantRecovery,
        )
        .join(
            MerchantRecovery,
            MerchantRecovery.recovery_id
            == SettlementRecoveryAllocation.recovery_id,
        )
        .where(
            SettlementRecoveryAllocation.settlement_id
            == settlement.settlement_id
        )
        .with_for_update()
    ).all()

    for allocation, recovery in allocations:
        amount = Decimal(allocation.allocated_amount)
        outstanding = (
            Decimal(recovery.recovery_amount)
            - Decimal(recovery.recovered_amount)
        )

        if amount <= ZERO or amount > outstanding:
            raise SettlementServiceError(
                "Recovery allocation exceeds the outstanding recovery",
                409,
            )

        recovery.recovered_amount = (
            Decimal(recovery.recovered_amount) + amount
        )

        if recovery.recovered_amount == recovery.recovery_amount:
            recovery.recovery_status = "RECOVERED"
        else:
            recovery.recovery_status = "PARTIALLY_RECOVERED"


def confirm_settlement(
    db: Session,
    settlement_id: int,
    outcome: str,
) -> Settlement:
    """
    Confirm the simulated payout result.

    SUCCESS:
        Validate allocations, post the settlement ledger transaction,
        and finalize recovery allocations atomically.

    FAILED:
        Mark FAILED without posting ledger entries or collecting
        recoveries. The same batch can be retried.
    """

    if outcome not in {"SUCCESS", "FAILED"}:
        raise SettlementServiceError(
            "Invalid settlement outcome",
            400,
        )

    try:
        initial = db.execute(
            select(Settlement).where(
                Settlement.settlement_id == settlement_id
            )
        ).scalar_one_or_none()

        if initial is None:
            raise SettlementServiceError("Settlement not found", 404)

        _lock_merchant(db, initial.merchant_id)

        settlement = db.execute(
            select(Settlement)
            .where(Settlement.settlement_id == settlement_id)
            .with_for_update()
        ).scalar_one_or_none()

        if settlement is None:
            raise SettlementServiceError("Settlement not found", 404)

        if settlement.settlement_status != "PROCESSING":
            raise SettlementServiceError(
                f"Cannot confirm settlement from status: "
                f"{settlement.settlement_status}",
                409,
            )

        if outcome == "FAILED":
            settlement.settlement_status = "FAILED"

        else:
            _validate_settlement_items(db, settlement)

            # Update status before ledger posting.
            settlement.settlement_status = "SETTLED"
            settlement.settled_at = (
                datetime.now(timezone.utc).replace(tzinfo=None)
            )

            # Both operations remain in the same SQL transaction.
            post_successful_settlement(db, settlement)
            _finalize_recovery_allocations(db, settlement)

            db.flush()
            db.refresh(settlement, attribute_names=["settled_at"])

        event_payload = _settlement_event_payload(settlement)
        if outcome == "SUCCESS":
            event_payload["settled_at"] = settlement.settled_at.isoformat(
                timespec="seconds"
            )

        create_outbox_event(
            db=db,
            aggregate_type="SETTLEMENT",
            aggregate_id=settlement.settlement_id,
            event_type=(
                "SETTLEMENT_SUCCEEDED"
                if outcome == "SUCCESS"
                else "SETTLEMENT_FAILED"
            ),
            payload=event_payload,
        )

        db.commit()
        db.refresh(settlement)

        return settlement

    except SettlementServiceError:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise
