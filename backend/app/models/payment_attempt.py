from uuid import uuid4

from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Integer,
    JSON,
    String,
    UniqueConstraint,
    text
)

from app.db.session import Base


def generate_attempt_reference() -> str:
    return f"ATT-{uuid4().hex.upper()}"


class PaymentAttempt(Base):
    __tablename__ = "payment_attempts"
    __table_args__ = (
        UniqueConstraint(
            "transaction_id",
            "attempt_number",
            name="uq_transaction_attempt",
        ),
        CheckConstraint("attempt_number > 0", name="chk_attempt_number"),
    )

    payment_attempt_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True
    )

    transaction_id = Column(
        BigInteger,
        ForeignKey("payment_transactions.transaction_id"),
        nullable=False
    )

    attempt_number = Column(
        Integer,
        nullable=False
    )

    attempt_reference = Column(
        String(100),
        nullable=False,
        unique=True,
        default=generate_attempt_reference,
    )

    provider_reference = Column(
        String(100),
        unique=True,
        nullable=True
    )

    provider_response = Column(
        JSON,
        nullable=True
    )

    attempted_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP")
    )

    response_at = Column(
        DateTime,
        nullable=True
    )
