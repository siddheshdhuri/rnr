from functools import lru_cache

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_ignore_empty=True)

    database_url: str | None = None
    database_sslmode: str = "verify-full"
    database_sslrootcert: str | None = None
    redis_url: str | None = None
    telegram_bot_token: SecretStr | None = None
    telegram_webhook_secret: SecretStr | None = None
    telegram_bot_id: int | None = None
    llm_api_key: SecretStr | None = None
    llm_agent_endpoint: str | None = None
    llm_model: str | None = None
    vision_api_key: SecretStr | None = None
    vision_model: str | None = None


@lru_cache
def get_settings() -> Settings:
    return Settings()
