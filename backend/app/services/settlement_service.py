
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

from app.services.settlement_posting_service import (
    post_successful_settlement,
)


MAX_AMOUNT = Decimal("9999999999.99")


class SettlementServiceError(Exception):
    def __init__(self, message: str, status_code: int):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _validate_settlement_items(
    db: Session,
    settlement: Settlement,
) -> None:
    """Validate all payments allocated to a settlement before payout."""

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

    allocated_total = Decimal("0.00")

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

        allocated_amount = Decimal(item.allocated_amount)
        payment_amount = Decimal(payment.amount)

        if (
            not allocated_amount.is_finite()
            or allocated_amount <= Decimal("0.00")
            or allocated_amount != payment_amount
        ):
            raise SettlementServiceError(
                "Settlement item allocation does not match payment amount",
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

    gross_amount = Decimal(settlement.gross_amount)
    adjustment_amount = Decimal(settlement.adjustment_amount)
    net_amount = Decimal(settlement.net_amount)

    if (
        not gross_amount.is_finite()
        or not adjustment_amount.is_finite()
        or not net_amount.is_finite()
        or allocated_total != gross_amount
        or gross_amount + adjustment_amount != net_amount
        or net_amount <= Decimal("0.00")
        or net_amount > MAX_AMOUNT
    ):
        raise SettlementServiceError(
            "Settlement financial totals failed validation",
            409,
        )


def create_settlement_batch(
    db: Session,
    merchant_id: int,
) -> Settlement:
    """
    Create one settlement batch containing all eligible payments.

    Eligible payments must:
    - Belong to the requested merchant.
    - Have SUCCESS status.
    - Have a PAYMENT ledger posting.
    - Not already belong to another settlement.

    The database transaction is committed by this service.
    """

    try:
        merchant = db.execute(
            select(Merchant).where(
                Merchant.merchant_id == merchant_id
            )
        ).scalar_one_or_none()

        if merchant is None:
            raise SettlementServiceError("Merchant not found", 404)

        if merchant.status != "ACTIVE":
            raise SettlementServiceError(
                "Merchant is not active",
                403,
            )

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

        if not eligible_payments:
            raise SettlementServiceError(
                "No eligible successful payments available for settlement",
                409,
            )

        gross_amount = sum(
            (
                Decimal(payment.amount)
                for payment in eligible_payments
            ),
            Decimal("0.00"),
        )

        adjustment_amount = Decimal("0.00")
        net_amount = gross_amount + adjustment_amount

        if (
            not gross_amount.is_finite()
            or gross_amount <= Decimal("0.00")
            or gross_amount > MAX_AMOUNT
            or net_amount > MAX_AMOUNT
        ):
            raise SettlementServiceError(
                "Settlement amount is outside the supported range",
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
                allocated_amount=Decimal(payment.amount),
            )
            for payment in eligible_payments
        ]

        db.add_all(settlement_items)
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
                "One or more payments have already been allocated to a settlement",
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
    """
    Start a payout or retry a previously failed payout.

    Allowed transitions:
    CREATED -> PROCESSING
    FAILED -> PROCESSING
    """

    try:
        settlement = db.execute(
            select(Settlement)
            .where(Settlement.settlement_id == settlement_id)
            .with_for_update()
        ).scalar_one_or_none()

        if settlement is None:
            raise SettlementServiceError(
                "Settlement not found",
                404,
            )

        if settlement.settlement_status not in {"CREATED", "FAILED"}:
            raise SettlementServiceError(
                f"Cannot process settlement from status: "
                f"{settlement.settlement_status}",
                409,
            )

        settlement.settlement_status = "PROCESSING"

        db.commit()
        db.refresh(settlement)

        return settlement

    except SettlementServiceError:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise


def confirm_settlement(
    db: Session,
    settlement_id: int,
    outcome: str,
) -> Settlement:
    """
    Confirm the simulated payout result.

    SUCCESS:
        Validate items, mark SETTLED and post the settlement
        ledger transaction atomically.

    FAILED:
        Mark FAILED without creating a settlement ledger posting.
        The same batch can subsequently be retried.
    """

    if outcome not in {"SUCCESS", "FAILED"}:
        raise SettlementServiceError(
            "Invalid settlement outcome",
            400,
        )

    try:
        settlement = db.execute(
            select(Settlement)
            .where(Settlement.settlement_id == settlement_id)
            .with_for_update()
        ).scalar_one_or_none()

        if settlement is None:
            raise SettlementServiceError(
                "Settlement not found",
                404,
            )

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

            settlement.settlement_status = "SETTLED"
            settlement.settled_at = (
                datetime.now(timezone.utc).replace(tzinfo=None)
            )

            post_successful_settlement(db, settlement)

        db.commit()
        db.refresh(settlement)

        return settlement

    except SettlementServiceError:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise
