from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    DECIMAL,
    ForeignKey,
    String,
    text
)

from app.db.session import Base


class Settlement(Base):
    __tablename__ = "settlements"
    __table_args__ = (
        CheckConstraint(
            "gross_amount >= 0 AND net_amount >= 0 AND "
            "net_amount = gross_amount + adjustment_amount",
            name="chk_settlement_amounts",
        ),
        CheckConstraint(
            "settlement_status IN ('CREATED', 'PROCESSING', 'SETTLED', 'FAILED')",
            name="chk_settlement_status",
        ),
    )

    settlement_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True
    )
    merchant_id = Column(
        BigInteger,
        ForeignKey("merchants.merchant_id"),
        nullable=False
    )
    settlement_reference = Column(
        String(100),
        nullable=False,
        unique=True
    )
    gross_amount = Column(DECIMAL(12, 2), nullable=False)
    adjustment_amount = Column(
        DECIMAL(12, 2),
        nullable=False,
        server_default=text("0.00")
    )
    net_amount = Column(DECIMAL(12, 2), nullable=False)
    settlement_status = Column(
        String(20),
        nullable=False,
        server_default=text("'CREATED'")
    )
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP")
    )
    settled_at = Column(DateTime, nullable=True)
