from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.payment_transaction import PaymentTransaction
from app.models.ledger_account import LedgerAccount
from app.models.ledger_transaction import LedgerTransaction
from app.models.ledger_entry import LedgerEntry

from app.services.ledger_account_service import (
    get_or_create_platform_account,
    get_or_create_merchant_account,
)


class LedgerPostingError(Exception):
    pass


def post_successful_payment(
    db: Session,
    payment: PaymentTransaction,
) -> LedgerTransaction:
    """
    Create a balanced double-entry ledger posting for a successful payment.

    This function does not commit. The caller owns the transaction so that
    payment status and ledger entries can be committed atomically.
    """

    if payment.transaction_status != "SUCCESS":
        raise LedgerPostingError(
            "Only successful payments can be posted to the ledger"
        )

    amount = Decimal(payment.amount)

    if not amount.is_finite() or amount <= Decimal("0.00"):
        raise LedgerPostingError("Payment amount must be greater than zero")

    posting_reference = f"PAYMENT:{payment.transaction_id}"

    # Idempotency: do not create another posting for the same payment.
    existing_posting = db.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.posting_reference == posting_reference
        )
    ).scalar_one_or_none()

    if existing_posting is not None:
        if (
            existing_posting.transaction_id != payment.transaction_id
            or existing_posting.settlement_id is not None
            or existing_posting.posting_type != "PAYMENT"
        ):
            raise LedgerPostingError(
                "Existing ledger posting does not match this payment"
            )

        return existing_posting

    platform_account = get_or_create_platform_account(db)

    merchant_account = get_or_create_merchant_account(
        db,
        payment.merchant_id,
    )

    if platform_account.account_id == merchant_account.account_id:
        raise LedgerPostingError(
            "Platform and merchant accounts must be different"
        )

    total_debits = amount
    total_credits = amount

    if total_debits != total_credits:
        raise LedgerPostingError("Ledger posting is not balanced")

    ledger_transaction = LedgerTransaction(
        transaction_id=payment.transaction_id,
        settlement_id=None,
        posting_type="PAYMENT",
        posting_reference=posting_reference,
    )

    db.add(ledger_transaction)
    db.flush()

    debit_entry = LedgerEntry(
        ledger_transaction_id=ledger_transaction.ledger_transaction_id,
        account_id=platform_account.account_id,
        entry_type="DEBIT",
        amount=amount,
    )

    credit_entry = LedgerEntry(
        ledger_transaction_id=ledger_transaction.ledger_transaction_id,
        account_id=merchant_account.account_id,
        entry_type="CREDIT",
        amount=amount,
    )

    db.add_all([debit_entry, credit_entry])
    db.flush()

    return ledger_transaction
