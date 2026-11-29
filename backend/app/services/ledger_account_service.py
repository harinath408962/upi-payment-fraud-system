from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.ledger_account import LedgerAccount
from app.models.merchant import Merchant


class LedgerAccountServiceError(Exception):
    def __init__(self, message: str, status_code: int):
        self.message = message
        self.status_code = status_code
        super().__init__(message)


def _is_account_scope_duplicate(error: IntegrityError) -> bool:
    original_error = error.orig
    error_args = getattr(original_error, "args", ())
    return (
        bool(error_args)
        and error_args[0] == 1062
        and "uq_ledger_account_scope" in str(original_error)
    )


def _get_existing_account(
    db: Session,
    account_type: str,
    merchant_id: int | None = None,
    lock: bool = False,
) -> LedgerAccount | None:
    query = select(LedgerAccount).where(
        LedgerAccount.account_type == account_type
    )

    if merchant_id is None:
        query = query.where(LedgerAccount.merchant_id.is_(None))
    else:
        query = query.where(LedgerAccount.merchant_id == merchant_id)

    if lock:
        query = query.with_for_update()

    return db.execute(query).scalar_one_or_none()


def _validate_active_account(account: LedgerAccount) -> LedgerAccount:
    if account.status != "ACTIVE":
        raise LedgerAccountServiceError(
            "Ledger account exists but is inactive", 409
        )
    return account


def get_or_create_platform_account(db: Session) -> LedgerAccount:
    existing_account = _get_existing_account(
        db=db, account_type="PLATFORM"
    )
    if existing_account is not None:
        return _validate_active_account(existing_account)

    new_account = LedgerAccount(
        merchant_id=None,
        account_name="Platform Escrow/Clearing",
        account_type="PLATFORM",
        status="ACTIVE",
    )

    try:
        with db.begin_nested():
            db.add(new_account)
            db.flush()
    except IntegrityError as error:
        if not _is_account_scope_duplicate(error):
            raise

        existing_account = _get_existing_account(
            db=db, account_type="PLATFORM", lock=True
        )
        if existing_account is None:
            raise
        return _validate_active_account(existing_account)

    return new_account


def get_or_create_merchant_account(
    db: Session, merchant_id: int
) -> LedgerAccount:
    merchant = db.execute(
        select(Merchant)
        .where(Merchant.merchant_id == merchant_id)
        .with_for_update()
    ).scalar_one_or_none()

    if merchant is None:
        raise LedgerAccountServiceError("Merchant not found", 404)

    if merchant.status != "ACTIVE":
        raise LedgerAccountServiceError("Merchant is not active", 403)

    existing_account = _get_existing_account(
        db=db,
        account_type="MERCHANT",
        merchant_id=merchant_id,
    )
    if existing_account is not None:
        return _validate_active_account(existing_account)

    new_account = LedgerAccount(
        merchant_id=merchant_id,
        account_name=f"{merchant.merchant_name} Payable",
        account_type="MERCHANT",
        status="ACTIVE",
    )

    try:
        with db.begin_nested():
            db.add(new_account)
            db.flush()
    except IntegrityError as error:
        if not _is_account_scope_duplicate(error):
            raise

        existing_account = _get_existing_account(
            db=db,
            account_type="MERCHANT",
            merchant_id=merchant_id,
            lock=True,
        )
        if existing_account is None:
            raise
        return _validate_active_account(existing_account)

    return new_account
