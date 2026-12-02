from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import TypeAlias

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.services.analytics_service import (
    AnalyticsCurrencyError,
    get_role3_analytics,
)


router = APIRouter(prefix="/analytics", tags=["Analytics"])

DateRange: TypeAlias = tuple[datetime | None, datetime | None]


class PaymentAnalyticsResponse(BaseModel):
    total_count: int
    total_amount_by_currency: dict[str, Decimal]
    counts_by_status: dict[str, int]
    success_rate: Decimal


class RefundAnalyticsResponse(BaseModel):
    total_count: int
    total_amount_by_currency: dict[str, Decimal]
    counts_by_status: dict[str, int]


class SettlementAnalyticsResponse(BaseModel):
    total_count: int
    gross_amount_by_currency: dict[str, Decimal]
    net_amount_by_currency: dict[str, Decimal]
    counts_by_status: dict[str, int]


class ReconciliationAnalyticsResponse(BaseModel):
    matched_runs: int
    mismatched_runs: int
    open_exceptions: int


class LedgerCurrencyTotalsResponse(BaseModel):
    debit_total: Decimal
    credit_total: Decimal


class Role3AnalyticsResponse(BaseModel):
    payments: PaymentAnalyticsResponse
    refunds: RefundAnalyticsResponse
    settlements: SettlementAnalyticsResponse
    reconciliation: ReconciliationAnalyticsResponse
    ledger: dict[str, LedgerCurrencyTotalsResponse]


def _get_date_range(
    start_date: date | None = Query(
        default=None,
        description="Inclusive start date in YYYY-MM-DD format.",
    ),
    end_date: date | None = Query(
        default=None,
        description="Inclusive end date in YYYY-MM-DD format.",
    ),
) -> DateRange:
    if (
        start_date is not None
        and end_date is not None
        and start_date > end_date
    ):
        raise HTTPException(
            status_code=422,
            detail="start_date must be on or before end_date",
        )

    start_at = (
        datetime.combine(start_date, time.min)
        if start_date is not None
        else None
    )
    try:
        end_at = (
            datetime.combine(end_date + timedelta(days=1), time.min)
            if end_date is not None
            else None
        )
    except OverflowError as error:
        raise HTTPException(
            status_code=422,
            detail="end_date is outside the supported range",
        ) from error

    return start_at, end_at


def _read_analytics(
    db: Session,
    date_range: DateRange,
):
    try:
        return get_role3_analytics(
            db,
            start_at=date_range[0],
            end_at=date_range[1],
        )
    except AnalyticsCurrencyError as error:
        raise HTTPException(
            status_code=409,
            detail=str(error),
        ) from error


@router.get("/overview", response_model=Role3AnalyticsResponse)
def get_analytics_overview(
    db: Session = Depends(get_db),
    date_range: DateRange = Depends(_get_date_range),
):
    return _read_analytics(db, date_range)


@router.get("/payments", response_model=PaymentAnalyticsResponse)
def get_payment_analytics(
    db: Session = Depends(get_db),
    date_range: DateRange = Depends(_get_date_range),
):
    return _read_analytics(db, date_range)["payments"]


@router.get("/refunds", response_model=RefundAnalyticsResponse)
def get_refund_analytics(
    db: Session = Depends(get_db),
    date_range: DateRange = Depends(_get_date_range),
):
    return _read_analytics(db, date_range)["refunds"]


@router.get("/settlements", response_model=SettlementAnalyticsResponse)
def get_settlement_analytics(
    db: Session = Depends(get_db),
    date_range: DateRange = Depends(_get_date_range),
):
    return _read_analytics(db, date_range)["settlements"]


@router.get("/reconciliation", response_model=ReconciliationAnalyticsResponse)
def get_reconciliation_analytics(
    db: Session = Depends(get_db),
    date_range: DateRange = Depends(_get_date_range),
):
    return _read_analytics(db, date_range)["reconciliation"]


@router.get(
    "/ledger",
    response_model=dict[str, LedgerCurrencyTotalsResponse],
)
def get_ledger_analytics(
    db: Session = Depends(get_db),
    date_range: DateRange = Depends(_get_date_range),
):
    return _read_analytics(db, date_range)["ledger"]
