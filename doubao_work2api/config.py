from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .catalog import DEFAULT_MODEL_ID


def _env_int(name: str, default: int) -> int:
    value = os.getenv(name, "").strip()
    return int(value) if value else default


@dataclass(frozen=True, slots=True)
class Settings:
    host: str = "127.0.0.1"
    port: int = 18789
    api_key: str = field(default="sk-local-change-me", repr=False)
    data_dir: Path = Path("data")
    accounts_dir: Path = Path("accounts")
    upstream_base: str = "https://www.doubao.com"
    request_timeout_seconds: float = 180.0
    cooldown_seconds: int = 60
    challenge_cooldown_seconds: int = 1800
    min_request_interval_seconds: float = 3.0
    queue_wait_seconds: float = 60.0
    account_max_concurrent: int = 0
    default_model: str = DEFAULT_MODEL_ID
    app_id: str = ""
    pc_version: str = "2.38.7"
    runtime_version: str = "3.48.1"
    model_key: str = "person-deepseek-v4-1-flash-261017"
    admin_password: str = field(default="admin", repr=False)
    proxy: str = field(default="", repr=False)

    @classmethod
    def from_env(cls) -> "Settings":
        return cls(
            host=os.getenv("DOUBAO_WORK_HOST", "127.0.0.1").strip(),
            port=_env_int("DOUBAO_WORK_PORT", 18789),
            api_key=os.getenv("DOUBAO_WORK_API_KEY", "sk-local-change-me").strip(),
            admin_password=os.getenv("DOUBAO_WORK_ADMIN_PASSWORD", "admin"),
            proxy=os.getenv("DOUBAO_WORK_PROXY", "").strip(),
            data_dir=Path(
                os.getenv("DOUBAO_WORK_DATA_DIR", "data")
            ).expanduser().resolve(),
            accounts_dir=Path(
                os.getenv("DOUBAO_WORK_ACCOUNTS_DIR", "accounts")
            ).expanduser().resolve(),
            upstream_base=os.getenv(
                "DOUBAO_WORK_UPSTREAM", "https://www.doubao.com"
            ).rstrip("/"),
            request_timeout_seconds=float(
                os.getenv("DOUBAO_WORK_TIMEOUT", "180")
            ),
            cooldown_seconds=_env_int("DOUBAO_WORK_COOLDOWN_SECONDS", 60),
            challenge_cooldown_seconds=_env_int(
                "DOUBAO_WORK_CHALLENGE_COOLDOWN_SECONDS", 1800
            ),
            min_request_interval_seconds=float(
                os.getenv("DOUBAO_WORK_MIN_INTERVAL_SECONDS", "3.0")
            ),
            queue_wait_seconds=float(
                os.getenv("DOUBAO_WORK_QUEUE_WAIT_SECONDS", "60")
            ),
            default_model=os.getenv(
                "DOUBAO_WORK_DEFAULT_MODEL", DEFAULT_MODEL_ID
            ).strip(),
            app_id=os.getenv("DOUBAO_WORK_APP_ID", "").strip(),
            pc_version=os.getenv(
                "DOUBAO_WORK_PC_VERSION", "2.38.7"
            ).strip(),
            runtime_version=os.getenv(
                "DOUBAO_WORK_RUNTIME_VERSION", "3.48.1"
            ).strip(),
            model_key=os.getenv(
                "DOUBAO_WORK_MODEL_KEY",
                "person-deepseek-v4-1-flash-261017",
            ).strip(),
        )
