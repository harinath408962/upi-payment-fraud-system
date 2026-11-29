
-- ==========================================
-- 06. REFUND AND MERCHANT RECOVERY SCHEMA
-- ==========================================

-- 1. REFUNDS
CREATE TABLE refunds (
    refund_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    transaction_id BIGINT NOT NULL,

    refund_reference VARCHAR(100) NOT NULL UNIQUE,
    idempotency_key VARCHAR(100) NOT NULL,

    amount DECIMAL(12,2) NOT NULL,
    refund_status VARCHAR(20) NOT NULL DEFAULT 'REQUESTED',

    provider_name VARCHAR(50) NOT NULL DEFAULT 'RAZORPAY_SIMULATOR',
    provider_reference VARCHAR(100) NULL UNIQUE,
    provider_response JSON NULL,

    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    completed_at DATETIME NULL,

    CONSTRAINT fk_refund_transaction
        FOREIGN KEY (transaction_id)
        REFERENCES payment_transactions(transaction_id)
        ON DELETE RESTRICT,

    CONSTRAINT uq_refund_transaction_idempotency
        UNIQUE (transaction_id, idempotency_key),

    CONSTRAINT chk_refund_amount
        CHECK (amount > 0),

    CONSTRAINT chk_refund_status
        CHECK (
            refund_status IN (
                'REQUESTED',
                'PROCESSING',
                'SUCCESS',
                'FAILED'
            )
        ),

    INDEX idx_refund_transaction_status (
        transaction_id,
        refund_status
    )
) ENGINE=InnoDB;


-- 2. MERCHANT RECOVERIES
-- Created when a successful refund belongs to an
-- already-settled payment.

CREATE TABLE merchant_recoveries (
    recovery_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    refund_id BIGINT NOT NULL,
    merchant_id BIGINT NOT NULL,

    recovery_amount DECIMAL(12,2) NOT NULL,
    recovered_amount DECIMAL(12,2) NOT NULL DEFAULT 0.00,

    recovery_status VARCHAR(30) NOT NULL DEFAULT 'OPEN',

    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
    updated_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP
        ON UPDATE CURRENT_TIMESTAMP,

    CONSTRAINT fk_recovery_refund
        FOREIGN KEY (refund_id)
        REFERENCES refunds(refund_id)
        ON DELETE RESTRICT,

    CONSTRAINT fk_recovery_merchant
        FOREIGN KEY (merchant_id)
        REFERENCES merchants(merchant_id)
        ON DELETE RESTRICT,

    CONSTRAINT uq_recovery_refund
        UNIQUE (refund_id),

    CONSTRAINT chk_recovery_amounts
        CHECK (
            recovery_amount > 0
            AND recovered_amount >= 0
            AND recovered_amount <= recovery_amount
        ),

    CONSTRAINT chk_recovery_status
        CHECK (
            recovery_status IN (
                'OPEN',
                'PARTIALLY_RECOVERED',
                'RECOVERED'
            )
        ),

    INDEX idx_recovery_merchant_status (
        merchant_id,
        recovery_status
    )
) ENGINE=InnoDB;


-- 3. SETTLEMENT RECOVERY ALLOCATIONS
-- Tracks how much of each merchant recovery is
-- deducted from an individual settlement.

CREATE TABLE settlement_recovery_allocations (
    allocation_id BIGINT AUTO_INCREMENT PRIMARY KEY,
    settlement_id BIGINT NOT NULL,
    recovery_id BIGINT NOT NULL,

    allocated_amount DECIMAL(12,2) NOT NULL,

    created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,

    CONSTRAINT fk_recovery_allocation_settlement
        FOREIGN KEY (settlement_id)
        REFERENCES settlements(settlement_id)
        ON DELETE RESTRICT,

    CONSTRAINT fk_recovery_allocation_recovery
        FOREIGN KEY (recovery_id)
        REFERENCES merchant_recoveries(recovery_id)
        ON DELETE RESTRICT,

    CONSTRAINT uq_settlement_recovery
        UNIQUE (settlement_id, recovery_id),

    CONSTRAINT chk_recovery_allocation_amount
        CHECK (allocated_amount > 0),

    INDEX idx_recovery_allocation_recovery (
        recovery_id
    )
) ENGINE=InnoDB;
