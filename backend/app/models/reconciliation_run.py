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


class ReconciliationRun(Base):
    __tablename__ = "reconciliation_runs"
    __table_args__ = (
        CheckConstraint(
            "expected_amount >= 0 AND actual_amount >= 0 AND "
            "difference_amount = actual_amount - expected_amount",
            name="chk_reconciliation_amounts",
        ),
        CheckConstraint(
            "reconciliation_status IN ('MATCHED', 'MISMATCHED', 'PENDING')",
            name="chk_reconciliation_status",
        ),
    )

    reconciliation_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True
    )
    settlement_id = Column(
        BigInteger,
        ForeignKey("settlements.settlement_id"),
        nullable=False
    )
    expected_amount = Column(DECIMAL(12, 2), nullable=False)
    actual_amount = Column(DECIMAL(12, 2), nullable=False)
    difference_amount = Column(DECIMAL(12, 2), nullable=False)
    reconciliation_status = Column(String(20), nullable=False)
    executed_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP")
    )
