import asyncio
from datetime import timezone
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.core.config import Settings
from app.db import mongo


class FakeMongoError(Exception):
    pass


class FakeCollection:
    def __init__(self, index_error=None):
        self.indexes = []
        self.index_error = index_error

    def create_index(self, keys, **options):
        if self.index_error is not None:
            raise self.index_error
        self.indexes.append((keys, options))


class FakeDatabase:
    def __init__(self, collection, codec_options=None):
        self.collection = collection
        self.codec_options = codec_options

    def __getitem__(self, name):
        assert name == mongo.PROVIDER_WEBHOOK_EVENTS_COLLECTION
        return self.collection


class FakeCodecOptions:
    def __init__(self, *, tz_aware, tzinfo):
        self.tz_aware = tz_aware
        self.tzinfo = tzinfo


class FakeClient:
    def __init__(self, database, ping_error=None, close_error=None):
        self.database = database
        self.ping_error = ping_error
        self.close_error = close_error
        self.ping_calls = []
        self.close_calls = 0
        self.admin = SimpleNamespace(command=self.command)

    def command(self, command_name):
        self.ping_calls.append(command_name)
        if self.ping_error is not None:
            raise self.ping_error
        return {"ok": 1}

    def get_database(self, name, *, codec_options):
        assert name == "webhook_test"
        self.database.codec_options = codec_options
        return self.database

    def close(self):
        self.close_calls += 1
        if self.close_error is not None:
            raise self.close_error


def make_settings(**overrides):
    values = {
        "DATABASE_URL": "mysql+pymysql://localhost/upi_fraud_system_test",
        "MONGODB_ENABLED": False,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_mongodb_settings_are_disabled_by_default():
    configuration = make_settings()

    assert configuration.MONGODB_ENABLED is False
    assert configuration.MONGODB_URL is None
    assert configuration.MONGODB_DATABASE is None


def test_enabled_mongodb_requires_url_and_database():
    with pytest.raises(ValidationError, match="MONGODB_URL and MONGODB_DATABASE"):
        make_settings(MONGODB_ENABLED=True)


def test_disabled_mongodb_does_not_load_driver(monkeypatch):
    monkeypatch.setattr(
        mongo,
        "_load_pymongo",
        lambda: pytest.fail("PyMongo should not be loaded when disabled"),
    )

    resources = mongo.initialize_mongodb(make_settings())

    assert resources.client is None
    assert resources.database is None
    assert resources.provider_webhook_events is None
    resources.close()


def test_initialization_pings_and_creates_indexes_with_bounded_timeouts(
    monkeypatch,
):
    collection = FakeCollection()
    client = FakeClient(FakeDatabase(collection))
    factory_calls = []

    def client_factory(url, **options):
        factory_calls.append((url, options))
        return client

    monkeypatch.setattr(
        mongo,
        "_load_pymongo",
        lambda: (client_factory, FakeMongoError, FakeCodecOptions),
    )

    resources = mongo.initialize_mongodb(
        make_settings(
            MONGODB_ENABLED=True,
            MONGODB_URL="mongodb://localhost:27017",
            MONGODB_DATABASE="webhook_test",
        )
    )

    assert client.ping_calls == ["ping"]
    assert factory_calls == [
        (
            "mongodb://localhost:27017",
            {
                "serverSelectionTimeoutMS": 5000,
                "connectTimeoutMS": 5000,
                "socketTimeoutMS": 5000,
            },
        )
    ]
    assert len(collection.indexes) == 2
    assert resources.client is client
    assert resources.database is client.database
    assert resources.provider_webhook_events is collection
    assert client.database.codec_options.tz_aware is True
    assert client.database.codec_options.tzinfo is timezone.utc

    resources.close()
    resources.close()
    assert client.close_calls == 1


def test_connection_failure_closes_client_and_fails_startup(monkeypatch):
    collection = FakeCollection()
    client = FakeClient(
        FakeDatabase(collection),
        ping_error=FakeMongoError("unavailable"),
    )
    monkeypatch.setattr(
        mongo,
        "_load_pymongo",
        lambda: (
            lambda *args, **kwargs: client,
            FakeMongoError,
            FakeCodecOptions,
        ),
    )

    with pytest.raises(
        mongo.MongoInitializationError,
        match="connection verification",
    ):
        mongo.initialize_mongodb(
            make_settings(
                MONGODB_ENABLED=True,
                MONGODB_URL="mongodb://localhost:27017",
                MONGODB_DATABASE="webhook_test",
            )
        )

    assert client.close_calls == 1


def test_unexpected_index_failure_closes_client(monkeypatch):
    index_error = RuntimeError("index initialization failed")
    collection = FakeCollection(index_error=index_error)
    client = FakeClient(FakeDatabase(collection))
    monkeypatch.setattr(
        mongo,
        "_load_pymongo",
        lambda: (
            lambda *args, **kwargs: client,
            FakeMongoError,
            FakeCodecOptions,
        ),
    )

    with pytest.raises(RuntimeError) as raised:
        mongo.initialize_mongodb(
            make_settings(
                MONGODB_ENABLED=True,
                MONGODB_URL="mongodb://localhost:27017",
                MONGODB_DATABASE="webhook_test",
            )
        )

    assert raised.value is index_error
    assert client.close_calls == 1


def test_cleanup_failure_does_not_mask_initialization_failure(monkeypatch):
    index_error = RuntimeError("index initialization failed")
    collection = FakeCollection(index_error=index_error)
    client = FakeClient(
        FakeDatabase(collection),
        close_error=RuntimeError("cleanup failed"),
    )
    monkeypatch.setattr(
        mongo,
        "_load_pymongo",
        lambda: (
            lambda *args, **kwargs: client,
            FakeMongoError,
            FakeCodecOptions,
        ),
    )

    with pytest.raises(RuntimeError) as raised:
        mongo.initialize_mongodb(
            make_settings(
                MONGODB_ENABLED=True,
                MONGODB_URL="mongodb://localhost:27017",
                MONGODB_DATABASE="webhook_test",
            )
        )

    assert raised.value is index_error
    assert "cleanup also failed" in raised.value.__notes__[0]
    assert client.close_calls == 1


def test_lifespan_closes_initialized_mongodb_resources(monkeypatch):
    from app import main

    client = FakeClient(FakeDatabase(FakeCollection()))
    resources = mongo.MongoResources(
        client=client,
        database=client.database,
        provider_webhook_events=client.database.collection,
    )
    monkeypatch.setattr(
        main,
        "initialize_mongodb",
        lambda configuration: resources,
    )

    async def exercise_lifespan():
        async with main.lifespan(main.app):
            assert main.app.state.mongo_client is client
            assert main.app.state.mongo_database is client.database
            assert (
                main.app.state.provider_webhook_events_collection
                is client.database.collection
            )

    asyncio.run(exercise_lifespan())

    assert client.close_calls == 1
