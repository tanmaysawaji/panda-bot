"""welcome.py: the welcome and leave lines, and the Gamer role."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda.checks import COMMANDS_CHANNEL_KEY, MUSIC_CHANNEL_KEY
from panda.db import Database
from panda.setup import (
    BOARD_CHANNEL_KEY,
    GAMER_ROLE_KEY,
    GENERAL_CHANNEL_KEY,
    VALORANT_CHANNEL_KEY,
)
from panda.welcome import Welcome
from tests.interaction_fakes import FakeRole, forbidden

GUILD_ID = 1234
GAMER = FakeRole(50, "Gamer")


@dataclass
class FakeChannel:
    id: int = 7
    sent: list[tuple[str, dict[str, Any]]] = field(default_factory=list)
    fail: bool = False

    async def send(self, content: str, **kwargs: Any) -> None:
        if self.fail:
            raise forbidden()
        self.sent.append((content, kwargs))


@dataclass
class FakeGuild:
    id: int = GUILD_ID
    name: str = "The *Squad*"
    channel: FakeChannel | None = field(default_factory=FakeChannel)
    roles: list[FakeRole] = field(default_factory=lambda: [GAMER])
    members: list[Any] = field(default_factory=list)

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return self.channel if self.channel and self.channel.id == channel_id else None

    def get_role(self, role_id: int) -> FakeRole | None:
        return next((r for r in self.roles if r.id == role_id), None)


@dataclass
class FakeMember:
    guild: FakeGuild
    id: int = 100
    bot: bool = False
    pending: bool = False
    roles: list[FakeRole] = field(default_factory=list)
    added: list[tuple[int, str | None]] = field(default_factory=list)
    error: Exception | None = None

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"

    async def add_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        if self.error is not None:
            raise self.error
        for role in roles:
            self.added.append((role.id, reason))
            self.roles.append(role)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(GENERAL_CHANNEL_KEY, "7")
    database.set_setting(GAMER_ROLE_KEY, "50")
    database.set_setting(BOARD_CHANNEL_KEY, "11")
    database.set_setting(MUSIC_CHANNEL_KEY, "12")
    database.set_setting(VALORANT_CHANNEL_KEY, "13")
    database.set_setting(COMMANDS_CHANNEL_KEY, "14")
    yield database
    database.close()


@pytest.fixture
def guild() -> FakeGuild:
    return FakeGuild()


@pytest.fixture
def welcome(db: Database, guild: FakeGuild) -> Welcome:
    bot = SimpleNamespace(db=db, config=SimpleNamespace(guild_id=GUILD_ID, background_jobs=True), get_guild=lambda _: guild)
    return Welcome(bot)


WELCOME = """\
Welcome <@100> to **The \\*Squad\\***! There aren't many rules, just don't be a dick to anyone in \
the server. That means nothing racist, no hate, no harassing people, and nothing NSFW or otherwise \
inappropriate. Joking around is fine, just don't be weird about it.

Here's what we've got:
🔊 **Soundboard:** hop in a voice channel and click a sound in <#11>
👋 **Entrance sound:** pick one with `/entrance set` and it plays when you join voice
🎵 **Music:** `/music play` in <#12>
🎯 **Valorant:** `/valorant link` and your matches show up in <#13>
💬 **Quotes:** someone said something dumb? Save it with `/quote add`
🎂 **Birthdays:** `/birthday set` and you'll get a shoutout on the day
🎋 **Bamboo:** hang out in voice and chat to earn it and rank up

