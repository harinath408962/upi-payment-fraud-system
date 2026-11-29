
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.refund import Refund
from app.models.ledger_account import LedgerAccount
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction

from app.services.ledger_account_service import (
    get_or_create_platform_account,
    get_or_create_merchant_account,
)


class RefundPostingError(Exception):
    pass


def post_successful_refund(
    db: Session,
    refund: Refund,
    merchant_id: int,
) -> LedgerTransaction:
    """
    Record a successful refund using double-entry accounting.

    Debit: Merchant payable liability.
    Credit: Platform clearing asset.

    Does not commit. The caller owns the database transaction.
    """

    if refund.refund_status != "SUCCESS":
        raise RefundPostingError(
            "Only successful refunds can be posted to the ledger"
        )

    amount = Decimal(refund.amount)

    if not amount.is_finite() or amount <= Decimal("0.00"):
        raise RefundPostingError(
            "Refund amount must be greater than zero"
        )

    posting_reference = f"REFUND:{refund.refund_id}"

    existing_posting = db.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.posting_reference == posting_reference
        )
    ).scalar_one_or_none()

    if existing_posting is not None:
        if (
            existing_posting.transaction_id != refund.transaction_id
            or existing_posting.settlement_id is not None
            or existing_posting.posting_type != "REFUND"
        ):
            raise RefundPostingError(
                "Existing ledger posting does not match this refund"
            )

        return existing_posting

    merchant_account = get_or_create_merchant_account(
        db,
        merchant_id,
    )
    platform_account = get_or_create_platform_account(db)

    if merchant_account.account_id == platform_account.account_id:
        raise RefundPostingError(
            "Merchant and platform accounts must be different"
        )

    ledger_transaction = LedgerTransaction(
        transaction_id=refund.transaction_id,
        settlement_id=None,
        posting_type="REFUND",
        posting_reference=posting_reference,
    )

    db.add(ledger_transaction)
    db.flush()

    debit_entry = LedgerEntry(
        ledger_transaction_id=ledger_transaction.ledger_transaction_id,
        account_id=merchant_account.account_id,
        entry_type="DEBIT",
        amount=amount,
    )

    credit_entry = LedgerEntry(
        ledger_transaction_id=ledger_transaction.ledger_transaction_id,
        account_id=platform_account.account_id,
        entry_type="CREDIT",
        amount=amount,
    )

    db.add_all([debit_entry, credit_entry])
    db.flush()

    return ledger_transaction
