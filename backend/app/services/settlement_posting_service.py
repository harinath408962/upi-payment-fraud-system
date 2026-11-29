
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.ledger_account import LedgerAccount
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.settlement import Settlement

from app.services.ledger_account_service import (
    get_or_create_platform_account,
    get_or_create_merchant_account,
)


class SettlementPostingError(Exception):
    pass


def post_successful_settlement(
    db: Session,
    settlement: Settlement,
) -> LedgerTransaction:
    """
    Record a successful merchant settlement using double-entry accounting.

    Debit: Merchant payable liability.
    Credit: Platform clearing asset.

    This function does not commit. The caller owns the transaction so that
    settlement status and ledger entries are committed atomically.
    """

    if settlement.settlement_status != "SETTLED":
        raise SettlementPostingError(
            "Only settled batches can be posted to the ledger"
        )

    amount = Decimal(settlement.net_amount)

    if not amount.is_finite() or amount <= Decimal("0.00"):
        raise SettlementPostingError(
            "Settlement amount must be greater than zero"
        )

    posting_reference = f"SETTLEMENT:{settlement.settlement_id}"

    existing_posting = db.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.posting_reference == posting_reference
        )
    ).scalar_one_or_none()

    if existing_posting is not None:
        if (
            existing_posting.settlement_id != settlement.settlement_id
            or existing_posting.transaction_id is not None
            or existing_posting.posting_type != "SETTLEMENT"
        ):
            raise SettlementPostingError(
                "Existing ledger posting does not match this settlement"
            )

        return existing_posting

    merchant_account = get_or_create_merchant_account(
        db,
        settlement.merchant_id
    )
    platform_account = get_or_create_platform_account(db)

    if merchant_account.account_id == platform_account.account_id:
        raise SettlementPostingError(
            "Merchant and platform accounts must be different"
        )

    ledger_transaction = LedgerTransaction(
        transaction_id=None,
        settlement_id=settlement.settlement_id,
        posting_type="SETTLEMENT",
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
