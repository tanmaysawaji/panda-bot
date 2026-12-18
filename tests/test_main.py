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
    for name, command in commands.items():
        admin = name in ADMIN_COMMANDS
        assert (require_admin in command.checks) is admin, name
        assert bool(command.extras.get("admin")) is admin, name
    for group in bot.tree.get_commands():
        if isinstance(group, discord.app_commands.Group):
            assert not group.extras.get("admin"), group.name
