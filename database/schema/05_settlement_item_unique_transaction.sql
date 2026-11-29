-- Prevent a payment from being included in more than one settlement batch.
ALTER TABLE settlement_items
ADD CONSTRAINT uq_settlement_item_transaction
UNIQUE (transaction_id);
