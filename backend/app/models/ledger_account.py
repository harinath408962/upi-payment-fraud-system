from sqlalchemy import (
    BigInteger,
    Column,
    DateTime,
    ForeignKey,
    String,
    text
)

from app.db.session import Base


class LedgerAccount(Base):
    __tablename__ = "ledger_accounts"

    account_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True
    )
    merchant_id = Column(
        BigInteger,
        ForeignKey("merchants.merchant_id"),
        nullable=True
    )
    account_name = Column(String(150), nullable=False)
    account_type = Column(String(30), nullable=False)
    status = Column(
        String(20),
        nullable=False,
        server_default=text("'ACTIVE'")
    )
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP")
    )
