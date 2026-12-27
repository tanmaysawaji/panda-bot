"""setup.py: find by stored ID, then by name, then create; IDs written back."""

from __future__ import annotations

import inspect
import logging
import time
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda.checks import ADMIN_ROLE_KEY, COMMANDS_CHANNEL_KEY
from panda.db import Database
from panda.setup import (
    ADMIN_LOG_CHANNEL_KEY,
    BOARD_CHANNEL_KEY,
    CATEGORY_KEY,
    COUNTING_CHANNEL_KEY,
    STATS_CHANNEL_KEY,
    STOCK_CHANNEL_KEY,
    BLACKJACK_CHANNEL_KEY,
    CATEGORY_KEY,
    board_overwrites,
    ensure_blackjack_channel,
    GAMER_ROLE_KEY,
    GENERAL_CHANNEL_KEY,
    EVENT_SIGN_CHANNEL_KEY,
    MODMAIL_CHANNEL_KEY,
    MUSIC_CHANNEL_KEY,
    NEWS_CHANNEL_KEY,
    VALORANT_CHANNEL_KEY,
    Server,
    ensure_server,
    find_existing,
    stats_overwrites,
)
from tests.interaction_fakes import forbidden


@dataclass(eq=False)
class Obj:
    id: int
    name: str
    category_id: int | None = None
    public: bool = False
    overwrites: dict[Any, Any] = field(default_factory=dict)
    edits: list[dict[str, Any]] = field(default_factory=list)
    fail_edit: bool = False
    position: int = 0
    moves: list[Any] = field(default_factory=list)
    fail_move: bool = False
    # Whether Panda may send here; only Panda's own right is ever asked about.
    can_post: bool = True
    permission_sets: list[tuple[Any, Any]] = field(default_factory=list)

    def permissions_for(self, _role: Any) -> discord.Permissions:
        return discord.Permissions(view_channel=self.public, send_messages=self.can_post)

    async def edit(self, **kwargs: Any) -> None:
        if self.fail_edit:
            raise forbidden()
        self.edits.append(kwargs)

    async def move(self, *, after: Any, reason: str) -> None:
        if self.fail_move:
            raise forbidden()
        self.moves.append(after)

    def overwrites_for(self, target: Any) -> discord.PermissionOverwrite:
        return self.overwrites.get(target, discord.PermissionOverwrite())

    async def set_permissions(self, target: Any, *, overwrite: Any, reason: str) -> None:
        if self.fail_edit:
            raise forbidden()
        self.permission_sets.append((target, overwrite))
        self.can_post = True


def test_find_prefers_the_stored_id_over_the_name() -> None:
    renamed = Obj(1, "sounds")
    same_name = Obj(2, "panda")
    assert find_existing([same_name, renamed], 1, "panda") is renamed


def test_find_falls_back_to_the_name_case_insensitively() -> None:
    category = Obj(2, "PANDA")
    assert find_existing([Obj(1, "other"), category], 99, "Panda") is category
    assert find_existing([Obj(1, "other"), category], None, "Panda") is category


def test_find_returns_none_so_the_caller_creates() -> None:
    assert find_existing([Obj(1, "other")], 99, "panda") is None
    assert find_existing([], None, "panda") is None


@dataclass
class FakeGuild:
    categories: list[Obj] = field(default_factory=list)
    text_channels: list[Obj] = field(default_factory=list)
    voice_channels: list[Obj] = field(default_factory=list)
    members: list[Any] = field(default_factory=list)
    stage_channels: list[Obj] = field(default_factory=list)
    scheduled_events: list[Any] = field(default_factory=list)
    fail_move: bool = False
    roles: list[Obj] = field(default_factory=list)
    created: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    fail: set[str] = field(default_factory=set)
    next_id: int = 100
    unavailable: bool = False
    id: int = 1
    default_role: Obj = field(default_factory=lambda: Obj(1, "@everyone"))
    me: Obj = field(default_factory=lambda: Obj(2, "Panda"))

    def get_role(self, role_id: int) -> Obj | None:
        return next((r for r in self.roles if r.id == role_id), None)

    def get_channel(self, channel_id: int) -> Obj | None:
        return next((c for c in self.voice_channels if c.id == channel_id), None)

    def _make(self, kind: str, name: str, **kwargs: Any) -> Obj:
        if kind in self.fail:
            raise forbidden()
        self.next_id += 1
        self.created.append((kind, name, kwargs))
        category = kwargs.get("category")
        return Obj(
            self.next_id,
            name,
            category.id if category is not None else None,
            position=kwargs.get("position", 0),
            fail_move=self.fail_move,
        )

    # Each create binds its arguments against discord.py's real signature, so a
    # misspelled or unsupported keyword fails here as it would against Discord.
    async def create_category(self, *args: Any, **kwargs: Any) -> Obj:
        bound = _bind(discord.Guild.create_category, args, kwargs)
        return self._make("category", bound.pop("name"), **bound)

    async def create_text_channel(self, *args: Any, **kwargs: Any) -> Obj:
        bound = _bind(discord.Guild.create_text_channel, args, kwargs)
        return self._make("text", bound.pop("name"), **bound)

    async def create_voice_channel(self, *args: Any, **kwargs: Any) -> Obj:
        bound = _bind(discord.Guild.create_voice_channel, args, kwargs)
        return self._make("voice", bound.pop("name"), **bound)

    async def create_role(self, *args: Any, **kwargs: Any) -> Obj:
        bound = _bind(discord.Guild.create_role, args, kwargs)
        return self._make("role", bound.pop("name"), **bound)


