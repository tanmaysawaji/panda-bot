"""commands/meta.py: /panda help lists groups or one group's commands; admin only for admins."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace

import discord
import pytest
from discord import app_commands

from panda.checks import ADMIN_ROLE_KEY, NOT_ADMIN
from panda.commands.meta import GROUP_NOT_FOUND, OVERVIEW, Meta, split_listing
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


def _group(name: str, *subs: str, admin: bool = False) -> app_commands.Group:
    group = app_commands.Group(
        name=name, description=f"{name} group", extras={"admin": True} if admin else {}
    )
    for sub in subs:
        group.add_command(_command(sub))
    return group


TREE = [
    _group("soundboard", "rename", "add"),
    _group("soundboard-admin", "list", "activate", admin=True),
    _group("random", "flip"),
    _command("ping"),
]


class FakeTree:
    def get_commands(self, guild: object = None) -> list[app_commands.Command | app_commands.Group]:
        return TREE


ADMIN_USER = FakeUser(roles=[FakeRole(ADMIN_ROLE)])
MEMBER_USER = FakeUser(roles=[FakeRole(1)])


def _cog(db: Database) -> Meta:
    bot = SimpleNamespace(db=db, tree=FakeTree())
    return Meta(bot)  # type: ignore[arg-type]


async def _help(db: Database, user: FakeUser, group: str | None = None) -> FakeInteraction:
    cog = _cog(db)
    interaction = FakeInteraction(cog.bot, user=user)
    interaction.guild = None  # type: ignore[attr-defined]
    await cog.panda_help.callback(cog, interaction, group)  # type: ignore[arg-type]
    return interaction


def _embed(interaction: FakeInteraction) -> discord.Embed:
    [sent] = interaction.response.sent
    assert sent.ephemeral
    return sent.kwargs["embed"]


async def test_overview_lists_groups_not_subcommands(db: Database) -> None:
    embed = _embed(await _help(db, MEMBER_USER))
    assert embed.description == OVERVIEW
    assert [(f.name, f.value) for f in embed.fields] == [
        ("/ping", "ping things"),
        ("/random", "random group"),
        ("/soundboard", "soundboard group"),
    ]


async def test_overview_shows_admin_groups_to_admins(db: Database) -> None:
    embed = _embed(await _help(db, ADMIN_USER))
    assert [f.name for f in embed.fields] == [
        "/ping", "/random", "/soundboard", "/soundboard-admin",
    ]


async def test_group_lists_its_commands(db: Database) -> None:
    embed = _embed(await _help(db, MEMBER_USER, "soundboard"))
    assert embed.title == "/soundboard"
    assert [(f.name, f.value) for f in embed.fields] == [
        ("/soundboard add", "add things"),
        ("/soundboard rename", "rename things"),
    ]


async def test_group_name_tolerates_a_slash_and_capitals(db: Database) -> None:
    assert _embed(await _help(db, MEMBER_USER, " /SoundBoard ")).title == "/soundboard"


async def test_admin_group_is_refused_to_members(db: Database) -> None:
    interaction = await _help(db, MEMBER_USER, "soundboard-admin")
    assert [(s.content, s.ephemeral) for s in interaction.response.sent] == [(NOT_ADMIN, True)]


async def test_admin_group_is_listed_for_admins(db: Database) -> None:
    embed = _embed(await _help(db, ADMIN_USER, "soundboard-admin"))
    assert [f.name for f in embed.fields] == [
        "/soundboard-admin activate", "/soundboard-admin list",
    ]


async def test_unknown_group(db: Database) -> None:
    for name in ("nope", "ping"):  # a plain command is not a group
        interaction = await _help(db, MEMBER_USER, name)
        assert [(s.content, s.ephemeral) for s in interaction.response.sent] == [
            (GROUP_NOT_FOUND, True)
        ]


async def test_group_choices_hide_admin_groups_from_members(db: Database) -> None:
    cog = _cog(db)
    member = FakeInteraction(cog.bot, user=MEMBER_USER)
    member.guild = None  # type: ignore[attr-defined]
    admin = FakeInteraction(cog.bot, user=ADMIN_USER)
    admin.guild = None  # type: ignore[attr-defined]
    assert [c.value for c in await cog._group_choices(member, "")] == ["random", "soundboard"]
    assert [c.value for c in await cog._group_choices(admin, "SOUND")] == [
        "soundboard", "soundboard-admin",
    ]
