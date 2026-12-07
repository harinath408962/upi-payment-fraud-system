from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    String,
    text
)

from app.db.session import Base


class LedgerTransaction(Base):
    __tablename__ = "ledger_transactions"
    __table_args__ = (
        CheckConstraint(
            "(transaction_id IS NOT NULL AND settlement_id IS NULL) OR "
            "(transaction_id IS NULL AND settlement_id IS NOT NULL)",
            name="chk_ledger_source",
        ),
        CheckConstraint(
            "posting_type IN ('PAYMENT', 'REFUND', 'SETTLEMENT', 'FEE')",
            name="chk_ledger_posting_type",
        ),
    )

    ledger_transaction_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True
    )
    transaction_id = Column(
        BigInteger,
        ForeignKey("payment_transactions.transaction_id"),
        nullable=True
    )
    settlement_id = Column(
        BigInteger,
        ForeignKey("settlements.settlement_id"),
        nullable=True
    )
    posting_type = Column(String(30), nullable=False)
    posting_reference = Column(
        String(100),
        nullable=False,
        unique=True
    )
    posted_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP")
    )
