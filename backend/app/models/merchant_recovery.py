
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    DECIMAL,
    ForeignKey,
    Index,
    String,
    UniqueConstraint,
    text,
)

from app.db.session import Base


class MerchantRecovery(Base):
    __tablename__ = "merchant_recoveries"

    __table_args__ = (
        UniqueConstraint(
            "refund_id",
            name="uq_recovery_refund",
        ),
        Index(
            "idx_recovery_merchant_status",
            "merchant_id",
            "recovery_status",
        ),
        CheckConstraint(
            "recovery_amount > 0 AND recovered_amount >= 0 AND "
            "recovered_amount <= recovery_amount",
            name="chk_recovery_amounts",
        ),
        CheckConstraint(
            "recovery_status IN ('OPEN', 'PARTIALLY_RECOVERED', 'RECOVERED')",
            name="chk_recovery_status",
        ),
    )

    recovery_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )
    refund_id = Column(
        BigInteger,
        ForeignKey("refunds.refund_id"),
        nullable=False,
    )
    merchant_id = Column(
        BigInteger,
        ForeignKey("merchants.merchant_id"),
        nullable=False,
    )

    recovery_amount = Column(DECIMAL(12, 2), nullable=False)
    recovered_amount = Column(
        DECIMAL(12, 2),
        nullable=False,
        server_default=text("0.00"),
    )

    recovery_status = Column(
        String(30),
        nullable=False,
        server_default=text("'OPEN'"),
    )

    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    updated_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
        onupdate=text("CURRENT_TIMESTAMP"),
    )
