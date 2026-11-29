
from decimal import Decimal
from uuid import uuid4

import pytest

from app.models.merchant import Merchant
from app.models.customer import Customer
from app.models.payment_method import PaymentMethod
from app.models.payment_transaction import PaymentTransaction

from app.services.ledger_posting_service import (
    post_successful_payment,
)


@pytest.fixture
def payment_factory(db_session):
    """Create successful payments with their payment ledger postings."""

    suffix = uuid4().hex

    merchant = Merchant(
        merchant_name="Test Merchant",
        email=f"merchant-{suffix}@example.com",
        phone="9000000001",
        status="ACTIVE",
    )
    customer = Customer(
        customer_name="Test Customer",
        email=f"customer-{suffix}@example.com",
        phone="9000000002",
    )

    db_session.add_all([merchant, customer])
    db_session.flush()

    payment_method = PaymentMethod(
        customer_id=customer.customer_id,
        method_type="UPI",
        payment_token=f"test-token-{suffix}",
        status="ACTIVE",
    )
    db_session.add(payment_method)
    db_session.flush()

    def create_payment(
        amount=Decimal("1000.00"),
        status="SUCCESS",
        create_ledger=True,
    ):
        payment = PaymentTransaction(
            merchant_id=merchant.merchant_id,
            customer_id=customer.customer_id,
            payment_method_id=payment_method.payment_method_id,
            idempotency_key=f"test-{uuid4().hex}",
            request_hash="a" * 64,
            amount=amount,
            currency="INR",
            transaction_status=status,
        )

        db_session.add(payment)
        db_session.flush()

        if create_ledger:
            if status != "SUCCESS":
                raise ValueError(
                    "Only successful payments can receive payment ledger postings"
                )

            post_successful_payment(db_session, payment)

        db_session.flush()
        return payment

    return {
        "merchant": merchant,
        "customer": customer,
        "payment_method": payment_method,
        "create_payment": create_payment,
    }
