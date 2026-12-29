"""Extended read-only analytics service for the modernized dashboard."""

from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import json
import math
from pathlib import Path
from typing import Any

from sqlalchemy import func, inspect, or_, select
from sqlalchemy.orm import Session

from app.core.config import settings
from app.models.inbox_event import InboxEvent
from app.models.ledger_account import LedgerAccount
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.merchant import Merchant
from app.models.merchant_recovery import MerchantRecovery
from app.models.outbox_event import OutboxEvent
from app.models.payment_attempt import PaymentAttempt
from app.models.payment_transaction import PaymentTransaction
from app.models.provider_webhook_receipt import ProviderWebhookReceipt
from app.models.reconciliation_exception import ReconciliationException
from app.models.reconciliation_run import ReconciliationRun
from app.models.refund import Refund
from app.models.retry_attempt import RetryAttempt
from app.models.settlement import Settlement
from app.models.settlement_item import SettlementItem
from app.services.fraud_ml_service import (
    FraudModelArtifactError,
    InvalidFraudModelVersionError,
    UnknownFraudModelVersionError,
)
from app.services.fraud_prediction_service import predict_transaction_fraud
from app.services.fraud_feature_service import (
    FraudFeatureError,
    get_transaction_fraud_features,
)
from app.services.fraud_risk_service import calculate_transaction_fraud_risk


_ZERO = Decimal("0.00")
_QUANTUM = Decimal("0.01")
_PAYMENT_STATUSES = ("CREATED", "PENDING", "SUCCESS", "FAILED", "CANCELLED")
_REFUND_STATUSES = ("REQUESTED", "PROCESSING", "SUCCESS", "FAILED")
_SETTLEMENT_STATUSES = ("CREATED", "PROCESSING", "SETTLED", "FAILED")
_RECON_STATUSES = ("MATCHED", "MISMATCHED", "PENDING")
_EXCEPTION_STATUSES = ("OPEN", "INVESTIGATING", "RESOLVED")
_OUTBOX_STATUSES = ("PENDING", "PROCESSING", "DELIVERED", "FAILED")


def _d(val: Any) -> Decimal:
    if val is None:
        return _ZERO
    if isinstance(val, Decimal):
        return val.quantize(_QUANTUM)
    return Decimal(str(val)).quantize(_QUANTUM)


def _table_exists(db: Session, table_name: str) -> bool:
    try:
        return bool(inspect(db.get_bind()).has_table(table_name))
    except Exception:
        return False


def _fmt_money_map(mapping: dict[str, Decimal]) -> dict[str, str]:
    return {k: str(_d(v)) for k, v in sorted(mapping.items())}


def _pct(numerator: Decimal | int, denominator: Decimal | int) -> float:
    denom = Decimal(str(denominator))
    if denom <= 0:
        return 0.0
    return float(
        (Decimal(str(numerator)) * Decimal("100") / denom).quantize(_QUANTUM)
    )


def _delta_pct(current: Decimal | int | float, previous: Decimal | int | float) -> float | None:
    prev = Decimal(str(previous))
    curr = Decimal(str(current))
    if prev == 0:
        return None if curr == 0 else None
    return float(((curr - prev) * Decimal("100") / abs(prev)).quantize(_QUANTUM))


def _bucket_key(dt: datetime | None, granularity: str) -> str:
    if dt is None:
        return "Unknown"
    d = dt.date() if isinstance(dt, datetime) else dt
    if granularity == "month":
        return d.strftime("%Y-%m")
    if granularity == "week":
        iso = d.isocalendar()
        week_start = date.fromisocalendar(iso.year, iso.week, 1)
        return week_start.isoformat()
    return d.isoformat()


def _date_filters(column, start_at: datetime | None, end_at: datetime | None) -> list:
    filters = []
    if start_at is not None:
        filters.append(column >= start_at)
    if end_at is not None:
        filters.append(column < end_at)
    return filters


def _payment_filters(
    start_at: datetime | None,
    end_at: datetime | None,
    status: str | None = None,
    merchant_id: int | None = None,
) -> list:
    filters = _date_filters(PaymentTransaction.created_at, start_at, end_at)
    if status:
        filters.append(PaymentTransaction.transaction_status == status.upper())
    if merchant_id is not None:
        filters.append(PaymentTransaction.merchant_id == merchant_id)
    return filters


def _compute_kpi_snapshot(
    db: Session,
    *,
    start_at: datetime | None,
    end_at: datetime | None,
    status: str | None,
    merchant_id: int | None,
) -> dict[str, Any]:
    p_filters = _payment_filters(start_at, end_at, status, merchant_id)
    p_rows = db.execute(
        select(
            PaymentTransaction.currency,
            PaymentTransaction.transaction_status,
            func.count(PaymentTransaction.transaction_id),
            func.sum(PaymentTransaction.amount),
        )
        .where(*p_filters)
        .group_by(PaymentTransaction.currency, PaymentTransaction.transaction_status)
    ).all()

    counts = {s: 0 for s in _PAYMENT_STATUSES}
    total_val: dict[str, Decimal] = {}
    success_val: dict[str, Decimal] = {}
    total_tx = 0
    for currency, tx_status, cnt, amt in p_rows:
        c = int(cnt or 0)
        a = _d(amt)
        total_tx += c
        counts[tx_status] = counts.get(tx_status, 0) + c
        total_val[currency] = total_val.get(currency, _ZERO) + a
        if tx_status == "SUCCESS":
            success_val[currency] = success_val.get(currency, _ZERO) + a

    r_filters = _date_filters(Refund.created_at, start_at, end_at)
    if merchant_id is not None:
        r_filters.append(PaymentTransaction.merchant_id == merchant_id)
    r_rows = db.execute(
        select(
            PaymentTransaction.currency,
            Refund.refund_status,
            func.count(Refund.refund_id),
            func.sum(Refund.amount),
        )
        .select_from(Refund)
        .join(PaymentTransaction, PaymentTransaction.transaction_id == Refund.transaction_id)
        .where(*r_filters)
        .group_by(PaymentTransaction.currency, Refund.refund_status)
    ).all()

    refund_total_val: dict[str, Decimal] = {}
    refund_success_val: dict[str, Decimal] = {}
    refund_total_count = 0
    for currency, r_status, cnt, amt in r_rows:
        c = int(cnt or 0)
        a = _d(amt)
        refund_total_count += c
        refund_total_val[currency] = refund_total_val.get(currency, _ZERO) + a
        if r_status == "SUCCESS":
            refund_success_val[currency] = refund_success_val.get(currency, _ZERO) + a

    primary_currency = "INR" if ("INR" in total_val or not total_val) else sorted(total_val.keys())[0]
    success_count = counts.get("SUCCESS", 0)
    avg_by_currency = {
        cur: str((amt / Decimal(total_tx)).quantize(_QUANTUM)) if total_tx else "0.00"
        for cur, amt in total_val.items()
    }
    p_succ_primary = success_val.get(primary_currency, _ZERO)
    r_succ_primary = refund_success_val.get(primary_currency, _ZERO)

    return {
        "total_transactions": total_tx,
        "successful_transactions": success_count,
        "failed_transactions": counts.get("FAILED", 0),
        "pending_transactions": counts.get("PENDING", 0),
        "created_transactions": counts.get("CREATED", 0),
        "cancelled_transactions": counts.get("CANCELLED", 0),
        "total_transaction_value": _fmt_money_map(total_val),
        "total_successful_value": _fmt_money_map(success_val),
        "total_refund_amount": _fmt_money_map(refund_total_val),
        "successful_refund_amount": _fmt_money_map(refund_success_val),
        "total_refund_count": refund_total_count,
        "payment_success_rate": _pct(success_count, total_tx),
        "refund_rate_pct": _pct(r_succ_primary, p_succ_primary),
        "average_transaction_value": avg_by_currency,
        "primary_currency": primary_currency,
    }


