from sqlalchemy import (
    BigInteger,
    CheckConstraint,
    Column,
    DateTime,
    ForeignKey,
    Index,
    JSON,
    String,
    UniqueConstraint,
    text,
)

from app.db.session import Base


class InboxEvent(Base):
    __tablename__ = "inbox_events"

    __table_args__ = (
        UniqueConstraint(
            "outbox_event_id",
            name="uq_inbox_outbox_event",
        ),
        CheckConstraint(
            "aggregate_id > 0",
            name="chk_inbox_aggregate_id",
        ),
        Index(
            "idx_inbox_aggregate",
            "aggregate_type",
            "aggregate_id",
        ),
    )

    inbox_event_id = Column(
        BigInteger,
        primary_key=True,
        autoincrement=True,
    )
    outbox_event_id = Column(
        BigInteger,
        ForeignKey(
            "outbox_events.outbox_event_id",
            name="fk_inbox_outbox_event",
            ondelete="RESTRICT",
        ),
        nullable=False,
    )
    event_type = Column(String(100), nullable=False)
    aggregate_type = Column(String(50), nullable=False)
    aggregate_id = Column(BigInteger, nullable=False)
    payload = Column(JSON, nullable=False)
    processed_at = Column(
        DateTime,
        nullable=False,
        server_default=text("CURRENT_TIMESTAMP"),
    )
