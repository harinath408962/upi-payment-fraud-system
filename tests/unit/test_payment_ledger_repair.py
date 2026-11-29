from decimal import Decimal
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from app.models.ledger_account import LedgerAccount
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.refund import Refund
from app.services import ledger_posting_service
from app.services.refund_posting_service import post_successful_refund
from app.utils import repair_missing_payment_ledger as repair


def _ensure_accounts(db_session, merchant, platform=True, merchant_account=True):
    platform_rows = db_session.execute(
        select(LedgerAccount).where(
            LedgerAccount.account_type == "PLATFORM",
            LedgerAccount.merchant_id.is_(None),
        )
    ).scalars().all()
    merchant_rows = db_session.execute(
        select(LedgerAccount).where(
            LedgerAccount.account_type == "MERCHANT",
            LedgerAccount.merchant_id == merchant.merchant_id,
        )
    ).scalars().all()

    if platform and not platform_rows:
        db_session.add(
            LedgerAccount(
                merchant_id=None,
                account_name="Platform Escrow/Clearing",
                account_type="PLATFORM",
                status="ACTIVE",
            )
        )
    if merchant_account and not merchant_rows:
        db_session.add(
            LedgerAccount(
                merchant_id=merchant.merchant_id,
                account_name="Test Merchant Payable",
                account_type="MERCHANT",
                status="ACTIVE",
            )
        )
    db_session.flush()


def _create_target_payment(payment_factory, amount=Decimal("1000.00")):
    payment = payment_factory["create_payment"](
        amount,
        status="SUCCESS",
        create_ledger=False,
    )
    expectation = repair.PaymentExpectation(amount=amount)
    return payment, {payment.transaction_id: expectation}


def _create_successful_refund(db_session, payment, amount=Decimal("100.00")):
    refund = Refund(
        transaction_id=payment.transaction_id,
        refund_reference=f"repair-refund-{payment.transaction_id}",
        idempotency_key=f"repair-refund-{payment.transaction_id}",
        amount=amount,
        refund_status="SUCCESS",
    )
    db_session.add(refund)
    db_session.flush()
    targets = {
        payment.transaction_id: repair.PaymentExpectation(
            amount=Decimal(payment.amount),
            refunds=(
                repair.ExpectedRefund(
                    refund.refund_id, "SUCCESS", amount
                ),
            ),
        )
    }
    return refund, targets


def _payment_posting_count(db_session, transaction_ids):
    return db_session.execute(
        select(func.count()).select_from(LedgerTransaction).where(
            LedgerTransaction.transaction_id.in_(transaction_ids),
            LedgerTransaction.posting_type == "PAYMENT",
        )
    ).scalar_one()


def test_target_snapshot_matches_verified_allocation_total():
    total = sum(
        (
            target.settlement_allocation
            for target in repair.TARGET_PAYMENTS.values()
        ),
        Decimal("0.00"),
    )

    assert total == Decimal("7151.00")


def test_dry_run_inspects_without_writing(db_session, payment_factory):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    payment, targets = _create_target_payment(payment_factory)

    before_headers = db_session.execute(
        select(func.count()).select_from(LedgerTransaction)
    ).scalar_one()
    before_entries = db_session.execute(
        select(func.count()).select_from(LedgerEntry)
    ).scalar_one()

    inspections, platform_accounts, merchant_accounts = repair.inspect_repair(
        db_session, targets, merchant.merchant_id
    )

    assert inspections[0].transaction_id == payment.transaction_id
    assert inspections[0].disposition == "eligible"
    assert inspections[0].settlement_allocations == ()
    assert inspections[0].refunds == ()
    assert len(platform_accounts) == 1
    assert len(merchant_accounts) == 1
    assert db_session.execute(
        select(func.count()).select_from(LedgerTransaction)
    ).scalar_one() == before_headers
    assert db_session.execute(
        select(func.count()).select_from(LedgerEntry)
    ).scalar_one() == before_entries


def test_apply_posts_full_balanced_payment_and_rerun_skips(
    db_session, payment_factory
):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    payment, targets = _create_target_payment(payment_factory)

    first_result = repair.apply_repair(
        db_session, targets, merchant.merchant_id
    )
    second_result = repair.apply_repair(
        db_session, targets, merchant.merchant_id
    )

    assert first_result == {payment.transaction_id: "repaired"}
    assert second_result == {payment.transaction_id: "already repaired"}

    posting = db_session.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.transaction_id == payment.transaction_id,
            LedgerTransaction.posting_type == "PAYMENT",
        )
    ).scalar_one()
    assert posting.posting_reference == f"PAYMENT:{payment.transaction_id}"
    assert posting.settlement_id is None

    entries = db_session.execute(
        select(LedgerEntry).where(
            LedgerEntry.ledger_transaction_id == posting.ledger_transaction_id
        )
    ).scalars().all()
    assert len(entries) == 2
    debit = next(entry for entry in entries if entry.entry_type == "DEBIT")
    credit = next(entry for entry in entries if entry.entry_type == "CREDIT")
    debit_account = db_session.get(LedgerAccount, debit.account_id)
    credit_account = db_session.get(LedgerAccount, credit.account_id)

    assert debit.amount == Decimal("1000.00")
    assert debit_account.account_type == "PLATFORM"
    assert debit_account.merchant_id is None
    assert credit.amount == Decimal("1000.00")
    assert credit_account.account_type == "MERCHANT"
    assert credit_account.merchant_id == merchant.merchant_id
    assert debit.amount == credit.amount
    assert payment.transaction_status == "SUCCESS"
    assert _payment_posting_count(db_session, [payment.transaction_id]) == 1


