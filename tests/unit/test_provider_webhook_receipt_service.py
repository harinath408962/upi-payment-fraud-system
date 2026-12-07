from unittest.mock import MagicMock, Mock

import pytest
from sqlalchemy import CheckConstraint, Index, UniqueConstraint
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.models.provider_webhook_receipt import ProviderWebhookReceipt
from app.services.provider_webhook_receipt_service import (
    ProviderWebhookReceiptConflict,
    ProviderWebhookReceiptSessionError,
    mark_provider_webhook_receipt_processed,
    register_provider_webhook_receipt,
)


BODY_SHA256 = "a" * 64


def _session():
    db = MagicMock(spec=Session)
    db.execute.return_value.scalar_one_or_none.return_value = None
    db.begin_nested.return_value.__enter__.return_value = None
    db.begin_nested.return_value.__exit__.return_value = False
    return db


def _register(db, **overrides):
    values = {
        "provider": "RAZORPAY_SIMULATOR",
        "provider_event_id": "evt-123",
        "body_sha256": BODY_SHA256,
        "event_type": "payment.status_updated",
        "aggregate_type": "PAYMENT",
        "aggregate_id": 321,
    }
    values.update(overrides)
    return register_provider_webhook_receipt(db, **values)


def _receipt(
    *,
    provider="RAZORPAY_SIMULATOR",
    provider_event_id="evt-123",
    body_sha256=BODY_SHA256,
    processing_status="PROCESSED",
):
    return ProviderWebhookReceipt(
        provider=provider,
        provider_event_id=provider_event_id,
        body_sha256=body_sha256,
        event_type="payment.status_updated",
        aggregate_type="PAYMENT",
        aggregate_id=321,
        processing_status=processing_status,
    )


def _result(value):
    result = Mock()
    result.scalar_one_or_none.return_value = value
    return result


def _duplicate_integrity_error(code=1062):
    return IntegrityError(
        "INSERT INTO provider_webhook_receipts",
        {},
        Exception(code, "Duplicate entry"),
    )


def test_new_receipt_is_added_and_flushed_without_owning_transaction():
    db = _session()

    result = _register(db)

    receipt = db.add.call_args.args[0]
    assert isinstance(receipt, ProviderWebhookReceipt)
    assert receipt.provider == "RAZORPAY_SIMULATOR"
    assert receipt.provider_event_id == "evt-123"
    assert receipt.body_sha256 == BODY_SHA256
    assert receipt.processing_status == "PROCESSING"
    assert result.outcome == "CREATED"
    assert result.receipt is receipt
    db.begin_nested.assert_called_once()
    db.flush.assert_called_once()
    db.commit.assert_not_called()
    db.rollback.assert_not_called()


def test_same_identity_and_hash_with_processed_receipt_is_duplicate():
    db = _session()
    existing = _receipt()
    db.execute.return_value.scalar_one_or_none.return_value = existing

    result = _register(db)

    assert result.outcome == "DUPLICATE"
    assert result.receipt is existing
    db.add.assert_not_called()
    db.begin_nested.assert_not_called()


def test_same_identity_with_different_hash_conflicts():
    db = _session()
    existing = _receipt()
    db.execute.return_value.scalar_one_or_none.return_value = existing

    with pytest.raises(ProviderWebhookReceiptConflict, match="different body"):
        _register(db, body_sha256="b" * 64)

    db.add.assert_not_called()


def test_same_identity_and_hash_with_processing_receipt_is_in_progress():
    db = _session()
    existing = _receipt(processing_status="PROCESSING")
    db.execute.return_value.scalar_one_or_none.return_value = existing

    result = _register(db)

    assert result.outcome == "IN_PROGRESS"
    assert result.receipt is existing
    db.add.assert_not_called()


def test_identity_is_scoped_by_provider():
    db = _session()
    db.execute.side_effect = [_result(None), _result(None)]

    first = _register(db, provider="RAZORPAY_SIMULATOR")
    second = _register(db, provider="OTHER_SIMULATOR")

    assert first.outcome == second.outcome == "CREATED"
    assert [
        call.args[0].provider
        for call in db.add.call_args_list
    ] == ["RAZORPAY_SIMULATOR", "OTHER_SIMULATOR"]
    statement = db.execute.call_args_list[0].args[0]
    assert "provider" in str(statement)
    assert "provider_event_id" in str(statement)


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"provider": ""}, "provider"),
        ({"provider": "p" * 51}, "provider"),
        ({"provider_event_id": " "}, "provider_event_id"),
        ({"provider_event_id": "e" * 257}, "provider_event_id"),
        ({"body_sha256": "A" * 64}, "body_sha256"),
        ({"body_sha256": "a" * 63}, "body_sha256"),
        ({"event_type": ""}, "event_type"),
        ({"event_type": "e" * 101}, "event_type"),
        ({"aggregate_type": "SETTLEMENT"}, "aggregate_type"),
        ({"aggregate_type": []}, "aggregate_type"),
        ({"aggregate_id": 0}, "aggregate_id"),
        ({"aggregate_id": True}, "aggregate_id"),
    ],
)
def test_rejects_invalid_receipt_values(overrides, error):
    db = _session()

    with pytest.raises(ValueError, match=error):
        _register(db, **overrides)

    db.execute.assert_not_called()
    db.add.assert_not_called()
    db.flush.assert_not_called()


