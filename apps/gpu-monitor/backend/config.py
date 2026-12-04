import os
from pathlib import Path
from typing import Annotated
from pydantic import AliasChoices, Field, PositiveInt, StringConstraints, field_validator, model_validator
from pydantic_settings import BaseSettings
from functools import lru_cache

# .env는 프로젝트 루트(backend/ 상위)에 위치
_ENV_FILE = Path(__file__).parent.parent / ".env"

# DB 기본 경로를 backend/ 기준 절대경로로 고정
_DEFAULT_DB = Path(__file__).parent / "data" / "gpu_monitor.db"

PsuSlot = Annotated[str, StringConstraints(pattern=r'^PSU[1-9][0-9]*$')]
RatedWatts = Annotated[float, Field(gt=0, allow_inf_nan=False)]


class Settings(BaseSettings):
    secret_key: str
    admin_password: str
    database_url: str = f"sqlite+aiosqlite:///{_DEFAULT_DB}"

    slack_bot_token: str = ""
    slack_app_token: str = ""
    slack_signing_secret: str = ""
    storage_monitor_api_url: str = "http://127.0.0.1:8088/api/servers"
    slack_log_channel: str = Field(
        default="#gpu-monitor",
        validation_alias=AliasChoices("SLACK_LOG_CHANNEL", "SLACK_LOG_CHANNEL_ID"),
    )

    # SSH collector
    collect_interval: int = 10   # seconds, real-time polling
    archive_interval: int = 60   # seconds, history save
    history_days: int = 7        # days to keep network_metrics
    # Raw 60 s gpu_metrics; days are pruned only after their daily usage rollup is final.
    gpu_metrics_retention_days: int = Field(default=400, ge=1)

    # Development-safe switches. They default to false so production behavior is unchanged.
    hardware_collect_enabled: bool = False
    hardware_collect_interval: int = Field(default=60, ge=30, le=3600)
    hardware_psu_rated_output_watts: dict[PositiveInt, dict[PsuSlot, RatedWatts]] = Field(default_factory=dict)
    monitoring_disable_collectors: bool = False
    monitoring_disable_slack: bool = False
    monitoring_expected_server_count: int = 0
    monitoring_database_backup_dir: str = ""
    monitoring_database_backup_keep: int = 5

    @field_validator("secret_key")
    @classmethod
    def secret_key_must_be_set(cls, v: str) -> str:
        if not v or v.startswith("dev-") or len(v) < 16:
            raise ValueError(
                "SECRET_KEY must be set to a random string of at least 16 characters. "
                "Generate one with: python -c \"import secrets; print(secrets.token_hex(32))\""
            )
        return v

    @field_validator("admin_password")
    @classmethod
    def admin_password_must_be_set(cls, v: str) -> str:
        if not v or v in ("admin", "password", "1234", "123456"):
            raise ValueError(
                "ADMIN_PASSWORD must be set to a non-trivial password in .env"
            )
        return v

    @field_validator(
        "collect_interval",
        "archive_interval",
        "history_days",
        "monitoring_expected_server_count",
        "monitoring_database_backup_keep",
    )
    @classmethod
    def integer_fields_must_be_non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("must be non-negative")
        return v

    @field_validator("monitoring_database_backup_dir")
    @classmethod
    def normalize_backup_dir(cls, v: str) -> str:
        return v.strip()

    @model_validator(mode="after")
    def validate_backup_retention(self) -> "Settings":
        if self.monitoring_database_backup_dir and self.monitoring_database_backup_keep < 1:
            raise ValueError(
                "MONITORING_DATABASE_BACKUP_KEEP must be at least 1 when MONITORING_DATABASE_BACKUP_DIR is configured"
            )
        return self

    class Config:
        env_file = str(_ENV_FILE)
        env_file_encoding = "utf-8"


@lru_cache
def get_settings() -> Settings:
    return Settings()
