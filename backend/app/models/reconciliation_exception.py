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


class ReconciliationException(Base):
    __tablename__ = "reconciliation_exceptions"
    __table_args__ = (
        CheckConstraint(
            "resolution_status IN ('OPEN', 'INVESTIGATING', 'RESOLVED')",
            name="chk_exception_status",
        ),
    )

    exception_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True
    )
    reconciliation_id = Column(
        BigInteger,
        ForeignKey("reconciliation_runs.reconciliation_id"),
        nullable=False
    )
    transaction_id = Column(
        BigInteger,
        ForeignKey("payment_transactions.transaction_id"),
        nullable=True
    )
    exception_type = Column(String(50), nullable=False)
    discrepancy_amount = Column(DECIMAL(12, 2), nullable=False)
    resolution_status = Column(
        String(20),
        nullable=False,
        server_default=text("'OPEN'")
    )
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP")
    )
    resolved_at = Column(DateTime, nullable=True)