def _amount_bucket_label(amount: Decimal) -> tuple[int, str, float, float | None]:
    val = float(amount)
    if val < 500:
        return (0, "₹0–₹499", 0, 500)
    if val < 1000:
        return (1, "₹500–₹999", 500, 1000)
    if val < 5000:
        return (2, "₹1k–₹5k", 1000, 5000)
    if val < 10000:
        return (3, "₹5k–₹10k", 5000, 10000)
    if val < 25000:
        return (4, "₹10k–₹25k", 10000, 25000)
    if val < 50000:
        return (5, "₹25k–₹50k", 25000, 50000)
    return (6, "₹50k+", 50000, None)


def get_dashboard_analytics(
    db: Session,
    *,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    status: str | None = None,
    merchant_id: int | None = None,
    granularity: str = "day",
) -> dict[str, Any]:
    """Return full aggregated dashboard analytics without loading raw unbounded rows to frontend."""
    if granularity not in {"day", "week", "month"}:
        granularity = "day"
    normalized_status = status.strip().upper() if status and status.strip() else None

    kpis = _compute_kpi_snapshot(
        db,
        start_at=start_at,
        end_at=end_at,
        status=normalized_status,
        merchant_id=merchant_id,
    )
    primary_currency = kpis["primary_currency"]

    # Previous period comparison (only when both bounds are provided)
    comparison: dict[str, float | None] | None = None
    if start_at is not None and end_at is not None and start_at < end_at:
        span = end_at - start_at
        prev_kpis = _compute_kpi_snapshot(
            db,
            start_at=start_at - span,
            end_at=start_at,
            status=normalized_status,
            merchant_id=merchant_id,
        )
        curr_tv = _d(kpis["total_transaction_value"].get(primary_currency, _ZERO))
        prev_tv = _d(prev_kpis["total_transaction_value"].get(primary_currency, _ZERO))
        curr_sv = _d(kpis["total_successful_value"].get(primary_currency, _ZERO))
        prev_sv = _d(prev_kpis["total_successful_value"].get(primary_currency, _ZERO))
        curr_rv = _d(kpis["total_refund_amount"].get(primary_currency, _ZERO))
        prev_rv = _d(prev_kpis["total_refund_amount"].get(primary_currency, _ZERO))
        comparison = {
            "total_transactions_pct": _delta_pct(kpis["total_transactions"], prev_kpis["total_transactions"]),
            "successful_transactions_pct": _delta_pct(kpis["successful_transactions"], prev_kpis["successful_transactions"]),
            "failed_transactions_pct": _delta_pct(kpis["failed_transactions"], prev_kpis["failed_transactions"]),
            "pending_transactions_pct": _delta_pct(kpis["pending_transactions"], prev_kpis["pending_transactions"]),
            "total_transaction_value_pct": _delta_pct(curr_tv, prev_tv),
            "total_successful_value_pct": _delta_pct(curr_sv, prev_sv),
            "total_refund_amount_pct": _delta_pct(curr_rv, prev_rv),
            "success_rate_pts": round(kpis["payment_success_rate"] - prev_kpis["payment_success_rate"], 2)
            if prev_kpis["total_transactions"] > 0
            else None,
            "previous_period_start": (start_at - span).date().isoformat(),
            "previous_period_end": (start_at - timedelta(days=1)).date().isoformat(),
        }

    # --- Merchant summary (for filter dropdown + performance chart) ---
    merchant_rows = db.execute(
        select(Merchant.merchant_id, Merchant.merchant_name, Merchant.status, Merchant.business_type)
        .order_by(Merchant.merchant_id.asc())
    ).all()
    merchant_names = {int(r.merchant_id): r.merchant_name for r in merchant_rows}
    m_tx_filters = _payment_filters(start_at, end_at, normalized_status, None)
    m_agg_rows = db.execute(
        select(
            PaymentTransaction.merchant_id,
            PaymentTransaction.currency,
            PaymentTransaction.transaction_status,
            func.count(PaymentTransaction.transaction_id),
            func.sum(PaymentTransaction.amount),
        )
        .where(*m_tx_filters)
        .group_by(
            PaymentTransaction.merchant_id,
            PaymentTransaction.currency,
            PaymentTransaction.transaction_status,
        )
    ).all()
    merchant_stats: dict[int, dict[str, Any]] = {}
    for m in merchant_rows:
        mid = int(m.merchant_id)
        merchant_stats[mid] = {
            "merchant_id": mid,
            "merchant_name": m.merchant_name,
            "status": m.status,
            "business_type": m.business_type,
            "transaction_count": 0,
            "success_count": 0,
            "failed_count": 0,
            "total_amount": _ZERO,
            "success_amount": _ZERO,
        }
    for mid, currency, tx_status, cnt, amt in m_agg_rows:
        mid_i = int(mid)
        entry = merchant_stats.setdefault(
            mid_i,
            {
                "merchant_id": mid_i,
                "merchant_name": f"Merchant #{mid_i}",
                "status": "ACTIVE",
                "business_type": None,
                "transaction_count": 0,
                "success_count": 0,
                "failed_count": 0,
                "total_amount": _ZERO,
                "success_amount": _ZERO,
            },
        )
        c = int(cnt or 0)
        entry["transaction_count"] += c
        if tx_status == "SUCCESS":
            entry["success_count"] += c
            if currency == primary_currency:
                entry["success_amount"] += _d(amt)
        elif tx_status == "FAILED":
            entry["failed_count"] += c
        if currency == primary_currency:
            entry["total_amount"] += _d(amt)

    merchants_list = []
    for entry in sorted(merchant_stats.values(), key=lambda x: (-x["transaction_count"], x["merchant_id"])):
        merchants_list.append({
            **entry,
            "total_amount": str(_d(entry["total_amount"])),
            "success_amount": str(_d(entry["success_amount"])),
            "success_rate": _pct(entry["success_count"], entry["transaction_count"]),
        })

    # --- Payments time series & amount histogram ---
    p_filters = _payment_filters(start_at, end_at, normalized_status, merchant_id)
    p_detail_rows = db.execute(
        select(
            PaymentTransaction.transaction_id,
            PaymentTransaction.created_at,
            PaymentTransaction.transaction_status,
            PaymentTransaction.amount,
            PaymentTransaction.currency,
        )
        .where(*p_filters)
        .order_by(PaymentTransaction.created_at.asc())
    ).all()

    payment_buckets: dict[str, dict[str, Any]] = {}
    histogram_map: dict[int, dict[str, Any]] = {
        idx: {"label": lbl, "min_amount": mn, "max_amount": mx, "count": 0, "total_amount": _ZERO}
        for idx, lbl, mn, mx in (
            (0, "₹0–₹499", 0, 500),
            (1, "₹500–₹999", 500, 1000),
            (2, "₹1k–₹5k", 1000, 5000),
            (3, "₹5k–₹10k", 5000, 10000),
            (4, "₹10k–₹25k", 10000, 25000),
            (5, "₹25k–₹50k", 25000, 50000),
            (6, "₹50k+", 50000, None),
        )
    }
    currencies_present: set[str] = set()
    filtered_tx_statuses: dict[int, str] = {}
    payment_status_counts = {s: 0 for s in _PAYMENT_STATUSES}

    for tx_id, created_at, tx_status, amt, currency in p_detail_rows:
        currencies_present.add(currency)
        filtered_tx_statuses[int(tx_id)] = tx_status
        payment_status_counts[tx_status] = payment_status_counts.get(tx_status, 0) + 1
        d_amt = _d(amt)
        bk = _bucket_key(created_at, granularity)
        b = payment_buckets.setdefault(
            bk,
            {
                "bucket": bk,
                "total_count": 0,
                "success_count": 0,
                "failed_count": 0,
                "pending_count": 0,
                "other_count": 0,
                "total_amount": _ZERO,
                "success_amount": _ZERO,
            },
        )
        b["total_count"] += 1
        if tx_status == "SUCCESS":
            b["success_count"] += 1
            if currency == primary_currency:
                b["success_amount"] += d_amt
        elif tx_status == "FAILED":
            b["failed_count"] += 1
        elif tx_status == "PENDING":
            b["pending_count"] += 1
        else:
            b["other_count"] += 1
        if currency == primary_currency:
            b["total_amount"] += d_amt
            h_idx, _, _, _ = _amount_bucket_label(d_amt)
            histogram_map[h_idx]["count"] += 1
            histogram_map[h_idx]["total_amount"] += d_amt

    payment_time_series = [
        {
            **b,
            "total_amount": str(_d(b["total_amount"])),
            "success_amount": str(_d(b["success_amount"])),
        }
        for _, b in sorted(payment_buckets.items())
    ]
    amount_distribution = [
        {
            "label": v["label"],
            "min_amount": v["min_amount"],
            "max_amount": v["max_amount"],
            "count": v["count"],
            "total_amount": str(_d(v["total_amount"])),
        }
        for _, v in sorted(histogram_map.items())
    ]

    # --- Payment attempts & retries ---
    attempt_query = (
        select(
            PaymentAttempt.transaction_id,
            func.count(PaymentAttempt.payment_attempt_id).label("attempt_count"),
        )
        .join(PaymentTransaction, PaymentTransaction.transaction_id == PaymentAttempt.transaction_id)
        .where(*p_filters)
        .group_by(PaymentAttempt.transaction_id)
    )
    attempt_rows = db.execute(attempt_query).all()
    total_attempts = 0
    multi_attempt_txs = 0
    attempts_dist: dict[str, int] = defaultdict(int)
    for tx_id, att_cnt in attempt_rows:
        c = int(att_cnt or 0)
        total_attempts += c
        if c > 1:
            multi_attempt_txs += 1
        bucket_label = "1" if c == 1 else "2" if c == 2 else "3" if c == 3 else "4+"
        attempts_dist[bucket_label] += 1

    retry_rows = db.execute(
        select(
            RetryAttempt.transaction_id,
            RetryAttempt.retry_status,
            RetryAttempt.retry_source,
            PaymentTransaction.transaction_status,
        )
        .join(PaymentTransaction, PaymentTransaction.transaction_id == RetryAttempt.transaction_id)
        .where(*p_filters)
    ).all()
    retries_by_status: dict[str, int] = defaultdict(int)
    retries_by_source: dict[str, int] = defaultdict(int)
    retried_tx_final: dict[int, str] = {}
    for tx_id, r_status, r_source, final_status in retry_rows:
        retries_by_status[r_status] += 1
        retries_by_source[r_source] += 1
        retried_tx_final[int(tx_id)] = final_status
    recovered_after_retry = sum(1 for st in retried_tx_final.values() if st == "SUCCESS")
    failed_after_retry = sum(1 for st in retried_tx_final.values() if st == "FAILED")

    attempt_analytics = {
        "total_attempts": total_attempts,
        "transactions_with_multiple_attempts": multi_attempt_txs,
        "total_retries": len(retry_rows),
        "retried_transactions": len(retried_tx_final),
        "recovered_after_retry_count": recovered_after_retry,
        "failed_after_retry_count": failed_after_retry,
        "retries_by_status": dict(sorted(retries_by_status.items())),
        "retries_by_source": dict(sorted(retries_by_source.items())),
        "attempts_distribution": [
            {"label": lbl, "count": attempts_dist.get(lbl, 0)}
            for lbl in ("1", "2", "3", "4+")
        ],
    }

    # --- Refund analytics ---
    r_filters = _date_filters(Refund.created_at, start_at, end_at)
    if merchant_id is not None:
        r_filters.append(PaymentTransaction.merchant_id == merchant_id)
    r_detail_rows = db.execute(
        select(
            Refund.refund_id,
            Refund.created_at,
            Refund.completed_at,
            Refund.refund_status,
            Refund.amount,
            PaymentTransaction.currency,
        )
        .select_from(Refund)
        .join(PaymentTransaction, PaymentTransaction.transaction_id == Refund.transaction_id)
        .where(*r_filters)
        .order_by(Refund.created_at.asc())
    ).all()
    refund_status_counts = {s: 0 for s in _REFUND_STATUSES}
    refund_buckets: dict[str, dict[str, Any]] = {}
    refund_total_by_cur: dict[str, Decimal] = {}
    refund_success_by_cur: dict[str, Decimal] = {}
    refund_durations_hrs: list[float] = []
    for _, created_at, completed_at, r_status, amt, currency in r_detail_rows:
        d_amt = _d(amt)
        refund_status_counts[r_status] = refund_status_counts.get(r_status, 0) + 1
        refund_total_by_cur[currency] = refund_total_by_cur.get(currency, _ZERO) + d_amt
        if r_status == "SUCCESS":
            refund_success_by_cur[currency] = refund_success_by_cur.get(currency, _ZERO) + d_amt
        if created_at and completed_at and completed_at >= created_at:
            refund_durations_hrs.append((completed_at - created_at).total_seconds() / 3600.0)
        bk = _bucket_key(created_at, granularity)
        b = refund_buckets.setdefault(
            bk,
            {"bucket": bk, "count": 0, "success_count": 0, "failed_count": 0, "pending_count": 0, "amount": _ZERO},
        )
        b["count"] += 1
        if r_status == "SUCCESS":
            b["success_count"] += 1
        elif r_status == "FAILED":
            b["failed_count"] += 1
        else:
            b["pending_count"] += 1
        if currency == primary_currency:
            b["amount"] += d_amt

    refund_time_series = [
        {**b, "amount": str(_d(b["amount"]))} for _, b in sorted(refund_buckets.items())
    ]

    # --- Settlement analytics ---
    s_filters = _date_filters(Settlement.created_at, start_at, end_at)
    if merchant_id is not None:
        s_filters.append(Settlement.merchant_id == merchant_id)
    s_rows = db.execute(
        select(
            Settlement.settlement_id,
            Settlement.settlement_reference,
            Settlement.merchant_id,
            Settlement.gross_amount,
            Settlement.adjustment_amount,
            Settlement.net_amount,
            Settlement.settlement_status,
            Settlement.created_at,
            Settlement.settled_at,
        )
        .where(*s_filters)
        .order_by(Settlement.created_at.desc())
    ).all()

    settlement_status_counts = {s: 0 for s in _SETTLEMENT_STATUSES}
    s_gross_total = _ZERO
    s_adj_total = _ZERO
    s_net_total = _ZERO
    s_settled_amt = _ZERO
    s_pending_amt = _ZERO
    s_buckets: dict[str, dict[str, Any]] = {}
    s_durations: list[float] = []
    recent_batches = []
    for row in s_rows:
        st = row.settlement_status
        settlement_status_counts[st] = settlement_status_counts.get(st, 0) + 1
        g = _d(row.gross_amount)
        adj = _d(row.adjustment_amount)
        net = _d(row.net_amount)
        s_gross_total += g
        s_adj_total += adj
        s_net_total += net
        if st == "SETTLED":
            s_settled_amt += net
        elif st in {"CREATED", "PROCESSING"}:
            s_pending_amt += net
        if row.created_at and row.settled_at and row.settled_at >= row.created_at:
            s_durations.append((row.settled_at - row.created_at).total_seconds() / 3600.0)
        bk = _bucket_key(row.created_at, granularity)
        b = s_buckets.setdefault(
            bk, {"bucket": bk, "count": 0, "gross_amount": _ZERO, "net_amount": _ZERO}
        )
        b["count"] += 1
        b["gross_amount"] += g
        b["net_amount"] += net
        if len(recent_batches) < 12:
            recent_batches.append({
                "settlement_id": int(row.settlement_id),
                "settlement_reference": row.settlement_reference,
                "merchant_id": int(row.merchant_id),
                "merchant_name": merchant_names.get(int(row.merchant_id), f"Merchant #{row.merchant_id}"),
                "gross_amount": str(g),
                "adjustment_amount": str(adj),
                "net_amount": str(net),
                "settlement_status": st,
                "created_at": row.created_at.isoformat() if row.created_at else None,
                "settled_at": row.settled_at.isoformat() if row.settled_at else None,
            })

    rec_filters = _date_filters(MerchantRecovery.created_at, start_at, end_at)
    if merchant_id is not None:
        rec_filters.append(MerchantRecovery.merchant_id == merchant_id)
    rec_rows = db.execute(
        select(
            MerchantRecovery.recovery_status,
            func.count(MerchantRecovery.recovery_id),
            func.sum(MerchantRecovery.recovery_amount),
            func.sum(MerchantRecovery.recovered_amount),
        )
        .where(*rec_filters)
        .group_by(MerchantRecovery.recovery_status)
    ).all()
    rec_by_status = {"OPEN": 0, "PARTIALLY_RECOVERED": 0, "RECOVERED": 0}
    rec_total_amt = _ZERO
    rec_recovered_amt = _ZERO
    rec_total_count = 0
    for st, cnt, r_amt, rec_amt in rec_rows:
        c = int(cnt or 0)
        rec_total_count += c
        rec_by_status[st] = c
        rec_total_amt += _d(r_amt)
        rec_recovered_amt += _d(rec_amt)

    # --- Double-entry ledger analytics ---
    l_filters = _date_filters(LedgerTransaction.posted_at, start_at, end_at)
    ledger_by_posting_rows = db.execute(
        select(
            LedgerTransaction.posting_type,
            LedgerEntry.entry_type,
            func.count(func.distinct(LedgerTransaction.ledger_transaction_id)),
            func.sum(LedgerEntry.amount),
        )
        .select_from(LedgerTransaction)
        .join(LedgerEntry, LedgerEntry.ledger_transaction_id == LedgerTransaction.ledger_transaction_id)
        .where(*l_filters)
        .group_by(LedgerTransaction.posting_type, LedgerEntry.entry_type)
    ).all()
    posting_map: dict[str, dict[str, Any]] = {}
    for p_type, e_type, tx_cnt, amt in ledger_by_posting_rows:
        pm = posting_map.setdefault(
            p_type,
            {"posting_type": p_type, "transaction_count": 0, "debit_total": _ZERO, "credit_total": _ZERO},
        )
        pm["transaction_count"] = max(pm["transaction_count"], int(tx_cnt or 0))
        if e_type == "DEBIT":
            pm["debit_total"] += _d(amt)
        else:
            pm["credit_total"] += _d(amt)

    ledger_by_account_type_rows = db.execute(
        select(
            LedgerAccount.account_type,
            LedgerEntry.entry_type,
            func.sum(LedgerEntry.amount),
        )
        .select_from(LedgerEntry)
        .join(LedgerTransaction, LedgerTransaction.ledger_transaction_id == LedgerEntry.ledger_transaction_id)
        .join(LedgerAccount, LedgerAccount.account_id == LedgerEntry.account_id)
        .where(*l_filters)
        .group_by(LedgerAccount.account_type, LedgerEntry.entry_type)
    ).all()
    acct_type_map: dict[str, dict[str, Any]] = {}
    total_debits = _ZERO
    total_credits = _ZERO
    for a_type, e_type, amt in ledger_by_account_type_rows:
        am = acct_type_map.setdefault(
            a_type, {"account_type": a_type, "debit_total": _ZERO, "credit_total": _ZERO}
        )
        d_amt = _d(amt)
        if e_type == "DEBIT":
            am["debit_total"] += d_amt
            total_debits += d_amt
        else:
            am["credit_total"] += d_amt
            total_credits += d_amt

    ledger_ts_rows = db.execute(
        select(
            LedgerTransaction.posted_at,
            LedgerTransaction.posting_type,
            LedgerEntry.entry_type,
            LedgerEntry.amount,
        )
        .select_from(LedgerEntry)
        .join(LedgerTransaction, LedgerTransaction.ledger_transaction_id == LedgerEntry.ledger_transaction_id)
        .where(*l_filters)
        .order_by(LedgerTransaction.posted_at.asc())
    ).all()
    ledger_buckets: dict[str, dict[str, Any]] = {}
    for posted_at, p_type, e_type, amt in ledger_ts_rows:
        bk = _bucket_key(posted_at, granularity)
        b = ledger_buckets.setdefault(
            bk,
            {"bucket": bk, "debit_total": _ZERO, "credit_total": _ZERO, "payment_amount": _ZERO, "refund_amount": _ZERO, "settlement_amount": _ZERO},
        )
        d_amt = _d(amt)
        if e_type == "DEBIT":
            b["debit_total"] += d_amt
            if p_type == "PAYMENT":
                b["payment_amount"] += d_amt
            elif p_type == "REFUND":
                b["refund_amount"] += d_amt
            elif p_type == "SETTLEMENT":
                b["settlement_amount"] += d_amt
        else:
            b["credit_total"] += d_amt

    ledger_acct_query = (
        select(
            LedgerAccount.account_id,
            LedgerAccount.account_name,
            LedgerAccount.account_type,
            LedgerAccount.merchant_id,
            LedgerEntry.entry_type,
            func.sum(LedgerEntry.amount),
        )
        .select_from(LedgerAccount)
        .outerjoin(LedgerEntry, LedgerEntry.account_id == LedgerAccount.account_id)
        .outerjoin(LedgerTransaction, LedgerTransaction.ledger_transaction_id == LedgerEntry.ledger_transaction_id)
    )
    if l_filters:
        ledger_acct_query = ledger_acct_query.where(*l_filters)
    ledger_acct_rows = db.execute(
        ledger_acct_query.group_by(
            LedgerAccount.account_id,
            LedgerAccount.account_name,
            LedgerAccount.account_type,
            LedgerAccount.merchant_id,
            LedgerEntry.entry_type,
        )
    ).all()
    acct_map: dict[int, dict[str, Any]] = {}
    for aid, aname, atype, mid, etype, amt in ledger_acct_rows:
        entry = acct_map.setdefault(
            int(aid),
            {
                "account_id": int(aid),
                "account_name": aname,
                "account_type": atype,
                "merchant_id": int(mid) if mid is not None else None,
                "debit_total": _ZERO,
                "credit_total": _ZERO,
            },
        )
        if etype == "DEBIT":
            entry["debit_total"] += _d(amt)
        elif etype == "CREDIT":
            entry["credit_total"] += _d(amt)
    ledger_accounts = [
        {
            **a,
            "debit_total": str(_d(a["debit_total"])),
            "credit_total": str(_d(a["credit_total"])),
            "net_credit_minus_debit": str(_d(a["credit_total"] - a["debit_total"])),
        }
        for a in sorted(acct_map.values(), key=lambda x: -(x["debit_total"] + x["credit_total"]))[:20]
    ]

    # --- Reconciliation analytics ---
    rc_filters = _date_filters(ReconciliationRun.executed_at, start_at, end_at)
    rc_rows = db.execute(
        select(
            ReconciliationRun.reconciliation_id,
            ReconciliationRun.settlement_id,
            ReconciliationRun.expected_amount,
            ReconciliationRun.actual_amount,
            ReconciliationRun.difference_amount,
            ReconciliationRun.reconciliation_status,
            ReconciliationRun.executed_at,
        )
        .where(*rc_filters)
        .order_by(ReconciliationRun.executed_at.desc())
    ).all()
    rc_counts = {s: 0 for s in _RECON_STATUSES}
    rc_buckets: dict[str, dict[str, Any]] = {}
    rc_recent = []
    for row in rc_rows:
        st = row.reconciliation_status
        rc_counts[st] = rc_counts.get(st, 0) + 1
        bk = _bucket_key(row.executed_at, granularity)
        b = rc_buckets.setdefault(
            bk, {"bucket": bk, "matched": 0, "mismatched": 0, "pending": 0, "abs_difference": _ZERO}
        )
        if st == "MATCHED":
            b["matched"] += 1
        elif st == "MISMATCHED":
            b["mismatched"] += 1
        else:
            b["pending"] += 1
        b["abs_difference"] += abs(_d(row.difference_amount))
        if len(rc_recent) < 12:
            rc_recent.append({
                "reconciliation_id": int(row.reconciliation_id),
                "settlement_id": int(row.settlement_id),
                "expected_amount": str(_d(row.expected_amount)),
                "actual_amount": str(_d(row.actual_amount)),
                "difference_amount": str(_d(row.difference_amount)),
                "reconciliation_status": st,
                "executed_at": row.executed_at.isoformat() if row.executed_at else None,
            })

    ex_filters = _date_filters(ReconciliationException.created_at, start_at, end_at)
    ex_rows = db.execute(
        select(
            ReconciliationException.exception_type,
            ReconciliationException.resolution_status,
            func.count(ReconciliationException.exception_id),
            func.sum(func.abs(ReconciliationException.discrepancy_amount)),
        )
        .where(*ex_filters)
        .group_by(ReconciliationException.exception_type, ReconciliationException.resolution_status)
    ).all()
    ex_status_counts = {s: 0 for s in _EXCEPTION_STATUSES}
    ex_type_map: dict[str, dict[str, Any]] = {}
    total_discrepancy = _ZERO
    open_discrepancy = _ZERO
    total_exceptions = 0
    for ex_type, res_status, cnt, disc in ex_rows:
        c = int(cnt or 0)
        d_amt = _d(disc)
        total_exceptions += c
        ex_status_counts[res_status] = ex_status_counts.get(res_status, 0) + c
        total_discrepancy += d_amt
        if res_status == "OPEN":
            open_discrepancy += d_amt
        tm = ex_type_map.setdefault(
            ex_type, {"exception_type": ex_type, "count": 0, "discrepancy_amount": _ZERO}
        )
        tm["count"] += c
        tm["discrepancy_amount"] += d_amt

    # --- Operations (Outbox / Inbox / Webhooks) ---
    ob_filters = _date_filters(OutboxEvent.created_at, start_at, end_at)
    ob_status_rows = db.execute(
        select(OutboxEvent.delivery_status, func.count(OutboxEvent.outbox_event_id), func.sum(OutboxEvent.retry_count))
        .where(*ob_filters)
        .group_by(OutboxEvent.delivery_status)
    ).all()
    ob_counts = {s: 0 for s in _OUTBOX_STATUSES}
    ob_total = 0
    ob_retries = 0
    for st, cnt, retries in ob_status_rows:
        c = int(cnt or 0)
        ob_total += c
        ob_counts[st] = c
        ob_retries += int(retries or 0)
    ob_types = [
        {"event_type": et, "count": int(cnt)}
        for et, cnt in db.execute(
            select(OutboxEvent.event_type, func.count(OutboxEvent.outbox_event_id))
            .where(*ob_filters)
            .group_by(OutboxEvent.event_type)
            .order_by(func.count(OutboxEvent.outbox_event_id).desc())
            .limit(8)
        ).all()
    ]

    ib_filters = _date_filters(InboxEvent.processed_at, start_at, end_at)
    ib_total = int(db.execute(select(func.count(InboxEvent.inbox_event_id)).where(*ib_filters)).scalar_one() or 0)
    ib_types = [
        {"event_type": et, "count": int(cnt)}
        for et, cnt in db.execute(
            select(InboxEvent.event_type, func.count(InboxEvent.inbox_event_id))
            .where(*ib_filters)
            .group_by(InboxEvent.event_type)
            .order_by(func.count(InboxEvent.inbox_event_id).desc())
            .limit(8)
        ).all()
    ]

    wh_available = _table_exists(db, ProviderWebhookReceipt.__tablename__)
    wh_counts = {"PROCESSING": 0, "PROCESSED": 0}
    wh_total = 0
    wh_by_agg: dict[str, int] = {}
    wh_by_provider: dict[str, int] = {}
    if wh_available:
        wh_filters = _date_filters(ProviderWebhookReceipt.received_at, start_at, end_at)
        wh_status_rows = db.execute(
            select(ProviderWebhookReceipt.processing_status, func.count(ProviderWebhookReceipt.provider_webhook_receipt_id))
            .where(*wh_filters)
            .group_by(ProviderWebhookReceipt.processing_status)
        ).all()
        for st, cnt in wh_status_rows:
            c = int(cnt or 0)
            wh_total += c
            wh_counts[st] = c
        wh_by_agg = {
            agg: int(cnt)
            for agg, cnt in db.execute(
                select(ProviderWebhookReceipt.aggregate_type, func.count(ProviderWebhookReceipt.provider_webhook_receipt_id))
                .where(*wh_filters)
                .group_by(ProviderWebhookReceipt.aggregate_type)
            ).all()
        }
        wh_by_provider = {
            prov: int(cnt)
            for prov, cnt in db.execute(
                select(ProviderWebhookReceipt.provider, func.count(ProviderWebhookReceipt.provider_webhook_receipt_id))
                .where(*wh_filters)
                .group_by(ProviderWebhookReceipt.provider)
            ).all()
        }

    return {
        "filters": {
            "start_date": start_at.date().isoformat() if start_at else None,
            "end_date": (end_at - timedelta(days=1)).date().isoformat() if end_at else None,
            "status": normalized_status,
            "merchant_id": merchant_id,
            "granularity": granularity,
        },
        "meta": {
            "primary_currency": primary_currency,
            "currencies_present": sorted(currencies_present) if currencies_present else ["INR"],
            "generated_at": datetime.now(timezone.utc).isoformat(),
        },
        "kpis": kpis,
        "comparison": comparison,
        "merchants": merchants_list,
        "payments": {
            "total_count": kpis["total_transactions"],
            "counts_by_status": payment_status_counts,
            "time_series": payment_time_series,
            "amount_distribution": amount_distribution,
            "attempt_analytics": attempt_analytics,
        },
        "refunds": {
            "total_count": len(r_detail_rows),
            "counts_by_status": refund_status_counts,
            "total_amount_by_currency": _fmt_money_map(refund_total_by_cur),
            "successful_amount_by_currency": _fmt_money_map(refund_success_by_cur),
            "refund_pct_of_successful_payments": kpis["refund_rate_pct"],
            "avg_completion_hours": round(sum(refund_durations_hrs) / len(refund_durations_hrs), 2)
            if refund_durations_hrs
            else None,
            "time_series": refund_time_series,
        },
        "settlements": {
            "total_count": len(s_rows),
            "counts_by_status": settlement_status_counts,
            "gross_amount": str(_d(s_gross_total)),
            "adjustment_amount": str(_d(s_adj_total)),
            "net_amount": str(_d(s_net_total)),
            "settled_amount": str(_d(s_settled_amt)),
            "pending_amount": str(_d(s_pending_amt)),
            "avg_settlement_hours": round(sum(s_durations) / len(s_durations), 2)
            if s_durations
            else None,
            "time_series": [
                {
                    "bucket": b["bucket"],
                    "count": b["count"],
                    "gross_amount": str(_d(b["gross_amount"])),
                    "net_amount": str(_d(b["net_amount"])),
                }
                for _, b in sorted(s_buckets.items())
            ],
            "recent_batches": recent_batches,
            "recovery_summary": {
                "total_recoveries": rec_total_count,
                "total_recovery_amount": str(_d(rec_total_amt)),
                "total_recovered_amount": str(_d(rec_recovered_amt)),
                "counts_by_status": rec_by_status,
            },
        },
        "ledger": {
            "total_debit": str(_d(total_debits)),
            "total_credit": str(_d(total_credits)),
            "is_balanced": total_debits == total_credits,
            "by_posting_type": [
                {
                    "posting_type": v["posting_type"],
                    "transaction_count": v["transaction_count"],
                    "debit_total": str(_d(v["debit_total"])),
                    "credit_total": str(_d(v["credit_total"])),
                }
                for _, v in sorted(posting_map.items())
            ],
            "by_account_type": [
                {
                    "account_type": v["account_type"],
                    "debit_total": str(_d(v["debit_total"])),
                    "credit_total": str(_d(v["credit_total"])),
                    "net_credit_minus_debit": str(_d(v["credit_total"] - v["debit_total"])),
                }
                for _, v in sorted(acct_type_map.items())
            ],
            "time_series": [
                {
                    "bucket": b["bucket"],
                    "debit_total": str(_d(b["debit_total"])),
                    "credit_total": str(_d(b["credit_total"])),
                    "payment_amount": str(_d(b["payment_amount"])),
                    "refund_amount": str(_d(b["refund_amount"])),
                    "settlement_amount": str(_d(b["settlement_amount"])),
                }
                for _, b in sorted(ledger_buckets.items())
            ],
            "accounts": ledger_accounts,
            "note": "Double-entry accounting totals computed directly from ledger_entries; net movement shown as credit minus debit per account type.",
        },
        "reconciliation": {
            "total_runs": len(rc_rows),
            "matched_runs": rc_counts["MATCHED"],
            "mismatched_runs": rc_counts["MISMATCHED"],
            "pending_runs": rc_counts["PENDING"],
            "total_exceptions": total_exceptions,
            "open_exceptions": ex_status_counts["OPEN"],
            "investigating_exceptions": ex_status_counts["INVESTIGATING"],
            "resolved_exceptions": ex_status_counts["RESOLVED"],
            "total_discrepancy_amount": str(_d(total_discrepancy)),
            "open_discrepancy_amount": str(_d(open_discrepancy)),
            "exceptions_by_type": [
                {
                    "exception_type": v["exception_type"],
                    "count": v["count"],
                    "discrepancy_amount": str(_d(v["discrepancy_amount"])),
                }
                for v in sorted(ex_type_map.values(), key=lambda x: -x["count"])
            ],
            "time_series": [
                {
                    "bucket": b["bucket"],
                    "matched": b["matched"],
                    "mismatched": b["mismatched"],
                    "pending": b["pending"],
                    "abs_difference": str(_d(b["abs_difference"])),
                }
                for _, b in sorted(rc_buckets.items())
            ],
            "recent_runs": rc_recent,
        },
        "operations": {
            "outbox": {
                "total": ob_total,
                "counts_by_status": ob_counts,
                "retry_total": ob_retries,
                "top_event_types": ob_types,
            },
            "inbox": {
                "total": ib_total,
                "top_event_types": ib_types,
            },
            "webhooks": {
                "available": wh_available,
                "total": wh_total,
                "counts_by_status": wh_counts,
                "by_aggregate_type": wh_by_agg,
                "by_provider": wh_by_provider,
            },
        },
    }


