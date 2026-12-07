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


class LedgerAccount(Base):
    __tablename__ = "ledger_accounts"
    __table_args__ = (
        CheckConstraint(
            "account_type IN ('CUSTOMER', 'MERCHANT', 'PLATFORM', 'FEE', 'SETTLEMENT')",
            name="chk_ledger_account_type",
        ),
        CheckConstraint(
            "status IN ('ACTIVE', 'INACTIVE')",
            name="chk_ledger_account_status",
        ),
        CheckConstraint(
            "account_type <> 'PLATFORM' OR merchant_id IS NULL",
            name="chk_ledger_platform_merchant_null",
        ),
        CheckConstraint(
            "account_type <> 'MERCHANT' OR merchant_id IS NOT NULL",
            name="chk_ledger_merchant_id_required",
        ),
    )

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
