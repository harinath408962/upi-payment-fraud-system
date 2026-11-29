
from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy.orm import Session

from app.db.session import get_db

from app.schemas.refund import (
    RefundCreate,
    RefundResponse,
    RefundConfirmationRequest,
)

from app.services.refund_service import (
    RefundServiceError,
    create_refund,
    confirm_refund,
)


router = APIRouter(prefix="/refunds", tags=["Refunds"])


@router.post("/", response_model=RefundResponse, status_code=201)
def create_refund_endpoint(
    request: RefundCreate,
    idempotency_key: str = Header(
        ...,
        alias="Idempotency-Key",
        min_length=1,
        max_length=100,
    ),
    db: Session = Depends(get_db),
):
    try:
        return create_refund(
            db=db,
            transaction_id=request.transaction_id,
            amount=request.amount,
            idempotency_key=idempotency_key,
            outcome=request.outcome,
        )
    except RefundServiceError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.message,
        )


@router.post("/{refund_id}/confirm", response_model=RefundResponse)
def confirm_refund_endpoint(
    refund_id: int,
    request: RefundConfirmationRequest,
    db: Session = Depends(get_db),
):
    try:
        return confirm_refund(
            db=db,
            refund_id=refund_id,
            outcome=request.outcome,
        )
    except RefundServiceError as error:
        raise HTTPException(
            status_code=error.status_code,
            detail=error.message,
        )
