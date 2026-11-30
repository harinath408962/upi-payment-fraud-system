from dataclasses import dataclass
from datetime import timezone
from typing import Any

from app.core.config import Settings, settings
from app.services.provider_webhook_event_store import (
    ensure_provider_webhook_event_indexes,
)


SERVER_SELECTION_TIMEOUT_MS = 5000
CONNECT_TIMEOUT_MS = 5000
SOCKET_TIMEOUT_MS = 5000
PROVIDER_WEBHOOK_EVENTS_COLLECTION = "provider_webhook_events"


class MongoConfigurationError(ValueError):
    pass


class MongoDriverUnavailableError(RuntimeError):
    pass


class MongoInitializationError(RuntimeError):
    pass


@dataclass
class MongoResources:
    client: Any | None = None
    database: Any | None = None
    provider_webhook_events: Any | None = None
    _closed: bool = False

    def close(self) -> None:
        if self._closed:
            return

        self._closed = True
        client = self.client
        self.client = None
        self.database = None
        self.provider_webhook_events = None

        if client is not None:
            client.close()


def _load_pymongo():
    try:
        from bson.codec_options import CodecOptions
        from pymongo import MongoClient
        from pymongo.errors import PyMongoError
    except ImportError as error:
        raise MongoDriverUnavailableError(
            "MongoDB is enabled but the pinned PyMongo dependency is unavailable"
        ) from error

    return MongoClient, PyMongoError, CodecOptions


def _close_client_after_failure(client: Any, original_error: BaseException) -> None:
    try:
        client.close()
    except BaseException as cleanup_error:
        original_error.add_note(
            "MongoDB client cleanup also failed "
            f"({type(cleanup_error).__name__})."
        )


def initialize_mongodb(
    configuration: Settings = settings,
) -> MongoResources:
    if not configuration.MONGODB_ENABLED:
        return MongoResources()

    mongo_url = configuration.MONGODB_URL
    database_name = configuration.MONGODB_DATABASE
    if (
        not mongo_url
        or not mongo_url.strip()
        or not database_name
        or not database_name.strip()
    ):
        raise MongoConfigurationError(
            "MONGODB_ENABLED=true requires non-empty "
            "MONGODB_URL and MONGODB_DATABASE"
        )

    client_factory, pymongo_error, codec_options_factory = _load_pymongo()
    client = None
    database = None
    collection = None
    try:
        client = client_factory(
            mongo_url,
            serverSelectionTimeoutMS=SERVER_SELECTION_TIMEOUT_MS,
            connectTimeoutMS=CONNECT_TIMEOUT_MS,
            socketTimeoutMS=SOCKET_TIMEOUT_MS,
        )
        client.admin.command("ping")

        codec_options = codec_options_factory(
            tz_aware=True,
            tzinfo=timezone.utc,
        )
        database = client.get_database(
            database_name,
            codec_options=codec_options,
        )
        collection = database[PROVIDER_WEBHOOK_EVENTS_COLLECTION]
        ensure_provider_webhook_event_indexes(collection)

        return MongoResources(
            client=client,
            database=database,
            provider_webhook_events=collection,
        )
    except BaseException as error:
        if client is not None:
            _close_client_after_failure(client, error)
        client = None
        database = None
        collection = None
        if isinstance(error, pymongo_error):
            raise MongoInitializationError(
                "MongoDB is enabled but connection verification or "
                "webhook index initialization failed"
            ) from error
        raise