def _bind(method: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> dict[str, Any]:
    arguments = inspect.signature(method).bind(None, *args, **kwargs).arguments
    arguments.pop("self")
    return dict(arguments)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


async def test_fresh_server_creates_everything(db: Database) -> None:
    guild = FakeGuild()
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    kinds = [(kind, name) for kind, name, _ in guild.created]
    assert kinds == [
        ("category", "Panda"),
        ("text", "panda"),
        ("text", "panda-soundboard"),
        ("text", "panda-valorant"),
        ("text", "panda-music"),
        ("text", "stock-market"),
        ("role", "panda-admin"),
        ("text", "panda-admin-log"),
        ("text", "panda-modmail"),
        ("voice", "Members: 0"),
        ("voice", "\U0001f4c5 No events"),
        ("text", "counting"),
        ("text", "panda-news"),
    ]
    _, _, commands_kwargs = guild.created[1]
    assert commands_kwargs["category"] is server.category
    # No overwrites: the channel syncs to its category.
    assert "overwrites" not in commands_kwargs

    _, _, board_kwargs = guild.created[2]
    assert board_kwargs["category"] is server.category
    everyone = board_kwargs["overwrites"][guild.default_role]
    assert everyone.send_messages is False
    assert everyone.add_reactions is False
    assert everyone.create_public_threads is False
    assert everyone.create_private_threads is False
    assert everyone.send_messages_in_threads is False
    assert everyone.view_channel is True
    assert everyone.read_message_history is True
    panda = board_kwargs["overwrites"][guild.me]
    assert (panda.view_channel, panda.send_messages, panda.embed_links, panda.read_message_history) == (
        True, True, True, True,
    )

    # The Valorant channel is read-only exactly like the board.
    _, _, valorant_kwargs = guild.created[3]
    assert valorant_kwargs["category"] is server.category
    assert valorant_kwargs["overwrites"] == board_kwargs["overwrites"]

    # #panda-music has no overwrites either: it syncs to the category.
    _, _, music_kwargs = guild.created[4]
    assert music_kwargs["category"] is server.category
    assert "overwrites" not in music_kwargs

    # #stock-market is read-only exactly like the board.
    _, _, stock_kwargs = guild.created[5]
    assert stock_kwargs["category"] is server.category
    assert stock_kwargs["overwrites"] == board_kwargs["overwrites"]
    assert db.get_setting(STOCK_CHANNEL_KEY) == str(server.stock_channel.id)  # type: ignore[union-attr]

    _, _, role_kwargs = guild.created[6]
    assert role_kwargs["permissions"] == discord.Permissions.none()
    assert role_kwargs["mentionable"] is False
    assert role_kwargs["hoist"] is False

    # Hidden from everyone, readable by panda-admin, postable by Panda alone.
    _, _, log_kwargs = guild.created[7]
    assert log_kwargs["category"] is server.category
    log_overwrites = log_kwargs["overwrites"]
    assert list(log_overwrites) == [guild.default_role, guild.me, server.admin_role]
    assert log_overwrites[guild.default_role] == discord.PermissionOverwrite(view_channel=False)
    assert log_overwrites[server.admin_role] == discord.PermissionOverwrite(
        view_channel=True, read_message_history=True, send_messages=False
    )
    assert log_overwrites[guild.me] == discord.PermissionOverwrite(
        view_channel=True, send_messages=True, embed_links=True, read_message_history=True
    )
    assert db.get_setting(ADMIN_LOG_CHANNEL_KEY) == str(server.admin_log_channel.id)  # type: ignore[union-attr]

    # Hidden from everyone; panda-admins read, write and run commands; Panda posts.
    _, _, mail_kwargs = guild.created[8]
    assert mail_kwargs["category"] is server.category
    mail_overwrites = mail_kwargs["overwrites"]
    assert list(mail_overwrites) == [guild.default_role, guild.me, server.admin_role]
    assert mail_overwrites[guild.default_role] == discord.PermissionOverwrite(view_channel=False)
    assert mail_overwrites[server.admin_role] == discord.PermissionOverwrite(
        view_channel=True,
        read_message_history=True,
        send_messages=True,
        use_application_commands=True,
    )
    assert mail_overwrites[guild.me] == discord.PermissionOverwrite(
        view_channel=True, send_messages=True, embed_links=True, read_message_history=True
    )
    assert db.get_setting(MODMAIL_CHANNEL_KEY) == str(server.modmail_channel.id)  # type: ignore[union-attr]

    assert db.get_setting(CATEGORY_KEY) == str(server.category.id)  # type: ignore[union-attr]
    assert db.get_setting(COMMANDS_CHANNEL_KEY) == str(server.commands_channel.id)  # type: ignore[union-attr]
    assert db.get_setting(BOARD_CHANNEL_KEY) == str(server.board_channel.id)  # type: ignore[union-attr]
    assert db.get_setting(VALORANT_CHANNEL_KEY) == str(server.valorant_channel.id)  # type: ignore[union-attr]
    assert db.get_setting(MUSIC_CHANNEL_KEY) == str(server.music_channel.id)  # type: ignore[union-attr]
    assert db.get_setting(ADMIN_ROLE_KEY) == str(server.admin_role.id)  # type: ignore[union-attr]

    # #panda-news syncs to the category, so people can chat there.
    _, _, news_kwargs = guild.created[11]
    assert news_kwargs["category"] is server.category
    assert "overwrites" not in news_kwargs
    assert db.get_setting(NEWS_CHANNEL_KEY) == str(server.news_channel.id)  # type: ignore[union-attr]


async def test_second_run_creates_nothing(db: Database) -> None:
    guild = FakeGuild()
    first = await ensure_server(guild, db)  # type: ignore[arg-type]
    guild.categories = [first.category]  # type: ignore[list-item]
    guild.text_channels = [  # type: ignore[list-item]
        first.commands_channel,
        first.board_channel,
        first.valorant_channel,
        first.music_channel,
        first.stock_channel,
        first.admin_log_channel,
        first.modmail_channel,
        first.counting_channel,
        first.news_channel,
    ]
    guild.voice_channels = [first.stats_channel, first.event_sign_channel]  # type: ignore[list-item]
    guild.roles = [first.admin_role]  # type: ignore[list-item]
    guild.created.clear()
    second = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert guild.created == []
    assert second == first


async def test_existing_objects_found_by_name_are_adopted(db: Database) -> None:
    role = Obj(900, "panda-admin")
    # Outside the category, on purpose: it must be left where it is.
    commands_channel = Obj(800, "panda", category_id=None)
    guild = FakeGuild(
        categories=[Obj(700, "Panda")],
        text_channels=[
            commands_channel,
            Obj(801, "panda-soundboard", 700),
            Obj(802, "panda-valorant", 700),
            Obj(803, "Panda-Music", 700),
            Obj(804, "Panda-Admin-Log", 700),
            Obj(805, "Panda-Modmail", 700),
            Obj(807, "Counting", 700),
            Obj(809, "Panda-News", 700),
            Obj(810, "Stock-Market", 700),
        ],
        voice_channels=[Obj(806, "Members: 12"), Obj(808, "\U0001f4c5 2 days: Old")],
        roles=[Obj(1, "@everyone"), role],
    )
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert guild.created == []
    assert server.commands_channel is commands_channel
    assert server.music_channel.id == 803  # type: ignore[union-attr]
    assert db.get_setting(MUSIC_CHANNEL_KEY) == "803"
    assert server.admin_log_channel.id == 804  # type: ignore[union-attr]
    assert db.get_setting(ADMIN_LOG_CHANNEL_KEY) == "804"
    assert server.modmail_channel.id == 805  # type: ignore[union-attr]
    assert db.get_setting(MODMAIL_CHANNEL_KEY) == "805"
    assert server.counting_channel.id == 807  # type: ignore[union-attr]
    assert db.get_setting(COUNTING_CHANNEL_KEY) == "807"
    assert db.get_setting(NEWS_CHANNEL_KEY) == "809"
    assert db.get_setting(STOCK_CHANNEL_KEY) == "810"
    assert db.get_setting(ADMIN_ROLE_KEY) == "900"
    assert db.get_setting(COMMANDS_CHANNEL_KEY) == "800"


async def test_renamed_objects_are_found_by_stored_id(db: Database) -> None:
    db.set_setting(BOARD_CHANNEL_KEY, "801")
    db.set_setting(VALORANT_CHANNEL_KEY, "802")
    db.set_setting(MUSIC_CHANNEL_KEY, "803")
    db.set_setting(ADMIN_ROLE_KEY, "900")
    db.set_setting(ADMIN_LOG_CHANNEL_KEY, "804")
    db.set_setting(MODMAIL_CHANNEL_KEY, "805")
    db.set_setting(COUNTING_CHANNEL_KEY, "807")
    db.set_setting(NEWS_CHANNEL_KEY, "809")
    db.set_setting(STOCK_CHANNEL_KEY, "810")
    guild = FakeGuild(
        categories=[Obj(700, "Panda")],
        text_channels=[
            Obj(800, "panda", 700),
            Obj(801, "sounds", 700),
            Obj(802, "games", 700),
            Obj(803, "tunes", 700),
            Obj(804, "audit", 700),
            Obj(805, "inbox", 700),
            Obj(807, "numbers", 700),
            Obj(809, "headlines", 700),
            Obj(810, "exchange", 700),
        ],
        voice_channels=[Obj(806, "counter"), Obj(808, "what's on")],
        roles=[Obj(900, "board people")],
    )
    db.set_setting(STATS_CHANNEL_KEY, "806")
    db.set_setting(EVENT_SIGN_CHANNEL_KEY, "808")
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert guild.created == []
    assert server.board_channel.id == 801  # type: ignore[union-attr]
    assert server.valorant_channel.id == 802  # type: ignore[union-attr]
    assert server.music_channel.id == 803  # type: ignore[union-attr]
    assert server.admin_role.id == 900  # type: ignore[union-attr]
    assert server.admin_log_channel.id == 804  # type: ignore[union-attr]
    assert server.modmail_channel.id == 805  # type: ignore[union-attr]
    assert server.counting_channel.id == 807  # type: ignore[union-attr]
    assert server.news_channel.id == 809  # type: ignore[union-attr]


async def test_a_same_named_channel_in_the_category_wins(db: Database) -> None:
    guild = FakeGuild(
        categories=[Obj(700, "Panda")],
        text_channels=[Obj(10, "panda", None), Obj(11, "panda", 700)],
    )
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.commands_channel.id == 11  # type: ignore[union-attr]


async def test_deleted_objects_are_recreated(db: Database) -> None:
    db.set_setting(BOARD_CHANNEL_KEY, "801")
    guild = FakeGuild(categories=[Obj(700, "Panda")], text_channels=[Obj(800, "panda", 700)])
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert ("text", "panda-valorant") in [(k, n) for k, n, _ in guild.created]
    assert ("text", "panda-soundboard") in [(k, n) for k, n, _ in guild.created]
    assert db.get_setting(BOARD_CHANNEL_KEY) == str(server.board_channel.id)  # type: ignore[union-attr]


async def test_failures_are_logged_and_setup_carries_on(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = FakeGuild(fail={"category", "role"})
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.category is None and server.admin_role is None
    # The channels are still made, at the top level.
    assert [n for _, n, _ in guild.created] == [
        "panda",
        "panda-soundboard",
        "panda-valorant",
        "panda-music",
        "stock-market",
        "panda-admin-log",
        "panda-modmail",
        "Members: 0",
        "\U0001f4c5 No events",
        "counting",
        "panda-news",
    ]
    assert server.commands_channel is not None
    assert db.get_setting(CATEGORY_KEY) is None
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("Panda category" in e for e in errors)
    assert any("panda-admin role" in e for e in errors)


async def test_a_music_channel_that_cannot_be_created_is_logged_and_left_none(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    class Guild(FakeGuild):
        async def create_text_channel(self, *args: Any, **kwargs: Any) -> Obj:
            if args[0] == "panda-music" or kwargs.get("name") == "panda-music":
                raise forbidden()
            return await super().create_text_channel(*args, **kwargs)

    server = await ensure_server(Guild(), db)  # type: ignore[arg-type]
    assert server.music_channel is None
    assert server.commands_channel is not None and server.admin_role is not None
    assert db.get_setting(MUSIC_CHANNEL_KEY) is None
    assert any("#panda-music" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")


def test_fake_guild_rejects_a_wrong_keyword() -> None:
    with pytest.raises(TypeError):
        _bind(discord.Guild.create_role, (), {"name": "x", "mentionible": False})


async def test_unavailable_placeholder_guild_is_left_alone(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    # What discord.py hands out when GUILD_CREATE misses the ready timeout.
    state = discord.Client(intents=discord.Intents(guilds=True))._connection
    state.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    guild = state._add_guild_from_data({"id": 1234, "unavailable": True})  # type: ignore[arg-type]
    assert guild.unavailable and guild.me is None and guild.default_role is None
    db.set_setting(CATEGORY_KEY, "700")

    server = await ensure_server(guild, db)

    assert server == Server()
    assert db.get_setting(CATEGORY_KEY) == "700"
    assert db.get_setting(COMMANDS_CHANNEL_KEY) is None
    assert any("unavailable" in r.getMessage() for r in caplog.records)


async def test_general_and_gamer_are_found_by_name_never_created(db: Database) -> None:
    general, gamer = Obj(300, "General", 700), Obj(301, "Gamer")
    guild = FakeGuild(
        categories=[Obj(700, "Panda")], text_channels=[general], roles=[Obj(1, "@everyone"), gamer]
    )
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.general_channel is general and server.gamer_role is gamer
    assert db.get_setting(GENERAL_CHANNEL_KEY) == "300"
    assert db.get_setting(GAMER_ROLE_KEY) == "301"
    assert ("text", "general") not in [(k, n) for k, n, _ in guild.created]
    assert ("role", "Gamer") not in [(k, n) for k, n, _ in guild.created]


async def test_general_and_gamer_are_found_by_stored_id_after_a_rename(db: Database) -> None:
    db.set_setting(GENERAL_CHANNEL_KEY, "300")
    db.set_setting(GAMER_ROLE_KEY, "301")
    guild = FakeGuild(
        text_channels=[Obj(299, "general"), Obj(300, "lobby")],
        roles=[Obj(298, "Gamer"), Obj(301, "players")],
    )
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.general_channel.id == 300  # type: ignore[union-attr]
    assert server.gamer_role.id == 301  # type: ignore[union-attr]


async def test_missing_general_and_gamer_are_logged_once_and_not_created(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = FakeGuild()
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.general_channel is None and server.gamer_role is None
    assert db.get_setting(GENERAL_CHANNEL_KEY) is None
    assert db.get_setting(GAMER_ROLE_KEY) is None
    assert ("text", "general") not in [(k, n) for k, n, _ in guild.created]
    assert ("role", "Gamer") not in [(k, n) for k, n, _ in guild.created]
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert sum("#general" in e for e in errors) == 1
    assert sum("Gamer role" in e for e in errors) == 1


async def test_the_admin_log_without_a_known_role_has_only_everyone_and_panda(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = FakeGuild(fail={"role"})
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.admin_role is None and server.admin_log_channel is not None
    [(_, _, kwargs)] = [c for c in guild.created if c[1] == "panda-admin-log"]
    assert list(kwargs["overwrites"]) == [guild.default_role, guild.me]
    assert kwargs["overwrites"][guild.default_role].view_channel is False
    warnings = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
    assert any("panda-admin-log" in w for w in warnings)


def _private_admin_log(role: Obj, guild_default: Obj) -> Obj:
    channel = Obj(804, "panda-admin-log", 700)
    channel.overwrites = {guild_default: object(), role: object()}
    return channel


async def test_a_private_found_admin_log_is_left_alone(db: Database) -> None:
    role = Obj(900, "panda-admin")
    guild = FakeGuild(categories=[Obj(700, "Panda")], roles=[Obj(1, "@everyone"), role])
    channel = _private_admin_log(role, guild.default_role)
    guild.text_channels = [channel]
    await ensure_server(guild, db)  # type: ignore[arg-type]
    assert channel.edits == []


async def test_a_public_found_admin_log_is_made_private(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    role = Obj(900, "panda-admin")
    guild = FakeGuild(categories=[Obj(700, "Panda")], roles=[Obj(1, "@everyone"), role])
    channel = _private_admin_log(role, guild.default_role)
    channel.public = True
    guild.text_channels = [channel]
    await ensure_server(guild, db)  # type: ignore[arg-type]
    (edit,) = channel.edits
    assert edit["overwrites"][guild.default_role].view_channel is False
    assert edit["overwrites"][role].view_channel is True
    assert any("fixed #panda-admin-log" in r.getMessage() for r in caplog.records)


async def test_a_found_admin_log_without_a_role_overwrite_gets_one(db: Database) -> None:
    role = Obj(900, "panda-admin")
    guild = FakeGuild(categories=[Obj(700, "Panda")], roles=[Obj(1, "@everyone"), role])
    channel = Obj(804, "panda-admin-log", 700)
    channel.overwrites = {guild.default_role: object()}
    guild.text_channels = [channel]
    await ensure_server(guild, db)  # type: ignore[arg-type]
    (edit,) = channel.edits
    assert role in edit["overwrites"]


async def test_a_failed_admin_log_repair_is_logged_not_raised(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = FakeGuild(categories=[Obj(700, "Panda")], roles=[Obj(1, "@everyone")])
    channel = Obj(804, "panda-admin-log", 700, public=True, fail_edit=True)
    guild.text_channels = [channel]
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.admin_log_channel is channel
    assert any(
        r.levelname == "ERROR" and "could not fix" in r.getMessage() for r in caplog.records
    )


async def test_the_unknown_role_warning_appears_only_when_the_channel_is_built(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = FakeGuild(fail={"role"}, categories=[Obj(700, "Panda")])
    channel = Obj(804, "panda-admin-log", 700)
    guild.text_channels = [channel]
    await ensure_server(guild, db)  # type: ignore[arg-type]
    assert not any("panda-admin-log" in r.getMessage() and r.levelname == "WARNING" for r in caplog.records)


async def test_modmail_without_a_known_role_has_only_everyone_and_panda(db: Database) -> None:
    guild = FakeGuild(fail={"role"})
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.modmail_channel is not None
    [(_, name, kwargs)] = [c for c in guild.created if c[1] == "panda-modmail"]
    assert name == "panda-modmail"
    assert list(kwargs["overwrites"]) == [guild.default_role, guild.me]
    assert kwargs["overwrites"][guild.default_role].view_channel is False


def _modmail_guild(role: Obj, channel: Obj) -> FakeGuild:
    channel.overwrites = {Obj(1, "@everyone"): object(), role: object()}
    return FakeGuild(
        categories=[Obj(700, "Panda")],
        roles=[Obj(1, "@everyone"), role],
        text_channels=[channel],
    )


async def test_a_private_found_modmail_is_left_alone(db: Database) -> None:
    role = Obj(900, "panda-admin")
    channel = Obj(805, "panda-modmail", 700)
    await ensure_server(_modmail_guild(role, channel), db)  # type: ignore[arg-type]
    assert channel.edits == []


async def test_a_public_found_modmail_is_made_private_and_usable_by_admins(
    db: Database,
) -> None:
    role = Obj(900, "panda-admin")
    channel = Obj(805, "panda-modmail", 700, public=True)
    guild = _modmail_guild(role, channel)
    await ensure_server(guild, db)  # type: ignore[arg-type]
    (edit,) = channel.edits
    assert edit["overwrites"][guild.default_role].view_channel is False
    assert edit["overwrites"][role].send_messages is True
    assert edit["overwrites"][role].use_application_commands is True


async def test_a_found_modmail_without_a_role_overwrite_gets_one(db: Database) -> None:
    role = Obj(900, "panda-admin")
    channel = Obj(805, "panda-modmail", 700)
    guild = FakeGuild(categories=[Obj(700, "Panda")], roles=[Obj(1, "@everyone"), role])
    channel.overwrites = {guild.default_role: object()}
    guild.text_channels = [channel]
    await ensure_server(guild, db)  # type: ignore[arg-type]
    (edit,) = channel.edits
    assert role in edit["overwrites"]


def _private_fake(overwrites: dict, *, everyone_can_view: bool = False) -> Any:
    everyone = discord.Object(id=1)
    guild = SimpleNamespace(default_role=everyone, me=discord.Object(id=2))
    channel = SimpleNamespace(
        overwrites=overwrites,
        permissions_for=lambda role: SimpleNamespace(
            view_channel=everyone_can_view and role is everyone
        ),
    )
    return channel, guild, everyone


def test_a_private_channel_open_to_another_role_counts_as_opened() -> None:
    from panda.setup import opened_to_others

    admin = discord.Object(id=3)
    gamer = discord.Object(id=4)
    allow = discord.PermissionOverwrite(view_channel=True)
    deny = discord.PermissionOverwrite(view_channel=False)

    channel, guild, everyone = _private_fake({})
    channel.overwrites.update({everyone: deny, admin: allow})
    assert not opened_to_others(channel, guild, admin)
    channel.overwrites[guild.me] = allow
    assert not opened_to_others(channel, guild, admin)
    channel.overwrites[gamer] = allow  # every member has Gamer
    assert opened_to_others(channel, guild, admin)
    channel.overwrites[gamer] = deny
    assert not opened_to_others(channel, guild, admin)
    channel.overwrites[discord.Object(id=99)] = allow  # one member let in
    assert opened_to_others(channel, guild, admin)


def test_a_private_channel_everyone_can_view_counts_as_opened() -> None:
    from panda.setup import opened_to_others

    channel, guild, _ = _private_fake({}, everyone_can_view=True)
    assert opened_to_others(channel, guild, None)


def _guild_with_people() -> FakeGuild:
    guild = FakeGuild()
    guild.members = [SimpleNamespace(bot=False)] * 3 + [SimpleNamespace(bot=True)] * 2
    return guild


async def test_the_stats_channel_is_created_at_the_top_outside_any_category(
    db: Database,
) -> None:
    guild = _guild_with_people()
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    [(kind, name, kwargs)] = [c for c in guild.created if c[1].startswith("Members:")]
    assert (kind, name) == ("voice", "Members: 3")
    assert kwargs["position"] == 0
    assert "category" not in kwargs
    assert kwargs["overwrites"] == {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=True, connect=False, send_messages=False
        ),
        guild.me: discord.PermissionOverwrite(
            view_channel=True, manage_channels=True, connect=True
        ),
    }
    assert db.get_setting(STATS_CHANNEL_KEY) == str(server.stats_channel.id)  # type: ignore[union-attr]


async def test_the_stats_channel_is_found_by_stored_id(db: Database) -> None:
    guild = _guild_with_people()
    channel = Obj(77, "Renamed by someone")
    guild.voice_channels = [Obj(78, "Members: 80"), channel]
    db.set_setting(STATS_CHANNEL_KEY, "77")
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.stats_channel is channel
    assert not [c for c in guild.created if c[1].startswith("Members:")]


async def test_a_renamed_stats_channel_is_found_by_its_prefix(db: Database) -> None:
    guild = _guild_with_people()
    channel = Obj(78, "Members: 80")
    guild.voice_channels = [Obj(5, "General"), channel]
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.stats_channel is channel
    assert db.get_setting(STATS_CHANNEL_KEY) == "78"
    assert not [c for c in guild.created if c[1].startswith("Members:")]


async def test_other_voice_channels_are_not_taken_for_the_stats_channel(db: Database) -> None:
    guild = _guild_with_people()
    guild.voice_channels = [Obj(5, "General"), Obj(6, "Team Members")]
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.stats_channel is not None
    assert server.stats_channel.id not in (5, 6)
    assert [c[:2] for c in guild.created if c[0] == "voice"] == [
        ("voice", "Members: 3"),
        ("voice", "\U0001f4c5 No events"),
    ]


async def test_a_stats_channel_that_cannot_be_created_is_logged_and_left_none(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = _guild_with_people()
    guild.fail = {"voice"}
    with caplog.at_level(logging.ERROR, logger="panda.setup"):
        server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.stats_channel is None
    assert server.modmail_channel is not None
    assert db.get_setting(STATS_CHANNEL_KEY) is None
    assert "could not create the Members: channel" in caplog.text


async def test_counting_is_created_in_the_category_synced_to_it(db: Database) -> None:
    guild = FakeGuild()
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    [(_, name, kwargs)] = [c for c in guild.created if c[1] == "counting"]
    assert name == "counting"
    assert kwargs["category"] is server.category
    assert "overwrites" not in kwargs
    assert db.get_setting(COUNTING_CHANNEL_KEY) == str(server.counting_channel.id)  # type: ignore[union-attr]


async def test_a_channel_that_only_starts_with_counting_is_not_taken_for_it(
    db: Database,
) -> None:
    guild = FakeGuild(
        categories=[Obj(700, "Panda")],
        text_channels=[Obj(20, "counter-strike", 700), Obj(21, "counting-room", 700)],
    )
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.counting_channel is not None
    assert server.counting_channel.id not in (20, 21)
    assert ("text", "counting") in [(k, n) for k, n, _ in guild.created]



@pytest.mark.parametrize("name", ["panda-soundboard", "panda-valorant", "stock-market"])
async def test_a_found_read_only_channel_gives_panda_back_its_right_to_post(
    db: Database, name: str, caplog: pytest.LogCaptureFixture
) -> None:
    # Discord drops a member's overwrites when they leave: a Panda invited back
    # finds its own channels refusing it.
    guild = FakeGuild()
    channel = Obj(50, name, can_post=False)
    guild.text_channels.append(channel)
    await ensure_server(guild, db)  # type: ignore[arg-type]
    assert channel.permission_sets == [
        (guild.me, discord.PermissionOverwrite(
            view_channel=True, send_messages=True, embed_links=True, read_message_history=True
        ))
    ]
    assert any("gave Panda back" in r.getMessage() for r in caplog.records)


async def test_a_channel_panda_can_post_in_is_left_alone(db: Database) -> None:
    guild = FakeGuild()
    channel = Obj(50, "panda-valorant")
    guild.text_channels.append(channel)
    await ensure_server(guild, db)  # type: ignore[arg-type]
    assert channel.permission_sets == []


async def test_a_failed_repair_is_logged_and_setup_carries_on(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = FakeGuild()
    channel = Obj(50, "panda-valorant", can_post=False, fail_edit=True)
    guild.text_channels.append(channel)
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.valorant_channel is channel
    assert any("couldn't fix it" in r.getMessage() for r in caplog.records)


def _event(name: str, in_seconds: float, channel_id: int | None = None) -> Any:
    start = datetime.fromtimestamp(time.time() + in_seconds, UTC)
    return SimpleNamespace(
        id=1,
        name=name,
        start_time=start,
        status=discord.EventStatus.scheduled,
        channel_id=channel_id,
    )


def _sign_creations(guild: FakeGuild) -> list[dict[str, Any]]:
    return [kwargs for _, name, kwargs in guild.created if name.startswith("\U0001f4c5")]


async def test_the_event_sign_is_created_under_the_stats_channel(db: Database) -> None:
    guild = FakeGuild(voice_channels=[Obj(50, "Members: 4", position=3)])
    guild.scheduled_events = [
        _event("Valorant night", 2 * 86400),
        # In a channel nobody is known to see, so its name stays off the sign.
        _event("Secret", 86400, channel_id=999),
    ]
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    [(kind, name, kwargs)] = [c for c in guild.created if c[0] == "voice"]
    assert (kind, name) == ("voice", "\U0001f4c5 2 days: Valorant night")
    assert kwargs["position"] == 3
    assert "category" not in kwargs
    assert kwargs["overwrites"] == stats_overwrites(guild)  # type: ignore[arg-type]
    sign = server.event_sign_channel
    assert sign is not None
    assert db.get_setting(EVENT_SIGN_CHANNEL_KEY) == str(sign.id)
    # Nothing else is on that position, so creating it there was enough.
    assert sign.moves == []  # type: ignore[attr-defined]


@pytest.mark.parametrize("kind", ["voice_channels", "stage_channels"])
async def test_the_event_sign_is_moved_past_a_newer_channel_on_the_same_position(
    db: Database, kind: str
) -> None:
    stats = Obj(50, "Members: 4")
    guild = FakeGuild(voice_channels=[stats])
    getattr(guild, kind).append(Obj(60, "server-hub"))
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.event_sign_channel.moves == [stats]  # type: ignore[union-attr]


async def test_channels_that_cannot_come_between_need_no_move(db: Database) -> None:
    guild = FakeGuild(
        voice_channels=[
            Obj(10, "older, same position"),
            Obj(50, "Members: 4"),
            Obj(60, "newer, further down", position=1),
            Obj(61, "newer, in a category", category_id=700),
        ]
    )
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.event_sign_channel.moves == []  # type: ignore[union-attr]


async def test_a_stats_channel_moved_into_a_category_does_not_place_the_sign(
    db: Database,
) -> None:
    db.set_setting(STATS_CHANNEL_KEY, "50")
    guild = FakeGuild(
        voice_channels=[Obj(50, "Members: 4", category_id=700, position=5), Obj(60, "x", position=5)]
    )
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    [kwargs] = _sign_creations(guild)
    assert kwargs["position"] == 0
    assert server.event_sign_channel.moves == []  # type: ignore[union-attr]


async def test_a_sign_that_cannot_be_placed_is_logged_and_kept(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = FakeGuild(
        voice_channels=[Obj(50, "Members: 4"), Obj(60, "server-hub")], fail_move=True
    )
    with caplog.at_level(logging.ERROR, logger="panda.setup"):
        server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.event_sign_channel is not None
    assert server.counting_channel is not None
    assert "could not place the event sign" in caplog.text


async def test_the_event_sign_is_found_by_stored_id(db: Database) -> None:
    sign = Obj(77, "Renamed by someone", category_id=700)
    guild = FakeGuild(voice_channels=[Obj(78, "\U0001f4c5 No events"), sign])
    db.set_setting(EVENT_SIGN_CHANNEL_KEY, "77")
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.event_sign_channel is sign
    assert _sign_creations(guild) == []


async def test_the_event_sign_is_found_by_its_prefix_outside_categories(db: Database) -> None:
    sign = Obj(78, "\U0001f4c5 5 hours: Movie")
    guild = FakeGuild(voice_channels=[Obj(5, "\U0001f4c5 game night", category_id=700), sign])
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.event_sign_channel is sign
    assert db.get_setting(EVENT_SIGN_CHANNEL_KEY) == "78"
    assert _sign_creations(guild) == []


async def test_a_categorised_calendar_channel_is_not_taken_for_the_sign(db: Database) -> None:
    guild = FakeGuild(voice_channels=[Obj(5, "\U0001f4c5 game night", category_id=700)])
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.event_sign_channel is not None
    assert server.event_sign_channel.id != 5
    assert len(_sign_creations(guild)) == 1


async def test_an_event_sign_that_cannot_be_created_is_logged_and_left_none(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = FakeGuild(fail={"voice"})
    with caplog.at_level(logging.ERROR, logger="panda.setup"):
        server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.event_sign_channel is None
    assert server.counting_channel is not None
    assert db.get_setting(EVENT_SIGN_CHANNEL_KEY) is None
    assert "could not create the event sign channel" in caplog.text


@pytest.mark.parametrize("key", [STATS_CHANNEL_KEY, EVENT_SIGN_CHANNEL_KEY])
async def test_a_sign_panda_may_not_connect_to_is_opened_to_it(db: Database, key: str) -> None:
    guild = _guild_with_people()
    old = discord.PermissionOverwrite(view_channel=True, manage_channels=True)
    channel = Obj(77, "Sign", overwrites={guild.me: old})
    guild.voice_channels = [channel]
    db.set_setting(key, "77")
    await ensure_server(guild, db)  # type: ignore[arg-type]
    [(target, overwrite)] = channel.permission_sets
    assert target is guild.me
    assert overwrite == discord.PermissionOverwrite(
        view_channel=True, manage_channels=True, connect=True
    )


@pytest.mark.parametrize("key", [STATS_CHANNEL_KEY, EVENT_SIGN_CHANNEL_KEY])
async def test_a_sign_panda_may_connect_to_is_left_alone(db: Database, key: str) -> None:
    guild = _guild_with_people()
    ours = discord.PermissionOverwrite(connect=True)
    channel = Obj(77, "Sign", overwrites={guild.me: ours})
    guild.voice_channels = [channel]
    db.set_setting(key, "77")
    await ensure_server(guild, db)  # type: ignore[arg-type]
    assert channel.permission_sets == []


async def test_a_sign_discord_will_not_open_is_logged_and_kept(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild = _guild_with_people()
    channel = Obj(77, "Sign", fail_edit=True)
    guild.voice_channels = [channel]
    db.set_setting(EVENT_SIGN_CHANNEL_KEY, "77")
    server = await ensure_server(guild, db)  # type: ignore[arg-type]
    assert server.event_sign_channel is channel
    assert "until an admin gives it Connect" in caplog.text


def test_panda_may_connect_to_the_signs_since_renaming_needs_it() -> None:
    guild = FakeGuild()
    assert stats_overwrites(guild)[guild.me].connect is True  # type: ignore[arg-type,index]


async def test_blackjack_is_not_part_of_server_setup(db: Database) -> None:
    guild = FakeGuild()
    await ensure_server(guild, db)  # type: ignore[arg-type]
    # A dev session runs server setup too.
    assert "blackjack" not in [name for _, name, _ in guild.created]
    assert db.get_setting(BLACKJACK_CHANNEL_KEY) is None


async def test_the_blackjack_channel_is_made_read_only_in_the_panda_category(
    db: Database,
) -> None:
    guild = FakeGuild()
    category = Obj(50, "Panda")
    guild.categories.append(category)
    db.set_setting(CATEGORY_KEY, "50")
    made = await ensure_blackjack_channel(guild, db)  # type: ignore[arg-type]
    [(kind, name, kwargs)] = guild.created
    assert (kind, name, kwargs["category"]) == ("text", "blackjack", category)
    assert kwargs["overwrites"] == board_overwrites(guild)  # type: ignore[arg-type]
    assert made is not None and db.get_setting(BLACKJACK_CHANNEL_KEY) == str(made.id)


async def test_without_the_category_no_blackjack_channel_is_made(db: Database) -> None:
    guild = FakeGuild()
    assert await ensure_blackjack_channel(guild, db) is None  # type: ignore[arg-type]
    assert guild.created == []
