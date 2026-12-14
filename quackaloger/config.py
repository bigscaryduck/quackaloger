"""Process-level settings, read from environment variables (``QUACK_*``).

User-editable preferences (metadata region, scan interval, ...) live in the
database instead, see :mod:`quackaloger.core.prefs`.
"""

from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="QUACK_", env_file=None, extra="ignore")

    host: str = "0.0.0.0"
    port: int = 8080
    log_level: str = "INFO"

    #: Where the SQLite database and other state live (the Docker ``/config`` volume).
    config_dir: Path = Field(default_factory=lambda: Path(os.environ.get("XDG_CONFIG_HOME", "~/.config")).expanduser() / "quackaloger")

    #: Folders the in-app folder picker may browse, separated by ``os.pathsep``.
    browse_roots: str = "/data"

    #: Use polling instead of inotify. Unraid user shares (shfs/FUSE) drop inotify events.
    watch_polling: bool = True

    #: Start the folder watchers and the scheduler (tests turn this off).
    background: bool = True

    #: Optional override for the database URL (defaults to SQLite in ``config_dir``).
    database_url: str | None = None

    @property
    def db_url(self) -> str:
        if self.database_url:
            return self.database_url
        return f"sqlite:///{self.config_dir / 'quackaloger.db'}"

    @property
    def browse_root_list(self) -> list[Path]:
        roots = [Path(p).expanduser() for p in self.browse_roots.split(os.pathsep) if p.strip()]
        existing = [p for p in roots if p.is_dir()]
        return existing or [Path.home()]


@lru_cache
def get_settings() -> Settings:
    s = Settings()
    s.config_dir.mkdir(parents=True, exist_ok=True)
    return s
