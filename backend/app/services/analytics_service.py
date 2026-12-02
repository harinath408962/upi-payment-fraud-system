from datetime import datetime
from decimal import Decimal
from typing import TypedDict

from sqlalchemy import func, or_, select, union
from sqlalchemy.orm import Session

from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.merchant_recovery import MerchantRecovery
from app.models.payment_transaction import PaymentTransaction
from app.models.reconciliation_exception import ReconciliationException
from app.models.reconciliation_run import ReconciliationRun
from app.models.refund import Refund
from app.models.settlement import Settlement
from app.models.settlement_item import SettlementItem
from app.models.settlement_recovery_allocation import (
    SettlementRecoveryAllocation,
)


_ZERO = Decimal("0.00")
_RATE_QUANTUM = Decimal("0.01")
_PAYMENT_STATUSES = ("CREATED", "PENDING", "SUCCESS", "FAILED", "CANCELLED")
_REFUND_STATUSES = ("REQUESTED", "PROCESSING", "SUCCESS", "FAILED")
_SETTLEMENT_STATUSES = ("CREATED", "PROCESSING", "SETTLED", "FAILED")


class AnalyticsCurrencyError(ValueError):
    """Raised when an aggregate amount cannot be assigned to one currency."""


class PaymentAnalytics(TypedDict):
    total_count: int
    total_amount_by_currency: dict[str, Decimal]
    counts_by_status: dict[str, int]
    success_rate: Decimal


class RefundAnalytics(TypedDict):
    total_count: int
    total_amount_by_currency: dict[str, Decimal]
    counts_by_status: dict[str, int]


class SettlementAnalytics(TypedDict):
    total_count: int
    gross_amount_by_currency: dict[str, Decimal]
    net_amount_by_currency: dict[str, Decimal]
    counts_by_status: dict[str, int]


class ReconciliationAnalytics(TypedDict):
    matched_runs: int
    mismatched_runs: int
    open_exceptions: int


class CurrencyLedgerTotals(TypedDict):
    debit_total: Decimal
    credit_total: Decimal


class Role3Analytics(TypedDict):
    payments: PaymentAnalytics
    refunds: RefundAnalytics
    settlements: SettlementAnalytics
    reconciliation: ReconciliationAnalytics
    ledger: dict[str, CurrencyLedgerTotals]


def _date_filters(
    column,
    start_at: datetime | None,
    end_at: datetime | None,
) -> list:
    filters = []
    if start_at is not None:
        filters.append(column >= start_at)
    if end_at is not None:
        filters.append(column < end_at)
    return filters


def _settlement_currency_map():
    item_currencies = select(
        SettlementItem.settlement_id.label("settlement_id"),
        PaymentTransaction.currency.label("currency"),
    ).join(
        PaymentTransaction,
        PaymentTransaction.transaction_id == SettlementItem.transaction_id,
    )
    recovery_currencies = (
        select(
            SettlementRecoveryAllocation.settlement_id.label("settlement_id"),
            PaymentTransaction.currency.label("currency"),
        )
        .join(
            MerchantRecovery,
            MerchantRecovery.recovery_id
            == SettlementRecoveryAllocation.recovery_id,
        )
        .join(Refund, Refund.refund_id == MerchantRecovery.refund_id)
        .join(
            PaymentTransaction,
            PaymentTransaction.transaction_id == Refund.transaction_id,
        )
    )
    sources = union(item_currencies, recovery_currencies).subquery(
        "settlement_currency_sources"
    )
    return (
        select(
            sources.c.settlement_id,
            func.min(sources.c.currency).label("currency"),
            func.count(sources.c.currency).label("currency_count"),
        )
        .group_by(sources.c.settlement_id)
        .subquery("settlement_currency_map")
    )


