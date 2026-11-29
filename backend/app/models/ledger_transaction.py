from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    String,
    text
)

from app.db.session import Base


class LedgerTransaction(Base):
    __tablename__ = "ledger_transactions"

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
