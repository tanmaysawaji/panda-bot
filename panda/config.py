"""Configuration, read from the environment.

Every value Panda needs is read once at startup and validated there, so a
missing or malformed setting is a clear message at boot rather than an
AttributeError twenty minutes later.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

from .audio import sweep_imports


class ConfigError(Exception):
    """Raised when the environment is missing or malformed."""


@dataclass(frozen=True)
class Config:
    token: str
    guild_id: int
    log_level: str
    # Absolute. Holds panda.db and sounds/.
    data_dir: Path
    # None leaves every Valorant feature switched off.
    henrikdev_api_key: str | None = None
    # False for debug runs against a copy of prod's data: no monthly quote and no
    # Valorant polling or recaps, so the copy can't repeat prod's posts.
    background_jobs: bool = True
    # Where yt-dlp finds Deno for YouTube's JavaScript challenges; None leaves the
    # lookup to yt-dlp.
    deno_path: str | None = None

    @property
    def db_path(self) -> Path:
        return self.data_dir / "panda.db"

    @property
    def sounds_dir(self) -> Path:
        return self.data_dir / "sounds"


def load() -> Config:
    """Read configuration from .env and the process environment.

    Real environment variables win over .env, which is what lets systemd
    supply the production values without a file sitting next to the code.
    """
    load_dotenv(override=False)

    problems: list[str] = []

    token = os.getenv("DISCORD_TOKEN", "").strip()
    if not token:
        problems.append("DISCORD_TOKEN is not set")

    raw_guild = os.getenv("GUILD_ID", "").strip()
    guild_id = 0
    if not raw_guild:
        problems.append("GUILD_ID is not set")
    else:
        try:
            guild_id = int(raw_guild)
        except ValueError:
            problems.append(f"GUILD_ID must be a number, got {raw_guild!r}")

    log_level = os.getenv("LOG_LEVEL", "INFO").strip().upper()
    henrikdev_api_key = os.getenv("HENRIKDEV_API_KEY", "").strip() or None

    deno_path = os.getenv("PANDA_DENO_PATH", "").strip() or None

    background_jobs = os.getenv("PANDA_BACKGROUND_JOBS", "").strip().lower() not in {
        "off",
        "0",
        "false",
        "no",
    }

    # Resolved now so a later chdir can never point Panda at another database.
    raw_data_dir = os.getenv("DATA_DIR", "").strip()
    data_dir = Path(raw_data_dir or "data").expanduser().resolve()

    if problems:
        raise ConfigError(
            "Configuration is incomplete:\n"
            + "\n".join(f"  - {p}" for p in problems)
            + "\n\nCopy .env.example to .env and fill it in."
        )

    # Created here so an unwritable DATA_DIR fails at boot, not at /soundboard add.
    # Sweeping here too means no startup path can forget it.
    try:
        (data_dir / "sounds").mkdir(parents=True, exist_ok=True)
        sweep_imports(data_dir / "sounds")
    except OSError as exc:
        raise ConfigError(
            f"DATA_DIR {str(data_dir)!r} cannot be created or used: {exc}"
        ) from exc

    return Config(
        token=token,
        guild_id=guild_id,
        log_level=log_level,
        data_dir=data_dir,
        henrikdev_api_key=henrikdev_api_key,
        background_jobs=background_jobs,
        deno_path=deno_path,
    )
