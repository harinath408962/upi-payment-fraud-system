"""Controlled repair for the seven verified missing payment postings.

Run from the backend directory:
    python -m app.utils.repair_missing_payment_ledger
    python -m app.utils.repair_missing_payment_ledger \
        --apply --confirm-database upi_fraud_system \
        --confirm-processing-stopped
"""

import argparse
from dataclasses import dataclass
from decimal import Decimal
import sys
from typing import Mapping

from sqlalchemy import or_, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.engine import Connection
from sqlalchemy.orm import Session

from app.db.session import engine
from app.models.ledger_account import LedgerAccount
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.merchant import Merchant
from app.models.merchant_recovery import MerchantRecovery
from app.models.payment_transaction import PaymentTransaction
from app.models.refund import Refund
from app.models.settlement import Settlement
from app.models.settlement_item import SettlementItem
from app.services.ledger_posting_service import post_successful_payment


DATABASE_NAME = "upi_fraud_system"
MERCHANT_ID = 1


@dataclass(frozen=True)
class ExpectedRefund:
    refund_id: int
    status: str
    amount: Decimal


@dataclass(frozen=True)
class PaymentExpectation:
    amount: Decimal
    refunds: tuple[ExpectedRefund, ...] = ()

    @property
    def successful_refund_total(self) -> Decimal:
        return sum(
            (
                refund.amount
                for refund in self.refunds
                if refund.status == "SUCCESS"
            ),
            Decimal("0.00"),
        )

    @property
    def settlement_allocation(self) -> Decimal:
        return self.amount - self.successful_refund_total


TARGET_PAYMENTS: dict[int, PaymentExpectation] = {
    1: PaymentExpectation(Decimal("1.00")),
    3: PaymentExpectation(Decimal("500.00")),
    4: PaymentExpectation(Decimal("750.00")),
    6: PaymentExpectation(Decimal("1200.00")),
    21: PaymentExpectation(
        Decimal("1800.00"),
        (
            ExpectedRefund(5, "SUCCESS", Decimal("150.00")),
            ExpectedRefund(6, "FAILED", Decimal("100.00")),
        ),
    ),
    22: PaymentExpectation(
        Decimal("1900.00"),
        (
            ExpectedRefund(3, "FAILED", Decimal("200.00")),
            ExpectedRefund(4, "SUCCESS", Decimal("250.00")),
        ),
    ),
    23: PaymentExpectation(
        Decimal("2000.00"),
        (
            ExpectedRefund(1, "SUCCESS", Decimal("300.00")),
            ExpectedRefund(2, "SUCCESS", Decimal("300.00")),
        ),
    ),
}


class RepairError(Exception):
    """Raised when a target payment is unsafe to repair."""


def verify_database_identity(connection: Connection) -> tuple[str, str]:
    if connection.dialect.name != "mysql":
        raise RepairError("repair requires a MySQL connection")

    database = connection.execute(
        text("SELECT DATABASE()")
    ).scalar_one_or_none()
    version = connection.execute(
        text("SELECT VERSION()")
    ).scalar_one()

    if database != DATABASE_NAME:
        raise RepairError(
            f"connected database is {database!r}, expected {DATABASE_NAME!r}"
        )
    if "mariadb" in version.casefold():
        raise RepairError("MariaDB is not supported; repair requires MySQL")
    return database, version


@dataclass(frozen=True)
class PaymentInspection:
    transaction_id: int
    status: str
    merchant_id: int | None
    amount: Decimal | None
    payment_headers: tuple[str, ...]
    posting_references: tuple[str, ...]
    settlement_allocations: tuple[str, ...]
    refunds: tuple[str, ...]
    recoveries: tuple[str, ...]
    expected_allocation: Decimal
    disposition: str
    reasons: tuple[str, ...]


