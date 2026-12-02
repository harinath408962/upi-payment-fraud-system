
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "UPI Payment and Fraud Detection System"
    DATABASE_URL: str
    FRAUD_MODEL_ARTIFACT_DIR: Path = Path("artifacts") / "fraud_models"

    # Controls development-only API endpoints.
    DEBUG: bool = False

    MONGODB_ENABLED: bool = False
    MONGODB_URL: str | None = None
    MONGODB_DATABASE: str | None = None
    PROVIDER_WEBHOOK_SECRET: str | None = Field(default=None, repr=False)

    @model_validator(mode="after")
    def validate_provider_webhook_secret(self):
        if (
            self.PROVIDER_WEBHOOK_SECRET is not None
            and len(self.PROVIDER_WEBHOOK_SECRET) < 32
        ):
            raise ValueError(
                "PROVIDER_WEBHOOK_SECRET must be at least 32 characters"
            )
        return self

    @model_validator(mode="after")
    def validate_mongodb_configuration(self):
        if self.MONGODB_ENABLED and (
            not self.MONGODB_URL
            or not self.MONGODB_URL.strip()
            or not self.MONGODB_DATABASE
            or not self.MONGODB_DATABASE.strip()
        ):
            raise ValueError(
                "MONGODB_ENABLED=true requires non-empty "
                "MONGODB_URL and MONGODB_DATABASE"
            )
        return self

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore"
    )


settings = Settings()
