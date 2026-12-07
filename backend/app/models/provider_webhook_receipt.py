from sqlalchemy import (
    BigInteger,
    CHAR,
    CheckConstraint,
    Column,
    DateTime,
    Index,
    String,
    UniqueConstraint,
    text,
)

from app.db.session import Base


class ProviderWebhookReceipt(Base):
    __tablename__ = "provider_webhook_receipts"

    __table_args__ = (
        UniqueConstraint(
            "provider",
            "provider_event_id",
            name="uq_provider_webhook_event",
        ),
        CheckConstraint(
            "aggregate_type IN ('PAYMENT', 'REFUND')",
            name="chk_provider_webhook_aggregate_type",
        ),
        CheckConstraint(
            "aggregate_id > 0",
            name="chk_provider_webhook_aggregate_id",
        ),
        CheckConstraint(
            "processing_status IN ('PROCESSING', 'PROCESSED')",
            name="chk_provider_webhook_processing_status",
        ),
        CheckConstraint(
            "(processing_status = 'PROCESSING' AND processed_at IS NULL) "
            "OR (processing_status = 'PROCESSED' AND processed_at IS NOT NULL)",
            name="chk_provider_webhook_processed_at",
        ),
        Index(
            "idx_provider_webhook_aggregate",
            "aggregate_type",
            "aggregate_id",
            "received_at",
        ),
        {
            "mysql_engine": "InnoDB",
            "mysql_charset": "utf8mb4",
        },
    )

    provider_webhook_receipt_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )
    provider = Column(
        String(50, collation="ascii_bin"),
        nullable=False,
    )
    provider_event_id = Column(
        String(256, collation="utf8mb4_0900_bin"),
        nullable=False,
    )
    body_sha256 = Column(
        CHAR(64, collation="ascii_bin"),
        nullable=False,
    )
    event_type = Column(String(100), nullable=False)
    aggregate_type = Column(String(50), nullable=False)
    aggregate_id = Column(BigInteger, nullable=False)
    processing_status = Column(
        String(20),
        nullable=False,
        server_default=text("'PROCESSING'"),
    )
    received_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
    processed_at = Column(DateTime, nullable=True)
