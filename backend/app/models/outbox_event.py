from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    JSON,
    String,
    Text,
    text,
)

from app.db.session import Base


class OutboxEvent(Base):
    __tablename__ = "outbox_events"

    __table_args__ = (
        CheckConstraint(
            "delivery_status IN ('PENDING', 'PROCESSING', 'DELIVERED', 'FAILED')",
            name="chk_outbox_delivery_status",
        ),
        CheckConstraint(
            "retry_count >= 0",
            name="chk_outbox_retry_count",
        ),
        Index(
            "idx_outbox_delivery",
            "delivery_status",
            "created_at",
        ),
        Index(
            "idx_outbox_retry_lookup",
            "delivery_status",
            "next_retry_at",
            "created_at",
        ),
        Index(
            "idx_outbox_aggregate",
            "aggregate_type",
            "aggregate_id",
        ),
        Index(
            "idx_outbox_processing_lease",
            "delivery_status",
            "locked_at",
        ),
    )

    outbox_event_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )
    transaction_id = Column(
        BigInteger,
        ForeignKey(
            "payment_transactions.transaction_id",
            name="fk_outbox_transaction",
            ondelete="RESTRICT",
        ),
        nullable=True,
    )
    aggregate_type = Column(String(50), nullable=False)
    aggregate_id = Column(BigInteger, nullable=False)
    event_type = Column(String(100), nullable=False)
    payload = Column(JSON, nullable=False)
    delivery_status = Column(
        String(20),
        nullable=False,
        server_default=text("'PENDING'"),
    )
    retry_count = Column(
        Integer,
        nullable=False,
        server_default=text("0"),
    )
    created_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    delivered_at = Column(DateTime, nullable=True)
    next_retry_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    locked_at = Column(DateTime, nullable=True)
    claim_token = Column(String(36), nullable=True)
    last_error = Column(Text, nullable=True)
