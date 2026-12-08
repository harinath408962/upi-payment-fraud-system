"""Generate repeatable synthetic payment activity for local demonstrations."""

import argparse
import calendar
import random
from datetime import datetime, timedelta
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.session import SessionLocal
from app.models.customer import Customer
from app.models.ledger_entry import LedgerEntry
from app.models.ledger_transaction import LedgerTransaction
from app.models.merchant import Merchant
from app.models.payment_attempt import PaymentAttempt
from app.models.payment_method import PaymentMethod
from app.models.payment_transaction import PaymentTransaction
from app.schemas.payment import PaymentCreate
from app.services.payment_service import create_payment
from app.services.provider_processing_service import process_provider_payment


DEFAULT_MONTHS = 6
DEFAULT_PAYMENTS_PER_MONTH = 24
MAX_MONTHS = 24
MAX_PAYMENTS_PER_MONTH = 500
METHOD_TYPES = ("UPI", "CARD", "WALLET")


def _month_start(year: int, month: int) -> datetime:
    return datetime(year, month, 1)


def _target_months(months: int, now: datetime) -> list[tuple[int, int]]:
    current = now.year * 12 + now.month - 1
    result = []
    for offset in reversed(range(months)):
        year, zero_based_month = divmod(current - offset, 12)
        result.append((year, zero_based_month + 1))
    return result


def _ensure_demo_entities(
    db: Session,
) -> tuple[list[Merchant], list[tuple[Customer, list[PaymentMethod]]]]:
    merchants = []
    for index in range(1, 4):
        email = f"synthetic-merchant-{index:02d}@example.test"
        merchant = db.execute(
            select(Merchant).where(Merchant.email == email)
        ).scalar_one_or_none()
        if merchant is None:
            merchant = Merchant(
                merchant_name=f"Demo Merchant {index}",
                email=email,
                phone=f"90080000{index:02d}",
                business_type=("Retail", "Food & Beverage", "Services")[
                    index - 1
                ],
            )
            db.add(merchant)
            db.flush()
        merchants.append(merchant)

    customers = []
    for customer_index in range(1, 13):
        email = f"synthetic-customer-{customer_index:02d}@example.test"
        customer = db.execute(
            select(Customer).where(Customer.email == email)
        ).scalar_one_or_none()
        if customer is None:
            customer = Customer(
                customer_name=f"Demo Customer {customer_index:02d}",
                email=email,
                phone=f"9007000{customer_index:04d}",
            )
            db.add(customer)
            db.flush()

        methods = []
        for method_type in METHOD_TYPES:
            token = f"synthetic-{customer_index:02d}-{method_type.lower()}"
            method = db.execute(
                select(PaymentMethod).where(
                    PaymentMethod.payment_token == token
                )
            ).scalar_one_or_none()
            if method is None:
                method = PaymentMethod(
                    customer_id=customer.customer_id,
                    method_type=method_type,
                    payment_token=token,
                    display_identifier=(
                        f"demo{customer_index:02d}@upi"
                        if method_type == "UPI"
                        else f"{method_type.title()} ending "
                        f"{customer_index:04d}"
                    ),
                )
                db.add(method)
                db.flush()
            methods.append(method)
        customers.append((customer, methods))

    db.commit()
    return merchants, customers


def _synthetic_outcome(rng: random.Random) -> str:
    value = rng.random()
    if value < 0.74:
        return "SUCCESS"
    if value < 0.87:
        return "FAILED"
    if value < 0.94:
        return "TIMEOUT"
    if value < 0.98:
        return "PENDING"
    return "CREATED"


def _backdate_payment(
    db: Session,
    payment: PaymentTransaction,
    created_at: datetime,
) -> None:
    payment.created_at = created_at
    payment.updated_at = created_at

    attempts = db.execute(
        select(PaymentAttempt).where(
            PaymentAttempt.transaction_id == payment.transaction_id
        )
    ).scalars()
    for attempt in attempts:
        attempt.attempted_at = created_at
        if attempt.response_at is not None:
            attempt.response_at = created_at

    postings = db.execute(
        select(LedgerTransaction).where(
            LedgerTransaction.transaction_id == payment.transaction_id
        )
    ).scalars()
    for posting in postings:
        posting.posted_at = created_at
        entries = db.execute(
            select(LedgerEntry).where(
                LedgerEntry.ledger_transaction_id
                == posting.ledger_transaction_id
            )
        ).scalars()
        for entry in entries:
            entry.created_at = created_at


