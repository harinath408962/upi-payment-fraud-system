
from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    DECIMAL,
    ForeignKey,
    Index,
    UniqueConstraint,
    text,
)

from app.db.session import Base


class SettlementRecoveryAllocation(Base):
    __tablename__ = "settlement_recovery_allocations"

    __table_args__ = (
        UniqueConstraint(
            "settlement_id",
            "recovery_id",
            name="uq_settlement_recovery",
        ),
        Index(
            "idx_recovery_allocation_recovery",
            "recovery_id",
        ),
        CheckConstraint(
            "allocated_amount > 0",
            name="chk_recovery_allocation_amount",
        ),
    )

    allocation_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )
    settlement_id = Column(
        BigInteger,
        ForeignKey("settlements.settlement_id"),
        nullable=False,
    )
    recovery_id = Column(
        BigInteger,
        ForeignKey("merchant_recoveries.recovery_id"),
        nullable=False,
    )

    allocated_amount = Column(DECIMAL(12, 2), nullable=False)

    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