def _account_rows(
    db: Session,
    merchant_id: int,
    lock: bool = False,
) -> tuple[list[LedgerAccount], list[LedgerAccount]]:
    platform_query = select(LedgerAccount).where(
        LedgerAccount.account_type == "PLATFORM",
        LedgerAccount.merchant_id.is_(None),
    )
    merchant_query = select(LedgerAccount).where(
        LedgerAccount.account_type == "MERCHANT",
        LedgerAccount.merchant_id == merchant_id,
    )
    if lock:
        platform_query = platform_query.with_for_update()
        merchant_query = merchant_query.with_for_update()

    platform_accounts = db.execute(platform_query).scalars().all()
    merchant_accounts = db.execute(merchant_query).scalars().all()
    return platform_accounts, merchant_accounts


def _account_errors(
    platform_accounts: list[LedgerAccount],
    merchant_accounts: list[LedgerAccount],
) -> list[str]:
    errors = []
    for label, accounts in (
        ("PLATFORM", platform_accounts),
        ("MERCHANT", merchant_accounts),
    ):
        if not accounts:
            errors.append(f"{label} ledger account is missing")
        elif len(accounts) != 1:
            errors.append(f"expected exactly one {label} ledger account")
        elif accounts[0].status != "ACTIVE":
            errors.append(f"{label} ledger account is inactive")
    return errors


def _entry_errors(
    entries: list[LedgerEntry],
    amount: Decimal,
    debit_account: LedgerAccount,
    credit_account: LedgerAccount,
    posting_label: str,
) -> list[str]:
    errors = []
    if len(entries) != 2:
        return [f"{posting_label} posting does not have exactly two entries"]

    debits = [entry for entry in entries if entry.entry_type == "DEBIT"]
    credits = [entry for entry in entries if entry.entry_type == "CREDIT"]
    if len(debits) != 1 or len(credits) != 1:
        return [
            f"{posting_label} posting must have one debit and one credit"
        ]

    debit = debits[0]
    credit = credits[0]
    if debit.account_id != debit_account.account_id:
        errors.append(f"{posting_label} debit uses the wrong account")
    if credit.account_id != credit_account.account_id:
        errors.append(f"{posting_label} credit uses the wrong account")
    if Decimal(debit.amount) != amount:
        errors.append(f"{posting_label} debit amount does not match")
    if Decimal(credit.amount) != amount:
        errors.append(f"{posting_label} credit amount does not match")
    if Decimal(debit.amount) != Decimal(credit.amount):
        errors.append(f"{posting_label} posting is not balanced")
    return errors


def _refund_posting_errors(
    transaction_id: int,
    refunds: list[Refund],
    headers: list[LedgerTransaction],
    entries: list[LedgerEntry],
    platform_account: LedgerAccount,
    merchant_account: LedgerAccount,
) -> list[str]:
    errors = []
    successful_references = {
        f"REFUND:{refund.refund_id}"
        for refund in refunds
        if refund.refund_status == "SUCCESS"
    }

    for refund in refunds:
        reference = f"REFUND:{refund.refund_id}"
        matching_headers = [
            header for header in headers
            if header.posting_reference == reference
        ]

        if refund.refund_status != "SUCCESS":
            if matching_headers:
                errors.append(
                    f"non-success refund {refund.refund_id} has a ledger posting"
                )
            continue

        if len(matching_headers) != 1:
            errors.append(
                f"successful refund {refund.refund_id} must have exactly one "
                "matching REFUND ledger transaction"
            )
            continue

        header = matching_headers[0]
        if (
            header.transaction_id != transaction_id
            or header.settlement_id is not None
            or header.posting_type != "REFUND"
        ):
            errors.append(
                f"successful refund {refund.refund_id} has a conflicting header"
            )
            continue

        refund_entries = [
            entry
            for entry in entries
            if entry.ledger_transaction_id == header.ledger_transaction_id
        ]
        errors.extend(
            _entry_errors(
                refund_entries,
                Decimal(refund.amount),
                merchant_account,
                platform_account,
                f"refund {refund.refund_id}",
            )
        )

    for header in headers:
        if (
            header.transaction_id == transaction_id
            and header.posting_type == "REFUND"
            and header.posting_reference not in successful_references
        ):
            errors.append(
                f"unexpected REFUND ledger header {header.ledger_transaction_id}"
            )
    return errors


