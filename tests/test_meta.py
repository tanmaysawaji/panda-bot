"""commands/meta.py: /panda help shows admin commands to panda-admins only."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from discord import app_commands

from panda.checks import ADMIN_ROLE_KEY
from panda.commands.meta import Meta, split_listing
from panda.db import Database
from tests.interaction_fakes import FakeInteraction, FakeRole, FakeUser

ADMIN_ROLE = 900


async def _noop(interaction: discord.Interaction) -> None: ...


def _command(name: str, admin: bool = False) -> app_commands.Command:
    return app_commands.Command(
        name=name,
        description=f"{name} things",
        callback=_noop,
        extras={"admin": True} if admin else {},
    )


COMMANDS = [_command("flip"), _command("sounds", admin=True), _command("add_sound"),
            _command("activate", admin=True)]


def test_split_listing() -> None:
    public, admin = split_listing(COMMANDS)  # type: ignore[arg-type]
    assert [c.name for c in public] == ["add_sound", "flip"]
    assert [c.name for c in admin] == ["activate", "sounds"]


def test_admin_group_marks_its_subcommands() -> None:
    group = app_commands.Group(name="board", description="b", extras={"admin": True})
    group.add_command(_command("wipe"))
    public, admin = split_listing([group, _command("flip")])
    assert [c.qualified_name for c in public] == ["flip"]
    assert [c.qualified_name for c in admin] == ["board wipe"]


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(ADMIN_ROLE_KEY, str(ADMIN_ROLE))
    yield database
    database.close()


class FakeTree:
    def get_commands(self, guild: object = None) -> list[app_commands.Command]:
        return COMMANDS


async def _panda(db: Database, user: FakeUser) -> list[discord.Embed]:
    bot = SimpleNamespace(db=db, tree=FakeTree())
    cog = Meta(bot)  # type: ignore[arg-type]
    interaction = FakeInteraction(bot, user=user)
    interaction.guild = None  # type: ignore[attr-defined]
    await cog.panda_help.callback(cog, interaction)  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert sent.ephemeral
    return sent.kwargs["embeds"]


async def test_admins_see_an_admin_section(db: Database) -> None:
    embeds = await _panda(db, FakeUser(roles=[FakeRole(ADMIN_ROLE)]))
    main, admin = embeds
    assert [f.name for f in main.fields] == ["/add_sound", "/flip"]
    assert admin.title == "Admin"
    assert [f.name for f in admin.fields] == ["/activate", "/sounds"]


async def test_everyone_else_sees_no_admin_commands(db: Database) -> None:
    [main] = await _panda(db, FakeUser(roles=[FakeRole(1)]))
    assert [f.name for f in main.fields] == ["/add_sound", "/flip"]
