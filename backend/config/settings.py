"""
Application configuration loaded from environment variables.
Credentials are never hardcoded, logged, or exposed to clients.
"""

from functools import lru_cache
from pathlib import Path
from typing import List, Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

BACKEND_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(BACKEND_DIR / ".env"),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Generation provider
    generation_provider: str = Field(default="mcpbytes", alias="GENERATION_PROVIDER")

    # MCPBytes REST API v1
    mcpbytes_api_key: SecretStr = Field(default=SecretStr(""), alias="MCPBYTES_API_KEY")
    mcpbytes_base_url: str = Field(
        default="https://api.mcpbytes.com/v1",
        alias="MCPBYTES_BASE_URL",
    )
    mcpbytes_quality: Literal["economy", "high", "max"] = Field(
        default="economy",
        alias="MCPBYTES_QUALITY",
    )
    mcpbytes_request_timeout_seconds: float = Field(
        default=30.0,
        alias="MCPBYTES_REQUEST_TIMEOUT_SECONDS",
        gt=0,
    )
    mcpbytes_download_timeout_seconds: float = Field(
        default=60.0,
        alias="MCPBYTES_DOWNLOAD_TIMEOUT_SECONDS",
        gt=0,
    )
    mcpbytes_poll_interval_seconds: float = Field(
        default=2.0,
        alias="MCPBYTES_POLL_INTERVAL_SECONDS",
        gt=0,
    )
    mcpbytes_generation_timeout_seconds: float = Field(
        default=300.0,
        alias="MCPBYTES_GENERATION_TIMEOUT_SECONDS",
        gt=0,
    )
    mcpbytes_max_poll_errors: int = Field(
        default=5,
        alias="MCPBYTES_MAX_POLL_ERRORS",
        ge=1,
    )

    # Upload & abuse-protection limits
    require_upload_access_code: bool = Field(
        default=True,
        alias="REQUIRE_UPLOAD_ACCESS_CODE",
    )
    upload_access_code: SecretStr = Field(
        default=SecretStr(""),
        alias="UPLOAD_ACCESS_CODE",
    )
    max_file_size_mb: int = Field(default=10, alias="MAX_FILE_SIZE_MB", ge=1)
    max_image_dimension: int = Field(default=4096, alias="MAX_IMAGE_DIMENSION", ge=64)
    max_concurrent_jobs: int = Field(default=4, alias="MAX_CONCURRENT_JOBS", ge=1)
    upload_rate_limit_per_minute: int = Field(
        default=15,
        alias="UPLOAD_RATE_LIMIT_PER_MINUTE",
        ge=1,
    )

    # CORS & HTTP security
    frontend_origin: str = Field(default="", alias="FRONTEND_ORIGIN")
    enable_hsts: bool = Field(default=False, alias="ENABLE_HSTS")

    # Storage paths
    static_dir: Path = Field(default=BACKEND_DIR / "static", alias="STATIC_DIR")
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

    def get_mcpbytes_api_key(self) -> str:
        return self.mcpbytes_api_key.get_secret_value().strip()

    def get_upload_access_code(self) -> str:
        return self.upload_access_code.get_secret_value().strip()

    def ensure_directories(self) -> None:
        self.static_dir.mkdir(parents=True, exist_ok=True)
        self.generated_dir.mkdir(parents=True, exist_ok=True)
        self.uploads_dir.mkdir(parents=True, exist_ok=True)
        self.database_path.parent.mkdir(parents=True, exist_ok=True)


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