def generate_synthetic_payment_history(
    db: Session,
    *,
    months: int = DEFAULT_MONTHS,
    payments_per_month: int = DEFAULT_PAYMENTS_PER_MONTH,
    seed: int = 20261208,
    now: datetime | None = None,
) -> dict[str, int]:
    if isinstance(months, bool) or not isinstance(months, int) or not 1 <= months <= MAX_MONTHS:
        raise ValueError(f"months must be an integer from 1 to {MAX_MONTHS}")
    if (
        isinstance(payments_per_month, bool)
        or not isinstance(payments_per_month, int)
        or not 1 <= payments_per_month <= MAX_PAYMENTS_PER_MONTH
    ):
        raise ValueError(
            "payments_per_month must be an integer from 1 to "
            f"{MAX_PAYMENTS_PER_MONTH}"
        )
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise ValueError("seed must be an integer")

    current_time = now or datetime.now()
    merchants, customers = _ensure_demo_entities(db)
    counts = {
        "new_payments": 0,
        "SUCCESS": 0,
        "FAILED": 0,
        "PENDING": 0,
        "CREATED": 0,
    }

    for year, month in _target_months(months, current_time):
        month_start = _month_start(year, month)
        month_end = _month_start(
            year + (month == 12),
            1 if month == 12 else month + 1,
        )
        latest_time = min(month_end, current_time + timedelta(seconds=1))
        month_seconds = max(int((latest_time - month_start).total_seconds()), 1)

        for item_number in range(1, payments_per_month + 1):
            item_rng = random.Random(
                f"{seed}:{year}-{month:02d}:{item_number}"
            )
            idempotency_key = (
                f"synthetic-history-{year}{month:02d}-{item_number:04d}"
            )
            existing = db.execute(
                select(PaymentTransaction).where(
                    PaymentTransaction.idempotency_key == idempotency_key
                )
            ).scalar_one_or_none()
            if existing is not None:
                continue

            merchant = item_rng.choice(merchants)
            customer, methods = item_rng.choice(customers)
            payment_method = item_rng.choice(methods)
            target_time = month_start + timedelta(
                seconds=item_rng.randrange(month_seconds)
            )
            amount = Decimal(item_rng.randint(120, 450_000)) / Decimal("100")

            payment = create_payment(
                db,
                PaymentCreate(
                    merchant_id=merchant.merchant_id,
                    customer_id=customer.customer_id,
                    payment_method_id=payment_method.payment_method_id,
                    amount=amount,
                    currency="INR",
                ),
                idempotency_key,
            )
            outcome = _synthetic_outcome(item_rng)
            if outcome != "CREATED":
                payment = process_provider_payment(
                    db,
                    payment.transaction_id,
                    outcome,
                )
                counts[payment.transaction_status] += 1
            else:
                counts["CREATED"] += 1

            _backdate_payment(db, payment, target_time)
            db.commit()
            counts["new_payments"] += 1

    return counts


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Seed repeatable synthetic payment activity for a local demo."
    )
    parser.add_argument("--months", type=int, default=DEFAULT_MONTHS)
    parser.add_argument(
        "--payments-per-month",
        type=int,
        default=DEFAULT_PAYMENTS_PER_MONTH,
    )
    parser.add_argument("--seed", type=int, default=20261208)
    args = parser.parse_args()

    db: Session = SessionLocal()
    try:
        result = generate_synthetic_payment_history(
            db,
            months=args.months,
            payments_per_month=args.payments_per_month,
            seed=args.seed,
        )
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()

    print(
        "Synthetic history complete: "
        f"{result['new_payments']} new payments; "
        f"{result['SUCCESS']} successful, "
        f"{result['FAILED']} failed, "
        f"{result['PENDING']} pending, "
        f"{result['CREATED']} unprocessed."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
