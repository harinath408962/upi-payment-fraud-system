USE upi_fraud_system;

-- Make transaction_id optional while retaining its existing foreign key.
-- Add aggregate columns as nullable so existing rows can be backfilled first.
ALTER TABLE outbox_events
    MODIFY COLUMN transaction_id BIGINT NULL,
    ADD COLUMN aggregate_type VARCHAR(50) NULL AFTER transaction_id,
    ADD COLUMN aggregate_id BIGINT NULL AFTER aggregate_type,
    ADD COLUMN next_retry_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        AFTER retry_count,
    ADD COLUMN locked_at DATETIME NULL AFTER next_retry_at,
    ADD COLUMN last_error TEXT NULL AFTER locked_at;

UPDATE outbox_events
SET
    aggregate_type = 'PAYMENT',
    aggregate_id = transaction_id
WHERE aggregate_type IS NULL
   OR aggregate_id IS NULL;

ALTER TABLE outbox_events
    MODIFY COLUMN aggregate_type VARCHAR(50) NOT NULL,
    MODIFY COLUMN aggregate_id BIGINT NOT NULL,
    ADD INDEX idx_outbox_retry_lookup (
        delivery_status,
        next_retry_at,
        created_at
    ),
    ADD INDEX idx_outbox_aggregate (
        aggregate_type,
        aggregate_id
    );