def _raise_if_unattributable_settlements(
    db: Session,
    currency_map,
    *,
    settlement_filters: list,
    ledger_filters: list | None = None,
) -> None:
    if ledger_filters is None:
        invalid_count = db.execute(
            select(func.count(Settlement.settlement_id))
            .select_from(Settlement)
            .outerjoin(
                currency_map,
                currency_map.c.settlement_id == Settlement.settlement_id,
            )
            .where(
                *settlement_filters,
                or_(
                    currency_map.c.settlement_id.is_(None),
                    currency_map.c.currency_count != 1,
                ),
            )
        ).scalar_one()
    else:
        invalid_count = db.execute(
            select(func.count(LedgerTransaction.ledger_transaction_id))
            .select_from(LedgerTransaction)
            .outerjoin(
                currency_map,
                currency_map.c.settlement_id == LedgerTransaction.settlement_id,
            )
            .where(
                LedgerTransaction.settlement_id.is_not(None),
                *ledger_filters,
                or_(
                    currency_map.c.settlement_id.is_(None),
                    currency_map.c.currency_count != 1,
                ),
            )
        ).scalar_one()

    if invalid_count:
        raise AnalyticsCurrencyError(
            "Settlement amounts require exactly one attributable currency"
        )


def get_role3_analytics(
    db: Session,
    *,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
) -> Role3Analytics:
    """Return read-only aggregate metrics for the requested half-open range."""
    if db is None:
        raise ValueError("db is required")
    if start_at is not None and end_at is not None and start_at >= end_at:
        raise ValueError("start_at must be earlier than end_at")

    payment_counts = {status: 0 for status in _PAYMENT_STATUSES}
    payment_amounts: dict[str, Decimal] = {}
    payment_count = 0
    payment_rows = db.execute(
        select(
            PaymentTransaction.currency,
            PaymentTransaction.transaction_status,
            func.count(PaymentTransaction.transaction_id),
            func.sum(PaymentTransaction.amount),
        )
        .where(
            *_date_filters(
                PaymentTransaction.created_at,
                start_at,
                end_at,
            )
        )
        .group_by(
            PaymentTransaction.currency,
            PaymentTransaction.transaction_status,
        )
    ).all()
    for currency, status, count, amount in payment_rows:
        payment_count += count
        payment_counts[status] = payment_counts.get(status, 0) + count
        payment_amounts[currency] = (
            payment_amounts.get(currency, _ZERO) + (amount or _ZERO)
        )

    refund_counts = {status: 0 for status in _REFUND_STATUSES}
    refund_amounts: dict[str, Decimal] = {}
    refund_count = 0
    refund_rows = db.execute(
        select(
            PaymentTransaction.currency,
            Refund.refund_status,
            func.count(Refund.refund_id),
            func.sum(Refund.amount),
        )
        .select_from(Refund)
        .join(
            PaymentTransaction,
            PaymentTransaction.transaction_id == Refund.transaction_id,
        )
        .where(*_date_filters(Refund.created_at, start_at, end_at))
        .group_by(PaymentTransaction.currency, Refund.refund_status)
    ).all()
    for currency, status, count, amount in refund_rows:
        refund_count += count
        refund_counts[status] = refund_counts.get(status, 0) + count
        refund_amounts[currency] = (
            refund_amounts.get(currency, _ZERO) + (amount or _ZERO)
        )

    settlement_filters = _date_filters(Settlement.created_at, start_at, end_at)
    currency_map = _settlement_currency_map()
    _raise_if_unattributable_settlements(
        db,
        currency_map,
        settlement_filters=settlement_filters,
    )
    settlement_counts = {status: 0 for status in _SETTLEMENT_STATUSES}
    settlement_gross: dict[str, Decimal] = {}
    settlement_net: dict[str, Decimal] = {}
    settlement_count = 0
    settlement_rows = db.execute(
        select(
            currency_map.c.currency,
            Settlement.settlement_status,
            func.count(Settlement.settlement_id),
            func.sum(Settlement.gross_amount),
            func.sum(Settlement.net_amount),
        )
        .select_from(Settlement)
        .join(
            currency_map,
            currency_map.c.settlement_id == Settlement.settlement_id,
        )
        .where(*settlement_filters)
        .group_by(currency_map.c.currency, Settlement.settlement_status)
    ).all()
    for currency, status, count, gross, net in settlement_rows:
        settlement_count += count
        settlement_counts[status] = settlement_counts.get(status, 0) + count
        settlement_gross[currency] = (
            settlement_gross.get(currency, _ZERO) + (gross or _ZERO)
        )
        settlement_net[currency] = (
            settlement_net.get(currency, _ZERO) + (net or _ZERO)
        )

    reconciliation_filters = _date_filters(
        ReconciliationRun.executed_at,
        start_at,
        end_at,
    )
    reconciliation_counts = {"MATCHED": 0, "MISMATCHED": 0}
    reconciliation_rows = db.execute(
        select(
            ReconciliationRun.reconciliation_status,
            func.count(ReconciliationRun.reconciliation_id),
        )
        .where(*reconciliation_filters)
        .group_by(ReconciliationRun.reconciliation_status)
    ).all()
    for status, count in reconciliation_rows:
        if status in reconciliation_counts:
            reconciliation_counts[status] = count

    exception_count = db.execute(
        select(func.count(ReconciliationException.exception_id)).where(
            ReconciliationException.resolution_status == "OPEN",
            *_date_filters(
                ReconciliationException.created_at,
                start_at,
                end_at,
            ),
        )
    ).scalar_one()

    ledger_filters = _date_filters(LedgerTransaction.posted_at, start_at, end_at)
    _raise_if_unattributable_settlements(
        db,
        currency_map,
        settlement_filters=[],
        ledger_filters=ledger_filters,
    )
    ledger_totals: dict[str, CurrencyLedgerTotals] = {}

    payment_ledger_rows = db.execute(
        select(
            PaymentTransaction.currency,
            LedgerEntry.entry_type,
            func.sum(LedgerEntry.amount),
        )
        .select_from(LedgerTransaction)
        .join(
            PaymentTransaction,
            PaymentTransaction.transaction_id == LedgerTransaction.transaction_id,
        )
        .join(
            LedgerEntry,
            LedgerEntry.ledger_transaction_id
            == LedgerTransaction.ledger_transaction_id,
        )
        .where(
            LedgerTransaction.transaction_id.is_not(None),
            *ledger_filters,
        )
        .group_by(PaymentTransaction.currency, LedgerEntry.entry_type)
    ).all()
    settlement_ledger_rows = db.execute(
        select(
            currency_map.c.currency,
            LedgerEntry.entry_type,
            func.sum(LedgerEntry.amount),
        )
        .select_from(LedgerTransaction)
        .join(
            currency_map,
            currency_map.c.settlement_id == LedgerTransaction.settlement_id,
        )
        .join(
            LedgerEntry,
            LedgerEntry.ledger_transaction_id
            == LedgerTransaction.ledger_transaction_id,
        )
        .where(
            LedgerTransaction.settlement_id.is_not(None),
            *ledger_filters,
        )
        .group_by(currency_map.c.currency, LedgerEntry.entry_type)
    ).all()
    for currency, entry_type, amount in (
        payment_ledger_rows + settlement_ledger_rows
    ):
        totals = ledger_totals.setdefault(
            currency,
            {"debit_total": _ZERO, "credit_total": _ZERO},
        )
        key = "debit_total" if entry_type == "DEBIT" else "credit_total"
        totals[key] += amount or _ZERO

    successful_count = payment_counts.get("SUCCESS", 0)
    success_rate = (
        (
            Decimal(successful_count)
            * Decimal("100")
            / Decimal(payment_count)
        ).quantize(_RATE_QUANTUM)
        if payment_count
        else _ZERO
    )

    return {
        "payments": {
            "total_count": payment_count,
            "total_amount_by_currency": payment_amounts,
            "counts_by_status": payment_counts,
            "success_rate": success_rate,
        },
        "refunds": {
            "total_count": refund_count,
            "total_amount_by_currency": refund_amounts,
            "counts_by_status": refund_counts,
        },
        "settlements": {
            "total_count": settlement_count,
            "gross_amount_by_currency": settlement_gross,
            "net_amount_by_currency": settlement_net,
            "counts_by_status": settlement_counts,
        },
        "reconciliation": {
            "matched_runs": reconciliation_counts["MATCHED"],
            "mismatched_runs": reconciliation_counts["MISMATCHED"],
            "open_exceptions": exception_count,
        },
        "ledger": ledger_totals,
    }
