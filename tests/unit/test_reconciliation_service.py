
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.models.reconciliation_exception import ReconciliationException
from app.models.reconciliation_run import ReconciliationRun
from app.services.settlement_service import (
    create_settlement_batch,
    start_settlement_processing,
    confirm_settlement,
)
from app.services.reconciliation_service import (
    reconcile_settlement,
    ReconciliationServiceError,
)


@pytest.fixture
def settled_batch(db_session, payment_factory):
    merchant = payment_factory["merchant"]

    payment_factory["create_payment"](
        Decimal("1000.00")
    )

    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    start_settlement_processing(
        db_session,
        settlement.settlement_id,
    )

    return confirm_settlement(
        db_session,
        settlement.settlement_id,
        "SUCCESS",
    )


def test_reconciliation_matches_exact_payout(
    db_session,
    settled_batch,
):
    result = reconcile_settlement(
        db_session,
        settled_batch.settlement_id,
        Decimal("1000.00"),
    )

    assert result.expected_amount == Decimal("1000.00")
    assert result.actual_amount == Decimal("1000.00")
    assert result.difference_amount == Decimal("0.00")
    assert result.reconciliation_status == "MATCHED"

    exception = db_session.execute(
        select(ReconciliationException).where(
            ReconciliationException.reconciliation_id
            == result.reconciliation_id
        )
    ).scalar_one_or_none()

    assert exception is None


def test_reconciliation_detects_short_payment(
    db_session,
    settled_batch,
):
    result = reconcile_settlement(
        db_session,
        settled_batch.settlement_id,
        Decimal("980.00"),
    )

    assert result.expected_amount == Decimal("1000.00")
    assert result.actual_amount == Decimal("980.00")
    assert result.difference_amount == Decimal("-20.00")
    assert result.reconciliation_status == "MISMATCHED"

    exception = db_session.execute(
        select(ReconciliationException).where(
            ReconciliationException.reconciliation_id
            == result.reconciliation_id
        )
    ).scalar_one()

    assert exception.exception_type == "SETTLEMENT_AMOUNT_MISMATCH"
    assert exception.discrepancy_amount == Decimal("20.00")
    assert exception.resolution_status == "OPEN"


def test_reconciliation_detects_excess_payment(
    db_session,
    settled_batch,
):
    result = reconcile_settlement(
        db_session,
        settled_batch.settlement_id,
        Decimal("1020.00"),
    )

    assert result.difference_amount == Decimal("20.00")
    assert result.reconciliation_status == "MISMATCHED"

    exception = db_session.execute(
        select(ReconciliationException).where(
            ReconciliationException.reconciliation_id
            == result.reconciliation_id
        )
    ).scalar_one()

    assert exception.discrepancy_amount == Decimal("20.00")


def test_unsettled_batch_cannot_be_reconciled(
    db_session,
    payment_factory,
):
    merchant = payment_factory["merchant"]

    payment_factory["create_payment"](
        Decimal("1000.00")
    )

    settlement = create_settlement_batch(
        db_session,
        merchant.merchant_id,
    )

    with pytest.raises(ReconciliationServiceError) as exc_info:
        reconcile_settlement(
            db_session,
            settlement.settlement_id,
            Decimal("1000.00"),
        )

    assert exc_info.value.status_code == 409

    runs = db_session.execute(
        select(ReconciliationRun).where(
            ReconciliationRun.settlement_id
            == settlement.settlement_id
        )
    ).scalars().all()

    assert runs == []


def test_negative_actual_amount_is_rejected(
    db_session,
    settled_batch,
):
    with pytest.raises(ReconciliationServiceError) as exc_info:
        reconcile_settlement(
            db_session,
            settled_batch.settlement_id,
            Decimal("-10.00"),
        )

    assert exc_info.value.status_code == 422
