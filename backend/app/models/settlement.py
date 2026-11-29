from sqlalchemy import (
    BigInteger,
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
