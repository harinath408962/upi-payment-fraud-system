USE upi_fraud_system;

CREATE TABLE provider_webhook_receipts (
    provider_webhook_receipt_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    provider VARCHAR(50) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    provider_event_id VARCHAR(256)
        CHARACTER SET utf8mb4 COLLATE utf8mb4_0900_bin NOT NULL,
    body_sha256 CHAR(64) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
    event_type VARCHAR(100) NOT NULL,
    aggregate_type VARCHAR(50) NOT NULL,
    aggregate_id BIGINT NOT NULL,
    processing_status VARCHAR(20) NOT NULL DEFAULT 'PROCESSING',
    received_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    processed_at DATETIME NULL,

    CONSTRAINT uq_provider_webhook_event
        UNIQUE (provider, provider_event_id),

    CONSTRAINT chk_provider_webhook_aggregate_type
        CHECK (aggregate_type IN ('PAYMENT', 'REFUND')),

    CONSTRAINT chk_provider_webhook_aggregate_id
        CHECK (aggregate_id > 0),

    CONSTRAINT chk_provider_webhook_processing_status
        CHECK (processing_status IN ('PROCESSING', 'PROCESSED')),

    CONSTRAINT chk_provider_webhook_processed_at
        CHECK (
            (processing_status = 'PROCESSING' AND processed_at IS NULL)
            OR (
                processing_status = 'PROCESSED'
                AND processed_at IS NOT NULL
            )
        ),

    INDEX idx_provider_webhook_aggregate (
        aggregate_type,
        aggregate_id,
        received_at
    )
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
