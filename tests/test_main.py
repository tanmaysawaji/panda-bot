"""main.py: setup waits for an available guild, and the admin commands are wired."""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import main
from panda.checks import require_admin
from panda.config import Config
from panda.main import EXTENSIONS, Panda

GUILD = 1234
ADMIN_COMMANDS = {"sounds", "preview", "activate", "deactivate", "remove_sound"}


@pytest.fixture
async def bot(tmp_path: Path) -> AsyncIterator[Panda]:
    (tmp_path / "sounds").mkdir()
    panda = Panda(Config(token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path))
    panda._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    yield panda
    panda.db.close()


@pytest.fixture
def startup_calls(bot: Panda, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def fake_setup(guild: discord.Guild, db: Any) -> None:
        calls.append(("setup", guild.id))

    async def fake_board_start() -> None:
        calls.append("board")

    monkeypatch.setattr(main, "ensure_server", fake_setup)
    monkeypatch.setattr(bot.board, "start", fake_board_start)
    return calls


def _placeholder(bot: Panda, guild_id: int = GUILD) -> discord.Guild:
    # What discord.py hands out when GUILD_CREATE misses the ready timeout.
    return bot._connection._add_guild_from_data({"id": guild_id, "unavailable": True})  # type: ignore[arg-type]


async def test_ready_with_an_unavailable_guild_does_not_run_setup(
    bot: Panda, startup_calls: list[Any]
) -> None:
    guild = _placeholder(bot)
    assert bot.get_guild(GUILD) is guild and guild.unavailable
    await bot.on_ready()
    assert startup_calls == []


async def test_setup_runs_once_the_guild_becomes_available(
    bot: Panda, startup_calls: list[Any]
) -> None:
    guild = _placeholder(bot)
    await bot.on_ready()
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert startup_calls == [("setup", GUILD), "board"]


async def test_setup_runs_once_per_process(bot: Panda, startup_calls: list[Any]) -> None:
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    await bot.on_ready()
    # An outage and recovery later in the run makes the guild available again.
    await bot.on_guild_available(guild)
    assert startup_calls == [("setup", GUILD), "board"]


async def test_ready_runs_setup_if_the_guild_is_already_available(
    bot: Panda, startup_calls: list[Any]
) -> None:
    _placeholder(bot).unavailable = False
    await bot.on_ready()
    assert startup_calls == [("setup", GUILD), "board"]


async def test_other_guilds_are_ignored(bot: Panda, startup_calls: list[Any]) -> None:
    other = _placeholder(bot, guild_id=999)
    other.unavailable = False
    await bot.on_guild_available(other)
    assert startup_calls == []


async def test_exactly_the_admin_commands_carry_the_admin_check(bot: Panda) -> None:
    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    commands = {
        c.qualified_name: c
        for c in bot.tree.walk_commands()
        if isinstance(c, discord.app_commands.Command)
    }
    assert ADMIN_COMMANDS <= commands.keys()
    assert {"entrance set", "entrance clear"} <= commands.keys()
    assert {"valorant link", "valorant unlink", "valorant stats"} <= commands.keys()
    for name, command in commands.items():
        admin = name in ADMIN_COMMANDS
        assert (require_admin in command.checks) is admin, name
        assert bool(command.extras.get("admin")) is admin, name
    for group in bot.tree.get_commands():
        if isinstance(group, discord.app_commands.Group):
            assert not group.extras.get("admin"), group.name


async def test_valorant_is_off_without_an_api_key(bot: Panda, startup_calls: list[Any]) -> None:
    assert bot.config.henrikdev_api_key is None
    assert bot.valorant is None
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    # Messages are handled with no service to hand them to.
    await bot.on_message(SimpleNamespace(channel=SimpleNamespace(id=1), author=SimpleNamespace(id=5)))  # type: ignore[arg-type]
    assert startup_calls == [("setup", GUILD), "board"]


@pytest.fixture
async def keyed_bot(tmp_path: Path) -> AsyncIterator[Panda]:
    (tmp_path / "sounds").mkdir()
    config = Config(
        token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path, henrikdev_api_key="k"
    )
    panda = Panda(config)
    panda._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    yield panda
    panda.db.close()


async def test_valorant_starts_after_the_board_and_gets_messages(
    keyed_bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = keyed_bot
    assert bot.valorant is not None
    calls: list[Any] = []

    async def fake_setup(guild: discord.Guild, db: Any) -> None:
        calls.append("setup")

    async def fake_board_start() -> None:
        calls.append("board")

    async def fake_valorant_start() -> None:
        calls.append("valorant")

    async def fake_on_message(message: Any) -> None:
        calls.append(("message", message))

    monkeypatch.setattr(main, "ensure_server", fake_setup)
    monkeypatch.setattr(bot.board, "start", fake_board_start)
    monkeypatch.setattr(bot.valorant, "start", fake_valorant_start)
    monkeypatch.setattr(bot.valorant, "on_message", fake_on_message)
    monkeypatch.setattr(bot.board, "on_message", lambda m: _noop())
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert calls == ["setup", "board", "valorant"]
    await bot.on_message("hello")  # type: ignore[arg-type]
    assert calls[-1] == ("message", "hello")


async def test_a_valorant_startup_failure_does_not_stop_the_bot(
    keyed_bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = keyed_bot
    assert bot.valorant is not None

    async def noop(*_: Any) -> None:
        return None

    async def boom() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", noop)
    monkeypatch.setattr(bot.valorant, "start", boom)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)


async def _noop() -> None:
    return None


async def test_panda_lists_the_valorant_commands_for_everyone(bot: Panda) -> None:
    from panda.commands.meta import split_listing

    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    public, admin = split_listing(list(bot.tree.get_commands()))
    assert {"valorant link", "valorant unlink", "valorant stats"} <= {c.qualified_name for c in public}
    assert not any(c.qualified_name.startswith("valorant") for c in admin)
