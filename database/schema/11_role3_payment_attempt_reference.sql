ALTER TABLE payment_attempts
    ADD COLUMN attempt_reference VARCHAR(100) NULL
        AFTER attempt_number;

UPDATE payment_attempts
SET attempt_reference = CONCAT('LEGACY-', payment_attempt_id)
WHERE attempt_reference IS NULL;

DELIMITER //

CREATE PROCEDURE role3_validate_payment_attempt_reference()
BEGIN
    IF EXISTS (
        SELECT 1
        FROM payment_attempts
        WHERE attempt_reference IS NULL
    ) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'payment_attempts.attempt_reference contains NULL values';
    END IF;

    IF EXISTS (
        SELECT 1
        FROM payment_attempts
        GROUP BY attempt_reference
        HAVING COUNT(*) > 1
    ) THEN
        SIGNAL SQLSTATE '45000'
            SET MESSAGE_TEXT = 'payment_attempts.attempt_reference contains duplicates';
    END IF;

    ALTER TABLE payment_attempts
        MODIFY COLUMN attempt_reference VARCHAR(100) NOT NULL,
        ADD CONSTRAINT uq_payment_attempt_reference
            UNIQUE (attempt_reference);
END//

DELIMITER ;

CALL role3_validate_payment_attempt_reference();
DROP PROCEDURE role3_validate_payment_attempt_reference;
