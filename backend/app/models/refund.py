
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    DECIMAL,
    ForeignKey,
    JSON,
    String,
    UniqueConstraint,
    Index,
    text,
)

from app.db.session import Base


class Refund(Base):
    __tablename__ = "refunds"

    __table_args__ = (
        UniqueConstraint(
            "transaction_id",
            "idempotency_key",
            name="uq_refund_transaction_idempotency",
        ),
        Index(
            "idx_refund_transaction_status",
            "transaction_id",
            "refund_status",
        ),
        CheckConstraint("amount > 0", name="chk_refund_amount"),
        CheckConstraint(
            "refund_status IN ('REQUESTED', 'PROCESSING', 'SUCCESS', 'FAILED')",
            name="chk_refund_status",
        ),
    )

    refund_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )
    transaction_id = Column(
        BigInteger,
        ForeignKey("payment_transactions.transaction_id"),
        nullable=False,
    )

    refund_reference = Column(
        String(100),
        nullable=False,
        unique=True,
    )
    idempotency_key = Column(String(100), nullable=False)

    amount = Column(DECIMAL(12, 2), nullable=False)
    refund_status = Column(
        String(20),
        nullable=False,
        server_default=text("'REQUESTED'"),
    )

    provider_name = Column(
        String(50),
        nullable=False,
        server_default=text("'RAZORPAY_SIMULATOR'"),
    )
    provider_reference = Column(
        String(100),
        nullable=True,
        unique=True,
    )
    provider_response = Column(JSON, nullable=True)

    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    completed_at = Column(DateTime, nullable=True)
