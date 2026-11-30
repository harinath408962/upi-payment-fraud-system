USE upi_fraud_system;

-- Store simulated consumer receipts without changing financial records.
-- The unique outbox_event_id constraint is the consumer idempotency key.
CREATE TABLE inbox_events (
    inbox_event_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    outbox_event_id BIGINT NOT NULL,
    event_type VARCHAR(100) NOT NULL,
    aggregate_type VARCHAR(50) NOT NULL,
    aggregate_id BIGINT NOT NULL,
    payload JSON NOT NULL,
    processed_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT uq_inbox_outbox_event
        UNIQUE (outbox_event_id),

    CONSTRAINT fk_inbox_outbox_event
        FOREIGN KEY (outbox_event_id)
        REFERENCES outbox_events(outbox_event_id)
        ON DELETE RESTRICT,

    CONSTRAINT chk_inbox_aggregate_id
        CHECK (aggregate_id > 0),

    INDEX idx_inbox_aggregate (aggregate_type, aggregate_id)
) ENGINE=InnoDB;
