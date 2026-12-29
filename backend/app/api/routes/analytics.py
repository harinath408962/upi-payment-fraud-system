from datetime import date, datetime, time, timedelta
from decimal import Decimal
from typing import TypeAlias

from fastapi import APIRouter, Depends, HTTPException, Path, Query, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import get_db
from app.core.dashboard_auth import require_dashboard_session
from app.core.config import settings
from app.models.payment_transaction import PaymentTransaction
from app.services.analytics_service import (
    AnalyticsCurrencyError,
    get_role3_analytics,
)
from app.services.dashboard_analytics_service import (
    get_dashboard_analytics,
    get_fraud_risk_summary,
    get_paginated_records,
    list_available_fraud_models,
)
from app.services.fraud_feature_service import (
    FraudFeatureError,
    get_transaction_fraud_features,
)
from app.services.fraud_ml_service import (
    FraudModelArtifactError,
    InvalidFraudModelVersionError,
    UnknownFraudModelVersionError,
)
from app.services.fraud_prediction_service import (
    FraudPredictionFeatureError,
    predict_transaction_fraud,
)
from app.services.fraud_risk_service import calculate_transaction_fraud_risk


def require_dashboard_access(request: Request) -> None:
    if settings.DASHBOARD_AUTH_ENABLED:
        require_dashboard_session(request)


router = APIRouter(
    prefix="/analytics",
    tags=["Analytics"],
    dependencies=[Depends(require_dashboard_access)],
)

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


class FraudDemonstrationPredictionResponse(BaseModel):
    fraud_probability: float
    predicted_class: int
    risk_category: str
    model_name: str
    model_version: str
    prediction_timestamp: datetime
    is_synthetic_demonstration: bool
    probability_is_calibrated: bool
    disclaimer: str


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


@router.get(
    "/fraud/predictions/{transaction_id}",
    response_model=FraudDemonstrationPredictionResponse,
)
def get_fraud_demonstration_prediction(
    transaction_id: int = Path(
        ...,
        gt=0,
        description="Existing payment transaction identifier.",
    ),
    model_version: str = Query(
        ...,
        description="Explicit persisted synthetic demonstration model version.",
    ),
    db: Session = Depends(get_db),
):
    payment = db.execute(
        select(PaymentTransaction).where(
            PaymentTransaction.transaction_id == transaction_id
        )
    ).scalar_one_or_none()
    if payment is None:
        raise HTTPException(
            status_code=404,
            detail="Payment transaction not found",
        )

    try:
        features = get_transaction_fraud_features(
            db,
            transaction_id,
            payment.created_at,
        )
        return predict_transaction_fraud(features, model_version)
    except InvalidFraudModelVersionError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error
    except UnknownFraudModelVersionError as error:
        raise HTTPException(status_code=404, detail=str(error)) from error
    except FraudModelArtifactError as error:
        raise HTTPException(
            status_code=503,
            detail="Fraud demonstration model artifact is unavailable or invalid",
        ) from error
    except (FraudFeatureError, FraudPredictionFeatureError) as error:
        raise HTTPException(
            status_code=422,
            detail=f"Fraud features are incompatible: {error}",
        ) from error


@router.get("/dashboard")
def get_dashboard_analytics_endpoint(
    status: str | None = Query(
        default=None,
        description="Optional payment status filter (CREATED, PENDING, SUCCESS, FAILED, CANCELLED).",
    ),
    merchant_id: int | None = Query(
        default=None,
        gt=0,
        description="Optional merchant identifier filter.",
    ),
    granularity: str = Query(
        default="day",
        pattern="^(day|week|month)$",
        description="Time-series bucket granularity.",
    ),
    db: Session = Depends(get_db),
    date_range: DateRange = Depends(_get_date_range),
):
    return get_dashboard_analytics(
        db,
        start_at=date_range[0],
        end_at=date_range[1],
        status=status,
        merchant_id=merchant_id,
        granularity=granularity,
    )


@router.get("/records")
def get_records_endpoint(
    entity: str = Query(
        default="payments",
        pattern="^(payments|refunds|settlements|reconciliation_exceptions|ledger_transactions|outbox_events|webhook_receipts)$",
    ),
    status: str | None = Query(default=None),
    merchant_id: int | None = Query(default=None, gt=0),
    search: str | None = Query(default=None, max_length=120),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=15, ge=1, le=100),
    db: Session = Depends(get_db),
    date_range: DateRange = Depends(_get_date_range),
):
    try:
        return get_paginated_records(
            db,
            entity=entity,
            start_at=date_range[0],
            end_at=date_range[1],
            status=status,
            merchant_id=merchant_id,
            search=search,
            page=page,
            page_size=page_size,
        )
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from error


@router.get("/fraud/models")
def get_available_fraud_models_endpoint():
    return {"models": list_available_fraud_models()}


@router.get("/fraud/summary")
def get_fraud_summary_endpoint(
    status: str | None = Query(default=None),
    merchant_id: int | None = Query(default=None, gt=0),
    sample_size: int = Query(default=30, ge=1, le=50),
    include_ml: bool = Query(default=False),
    model_version: str | None = Query(default=None),
    db: Session = Depends(get_db),
    date_range: DateRange = Depends(_get_date_range),
):
    return get_fraud_risk_summary(
        db,
        start_at=date_range[0],
        end_at=date_range[1],
        status=status,
        merchant_id=merchant_id,
        sample_size=sample_size,
        include_ml=include_ml,
        model_version=model_version,
    )


@router.get("/fraud/risk/{transaction_id}")
def get_transaction_fraud_risk_endpoint(
    transaction_id: int = Path(..., gt=0),
    db: Session = Depends(get_db),
):
    payment = db.execute(
        select(PaymentTransaction).where(
            PaymentTransaction.transaction_id == transaction_id
        )
    ).scalar_one_or_none()
    if payment is None:
        raise HTTPException(
            status_code=404,
            detail="Payment transaction not found",
        )
    try:
        return calculate_transaction_fraud_risk(
            db,
            transaction_id,
            payment.created_at,
        )
    except FraudFeatureError as error:
        raise HTTPException(
            status_code=422,
            detail=f"Fraud features are incompatible: {error}",
        ) from error
