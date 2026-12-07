
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    DECIMAL,
    ForeignKey,
    UniqueConstraint,
    text
)

from app.db.session import Base


class SettlementItem(Base):
    __tablename__ = "settlement_items"

    __table_args__ = (
        UniqueConstraint(
            "settlement_id",
            "transaction_id",
            name="uq_settlement_transaction"
        ),
        UniqueConstraint(
            "transaction_id",
            name="uq_settlement_item_transaction"
        ),
        CheckConstraint(
            "allocated_amount > 0",
            name="chk_allocated_amount",
        ),
    )

    settlement_item_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True
    )
    settlement_id = Column(
        BigInteger,
        ForeignKey("settlements.settlement_id"),
        nullable=False
    )
    transaction_id = Column(
        BigInteger,
        ForeignKey("payment_transactions.transaction_id"),
        nullable=False
    )
    allocated_amount = Column(DECIMAL(12, 2), nullable=False)
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP")
    )
