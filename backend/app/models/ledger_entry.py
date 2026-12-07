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


class LedgerEntry(Base):
    __tablename__ = "ledger_entries"
    __table_args__ = (
        CheckConstraint(
            "entry_type IN ('DEBIT', 'CREDIT')",
            name="chk_ledger_entry_type",
        ),
        CheckConstraint("amount > 0", name="chk_ledger_entry_amount"),
    )

    ledger_entry_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True
    )
    ledger_transaction_id = Column(
        BigInteger,
        ForeignKey("ledger_transactions.ledger_transaction_id"),
        nullable=False
    )
    account_id = Column(
        BigInteger,
        ForeignKey("ledger_accounts.account_id"),
        nullable=False
    )
    entry_type = Column(String(10), nullable=False)
    amount = Column(DECIMAL(12, 2), nullable=False)
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP")
    )
