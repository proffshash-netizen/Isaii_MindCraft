"""
Application configuration loaded from environment variables.
Credentials are never hardcoded, logged, or exposed to clients.
"""

from functools import lru_cache
from pathlib import Path
from typing import List

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Tripo Developer API v3
    tripo_api_key: SecretStr = Field(default=SecretStr(""), alias="TRIPO_API_KEY")
    tripo_base_url: str = Field(
        default="https://openapi.tripo3d.ai/v3",
        alias="TRIPO_BASE_URL",
    )
    tripo_model_version: str = Field(
        default="v3.1-20260211",
        alias="TRIPO_MODEL_VERSION",
    )
    tripo_request_timeout_seconds: float = Field(
        default=30.0,
        alias="TRIPO_REQUEST_TIMEOUT_SECONDS",
        gt=0,
    )
    tripo_download_timeout_seconds: float = Field(
        default=60.0,
        alias="TRIPO_DOWNLOAD_TIMEOUT_SECONDS",
        gt=0,
    )
    tripo_poll_interval_seconds: float = Field(
        default=2.0,
        alias="TRIPO_POLL_INTERVAL_SECONDS",
        gt=0,
    )
    tripo_generation_timeout_seconds: float = Field(
        default=300.0,
        alias="TRIPO_GENERATION_TIMEOUT_SECONDS",
        gt=0,
    )
    tripo_max_poll_errors: int = Field(
        default=5,
        alias="TRIPO_MAX_POLL_ERRORS",
        ge=1,
    )

    # Upload limits
    max_file_size_mb: int = Field(default=10, alias="MAX_FILE_SIZE_MB", ge=1)

    # CORS & HTTP security
    frontend_origin: str = Field(default="", alias="FRONTEND_ORIGIN")
    enable_hsts: bool = Field(default=False, alias="ENABLE_HSTS")

    # Storage paths
    static_dir: Path = Field(default=BACKEND_DIR / "static")
    database_path: Path = Field(
        default=BACKEND_DIR / "data" / "snapto3d.db",
        alias="DATABASE_PATH",
    )

    @property
    def generated_dir(self) -> Path:
        return self.static_dir / "generated"

    @property
    def uploads_dir(self) -> Path:
        return self.static_dir / "uploads"

    @property
    def allowed_origins(self) -> List[str]:
        origins = [
            "http://localhost:3000",
            "http://127.0.0.1:3000",
        ]
        for item in self.frontend_origin.split(","):
            extra = item.strip().rstrip("/")
            if extra and extra not in origins:
                origins.append(extra)
        return origins

    def get_tripo_api_key(self) -> str:
        return self.tripo_api_key.get_secret_value().strip()

    def ensure_directories(self) -> None:
        self.static_dir.mkdir(parents=True, exist_ok=True)
        self.generated_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
