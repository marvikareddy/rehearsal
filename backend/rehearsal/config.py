"""Settings, read from the environment (prefix REHEARSAL_) or a local .env file."""
from functools import lru_cache
from pathlib import Path

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="REHEARSAL_", env_file=".env", extra="ignore")

    database_url: str = "postgresql://postgres@127.0.0.1:55432/rehearsal"
    # Superuser connection to the disposable sandbox server. Never point this at production.
    sandbox_url: str = "postgresql://postgres@127.0.0.1:55432/postgres"
    jwt_secret: SecretStr = Field(min_length=32)
    token_minutes: int = 480
    cors_origins: list[str] = ["http://localhost:3000"]
    allow_signup: bool = True

    java: str = "java"
    engine_jar: Path = ROOT / "engine" / "target" / "replay-engine.jar"
    max_rehearsal_seconds: int = 180
    lease_seconds: int = 30
    worker_metrics_port: int = 9101

    # Any OpenAI-compatible endpoints, tried in order. JSON list of {name, base_url, api_key, model, ...}.
    models: str = "[]"
    max_model_attempts: int = 3
    otlp_endpoint: str | None = None


@lru_cache
def settings() -> Settings:
    return Settings()