def list_available_fraud_models() -> list[dict[str, Any]]:
    """Discover persisted fraud model metadata JSON files without loading joblib pickles."""
    artifact_root = Path(settings.FRAUD_MODEL_ARTIFACT_DIR).expanduser()
    if not artifact_root.is_absolute():
        # Resolve relative to repo root if running from backend/
        candidates = [
            Path.cwd() / artifact_root,
            Path(__file__).resolve().parents[3] / artifact_root,
        ]
    else:
        candidates = [artifact_root]

    models: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for root in candidates:
        if not root.exists():
            continue
        for meta_path in sorted(root.rglob("metadata.json")):
            try:
                data = json.loads(meta_path.read_text(encoding="utf-8"))
                name = str(data.get("model_name", ""))
                version = str(data.get("model_version", ""))
                if not name or not version or (name, version) in seen:
                    continue
                seen.add((name, version))
                models.append({
                    "model_name": name,
                    "model_version": version,
                    "classification_threshold": data.get("classification_threshold"),
                    "training_timestamp": data.get("training_timestamp"),
                    "dataset_generator_version": data.get("dataset_generator_version"),
                    "feature_count": len(data.get("feature_schema", {}).get("columns", [])),
                    "currency_codes": data.get("feature_schema", {}).get("currency_codes", []),
                    "disclaimer": data.get("synthetic_data_disclaimer", ""),
                })
            except Exception:
                continue
    return models


