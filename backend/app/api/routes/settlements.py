
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from app.db.session import get_db

from app.schemas.settlement import (
    SettlementCreate,
    SettlementResponse,
    SettlementConfirmationRequest,
    ReconciliationCreate,
    ReconciliationResponse,
)

from app.services.settlement_service import (
    SettlementServiceError,
    create_settlement_batch,
    start_settlement_processing,
    confirm_settlement,
)

from app.services.reconciliation_service import (
    ReconciliationServiceError,
    reconcile_settlement,
)


router = APIRouter(
    prefix="/settlements",
    tags=["Settlements and Reconciliation"],
)


@router.post(
    "/",
    response_model=SettlementResponse,
    status_code=201,
)
def create_settlement_endpoint(
    request: SettlementCreate,
    db: Session = Depends(get_db),
):
    try:
        return create_settlement_batch(
            db=db,
            merchant_id=request.merchant_id,
        )
    except SettlementServiceError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.message,
        )


@router.post(
    "/{settlement_id}/process",
    response_model=SettlementResponse,
)
def start_settlement_endpoint(
    settlement_id: int,
    db: Session = Depends(get_db),
):
    try:
        return start_settlement_processing(
            db=db,
            settlement_id=settlement_id,
        )
    except SettlementServiceError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.message,
        )


@router.post(
    "/{settlement_id}/confirm",
    response_model=SettlementResponse,
)
def confirm_settlement_endpoint(
    settlement_id: int,
    request: SettlementConfirmationRequest,
    db: Session = Depends(get_db),
):
    try:
        return confirm_settlement(
            db=db,
            settlement_id=settlement_id,
            outcome=request.outcome,
        )
    except SettlementServiceError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.message,
        )


@router.post(
    "/{settlement_id}/reconcile",
    response_model=ReconciliationResponse,
)
def reconcile_settlement_endpoint(
    settlement_id: int,
    request: ReconciliationCreate,
    db: Session = Depends(get_db),
):
    try:
        return reconcile_settlement(
            db=db,
            settlement_id=settlement_id,
            actual_amount=request.actual_amount,
        )
    except ReconciliationServiceError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.message,
        )