def _inspect_payment(
    db: Session,
    transaction_id: int,
    expectation: PaymentExpectation,
    merchant_id: int,
    platform_accounts: list[LedgerAccount],
    merchant_accounts: list[LedgerAccount],
    merchant_is_active: bool,
    payment: PaymentTransaction | None = None,
    lock_records: bool = False,
) -> PaymentInspection:
    if payment is None:
        payment = db.get(PaymentTransaction, transaction_id)

    expected_reference = f"PAYMENT:{transaction_id}"
    refund_query = (
        select(Refund)
        .where(Refund.transaction_id == transaction_id)
        .order_by(Refund.refund_id)
    )
    if lock_records:
        refund_query = refund_query.with_for_update()
    refund_rows = db.execute(refund_query).scalars().all()

    related_header_conditions = [
        LedgerTransaction.transaction_id == transaction_id,
        LedgerTransaction.posting_reference == expected_reference,
    ]
    refund_references = [
        f"REFUND:{refund.refund_id}" for refund in refund_rows
    ]
    if refund_references:
        related_header_conditions.append(
            LedgerTransaction.posting_reference.in_(refund_references)
        )
    header_query = (
        select(LedgerTransaction)
        .where(or_(*related_header_conditions))
        .order_by(LedgerTransaction.ledger_transaction_id)
    )
    if lock_records:
        header_query = header_query.with_for_update()
    headers = db.execute(header_query).scalars().all()

    entries: list[LedgerEntry] = []
    if headers:
        entry_query = (
            select(LedgerEntry)
            .where(
                LedgerEntry.ledger_transaction_id.in_(
                    [header.ledger_transaction_id for header in headers]
                )
            )
            .order_by(
                LedgerEntry.ledger_transaction_id,
                LedgerEntry.ledger_entry_id,
            )
        )
        if lock_records:
            entry_query = entry_query.with_for_update()
        entries = db.execute(entry_query).scalars().all()

    payment_headers = [
        header
        for header in headers
        if header.posting_type == "PAYMENT"
        and (
            header.transaction_id == transaction_id
            or header.posting_reference == expected_reference
        )
    ]
    references = tuple(sorted({header.posting_reference for header in headers}))

    allocation_rows = db.execute(
        select(SettlementItem, Settlement)
        .join(
            Settlement,
            Settlement.settlement_id == SettlementItem.settlement_id,
        )
        .where(SettlementItem.transaction_id == transaction_id)
        .order_by(SettlementItem.settlement_item_id)
    ).all()
    allocations = tuple(
        f"settlement={item.settlement_id}, amount={item.allocated_amount}, "
        f"status={settlement.settlement_status}"
        for item, settlement in allocation_rows
    )

    actual_refunds = tuple(
        ExpectedRefund(
            refund.refund_id,
            refund.refund_status,
            Decimal(refund.amount),
        )
        for refund in refund_rows
    )
    refund_report = tuple(
        f"id={refund.refund_id}, status={refund.refund_status}, "
        f"amount={refund.amount}"
        for refund in refund_rows
    )

    recovery_rows = db.execute(
        select(MerchantRecovery)
        .join(Refund, Refund.refund_id == MerchantRecovery.refund_id)
        .where(
            Refund.transaction_id == transaction_id,
            MerchantRecovery.merchant_id == merchant_id,
        )
        .order_by(MerchantRecovery.recovery_id)
    ).scalars().all()
    recovery_report = tuple(
        f"id={recovery.recovery_id}, status={recovery.recovery_status}, "
        f"amount={recovery.recovery_amount}, "
        f"recovered={recovery.recovered_amount}"
        for recovery in recovery_rows
    )

    reasons = _account_errors(platform_accounts, merchant_accounts)
    if not merchant_is_active:
        reasons.append(f"merchant {merchant_id} is missing or inactive")
    if payment is None:
        reasons.append("payment not found")
        status = "MISSING"
        actual_merchant_id = None
        actual_amount = None
    else:
        status = payment.transaction_status
        actual_merchant_id = payment.merchant_id
        actual_amount = Decimal(payment.amount)
        if status != "SUCCESS":
            reasons.append(f"payment status is {status}, not SUCCESS")
        if actual_merchant_id != merchant_id:
            reasons.append(f"payment does not belong to merchant {merchant_id}")
        if actual_amount != expectation.amount:
            reasons.append("payment amount differs from the verified amount")

    if actual_refunds != expectation.refunds:
        reasons.append("refund rows differ from the verified refund snapshot")
    if any(refund.status not in {"SUCCESS", "FAILED"} for refund in actual_refunds):
        reasons.append("payment has a pending or unresolved refund")
    successful_refund_total = sum(
        (
            refund.amount
            for refund in actual_refunds
            if refund.status == "SUCCESS"
        ),
        Decimal("0.00"),
    )
    if successful_refund_total != expectation.successful_refund_total:
        reasons.append("successful refund total differs from expectation")
    if successful_refund_total > expectation.amount:
        reasons.append("successful refunds exceed the original payment amount")
    if allocation_rows:
        reasons.append("payment already has a settlement allocation")
    if recovery_rows:
        reasons.append("unexpected merchant recovery exists for this payment")
    if len(platform_accounts) == 1 and len(merchant_accounts) == 1:
        reasons.extend(
            _refund_posting_errors(
                transaction_id,
                refund_rows,
                headers,
                entries,
                platform_accounts[0],
                merchant_accounts[0],
            )
        )

    exact_reference_headers = [
        header
        for header in headers
        if header.posting_reference == expected_reference
    ]
    valid_existing_posting = False
    if not payment_headers and not exact_reference_headers:
        pass
    elif (
        len(payment_headers) == 1
        and len(exact_reference_headers) == 1
        and payment_headers[0].ledger_transaction_id
        == exact_reference_headers[0].ledger_transaction_id
        and payment_headers[0].transaction_id == transaction_id
        and payment_headers[0].settlement_id is None
        and payment_headers[0].posting_type == "PAYMENT"
    ):
        if len(platform_accounts) == 1 and len(merchant_accounts) == 1:
            payment_entries = [
                entry
                for entry in entries
                if entry.ledger_transaction_id
                == payment_headers[0].ledger_transaction_id
            ]
            posting_validation_errors = _entry_errors(
                payment_entries,
                expectation.amount,
                platform_accounts[0],
                merchant_accounts[0],
                "existing PAYMENT",
            )
            reasons.extend(posting_validation_errors)
            valid_existing_posting = not posting_validation_errors
        else:
            reasons.append(
                "existing PAYMENT posting cannot be validated without unique accounts"
            )
    else:
        reasons.append("conflicting or duplicate PAYMENT header/reference exists")

    if reasons:
        disposition = "ineligible"
    elif valid_existing_posting:
        disposition = "already repaired"
    else:
        disposition = "eligible"

    header_report = tuple(
        f"id={header.ledger_transaction_id}, type={header.posting_type}, "
        f"reference={header.posting_reference}, "
        f"transaction_id={header.transaction_id}, "
        f"settlement_id={header.settlement_id}"
        for header in headers
        if header.posting_type == "PAYMENT"
        or header.posting_reference == expected_reference
    )
    return PaymentInspection(
        transaction_id=transaction_id,
        status=status,
        merchant_id=actual_merchant_id,
        amount=actual_amount,
        payment_headers=header_report,
        posting_references=references,
        settlement_allocations=allocations,
        refunds=refund_report,
        recoveries=recovery_report,
        expected_allocation=expectation.settlement_allocation,
        disposition=disposition,
        reasons=tuple(dict.fromkeys(reasons)),
    )