def get_fraud_risk_summary(
    db: Session,
    *,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    status: str | None = None,
    merchant_id: int | None = None,
    sample_size: int = 30,
    include_ml: bool = False,
    model_version: str | None = None,
) -> dict[str, Any]:
    """Run read-only on-demand fraud risk evaluation over a bounded sample of real transactions.

    Does NOT invent fraud labels or confuse failed payments with fraud.
    Predictions are NOT persisted in the database; this computes real feature-based
    risk scores (and optional synthetic ML predictions) on demand.
    """
    sample_limit = max(1, min(int(sample_size or 30), 50))
    p_filters = _payment_filters(start_at, end_at, status, merchant_id)

    total_matching = int(
        db.execute(select(func.count(PaymentTransaction.transaction_id)).where(*p_filters)).scalar_one() or 0
    )
    rows = db.execute(
        select(
            PaymentTransaction.transaction_id,
            PaymentTransaction.merchant_id,
            PaymentTransaction.amount,
            PaymentTransaction.currency,
            PaymentTransaction.transaction_status,
            PaymentTransaction.created_at,
        )
        .where(*p_filters)
        .order_by(PaymentTransaction.created_at.desc(), PaymentTransaction.transaction_id.desc())
        .limit(sample_limit)
    ).all()

    risk_levels = {"LOW": 0, "MEDIUM": 0, "HIGH": 0, "CRITICAL": 0}
    score_hist = [
        {"label": "0–19", "min": 0, "max": 19, "count": 0},
        {"label": "20–39", "min": 20, "max": 39, "count": 0},
        {"label": "40–59", "min": 40, "max": 59, "count": 0},
        {"label": "60–79", "min": 60, "max": 79, "count": 0},
        {"label": "80–100", "min": 80, "max": 100, "count": 0},
    ]
    feature_points_totals: dict[str, float] = defaultdict(float)
    feature_max_totals: dict[str, float] = defaultdict(float)
    ml_classes = {"legitimate": 0, "flagged": 0, "unavailable": 0}
    ml_risk_levels = {"LOW": 0, "MEDIUM": 0, "HIGH": 0, "CRITICAL": 0}
    ml_error: str | None = None
    ml_used = False
    daily_trend: dict[str, dict[str, Any]] = {}
    evaluated: list[dict[str, Any]] = []

    for row in rows:
        tx_id = int(row.transaction_id)
        try:
            assessment = calculate_transaction_fraud_risk(db, tx_id, row.created_at)
        except Exception:
            continue
        score = int(assessment["risk_score"])
        level = assessment["risk_level"]
        risk_levels[level] = risk_levels.get(level, 0) + 1
        bucket_idx = min(score // 20, 4)
        score_hist[bucket_idx]["count"] += 1

        for fname, contrib in assessment["feature_contributions"].items():
            feature_points_totals[fname] += float(contrib["points"])
            feature_max_totals[fname] += float(contrib["maximum_points"])

        ml_prob = None
        ml_pred_class = None
        ml_risk_cat = None
        if include_ml and model_version:
            try:
                feats = get_transaction_fraud_features(db, tx_id, row.created_at)
                pred = predict_transaction_fraud(feats, model_version)
                ml_prob = round(float(pred["fraud_probability"]), 4)
                ml_pred_class = int(pred["predicted_class"])
                ml_risk_cat = pred["risk_category"]
                ml_used = True
                if ml_pred_class == 1:
                    ml_classes["flagged"] += 1
                else:
                    ml_classes["legitimate"] += 1
                ml_risk_levels[ml_risk_cat] = ml_risk_levels.get(ml_risk_cat, 0) + 1
            except (
                InvalidFraudModelVersionError,
                UnknownFraudModelVersionError,
                FraudModelArtifactError,
                FraudFeatureError,
                Exception,
            ) as err:
                ml_classes["unavailable"] += 1
                if ml_error is None:
                    ml_error = str(err)

        dk = _bucket_key(row.created_at, "day")
        dt_entry = daily_trend.setdefault(
            dk, {"bucket": dk, "evaluated_count": 0, "score_sum": 0, "high_or_critical": 0}
        )
        dt_entry["evaluated_count"] += 1
        dt_entry["score_sum"] += score
        if level in {"HIGH", "CRITICAL"}:
            dt_entry["high_or_critical"] += 1

        evaluated.append({
            "transaction_id": tx_id,
            "merchant_id": int(row.merchant_id),
            "amount": str(_d(row.amount)),
            "currency": row.currency,
            "transaction_status": row.transaction_status,
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "risk_score": score,
            "risk_level": level,
            "top_reasons": assessment["reasons"][:2],
            "ml_fraud_probability": ml_prob,
            "ml_predicted_class": ml_pred_class,
            "ml_risk_category": ml_risk_cat,
        })

    n_eval = len(evaluated)
    feature_breakdown = [
        {
            "feature": fname,
            "label": fname.replace("_", " ").title(),
            "avg_points": round(feature_points_totals[fname] / n_eval, 2) if n_eval else 0.0,
            "max_points": round(feature_max_totals[fname] / n_eval, 2) if n_eval else 0.0,
        }
        for fname in sorted(feature_points_totals.keys())
    ]

    top_risk = sorted(evaluated, key=lambda x: (-x["risk_score"], -x["transaction_id"]))[:12]
    trend_series = [
        {
            "bucket": b["bucket"],
            "evaluated_count": b["evaluated_count"],
            "avg_risk_score": round(b["score_sum"] / b["evaluated_count"], 1) if b["evaluated_count"] else 0.0,
            "high_or_critical": b["high_or_critical"],
        }
        for _, b in sorted(daily_trend.items())
    ]

    return {
        "is_persisted": False,
        "is_sample_evaluation": True,
        "sample_size": n_eval,
        "requested_sample_size": sample_limit,
        "total_matching_transactions": total_matching,
        "high_risk_count": risk_levels["HIGH"] + risk_levels["CRITICAL"],
        "risk_levels": risk_levels,
        "score_distribution": score_hist,
        "feature_contributions": feature_breakdown,
        "trend_series": trend_series,
        "top_risk_transactions": top_risk,
        "ml_evaluation": {
            "enabled": include_ml and bool(model_version),
            "used": ml_used,
            "model_version": model_version,
            "classes": ml_classes,
            "risk_levels": ml_risk_levels,
            "error": ml_error,
            "is_synthetic_demonstration": True,
        },
        "disclaimer": (
            "On-demand read-only risk evaluation computed from the rule-based fraud_risk_service "
            f"(latest {n_eval} of {total_matching} matching transactions). Predictions are not persisted in a DB table "
            "and never influence payment authorization. Failed payments are NOT counted as fraudulent."
        ),
    }


def get_paginated_records(
    db: Session,
    *,
    entity: str,
    start_at: datetime | None = None,
    end_at: datetime | None = None,
    status: str | None = None,
    merchant_id: int | None = None,
    search: str | None = None,
    page: int = 1,
    page_size: int = 15,
) -> dict[str, Any]:
    """Read-only paginated record explorer for drill-down tables."""
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 15), 100))
    offset = (page - 1) * page_size
    norm_status = status.strip().upper() if status and status.strip() else None
    q = search.strip() if search and search.strip() else None

    items: list[dict[str, Any]] = []
    total = 0

    if entity == "payments":
        filters = _payment_filters(start_at, end_at, norm_status, merchant_id)
        if q:
            if q.isdigit():
                filters.append(PaymentTransaction.transaction_id == int(q))
            else:
                filters.append(PaymentTransaction.idempotency_key.ilike(f"%{q}%"))
        total = int(db.execute(select(func.count(PaymentTransaction.transaction_id)).where(*filters)).scalar_one() or 0)
        rows = db.execute(
            select(PaymentTransaction, Merchant.merchant_name)
            .join(Merchant, Merchant.merchant_id == PaymentTransaction.merchant_id)
            .where(*filters)
            .order_by(PaymentTransaction.created_at.desc(), PaymentTransaction.transaction_id.desc())
            .offset(offset)
            .limit(page_size)
        ).all()
        for tx, mname in rows:
            items.append({
                "transaction_id": int(tx.transaction_id),
                "merchant_id": int(tx.merchant_id),
                "merchant_name": mname,
                "customer_id": int(tx.customer_id),
                "amount": str(_d(tx.amount)),
                "currency": tx.currency,
                "status": tx.transaction_status,
                "idempotency_key": tx.idempotency_key,
                "created_at": tx.created_at.isoformat() if tx.created_at else None,
            })

    elif entity == "refunds":
        filters = _date_filters(Refund.created_at, start_at, end_at)
        if norm_status:
            filters.append(Refund.refund_status == norm_status)
        if merchant_id is not None:
            filters.append(PaymentTransaction.merchant_id == merchant_id)
        if q:
            if q.isdigit():
                filters.append(or_(Refund.refund_id == int(q), Refund.transaction_id == int(q)))
            else:
                filters.append(Refund.refund_reference.ilike(f"%{q}%"))
        base = select(Refund, PaymentTransaction.currency, PaymentTransaction.merchant_id).join(
            PaymentTransaction, PaymentTransaction.transaction_id == Refund.transaction_id
        ).where(*filters)
        total = int(db.execute(select(func.count()).select_from(base.subquery())).scalar_one() or 0)
        rows = db.execute(base.order_by(Refund.created_at.desc(), Refund.refund_id.desc()).offset(offset).limit(page_size)).all()
        for rf, cur, mid in rows:
            items.append({
                "refund_id": int(rf.refund_id),
                "transaction_id": int(rf.transaction_id),
                "merchant_id": int(mid),
                "refund_reference": rf.refund_reference,
                "amount": str(_d(rf.amount)),
                "currency": cur,
                "status": rf.refund_status,
                "provider_reference": rf.provider_reference,
                "created_at": rf.created_at.isoformat() if rf.created_at else None,
                "completed_at": rf.completed_at.isoformat() if rf.completed_at else None,
            })

    elif entity == "settlements":
        filters = _date_filters(Settlement.created_at, start_at, end_at)
        if norm_status:
            filters.append(Settlement.settlement_status == norm_status)
        if merchant_id is not None:
            filters.append(Settlement.merchant_id == merchant_id)
        if q:
            if q.isdigit():
                filters.append(Settlement.settlement_id == int(q))
            else:
                filters.append(Settlement.settlement_reference.ilike(f"%{q}%"))
        total = int(db.execute(select(func.count(Settlement.settlement_id)).where(*filters)).scalar_one() or 0)
        rows = db.execute(
            select(Settlement, Merchant.merchant_name)
            .join(Merchant, Merchant.merchant_id == Settlement.merchant_id)
            .where(*filters)
            .order_by(Settlement.created_at.desc(), Settlement.settlement_id.desc())
            .offset(offset)
            .limit(page_size)
        ).all()
        for s, mname in rows:
            items.append({
                "settlement_id": int(s.settlement_id),
                "settlement_reference": s.settlement_reference,
                "merchant_name": mname,
                "gross_amount": str(_d(s.gross_amount)),
                "adjustment_amount": str(_d(s.adjustment_amount)),
                "net_amount": str(_d(s.net_amount)),
                "status": s.settlement_status,
                "created_at": s.created_at.isoformat() if s.created_at else None,
                "settled_at": s.settled_at.isoformat() if s.settled_at else None,
            })

    elif entity == "reconciliation_exceptions":
        filters = _date_filters(ReconciliationException.created_at, start_at, end_at)
        if norm_status:
            filters.append(ReconciliationException.resolution_status == norm_status)
        if q:
            if q.isdigit():
                filters.append(ReconciliationException.exception_id == int(q))
            else:
                filters.append(ReconciliationException.exception_type.ilike(f"%{q}%"))
        total = int(db.execute(select(func.count(ReconciliationException.exception_id)).where(*filters)).scalar_one() or 0)
        rows = db.execute(
            select(ReconciliationException)
            .where(*filters)
            .order_by(ReconciliationException.created_at.desc(), ReconciliationException.exception_id.desc())
            .offset(offset)
            .limit(page_size)
        ).all()
        for ex, in rows:
            items.append({
                "exception_id": int(ex.exception_id),
                "reconciliation_id": int(ex.reconciliation_id),
                "transaction_id": int(ex.transaction_id) if ex.transaction_id is not None else None,
                "exception_type": ex.exception_type,
                "discrepancy_amount": str(_d(ex.discrepancy_amount)),
                "status": ex.resolution_status,
                "created_at": ex.created_at.isoformat() if ex.created_at else None,
                "resolved_at": ex.resolved_at.isoformat() if ex.resolved_at else None,
            })

    elif entity == "ledger_transactions":
        filters = _date_filters(LedgerTransaction.posted_at, start_at, end_at)
        if norm_status:
            filters.append(LedgerTransaction.posting_type == norm_status)
        if q:
            filters.append(LedgerTransaction.posting_reference.ilike(f"%{q}%"))
        total = int(db.execute(select(func.count(LedgerTransaction.ledger_transaction_id)).where(*filters)).scalar_one() or 0)
        rows = db.execute(
            select(
                LedgerTransaction.ledger_transaction_id,
                LedgerTransaction.posting_type,
                LedgerTransaction.posting_reference,
                LedgerTransaction.transaction_id,
                LedgerTransaction.settlement_id,
                LedgerTransaction.posted_at,
                func.count(LedgerEntry.ledger_entry_id).label("entry_count"),
            )
            .outerjoin(LedgerEntry, LedgerEntry.ledger_transaction_id == LedgerTransaction.ledger_transaction_id)
            .where(*filters)
            .group_by(LedgerTransaction.ledger_transaction_id)
            .order_by(LedgerTransaction.posted_at.desc(), LedgerTransaction.ledger_transaction_id.desc())
            .offset(offset)
            .limit(page_size)
        ).all()
        for r in rows:
            items.append({
                "ledger_transaction_id": int(r.ledger_transaction_id),
                "posting_type": r.posting_type,
                "posting_reference": r.posting_reference,
                "transaction_id": int(r.transaction_id) if r.transaction_id is not None else None,
                "settlement_id": int(r.settlement_id) if r.settlement_id is not None else None,
                "entry_count": int(r.entry_count or 0),
                "posted_at": r.posted_at.isoformat() if r.posted_at else None,
            })

    elif entity == "outbox_events":
        filters = _date_filters(OutboxEvent.created_at, start_at, end_at)
        if norm_status:
            filters.append(OutboxEvent.delivery_status == norm_status)
        if q:
            filters.append(OutboxEvent.event_type.ilike(f"%{q}%"))
        total = int(db.execute(select(func.count(OutboxEvent.outbox_event_id)).where(*filters)).scalar_one() or 0)
        rows = db.execute(
            select(OutboxEvent)
            .where(*filters)
            .order_by(OutboxEvent.created_at.desc(), OutboxEvent.outbox_event_id.desc())
            .offset(offset)
            .limit(page_size)
        ).all()
        for ob, in rows:
            items.append({
                "outbox_event_id": int(ob.outbox_event_id),
                "aggregate_type": ob.aggregate_type,
                "aggregate_id": int(ob.aggregate_id),
                "event_type": ob.event_type,
                "status": ob.delivery_status,
                "retry_count": int(ob.retry_count or 0),
                "created_at": ob.created_at.isoformat() if ob.created_at else None,
                "delivered_at": ob.delivered_at.isoformat() if ob.delivered_at else None,
            })

    elif entity == "webhook_receipts":
        if not _table_exists(db, ProviderWebhookReceipt.__tablename__):
            return {
                "entity": entity,
                "items": [],
                "total": 0,
                "page": page,
                "page_size": page_size,
                "total_pages": 1,
                "available": False,
            }
        filters = _date_filters(ProviderWebhookReceipt.received_at, start_at, end_at)
        if norm_status:
            filters.append(ProviderWebhookReceipt.processing_status == norm_status)
        if q:
            filters.append(
                or_(
                    ProviderWebhookReceipt.provider_event_id.ilike(f"%{q}%"),
                    ProviderWebhookReceipt.event_type.ilike(f"%{q}%"),
                )
            )
        total = int(
            db.execute(select(func.count(ProviderWebhookReceipt.provider_webhook_receipt_id)).where(*filters)).scalar_one() or 0
        )
        rows = db.execute(
            select(ProviderWebhookReceipt)
            .where(*filters)
            .order_by(ProviderWebhookReceipt.received_at.desc(), ProviderWebhookReceipt.provider_webhook_receipt_id.desc())
            .offset(offset)
            .limit(page_size)
        ).all()
        for wh, in rows:
            items.append({
                "receipt_id": int(wh.provider_webhook_receipt_id),
                "provider": wh.provider,
                "provider_event_id": wh.provider_event_id,
                "event_type": wh.event_type,
                "aggregate_type": wh.aggregate_type,
                "aggregate_id": int(wh.aggregate_id),
                "status": wh.processing_status,
                "received_at": wh.received_at.isoformat() if wh.received_at else None,
                "processed_at": wh.processed_at.isoformat() if wh.processed_at else None,
            })
    else:
        raise ValueError(f"Unsupported entity: {entity}")

    total_pages = max(1, math.ceil(total / page_size)) if total > 0 else 1
    return {
        "entity": entity,
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
        "total_pages": total_pages,
    }
