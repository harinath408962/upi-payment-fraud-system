
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    String,
    UniqueConstraint,
    text
)

from app.db.session import Base


class RetryAttempt(Base):
    __tablename__ = "retry_attempts"
    __table_args__ = (
        UniqueConstraint(
            "transaction_id",
            "retry_number",
            name="uq_transaction_retry",
        ),
        CheckConstraint("retry_number > 0", name="chk_retry_number"),
        CheckConstraint(
            "retry_status IN ('REQUESTED', 'COMPLETED', 'FAILED', 'SKIPPED')",
            name="chk_retry_status",
        ),
    )

    retry_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True
    )

    transaction_id = Column(
        BigInteger,
        ForeignKey("payment_transactions.transaction_id"),
        nullable=False
    )

    retry_number = Column(
        Integer,
        nullable=False
    )

    retry_source = Column(
        String(30),
        nullable=False
    )

    retry_reason = Column(
        String(255),
        nullable=True
    )

    retry_status = Column(
        String(20),
        nullable=False
    )

    requested_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP")
    )
