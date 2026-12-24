"""config.py: DATA_DIR resolution and creation."""

from __future__ import annotations

from pathlib import Path

import pytest

from panda import config
from panda.config import ConfigError, load


@pytest.fixture(autouse=True)
def env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    # Never read the developer's real .env during tests.
    monkeypatch.setattr(config, "load_dotenv", lambda **_: None)
    monkeypatch.setenv("DISCORD_TOKEN", "token")
    monkeypatch.setenv("GUILD_ID", "123")
    monkeypatch.delenv("DATA_DIR", raising=False)
    monkeypatch.delenv("HENRIKDEV_API_KEY", raising=False)
    monkeypatch.delenv("PANDA_BACKGROUND_JOBS", raising=False)
    monkeypatch.delenv("PANDA_DENO_PATH", raising=False)
    return monkeypatch


@pytest.mark.parametrize("value", [None, "", "   "])
def test_data_dir_defaults_to_cwd_data(
    env: pytest.MonkeyPatch, tmp_path: Path, value: str | None
) -> None:
    env.chdir(tmp_path)
    if value is not None:
        env.setenv("DATA_DIR", value)
    cfg = load()
    assert cfg.data_dir == tmp_path.resolve() / "data"
    assert cfg.data_dir.is_absolute()
    assert cfg.sounds_dir.is_dir()
    assert cfg.db_path == cfg.data_dir / "panda.db"


def test_data_dir_from_env(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    target = tmp_path / "nested" / "prod"
    env.setenv("DATA_DIR", f"  {target}  ")
    cfg = load()
    assert cfg.data_dir == target
    assert (target / "sounds").is_dir()


def test_relative_data_dir_resolved_against_cwd(
    env: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    env.chdir(tmp_path)
    env.setenv("DATA_DIR", "rel/dir")
    assert load().data_dir == tmp_path.resolve() / "rel" / "dir"


def test_unusable_data_dir(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    blocker = tmp_path / "file"
    blocker.write_text("not a directory")
    env.setenv("DATA_DIR", str(blocker))
    with pytest.raises(ConfigError, match="DATA_DIR"):
        load()


def test_missing_token_still_reported_first(env: pytest.MonkeyPatch) -> None:
    env.delenv("DISCORD_TOKEN")
    with pytest.raises(ConfigError, match="DISCORD_TOKEN is not set"):
        load()


def test_load_sweeps_leftover_imports(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    leftover = tmp_path / "sounds" / ".import-crashed"
    leftover.mkdir(parents=True)
    (tmp_path / "sounds" / "3.ogg").write_bytes(b"keep")
    env.setenv("DATA_DIR", str(tmp_path))
    load()
    assert not leftover.exists()
    assert (tmp_path / "sounds" / "3.ogg").exists()


@pytest.mark.parametrize("value", [None, "", "   "])
def test_the_henrikdev_key_is_optional(
    env: pytest.MonkeyPatch, tmp_path: Path, value: str | None
) -> None:
    env.setenv("DATA_DIR", str(tmp_path))
    if value is not None:
        env.setenv("HENRIKDEV_API_KEY", value)
    assert load().henrikdev_api_key is None


def test_the_henrikdev_key_is_read_and_trimmed(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env.setenv("DATA_DIR", str(tmp_path))
    env.setenv("HENRIKDEV_API_KEY", "  abc  ")
    assert load().henrikdev_api_key == "abc"


@pytest.mark.parametrize("value", [None, "", "  ", "on", "1", "true", "yes", "anything"])
def test_background_jobs_default_on(
    env: pytest.MonkeyPatch, tmp_path: Path, value: str | None
) -> None:
    env.setenv("DATA_DIR", str(tmp_path))
    if value is not None:
        env.setenv("PANDA_BACKGROUND_JOBS", value)
    assert load().background_jobs is True


@pytest.mark.parametrize("value", ["off", "OFF", "0", "false", "False", "no", "NO", "  off  "])
def test_background_jobs_can_be_turned_off(
    env: pytest.MonkeyPatch, tmp_path: Path, value: str
) -> None:
    env.setenv("DATA_DIR", str(tmp_path))
    env.setenv("PANDA_BACKGROUND_JOBS", value)
    assert load().background_jobs is False


def test_deno_path_is_optional_and_trimmed(env: pytest.MonkeyPatch, tmp_path: Path) -> None:
    env.setenv("DATA_DIR", str(tmp_path))
    assert load().deno_path is None
    env.setenv("PANDA_DENO_PATH", "  ")
    assert load().deno_path is None
    env.setenv("PANDA_DENO_PATH", " /home/pi/.deno/bin/deno ")
    assert load().deno_path == "/home/pi/.deno/bin/deno"
