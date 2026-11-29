-- Role 2: Ledger Account Integrity Enhancement
-- MySQL 8.0.46
--
-- Rules:
-- 1. Only one global PLATFORM account.
-- 2. Only one MERCHANT account per merchant.
-- 3. PLATFORM accounts must not reference a merchant.
-- 4. MERCHANT accounts must reference a merchant.
-- 5. Other account types remain unrestricted by account_scope_key.

ALTER TABLE ledger_accounts

ADD COLUMN account_scope_key VARCHAR(100)
GENERATED ALWAYS AS (
    CASE
        WHEN account_type = 'PLATFORM'
            THEN 'PLATFORM:GLOBAL'
        WHEN account_type = 'MERCHANT'
             AND merchant_id IS NOT NULL
            THEN CONCAT('MERCHANT:', merchant_id)
        ELSE NULL
    END
) STORED,

ADD CONSTRAINT chk_ledger_platform_merchant_null
CHECK (
    account_type <> 'PLATFORM'
    OR merchant_id IS NULL
),

ADD CONSTRAINT chk_ledger_merchant_id_required
CHECK (
    account_type <> 'MERCHANT'
    OR merchant_id IS NOT NULL
),

ADD UNIQUE KEY uq_ledger_account_scope (account_scope_key);
