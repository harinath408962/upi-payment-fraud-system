from datetime import datetime, timedelta, timezone
from hashlib import sha256

import pytest

from app.services.provider_webhook_event_store import (
    ProviderWebhookEventConflict,
    archive_provider_webhook_event,
    ensure_provider_webhook_event_indexes,
)


class DuplicateKeyError(Exception):
    code = 11000


class FakeCollection:
    def __init__(self):
        self.documents = []
        self.indexes = []
        self.next_id = 1

    def create_index(self, keys, **options):
        self.indexes.append((keys, options))

    def insert_one(self, document):
        event_id = document.get("provider_event_id")
        if event_id is not None and any(
            stored.get("provider") == document["provider"]
            and stored.get("provider_event_id") == event_id
            for stored in self.documents
        ):
            raise DuplicateKeyError("duplicate event ID")

        document["_id"] = self.next_id
        self.next_id += 1
        self.documents.append(document.copy())
        return type("InsertResult", (), {"inserted_id": document["_id"]})()

    def find_one(self, query, projection=None):
        for document in self.documents:
            if all(document.get(key) == value for key, value in query.items()):
                return document.copy()
        return None


def archive(collection, **overrides):
    values = {
        "provider": "provider-a",
        "provider_event_id": "evt-123",
        "event_type": "payment.updated",
        "raw_body": b'{"event":"payment.updated"}',
        "received_at": datetime(2026, 5, 1, 12, tzinfo=timezone.utc),
        "provider_occurred_at": None,
        "signature_verified": True,
        "metadata": None,
    }
    values.update(overrides)
    return archive_provider_webhook_event(collection, **values)


def test_archives_exact_body_and_calculates_sha256():
    collection = FakeCollection()
    body = b'{"amount":100,"status":"captured"}'

    result = archive(collection, raw_body=body)

    stored = collection.documents[0]
    assert result.status == "ARCHIVED"
    assert stored["raw_body"] is body
    assert stored["body_sha256"] == sha256(body).hexdigest()
    assert result.body_sha256 == sha256(body).hexdigest()
    assert "financial_status" not in stored


def test_normalizes_timestamps_to_utc():
    collection = FakeCollection()
    received_at = datetime(
        2026,
        5,
        1,
        17,
        30,
        tzinfo=timezone(timedelta(hours=5, minutes=30)),
    )
    occurred_at = datetime(
        2026,
        5,
        1,
        7,
        tzinfo=timezone(timedelta(hours=-5)),
    )

    archive(
        collection,
        received_at=received_at,
        provider_occurred_at=occurred_at,
    )

    stored = collection.documents[0]
    assert stored["received_at"] == datetime(
        2026, 5, 1, 12, tzinfo=timezone.utc
    )
    assert stored["provider_occurred_at"] == datetime(
        2026, 5, 1, 12, tzinfo=timezone.utc
    )


def test_filters_metadata_to_valid_allow_list_values():
    collection = FakeCollection()

    archive(
        collection,
        metadata={
            "content_type": "application/json; charset=utf-8",
            "provider_api_version": "2026-01-01",
            "authorization": "Bearer secret",
            "password": "secret",
            "headers": {"authorization": "Bearer nested-secret"},
            "content_type_extra": "not-allowed",
        },
    )

    assert collection.documents[0]["metadata"] == {
        "content_type": "application/json; charset=utf-8",
        "provider_api_version": "2026-01-01"
    }


def test_filters_credentials_from_allow_list_fields():
    collection = FakeCollection()

    archive(
        collection,
        metadata={
            "content_type": "Authorization: Bearer secret",
            "provider_api_version": "Bearer secret",
        },
    )

    assert "metadata" not in collection.documents[0]


def test_same_event_id_and_body_is_reported_as_archive_duplicate():
    collection = FakeCollection()
    first = archive(collection)
    second = archive(collection)

    assert first.status == "ARCHIVED"
    assert second.status == "DUPLICATE"
    assert second.document_id == first.document_id
    assert len(collection.documents) == 1


def test_same_event_id_with_different_body_raises_conflict():
    collection = FakeCollection()
    archive(collection)

    with pytest.raises(ProviderWebhookEventConflict, match="different body"):
        archive(collection, raw_body=b'{"event":"different"}')

    assert len(collection.documents) == 1


def test_missing_provider_event_id_does_not_deduplicate():
    collection = FakeCollection()

    first = archive(collection, provider_event_id=None)
    second = archive(collection, provider_event_id=None)

    assert first.status == second.status == "ARCHIVED"
    assert len(collection.documents) == 2
    assert all(
        "provider_event_id" not in document
        for document in collection.documents
    )


def test_provider_is_part_of_duplicate_identity():
    collection = FakeCollection()
    archive(collection)

    result = archive(collection, provider="provider-b")

    assert result.status == "ARCHIVED"
    assert len(collection.documents) == 2


def test_creates_expected_idempotent_indexes():
    collection = FakeCollection()

    ensure_provider_webhook_event_indexes(collection)

    assert collection.indexes == [
        (
            [("provider", 1), ("provider_event_id", 1)],
            {
                "name": "uq_provider_event_id",
                "unique": True,
                "partialFilterExpression": {
                    "provider_event_id": {
                        "$type": "string",
                        "$gt": "",
                    }
                },
            },
        ),
        (
            [("received_at", -1)],
            {"name": "idx_provider_webhook_received_at"},
        ),
    ]


@pytest.mark.parametrize(
    ("overrides", "error"),
    [
        ({"provider": ""}, "provider"),
        ({"event_type": " "}, "event_type"),
        ({"provider_event_id": ""}, "provider_event_id"),
        ({"raw_body": bytearray(b"body")}, "raw_body"),
        ({"received_at": datetime(2026, 5, 1)}, "received_at"),
        ({"signature_verified": 1}, "signature_verified"),
    ],
)
def test_rejects_invalid_required_values(overrides, error):
    with pytest.raises(ValueError, match=error):
        archive(FakeCollection(), **overrides)
