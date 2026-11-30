
from pydantic import model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    APP_NAME: str = "UPI Payment and Fraud Detection System"
    DATABASE_URL: str

    # Controls development-only API endpoints.
    DEBUG: bool = False

    MONGODB_ENABLED: bool = False
    MONGODB_URL: str | None = None
    MONGODB_DATABASE: str | None = None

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