def test_malformed_existing_posting_is_rejected_unchanged(
    db_session, payment_factory
):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    payment, targets = _create_target_payment(payment_factory)
    platform_account = db_session.execute(
        select(LedgerAccount).where(
            LedgerAccount.account_type == "PLATFORM",
            LedgerAccount.merchant_id.is_(None),
        )
    ).scalar_one()

    malformed = LedgerTransaction(
        transaction_id=payment.transaction_id,
        settlement_id=None,
        posting_type="PAYMENT",
        posting_reference=f"PAYMENT:{payment.transaction_id}",
    )
    db_session.add(malformed)
    db_session.flush()
    db_session.add(
        LedgerEntry(
            ledger_transaction_id=malformed.ledger_transaction_id,
            account_id=platform_account.account_id,
            entry_type="DEBIT",
            amount=payment.amount,
        )
    )
    db_session.flush()

    with pytest.raises(repair.RepairError, match="exactly two entries"):
        repair.apply_repair(db_session, targets, merchant.merchant_id)

    assert _payment_posting_count(db_session, [payment.transaction_id]) == 1
    assert db_session.execute(
        select(func.count()).select_from(LedgerEntry).where(
            LedgerEntry.ledger_transaction_id == malformed.ledger_transaction_id
        )
    ).scalar_one() == 1


def test_missing_account_aborts_without_creating_accounts(
    db_session, payment_factory
):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant, platform=False)
    payment, targets = _create_target_payment(payment_factory)

    with pytest.raises(repair.RepairError, match="PLATFORM ledger account is missing"):
        repair.apply_repair(db_session, targets, merchant.merchant_id)

    assert _payment_posting_count(db_session, [payment.transaction_id]) == 0
    assert db_session.execute(
        select(func.count()).select_from(LedgerAccount).where(
            LedgerAccount.account_type == "PLATFORM",
            LedgerAccount.merchant_id.is_(None),
        )
    ).scalar_one() == 0


def test_inactive_account_aborts_repair(db_session, payment_factory):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    payment, targets = _create_target_payment(payment_factory)
    merchant_account = db_session.execute(
        select(LedgerAccount).where(
            LedgerAccount.account_type == "MERCHANT",
            LedgerAccount.merchant_id == merchant.merchant_id,
        )
    ).scalar_one()
    merchant_account.status = "INACTIVE"
    db_session.flush()

    with pytest.raises(repair.RepairError, match="MERCHANT ledger account is inactive"):
        repair.apply_repair(db_session, targets, merchant.merchant_id)

    assert _payment_posting_count(db_session, [payment.transaction_id]) == 0


def test_ineligible_payment_aborts_repair(db_session, payment_factory):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    payment = payment_factory["create_payment"](
        status="FAILED",
        create_ledger=False,
    )
    targets = {
        payment.transaction_id: repair.PaymentExpectation(
            amount=Decimal("1000.00")
        )
    }

    with pytest.raises(repair.RepairError, match="not SUCCESS"):
        repair.apply_repair(db_session, targets, merchant.merchant_id)

    assert _payment_posting_count(db_session, [payment.transaction_id]) == 0


def test_pending_refund_aborts_repair(db_session, payment_factory):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    payment, targets = _create_target_payment(payment_factory)
    db_session.add(
        Refund(
            transaction_id=payment.transaction_id,
            refund_reference="repair-pending-refund",
            idempotency_key="repair-pending-refund",
            amount=Decimal("100.00"),
            refund_status="PROCESSING",
        )
    )
    db_session.flush()

    with pytest.raises(repair.RepairError, match="refund rows differ"):
        repair.apply_repair(db_session, targets, merchant.merchant_id)

    assert _payment_posting_count(db_session, [payment.transaction_id]) == 0


def test_missing_successful_refund_posting_aborts_repair(
    db_session, payment_factory
):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    payment, _ = _create_target_payment(payment_factory)
    _, targets = _create_successful_refund(db_session, payment)

    with pytest.raises(
        repair.RepairError,
        match="must have exactly one matching REFUND ledger transaction",
    ):
        repair.apply_repair(db_session, targets, merchant.merchant_id)

    assert _payment_posting_count(db_session, [payment.transaction_id]) == 0