Commands go in <#14>, except music. `/panda help` has the rest.
Want something added, or need the admins? Just DM Panda Bot. Have fun!"""


async def test_a_join_is_welcomed_word_for_word_and_given_gamer(
    welcome: Welcome, guild: FakeGuild
) -> None:
    member = FakeMember(guild)
    await welcome.on_member_join(member)  # type: ignore[arg-type]
    assert guild.channel is not None
    assert guild.channel.sent == [(WELCOME, {"suppress_embeds": True})]
    assert member.added == [(50, "Panda auto-role")]


async def test_unknown_channels_are_named_in_plain_text(
    tmp_path: Path, guild: FakeGuild
) -> None:
    database = Database(tmp_path / "bare.db")
    database.set_setting(GENERAL_CHANNEL_KEY, "7")
    database.set_setting(MUSIC_CHANNEL_KEY, "oops")
    bot = SimpleNamespace(
        db=database, config=SimpleNamespace(guild_id=GUILD_ID, background_jobs=True), get_guild=lambda _: guild
    )
    await Welcome(bot).on_member_join(FakeMember(guild))  # type: ignore[arg-type]
    database.close()
    assert guild.channel is not None
    [(text, _)] = guild.channel.sent
    assert "<#" not in text
    assert "a sound in #panda-soundboard\n" in text
    assert "`/music play` in #panda-music\n" in text
    assert "show up in #panda-valorant\n" in text
    assert "Commands go in #panda, except music." in text


async def test_a_bot_gets_neither(welcome: Welcome, guild: FakeGuild) -> None:
    member = FakeMember(guild, bot=True)
    await welcome.on_member_join(member)  # type: ignore[arg-type]
    await welcome.on_member_update(FakeMember(guild, bot=True, pending=True), member)  # type: ignore[arg-type]
    assert guild.channel is not None and guild.channel.sent == []
    assert member.added == []


async def test_another_guild_is_ignored(welcome: Welcome) -> None:
    other = FakeGuild(id=999)
    member = FakeMember(other)
    await welcome.on_member_join(member)  # type: ignore[arg-type]
    assert other.channel is not None and other.channel.sent == []
    assert member.added == []


async def test_a_pending_member_is_welcomed_now_and_gets_gamer_when_pending_clears(
    welcome: Welcome, guild: FakeGuild
) -> None:
    member = FakeMember(guild, pending=True)
    await welcome.on_member_join(member)  # type: ignore[arg-type]
    assert guild.channel is not None and len(guild.channel.sent) == 1
    assert member.added == []

    # Unrelated updates (still pending, or never was) give nothing.
    await welcome.on_member_update(member, member)  # type: ignore[arg-type]
    unrelated = FakeMember(guild)
    await welcome.on_member_update(FakeMember(guild), unrelated)  # type: ignore[arg-type]
    assert member.added == [] and unrelated.added == []

    cleared = FakeMember(guild, pending=False)
    await welcome.on_member_update(member, cleared)  # type: ignore[arg-type]
    assert cleared.added == [(50, "Panda auto-role")]


async def test_a_pending_member_who_stays_pending_but_is_updated_gets_nothing(
    welcome: Welcome, guild: FakeGuild
) -> None:
    before = FakeMember(guild, pending=True)
    after = FakeMember(guild, pending=True)
    await welcome.on_member_update(before, after)  # type: ignore[arg-type]
    assert after.added == []


def _remove(guild_id: int, user: Any) -> Any:
    return SimpleNamespace(guild_id=guild_id, user=user)


async def test_a_cached_member_leaves_under_their_nickname(
    welcome: Welcome, guild: FakeGuild
) -> None:
    member = SimpleNamespace(bot=False, display_name="Big_Panda")
    await welcome.on_raw_member_remove(_remove(GUILD_ID, member))
    assert guild.channel is not None
    assert guild.channel.sent == [
        ("**Big\\_Panda** left. Gone but never forgotten...", {"suppress_embeds": True})
    ]


async def test_an_uncached_user_leaves_under_their_global_name_or_username(
    welcome: Welcome, guild: FakeGuild
) -> None:
    await welcome.on_raw_member_remove(
        _remove(GUILD_ID, SimpleNamespace(bot=False, display_name="*Global*"))
    )
    await welcome.on_raw_member_remove(
        _remove(GUILD_ID, SimpleNamespace(bot=False, display_name="user_name"))
    )
    assert guild.channel is not None
    assert [c for c, _ in guild.channel.sent] == [
        "**\\*Global\\*** left. Gone but never forgotten...",
        "**user\\_name** left. Gone but never forgotten...",
    ]


async def test_a_real_uncached_user_uses_global_name_then_username() -> None:
    # The payload's user is a discord.User when the member wasn't cached; make
    # sure the attribute the handler reads is the one that falls back that way.
    state = SimpleNamespace()
    named = discord.User(
        state=state,  # type: ignore[arg-type]
        data={"id": "1", "username": "uname", "global_name": "Glob", "discriminator": "0", "avatar": None},
    )
    plain = discord.User(
        state=state,  # type: ignore[arg-type]
        data={"id": "2", "username": "uname", "global_name": None, "discriminator": "0", "avatar": None},
    )
    assert (named.display_name, plain.display_name) == ("Glob", "uname")


async def test_a_departing_bot_and_another_guild_are_skipped(
    welcome: Welcome, guild: FakeGuild
) -> None:
    await welcome.on_raw_member_remove(
        _remove(GUILD_ID, SimpleNamespace(bot=True, display_name="Bot"))
    )
    await welcome.on_raw_member_remove(
        _remove(999, SimpleNamespace(bot=False, display_name="Someone"))
    )
    assert guild.channel is not None and guild.channel.sent == []


async def test_a_missing_general_is_logged_and_gamer_is_still_given(
    welcome: Welcome, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    guild.channel = None
    member = FakeMember(guild)
    await welcome.on_member_join(member)  # type: ignore[arg-type]
    assert member.added == [(50, "Panda auto-role")]
    assert any("#general" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")
    # Leaving with no channel is only logged too.
    await welcome.on_raw_member_remove(
        _remove(GUILD_ID, SimpleNamespace(bot=False, display_name="x"))
    )


async def test_a_missing_gamer_is_logged_and_the_welcome_is_still_posted(
    welcome: Welcome, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    guild.roles = []
    member = FakeMember(guild)
    await welcome.on_member_join(member)  # type: ignore[arg-type]
    assert guild.channel is not None and len(guild.channel.sent) == 1
    assert member.added == []
    assert any("Gamer" in r.getMessage() for r in caplog.records if r.levelname == "ERROR")


async def test_an_unset_setting_is_the_same_as_missing(db: Database, guild: FakeGuild) -> None:
    db.set_setting(GENERAL_CHANNEL_KEY, "oops")
    bot = SimpleNamespace(db=db, config=SimpleNamespace(guild_id=GUILD_ID, background_jobs=True), get_guild=lambda _: guild)
    member = FakeMember(guild)
    await Welcome(bot).on_member_join(member)  # type: ignore[arg-type]
    assert member.added == [(50, "Panda auto-role")]


async def test_a_failed_post_does_not_stop_the_role(
    welcome: Welcome, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    assert guild.channel is not None
    guild.channel.fail = True
    member = FakeMember(guild)
    await welcome.on_member_join(member)  # type: ignore[arg-type]
    assert member.added == [(50, "Panda auto-role")]
    assert any("could not post" in r.getMessage() for r in caplog.records)


async def test_a_failed_role_add_does_not_stop_the_welcome(
    welcome: Welcome, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    member = FakeMember(guild, error=forbidden())
    await welcome.on_member_join(member)  # type: ignore[arg-type]
    assert guild.channel is not None and len(guild.channel.sent) == 1
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("Manage Roles" in e and "below Gamer" in e for e in errors)


async def test_an_unexpected_role_error_is_logged_not_raised(
    welcome: Welcome, guild: FakeGuild
) -> None:
    member = FakeMember(guild, error=RuntimeError("boom"))
    await welcome.on_member_join(member)  # type: ignore[arg-type]
    assert guild.channel is not None and len(guild.channel.sent) == 1


async def test_backfill_gives_gamer_only_to_humans_who_lack_it(
    welcome: Welcome, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    lacking = FakeMember(guild, id=1)
    has = FakeMember(guild, id=2, roles=[GAMER])
    bot = FakeMember(guild, id=3, bot=True)
    pending = FakeMember(guild, id=4, pending=True)
    lacking2 = FakeMember(guild, id=5)
    guild.members = [lacking, has, bot, pending, lacking2]

    assert await welcome.give_gamer_to_everyone(guild) == 2  # type: ignore[arg-type]
    assert lacking.added == [(50, "Panda auto-role")]
    assert lacking2.added == [(50, "Panda auto-role")]
    assert has.added == bot.added == pending.added == []
    assert any("gave Gamer to 2" in r.getMessage() for r in caplog.records)

    # Runs once: a later start gives nothing, even to someone who lost Gamer since.
    removed = FakeMember(guild, id=6)
    guild.members.append(removed)
    assert await welcome.give_gamer_to_everyone(guild) == 0  # type: ignore[arg-type]
    assert removed.added == []


async def test_backfill_stops_at_the_first_forbidden(
    welcome: Welcome, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    first = FakeMember(guild, id=1, error=forbidden())
    second = FakeMember(guild, id=2)
    guild.members = [first, second]
    assert await welcome.give_gamer_to_everyone(guild) == 0  # type: ignore[arg-type]
    assert second.added == []
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1 and "below Gamer" in errors[0]
    # Not marked done, so the next start tries again.
    first.error = None
    assert await welcome.give_gamer_to_everyone(guild) == 2  # type: ignore[arg-type]


async def test_backfill_carries_on_after_another_error(
    welcome: Welcome, guild: FakeGuild
) -> None:
    first = FakeMember(guild, id=1, error=RuntimeError("boom"))
    second = FakeMember(guild, id=2)
    guild.members = [first, second]
    assert await welcome.give_gamer_to_everyone(guild) == 1  # type: ignore[arg-type]
    assert second.added == [(50, "Panda auto-role")]


async def test_backfill_with_no_gamer_role_does_nothing(
    welcome: Welcome, guild: FakeGuild
) -> None:
    guild.roles = []
    member = FakeMember(guild)
    guild.members = [member]
    assert await welcome.give_gamer_to_everyone(guild) == 0  # type: ignore[arg-type]
    assert member.added == []


async def test_updates_from_another_server_are_ignored(
    welcome: Welcome, guild: FakeGuild
) -> None:
    other = FakeGuild(id=GUILD_ID + 1)
    before = FakeMember(other, pending=True)
    after = FakeMember(other, pending=False)
    await welcome.on_member_update(before, after)  # type: ignore[arg-type]
    assert after.added == []
