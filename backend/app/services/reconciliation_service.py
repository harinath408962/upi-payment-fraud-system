
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.settlement import Settlement
from app.models.reconciliation_run import ReconciliationRun
from app.models.reconciliation_exception import ReconciliationException
from app.services.outbox_service import create_outbox_event


MAX_AMOUNT = Decimal("9999999999.99")


class ReconciliationServiceError(Exception):
    def __init__(self, message: str, status_code: int):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def reconcile_settlement(
    db: Session,
    settlement_id: int,
    actual_amount: Decimal,
) -> ReconciliationRun:
    """
    Reconcile a completed settlement against the actual payout amount.

    Expected amount = settlement net amount.
    Difference = actual amount - expected amount.

    A mismatch creates a reconciliation exception.
    The reconciliation run and exception are committed atomically.
    """

    try:
        actual_amount = Decimal(actual_amount)

        if (
            not actual_amount.is_finite()
            or actual_amount < Decimal("0.00")
            or actual_amount > MAX_AMOUNT
        ):
            raise ReconciliationServiceError(
                "Actual amount is outside the supported range",
                422,
            )

        settlement = db.execute(
            select(Settlement)
            .where(Settlement.settlement_id == settlement_id)
            .with_for_update()
        ).scalar_one_or_none()

        if settlement is None:
            raise ReconciliationServiceError(
                "Settlement not found",
                404,
            )

        if settlement.settlement_status != "SETTLED":
            raise ReconciliationServiceError(
                "Only settled batches can be reconciled",
                409,
            )

        expected_amount = Decimal(settlement.net_amount)

        if (
            not expected_amount.is_finite()
            or expected_amount < Decimal("0.00")
            or expected_amount > MAX_AMOUNT
        ):
            raise ReconciliationServiceError(
                "Expected settlement amount is invalid",
                409,
            )

        difference_amount = actual_amount - expected_amount

        reconciliation_status = (
            "MATCHED"
            if difference_amount == Decimal("0.00")
            else "MISMATCHED"
        )

        reconciliation = ReconciliationRun(
            settlement_id=settlement.settlement_id,
            expected_amount=expected_amount,
            actual_amount=actual_amount,
            difference_amount=difference_amount,
            reconciliation_status=reconciliation_status,
        )

        db.add(reconciliation)
        db.flush()

        event_payload = {
            "reconciliation_id": reconciliation.reconciliation_id,
            "settlement_id": settlement.settlement_id,
            "merchant_id": settlement.merchant_id,
            "settlement_reference": settlement.settlement_reference,
            "reconciliation_status": reconciliation_status,
            "expected_amount": format(expected_amount, ".2f"),
            "actual_amount": format(actual_amount, ".2f"),
            "difference_amount": format(difference_amount, ".2f"),
            "executed_at": reconciliation.executed_at.isoformat(
                timespec="seconds"
            ),
        }

        if reconciliation_status == "MISMATCHED":
            exception = ReconciliationException(
                reconciliation_id=reconciliation.reconciliation_id,
                transaction_id=None,
                exception_type="SETTLEMENT_AMOUNT_MISMATCH",
                discrepancy_amount=abs(difference_amount),
                resolution_status="OPEN",
            )

            db.add(exception)
            db.flush()

            event_payload.update(
                {
                    "exception_type": exception.exception_type,
                    "discrepancy_amount": format(
                        Decimal(exception.discrepancy_amount),
                        ".2f",
                    ),
                    "resolution_status": exception.resolution_status,
                    "exception_id": exception.exception_id,
                }
            )

        create_outbox_event(
            db=db,
            aggregate_type="RECONCILIATION",
            aggregate_id=reconciliation.reconciliation_id,
            event_type=(
                "RECONCILIATION_MATCHED"
                if reconciliation_status == "MATCHED"
                else "RECONCILIATION_MISMATCHED"
            ),
            payload=event_payload,
        )

        db.commit()
        db.refresh(reconciliation)

        return reconciliation

    except ReconciliationServiceError:
        db.rollback()
        raise

    except Exception:
        db.rollback()
        raise