@pytest.mark.parametrize(
    ("malformation", "error"),
    [
        ("amount", "refund .* amount does not match"),
        ("direction", "refund .* debit uses the wrong account"),
    ],
)
def test_malformed_successful_refund_posting_aborts_repair(
    db_session, payment_factory, malformation, error
):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    payment, _ = _create_target_payment(payment_factory)
    refund, targets = _create_successful_refund(db_session, payment)
    posting = post_successful_refund(db_session, refund, merchant.merchant_id)
    entries = db_session.execute(
        select(LedgerEntry).where(
            LedgerEntry.ledger_transaction_id == posting.ledger_transaction_id
        )
    ).scalars().all()

    if malformation == "amount":
        entries[0].amount = Decimal("99.00")
    else:
        for entry in entries:
            entry.entry_type = (
                "CREDIT" if entry.entry_type == "DEBIT" else "DEBIT"
            )
    db_session.flush()

    with pytest.raises(repair.RepairError, match=error):
        repair.apply_repair(db_session, targets, merchant.merchant_id)

    assert _payment_posting_count(db_session, [payment.transaction_id]) == 0


def test_valid_successful_refund_posting_allows_repair(
    db_session, payment_factory
):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    payment, _ = _create_target_payment(payment_factory)
    refund, targets = _create_successful_refund(db_session, payment)
    refund_posting = post_successful_refund(
        db_session, refund, merchant.merchant_id
    )
    before_entries = db_session.execute(
        select(LedgerEntry)
        .where(
            LedgerEntry.ledger_transaction_id
            == refund_posting.ledger_transaction_id
        )
        .order_by(LedgerEntry.ledger_entry_id)
    ).scalars().all()
    before_entry_values = [
        (entry.account_id, entry.entry_type, Decimal(entry.amount))
        for entry in before_entries
    ]

    outcomes = repair.apply_repair(
        db_session, targets, merchant.merchant_id
    )

    after_entries = db_session.execute(
        select(LedgerEntry)
        .where(
            LedgerEntry.ledger_transaction_id
            == refund_posting.ledger_transaction_id
        )
        .order_by(LedgerEntry.ledger_entry_id)
    ).scalars().all()
    after_entry_values = [
        (entry.account_id, entry.entry_type, Decimal(entry.amount))
        for entry in after_entries
    ]
    assert outcomes == {payment.transaction_id: "repaired"}
    assert before_entry_values == after_entry_values
    assert _payment_posting_count(db_session, [payment.transaction_id]) == 1


def test_failure_on_later_payment_rolls_back_earlier_posting(
    db_session, payment_factory, monkeypatch
):
    merchant = payment_factory["merchant"]
    _ensure_accounts(db_session, merchant)
    first, _ = _create_target_payment(
        payment_factory, Decimal("100.00")
    )
    second, _ = _create_target_payment(
        payment_factory, Decimal("200.00")
    )
    targets = {
        first.transaction_id: repair.PaymentExpectation(Decimal("100.00")),
        second.transaction_id: repair.PaymentExpectation(Decimal("200.00")),
    }
    original_posting = ledger_posting_service.post_successful_payment
    calls = 0

    def fail_second_posting(db, payment):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise repair.RepairError("simulated second-payment failure")
        return original_posting(db, payment)

    monkeypatch.setattr(repair, "post_successful_payment", fail_second_posting)

    with pytest.raises(repair.RepairError, match="second-payment failure"):
        repair.apply_repair(db_session, targets, merchant.merchant_id)

    assert _payment_posting_count(
        db_session, [first.transaction_id, second.transaction_id]
    ) == 0


def test_apply_cli_requires_database_confirmation():
    with pytest.raises(SystemExit) as error:
        repair.main(["--apply"])

    assert error.value.code == 2


def test_apply_cli_requires_maintenance_confirmation():
    with pytest.raises(SystemExit) as error:
        repair.main(
            [
                "--apply",
                "--confirm-database",
                "upi_fraud_system",
            ]
        )

    assert error.value.code == 2


def test_database_identity_rejects_unexpected_selected_database():
    class ScalarResult:
        def __init__(self, value):
            self.value = value

        def scalar_one_or_none(self):
            return self.value

        def scalar_one(self):
            return self.value

    class FakeConnection:
        dialect = SimpleNamespace(name="mysql")

        def __init__(self):
            self.statements = []

        def execute(self, statement):
            self.statements.append(str(statement))
            if len(self.statements) == 1:
                return ScalarResult("upi_fraud_system_test")
            return ScalarResult("8.0.46")

    connection = FakeConnection()
    with pytest.raises(repair.RepairError, match="connected database is"):
        repair.verify_database_identity(connection)

    assert connection.statements == ["SELECT DATABASE()", "SELECT VERSION()"]


def test_cli_refuses_the_isolated_test_database():
    assert repair.engine.url.database == "upi_fraud_system_test"
    assert repair.main([]) == 2
