"""commandsync.py: the sync is skipped only when nothing differs."""

from __future__ import annotations

from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord import app_commands

from panda.commandsync import HASH_KEY, sync_commands
from panda.db import Database


class World:
    def __init__(self) -> None:
        self.db = Database(":memory:")
        self.config = SimpleNamespace(guild_id=1)
        self.guild = discord.Object(id=1)
        self.application_id = 9
        self.registered: list[dict[str, Any]] = []
        self.syncs = 0
        self.fail_sync = False
        self.fail_fetch = False
        self.commands: list[Any] = []
        self.tree = SimpleNamespace(
            get_commands=lambda guild: self.commands,
            sync=self.sync,
            allowed_contexts=app_commands.AppCommandContext(),
            allowed_installs=app_commands.AppInstallationType(),
        )
        self.http = SimpleNamespace(get_guild_commands=self.fetch)

    def add(self, name: str = "ping", description: str = "d", **kwargs: Any) -> None:
        async def callback(interaction: discord.Interaction) -> None:
            pass

        command = app_commands.Command(name=name, description=description, callback=callback)
        if kwargs:
            command.default_permissions = discord.Permissions(**kwargs)
        self.commands = [c for c in self.commands if c.name != name] + [command]

    async def sync(self, guild: Any) -> list[Any]:
        if self.fail_sync:
            raise RuntimeError("down")
        self.syncs += 1
        self.registered = [
            {"id": str(i), "version": str(self.syncs)} for i, _ in enumerate(self.commands)
        ]
        return self.commands

    async def fetch(self, application_id: int, guild_id: int) -> list[dict[str, Any]]:
        if self.fail_fetch:
            raise RuntimeError("down")
        return self.registered


@pytest.fixture
async def world() -> AsyncIterator[World]:
    w = World()
    w.add()
    await sync_commands(w)
    assert w.syncs == 1
    yield w
    w.db.close()


async def test_unchanged_commands_are_not_synced(world: World) -> None:
    await sync_commands(world)
    assert world.syncs == 1


@pytest.mark.parametrize(
    "change",
    [
        lambda w: w.add("pong"),
        lambda w: w.add(description="other"),
        lambda w: w.add(administrator=True),
    ],
)
async def test_a_changed_tree_is_synced(world: World, change: Any) -> None:
    change(world)
    await sync_commands(world)
    assert world.syncs == 2


async def test_commands_replaced_on_discords_side_are_synced(world: World) -> None:
    world.registered = [{"id": "0", "version": "77"}]
    await sync_commands(world)
    assert world.syncs == 2
    world.registered = []
    await sync_commands(world)
    assert world.syncs == 3


async def test_force_syncs(world: World) -> None:
    await sync_commands(world, force=True)
    assert world.syncs == 2


async def test_a_failed_check_syncs(world: World) -> None:
    world.fail_fetch = True
    await sync_commands(world)
    assert world.syncs == 2
    assert world.db.get_setting(HASH_KEY) is None


async def test_a_failed_sync_is_tried_again(world: World) -> None:
    world.fail_sync = True
    with pytest.raises(RuntimeError):
        await sync_commands(world, force=True)
    world.fail_sync = False
    await sync_commands(world)
    assert world.syncs == 2