def inspect_repair(
    db: Session,
    targets: Mapping[int, PaymentExpectation] | None = None,
    merchant_id: int = MERCHANT_ID,
) -> tuple[list[PaymentInspection], list[LedgerAccount], list[LedgerAccount]]:
    """Read-only inspection; performs SELECTs only."""

    targets = TARGET_PAYMENTS if targets is None else targets
    merchant = db.get(Merchant, merchant_id)
    platform_accounts, merchant_accounts = _account_rows(db, merchant_id)
    inspections = [
        _inspect_payment(
            db,
            transaction_id,
            targets[transaction_id],
            merchant_id,
            platform_accounts,
            merchant_accounts,
            merchant is not None and merchant.status == "ACTIVE",
        )
        for transaction_id in sorted(targets)
    ]
    return inspections, platform_accounts, merchant_accounts


def apply_repair(
    db: Session,
    targets: Mapping[int, PaymentExpectation] | None = None,
    merchant_id: int = MERCHANT_ID,
) -> dict[int, str]:
    """Post all eligible payments in a savepoint; only the caller commits.

    Lock order: merchant, ascending payment IDs, accounts, then for each
    payment refunds, ledger headers, and ledger entries in ID order.
    """

    targets = TARGET_PAYMENTS if targets is None else targets
    transaction_ids = sorted(targets)
    outcomes: dict[int, str] = {}

    with db.begin_nested():
        merchant = db.execute(
            select(Merchant)
            .where(Merchant.merchant_id == merchant_id)
            .with_for_update()
        ).scalar_one_or_none()
        if merchant is None or merchant.status != "ACTIVE":
            raise RepairError(f"merchant {merchant_id} is missing or inactive")

        locked_payments = db.execute(
            select(PaymentTransaction)
            .where(PaymentTransaction.transaction_id.in_(transaction_ids))
            .order_by(PaymentTransaction.transaction_id)
            .with_for_update()
        ).scalars().all()
        payments_by_id = {
            payment.transaction_id: payment for payment in locked_payments
        }
        missing_ids = sorted(set(transaction_ids) - set(payments_by_id))
        if missing_ids:
            raise RepairError(f"payments not found: {missing_ids}")

        platform_accounts, merchant_accounts = _account_rows(
            db, merchant_id, lock=True
        )
        account_errors = _account_errors(
            platform_accounts,
            merchant_accounts,
        )
        if account_errors:
            raise RepairError("; ".join(account_errors))

        inspections = [
            _inspect_payment(
                db,
                transaction_id,
                targets[transaction_id],
                merchant_id,
                platform_accounts,
                merchant_accounts,
                merchant.status == "ACTIVE",
                payment=payments_by_id[transaction_id],
                lock_records=True,
            )
            for transaction_id in transaction_ids
        ]
        ineligible = [
            f"{item.transaction_id}: {', '.join(item.reasons)}"
            for item in inspections
            if item.disposition == "ineligible"
        ]
        if ineligible:
            raise RepairError("repair preflight failed: " + "; ".join(ineligible))

        for inspection in inspections:
            if inspection.disposition == "already repaired":
                outcomes[inspection.transaction_id] = "already repaired"
                continue
            post_successful_payment(
                db,
                payments_by_id[inspection.transaction_id],
            )
            outcomes[inspection.transaction_id] = "repaired"

        db.flush()
        final_inspections = [
            _inspect_payment(
                db,
                transaction_id,
                targets[transaction_id],
                merchant_id,
                platform_accounts,
                merchant_accounts,
                merchant.status == "ACTIVE",
                payment=payments_by_id[transaction_id],
                lock_records=True,
            )
            for transaction_id in transaction_ids
        ]
        failed_postconditions = [
            f"{item.transaction_id}: {', '.join(item.reasons) or item.disposition}"
            for item in final_inspections
            if item.disposition != "already repaired"
        ]
        if failed_postconditions:
            raise RepairError(
                "postcondition verification failed: "
                + "; ".join(failed_postconditions)
            )

    return outcomes