def test_duplicate_key_race_reloads_locked_row_and_returns_duplicate():
    db = _session()
    existing = _receipt()
    db.execute.side_effect = [_result(None), _result(existing)]
    db.flush.side_effect = _duplicate_integrity_error()

    result = _register(db)

    assert result.outcome == "DUPLICATE"
    assert result.receipt is existing
    assert db.execute.call_count == 2
    assert db.execute.call_args.args[0]._for_update_arg is not None
    db.rollback.assert_not_called()
    db.commit.assert_not_called()


def test_duplicate_key_race_with_different_hash_conflicts():
    db = _session()
    existing = _receipt(body_sha256="b" * 64)
    db.execute.side_effect = [_result(None), _result(existing)]
    db.flush.side_effect = _duplicate_integrity_error()

    with pytest.raises(ProviderWebhookReceiptConflict, match="different body"):
        _register(db)

    assert db.execute.call_count == 2
    db.rollback.assert_not_called()


@pytest.mark.parametrize("error_code", [1062, 1452])
def test_integrity_error_without_matching_duplicate_is_propagated(error_code):
    db = _session()
    error = _duplicate_integrity_error(error_code)
    db.flush.side_effect = error

    with pytest.raises(IntegrityError) as raised:
        _register(db)

    assert raised.value is error
    if error_code == 1062:
        assert db.execute.call_count == 2
    else:
        assert db.execute.call_count == 1


def test_mark_processed_sets_status_and_timestamp_and_only_flushes(monkeypatch):
    db = Session()
    receipt = _receipt(processing_status="PROCESSING")
    db.add(receipt)
    flush = Mock()
    commit = Mock()
    rollback = Mock()
    monkeypatch.setattr(db, "flush", flush)
    monkeypatch.setattr(db, "commit", commit)
    monkeypatch.setattr(db, "rollback", rollback)

    try:
        mark_provider_webhook_receipt_processed(db, receipt)

        assert receipt.processing_status == "PROCESSED"
        assert receipt.processed_at is not None
        assert receipt.processed_at.tzinfo is None
        flush.assert_called_once()
        commit.assert_not_called()
        rollback.assert_not_called()
    finally:
        db.close()


def test_mark_processed_rejects_non_processing_receipt(monkeypatch):
    db = Session()
    receipt = _receipt()
    db.add(receipt)
    flush = Mock()
    monkeypatch.setattr(db, "flush", flush)

    try:
        with pytest.raises(ValueError, match="unprocessed"):
            mark_provider_webhook_receipt_processed(db, receipt)

        flush.assert_not_called()
    finally:
        db.close()


def test_mark_processed_rejects_detached_receipt():
    db = Session()
    receipt = _receipt(processing_status="PROCESSING")

    try:
        with pytest.raises(
            ProviderWebhookReceiptSessionError,
            match="supplied SQLAlchemy Session",
        ):
            mark_provider_webhook_receipt_processed(db, receipt)
    finally:
        db.close()


def test_mark_processed_rejects_receipt_from_another_session():
    db = Session()
    receipt_owner = Session()
    receipt = _receipt(processing_status="PROCESSING")
    receipt_owner.add(receipt)

    try:
        with pytest.raises(
            ProviderWebhookReceiptSessionError,
            match="supplied SQLAlchemy Session",
        ):
            mark_provider_webhook_receipt_processed(db, receipt)
    finally:
        db.close()
        receipt_owner.close()


def test_model_declares_constraints_indexes_and_no_raw_payload_columns():
    table = ProviderWebhookReceipt.__table__
    unique_constraints = {
        constraint.name: tuple(column.name for column in constraint.columns)
        for constraint in table.constraints
        if isinstance(constraint, UniqueConstraint)
    }
    check_constraints = {
        constraint.name for constraint in table.constraints
        if isinstance(constraint, CheckConstraint)
    }
    indexes = {index.name: index for index in table.indexes}

    assert unique_constraints["uq_provider_webhook_event"] == (
        "provider",
        "provider_event_id",
    )
    assert {
        "chk_provider_webhook_aggregate_type",
        "chk_provider_webhook_aggregate_id",
        "chk_provider_webhook_processing_status",
        "chk_provider_webhook_processed_at",
    } <= check_constraints
    assert [
        column.name
        for column in indexes["idx_provider_webhook_aggregate"].columns
    ] == ["aggregate_type", "aggregate_id", "received_at"]
    assert "raw_body" not in table.c
    assert "secret" not in table.c
    assert table.dialect_options["mysql"]["engine"] == "InnoDB"
    assert table.c.provider.type.collation == "ascii_bin"
    assert table.c.provider_event_id.type.collation == "utf8mb4_0900_bin"


def test_db_is_required():
    with pytest.raises(ValueError, match="db is required"):
        register_provider_webhook_receipt(
            None,
            provider="RAZORPAY_SIMULATOR",
            provider_event_id="evt-123",
            body_sha256=BODY_SHA256,
            event_type="payment.status_updated",
            aggregate_type="PAYMENT",
            aggregate_id=321,
        )
