USE upi_fraud_system;

-- Add nullable ownership metadata for worker claims without changing existing
-- outbox records or delivery state.
ALTER TABLE outbox_events
    ADD COLUMN claim_token VARCHAR(36) NULL AFTER locked_at,
    ADD INDEX idx_outbox_processing_lease (
        delivery_status,
        locked_at
    );