def _format_accounts(
    label: str,
    accounts: list[LedgerAccount],
) -> str:
    if not accounts:
        return f"{label}: missing"
    return "; ".join(
        f"id={account.account_id}, status={account.status}, "
        f"merchant_id={account.merchant_id}"
        for account in accounts
    )


def print_report(
    inspections: list[PaymentInspection],
    platform_accounts: list[LedgerAccount],
    merchant_accounts: list[LedgerAccount],
    mode: str,
) -> None:
    print(f"Database: {DATABASE_NAME} ({mode})")
    print(_format_accounts("PLATFORM accounts", platform_accounts))
    print(_format_accounts("MERCHANT accounts", merchant_accounts))
    repairable_allocation = sum(
        (
            item.expected_allocation
            for item in inspections
            if item.disposition != "ineligible"
        ),
        Decimal("0.00"),
    )
    print(f"Expected allocation for repairable targets: {repairable_allocation}")
    for item in inspections:
        print(
            f"transaction_id={item.transaction_id} "
            f"status={item.status} merchant_id={item.merchant_id} "
            f"amount={item.amount} "
            f"expected_allocation={item.expected_allocation} "
            f"disposition={item.disposition}"
        )
        print(f"  payment_headers={list(item.payment_headers)}")
        print(f"  posting_references={list(item.posting_references)}")
        print(f"  settlement_allocations={list(item.settlement_allocations)}")
        print(f"  refunds={list(item.refunds)}")
        print(f"  recoveries={list(item.recoveries)}")
        if item.reasons:
            print(f"  reasons={list(item.reasons)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Dry-run or explicitly apply the verified missing payment-ledger repair."
        )
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="apply the repair; omitted means read-only dry run",
    )
    parser.add_argument(
        "--confirm-database",
        help="must be exactly upi_fraud_system when --apply is used",
    )
    parser.add_argument(
        "--confirm-processing-stopped",
        action="store_true",
        help=(
            "confirm payment, refund, settlement, and direct database "
            "writers are stopped; required with --apply"
        ),
    )
    args = parser.parse_args(argv)

    if args.apply and args.confirm_database != DATABASE_NAME:
        parser.error("--apply requires --confirm-database upi_fraud_system")
    if args.apply and not args.confirm_processing_stopped:
        parser.error(
            "--apply requires --confirm-processing-stopped; stop payment, "
            "refund, settlement, and direct database writers first"
        )
    if args.confirm_database and args.confirm_database != DATABASE_NAME:
        parser.error("--confirm-database must be upi_fraud_system")
    if not args.apply and (
        args.confirm_database or args.confirm_processing_stopped
    ):
        parser.error("apply confirmation flags can only be used with --apply")

    if args.apply:
        print(
            "!!! MAINTENANCE WINDOW REQUIRED: stop payment, refund, "
            "settlement processing AND all direct database writers. !!!",
            file=sys.stderr,
        )

    try:
        with engine.connect() as connection:
            database, version = verify_database_identity(connection)
            connection.rollback()
            print(f"Verified database: {database}; MySQL version: {version}")

            with Session(
                bind=connection,
                autoflush=False,
                expire_on_commit=False,
            ) as db:
                if not args.apply:
                    inspections, platform_accounts, merchant_accounts = (
                        inspect_repair(db)
                    )
                    print_report(
                        inspections,
                        platform_accounts,
                        merchant_accounts,
                        "dry run; no writes",
                    )
                    if all(
                        item.disposition != "ineligible"
                        for item in inspections
                    ):
                        print(
                            "No changes made. To apply, use "
                            "--apply --confirm-database upi_fraud_system "
                            "--confirm-processing-stopped."
                        )
                        return 0
                    return 1

                with db.begin():
                    outcomes = apply_repair(db)

            for transaction_id in sorted(outcomes):
                print(
                    f"transaction_id={transaction_id}: "
                    f"{outcomes[transaction_id]}"
                )
            print("Repair committed to upi_fraud_system.")
            return 0
    except RepairError as error:
        print(f"Repair refused: {error}", file=sys.stderr)
        return 2
    except SQLAlchemyError as error:
        print(f"Database operation failed: {error}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
