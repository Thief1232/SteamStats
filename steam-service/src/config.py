"""Settings from the environment: Dokploy's Environment tab / docker-compose.yml on the
server, .env locally. Read once at startup; a wrong value stops the service right away."""

import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path

DEFAULT_GAMES_SERVICE_URL = "http://games_service:8081"
# The docker volume with the SQLite file is mounted here in production.
DEFAULT_DATA_DIR = "/data"
DB_FILE_NAME = "steam-service.sqlite3"

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"", "0", "false", "no", "off"}


def parse_flag(name: str, value: str | None) -> bool:
    text = (value or "").strip().lower()
    if text in _TRUE:
        return True
    if text in _FALSE:
        return False
    raise RuntimeError(f"{name} must be 1 or 0, got {value!r}")


@dataclass(frozen=True)
class Settings:
    # repr=False: the settings may end up in a log line or a traceback, the key must not.
    steam_api_key: str = field(repr=False)
    games_service_url: str = DEFAULT_GAMES_SERVICE_URL
    # Off unless asked for: a local stack would otherwise call Steam every 10 minutes
    # from the developer's home IP.
    collector_enabled: bool = False
    data_dir: Path = Path(DEFAULT_DATA_DIR)

    @property
    def db_path(self) -> Path:
        return self.data_dir / DB_FILE_NAME

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Settings":
        key = env.get("STEAM_API_KEY", "").strip()
        if not key:
            raise RuntimeError(
                "STEAM_API_KEY is not set: steam-service makes the project's Steam Web API calls "
                "with it (https://steamcommunity.com/dev/apikey)"
            )
        return cls(
            steam_api_key=key,
            games_service_url=(env.get("GAMES_SERVICE_URL") or DEFAULT_GAMES_SERVICE_URL).rstrip("/"),
            collector_enabled=parse_flag("COLLECTOR_ENABLED", env.get("COLLECTOR_ENABLED")),
            data_dir=Path(env.get("DATA_DIR") or DEFAULT_DATA_DIR),
        )
