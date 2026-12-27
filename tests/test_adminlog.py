"""adminlog.py: what is logged, once, and shown as typed."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda.adminlog import (
    DESCRIPTION_LIMIT,
    FIELD_LIMIT,
    LOGGED_EDITS_KEPT,
    AdminLog,
    safe_text,
)
from panda.checks import ADMIN_ROLE_KEY
from panda.db import Database
from panda.quotes import escape_text
from panda.setup import (
    ADMIN_LOG_CHANNEL_KEY,
    BLACKJACK_CHANNEL_KEY,
    BOARD_CHANNEL_KEY,
    STOCK_CHANNEL_KEY,
    VALORANT_CHANNEL_KEY,
)
from tests.interaction_fakes import forbidden

GUILD_ID = 1234
LOG_ID = 7
CHAT_ID = 8
BOARD_ID = 9
VALORANT_ID = 10
STOCK_ID = 4242
BLACKJACK_ID = 4343
ADMIN_ROLE_ID = 55
EVERYONE = SimpleNamespace(id=GUILD_ID)
ADMIN_ROLE = SimpleNamespace(id=ADMIN_ROLE_ID)


@dataclass
class FakeChannel:
    id: int
    admins_see: bool = True

    def permissions_for(self, role: Any) -> Any:
        return SimpleNamespace(view_channel=self.admins_see)


@dataclass
class FakeLog:
    id: int = LOG_ID
    sent: list[discord.Embed] = field(default_factory=list)
    fail: bool = False
    public: bool = False

    def permissions_for(self, role: Any) -> Any:
        return SimpleNamespace(view_channel=self.public and role is EVERYONE)

    async def send(self, **kwargs: Any) -> None:
        assert set(kwargs) == {"embed"}
        if self.fail:
            raise forbidden()
        self.sent.append(kwargs["embed"])


@dataclass
class FakeGuild:
    id: int = GUILD_ID
    log_channel: FakeLog | None = field(default_factory=FakeLog)
    default_role: Any = field(default_factory=lambda: EVERYONE)
    channels: dict[int, FakeChannel] = field(default_factory=dict)
    role_known: bool = True

    def get_role(self, role_id: int) -> Any:
        return ADMIN_ROLE if self.role_known and role_id == ADMIN_ROLE_ID else None

    def get_channel_or_thread(self, channel_id: int) -> FakeChannel | None:
        return self.channels.get(channel_id)

    def get_channel(self, channel_id: int) -> FakeLog | None:
        if self.log_channel and self.log_channel.id == channel_id:
            return self.log_channel
        return None


@dataclass
class FakeAuthor:
    id: int = 100
    name: str = "alice"
    bot: bool = False

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"


@dataclass
class FakeMember(FakeAuthor):
    guild: Any = None
    created_at: datetime = datetime(2020, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


def message(
    content: str = "hello",
    *,
    channel_id: int = CHAT_ID,
    author: FakeAuthor | None = None,
    guild_id: int | None = GUILD_ID,
    attachments: list[str] | None = None,
    message_id: int = 555,
    edited: bool = True,
) -> Any:
    return SimpleNamespace(
        id=message_id,
        content=content,
        author=author or FakeAuthor(),
        channel=SimpleNamespace(id=channel_id),
        guild=SimpleNamespace(id=guild_id) if guild_id is not None else None,
        attachments=[SimpleNamespace(filename=n) for n in attachments or []],
        jump_url=f"https://discord.com/channels/{guild_id}/{channel_id}/{message_id}",
        edited_at=discord.utils.utcnow() if edited else None,
    )


def edit_payload(after: Any, cached: Any = None, *, with_content: bool = True) -> Any:
    return SimpleNamespace(
        cached_message=cached,
        message=after,
        message_id=after.id,
        channel_id=after.channel.id,
        guild_id=after.guild.id if after.guild else None,
        data={"content": after.content} if with_content else {},
    )


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(ADMIN_LOG_CHANNEL_KEY, str(LOG_ID))
    database.set_setting(BOARD_CHANNEL_KEY, str(BOARD_ID))
    database.set_setting(VALORANT_CHANNEL_KEY, str(VALORANT_ID))
    database.set_setting(STOCK_CHANNEL_KEY, str(STOCK_ID))
    database.set_setting(BLACKJACK_CHANNEL_KEY, str(BLACKJACK_ID))
    yield database
    database.close()


@pytest.fixture
def guild() -> FakeGuild:
    return FakeGuild()


@pytest.fixture
def adminlog(db: Database, guild: FakeGuild) -> AdminLog:
    bot = SimpleNamespace(
        db=db, config=SimpleNamespace(guild_id=GUILD_ID), get_guild=lambda _: guild
    )
    return AdminLog(bot)


def sent(guild: FakeGuild) -> list[discord.Embed]:
    assert guild.log_channel is not None
    return guild.log_channel.sent


def fields(embed: discord.Embed) -> dict[str, str]:
    return {f.name: f.value for f in embed.fields}


async def test_a_join_shows_the_member_and_account_age(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_member_join(FakeMember(guild=guild))  # type: ignore[arg-type]
    (embed,) = sent(guild)
    assert embed.title == "📥 Joined"
    assert embed.description == "<@100> (alice)"
    assert fields(embed) == {"Account created": "<t:1577934245:F> (<t:1577934245:R>)"}


async def test_a_leave_shows_the_member(adminlog: AdminLog, guild: FakeGuild) -> None:
    payload = SimpleNamespace(guild_id=GUILD_ID, user=FakeAuthor(name="a_b"))
    await adminlog.on_raw_member_remove(payload)  # type: ignore[arg-type]
    (embed,) = sent(guild)
    assert embed.title == "📤 Left"
    assert embed.description == "<@100> (a\\_b)"


async def test_other_guilds_do_not_join_or_leave(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_member_join(FakeMember(guild=FakeGuild(id=9)))  # type: ignore[arg-type]
    await adminlog.on_raw_member_remove(SimpleNamespace(guild_id=9, user=FakeAuthor()))  # type: ignore[arg-type]
    assert sent(guild) == []


async def test_a_bot_joining_and_leaving_is_logged(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_member_join(FakeMember(bot=True, guild=guild))  # type: ignore[arg-type]
    await adminlog.on_raw_member_remove(
        SimpleNamespace(guild_id=GUILD_ID, user=FakeAuthor(bot=True))  # type: ignore[arg-type]
    )
    assert [e.title for e in sent(guild)] == ["📥 Joined", "📤 Left"]


async def test_a_cached_delete_shows_author_channel_text_and_files(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_message_delete(message("bye", attachments=["a.png", "b_c.txt"]))
    (embed,) = sent(guild)
    assert embed.title == "🗑️ Message deleted"
    assert embed.description == "bye"
    assert fields(embed) == {
        "Author": "<@100> (alice)",
        "Channel": f"<#{CHAT_ID}>",
        "Attachments": "a.png\nb\\_c.txt",
    }


async def test_a_delete_with_no_text_says_so(adminlog: AdminLog, guild: FakeGuild) -> None:
    await adminlog.on_message_delete(message("", attachments=["a.png"]))
    assert sent(guild)[0].description == "(no text)"


async def test_an_uncached_delete_gives_the_agreed_line(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    payload = SimpleNamespace(cached_message=None, guild_id=GUILD_ID, channel_id=CHAT_ID)
    await adminlog.on_raw_message_delete(payload)  # type: ignore[arg-type]
    (embed,) = sent(guild)
    assert embed.description == (
        f"🗑️ A message from before Panda's last restart was deleted in <#{CHAT_ID}> "
        "(text unknown)."
    )


async def test_a_delete_the_cache_saw_is_logged_once(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    cached = message("seen")
    payload = SimpleNamespace(cached_message=cached, guild_id=GUILD_ID, channel_id=CHAT_ID)
    await adminlog.on_raw_message_delete(payload)  # type: ignore[arg-type]
    await adminlog.on_message_delete(cached)
    assert len(sent(guild)) == 1
    assert sent(guild)[0].description == "seen"


async def test_bulk_delete_logs_each_cached_message_and_one_line_for_the_rest(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    payload = SimpleNamespace(
        guild_id=GUILD_ID,
        channel_id=CHAT_ID,
        message_ids={1, 2, 3, 4, 5},
        cached_messages=[message("one"), message("two", author=FakeAuthor(bot=True))],
    )
    await adminlog.on_raw_bulk_message_delete(payload)  # type: ignore[arg-type]
    first, line = sent(guild)
    assert first.description == "one"
    assert line.description == (
        f"🗑️ 3 messages from before Panda's last restart were deleted in <#{CHAT_ID}> "
        "(text unknown)."
    )


async def test_bulk_delete_of_only_cached_messages_has_no_unknown_line(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    payload = SimpleNamespace(
        guild_id=GUILD_ID,
        channel_id=CHAT_ID,
        message_ids={1, 2},
        cached_messages=[message("one", message_id=1), message("two", message_id=2)],
    )
    await adminlog.on_raw_bulk_message_delete(payload)  # type: ignore[arg-type]
    assert [e.description for e in sent(guild)] == ["one", "two"]


async def test_a_cached_edit_shows_before_and_after_with_a_link(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_message_edit(message("old"), message("new *text*"))
    (embed,) = sent(guild)
    assert embed.title == "✏️ Message edited"
    assert fields(embed) == {
        "Author": "<@100> (alice)",
        "Channel": f"<#{CHAT_ID}>",
        "Message": f"[Jump to message](https://discord.com/channels/{GUILD_ID}/{CHAT_ID}/555)",
        "Before": "old",
        "After": "new \\*text\\*",
    }


async def test_an_edit_that_keeps_the_text_logs_nothing(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_message_edit(message("same"), message("same"))
    assert sent(guild) == []


async def test_an_uncached_edit_says_before_is_unknown(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_raw_message_edit(edit_payload(message("now")))  # type: ignore[arg-type]
    (embed,) = sent(guild)
    assert fields(embed)["Before"] == "(unknown: from before Panda's last restart)"
    assert fields(embed)["After"] == "now"


async def test_an_edit_the_cache_saw_is_logged_once(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    before, after = message("a"), message("b")
    await adminlog.on_raw_message_edit(edit_payload(after, cached=before))  # type: ignore[arg-type]
    await adminlog.on_message_edit(before, after)
    assert len(sent(guild)) == 1


async def test_an_uncached_update_without_content_logs_nothing(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_raw_message_edit(edit_payload(message("x"), with_content=False))  # type: ignore[arg-type]
    assert sent(guild) == []


async def test_an_uncached_update_that_never_stamped_an_edit_logs_nothing(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_raw_message_edit(edit_payload(message("x", edited=False)))  # type: ignore[arg-type]
    assert sent(guild) == []


async def test_bots_dms_other_guilds_and_the_log_itself_are_ignored(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    bot_msg = message("x", author=FakeAuthor(bot=True))
    dm = message("x", guild_id=None)
    other = message("x", guild_id=9)
    in_log = message("x", channel_id=LOG_ID)
    for m in (bot_msg, dm, other, in_log):
        await adminlog.on_message_delete(m)
        await adminlog.on_message_edit(message("y", channel_id=m.channel.id), m)
        await adminlog.on_raw_message_edit(edit_payload(m))  # type: ignore[arg-type]
    for guild_id, channel_id in ((None, CHAT_ID), (9, CHAT_ID), (GUILD_ID, LOG_ID)):
        await adminlog.on_raw_message_delete(  # type: ignore[arg-type]
            SimpleNamespace(cached_message=None, guild_id=guild_id, channel_id=channel_id)
        )
        await adminlog.on_raw_bulk_message_delete(  # type: ignore[arg-type]
            SimpleNamespace(
                guild_id=guild_id, channel_id=channel_id, message_ids={1}, cached_messages=[]
            )
        )
    assert sent(guild) == []


async def test_a_bot_edit_is_ignored_in_the_cached_listener_too(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    bot = FakeAuthor(bot=True)
    await adminlog.on_message_edit(message("a", author=bot), message("b", author=bot))
    assert sent(guild) == []


async def test_a_failed_post_is_logged_not_raised(
    adminlog: AdminLog, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    assert guild.log_channel is not None
    guild.log_channel.fail = True
    await adminlog.on_message_delete(message("x"))
    assert any("could not post" in r.getMessage() for r in caplog.records)


async def test_a_bamboo_give_and_take_are_logged_with_the_agreed_text(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    admin = SimpleNamespace(mention="<@9>")
    member = SimpleNamespace(mention="<@6>")
    await adminlog.bamboo_granted(admin, member, 1_500, 2_000)  # type: ignore[arg-type]
    await adminlog.bamboo_granted(admin, member, -500, 1_500)  # type: ignore[arg-type]
    given, taken = sent(guild)
    assert (given.title, given.description) == (
        "\N{TANABATA TREE} Bamboo given",
        "<@9> gave 1,500 \N{TANABATA TREE} to <@6>. They have 2,000 \N{TANABATA TREE} now.",
    )
    assert (taken.title, taken.description) == (
        "\N{TANABATA TREE} Bamboo taken",
        "<@9> took 500 \N{TANABATA TREE} from <@6>. They have 1,500 \N{TANABATA TREE} now.",
    )


async def test_a_bamboo_entry_that_cannot_be_built_is_logged_not_raised(
    adminlog: AdminLog, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    await adminlog.bamboo_granted(object(), object(), 5, 5)  # type: ignore[arg-type]
    assert sent(guild) == []
    assert "could not log a bamboo grant" in caplog.text


async def test_a_bamboo_grant_is_not_posted_to_a_public_channel(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    assert guild.log_channel is not None
    guild.log_channel.public = True
    who = SimpleNamespace(mention="<@9>")
    await adminlog.bamboo_granted(who, who, 5, 5)  # type: ignore[arg-type]
    assert sent(guild) == []


async def test_an_unknown_log_channel_is_logged_not_raised(
    adminlog: AdminLog, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    guild.log_channel = None
    await adminlog.on_message_delete(message("x"))
    assert any("not known" in r.getMessage() for r in caplog.records)


async def test_text_is_escaped_so_it_pings_no_one_and_shows_as_typed(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    await adminlog.on_message_delete(message("@everyone <@5> **hi** `x` [a](b)"))
    text = sent(guild)[0].description
    assert text == escape_text("@everyone <@5> **hi** `x` [a](b)")
    assert "@everyone" not in text and "<@5>" not in text and "**" not in text


def test_a_long_description_is_cut_within_the_limit() -> None:
    cut = safe_text("a" * 5000, DESCRIPTION_LIMIT)
    assert len(cut) == DESCRIPTION_LIMIT and cut.endswith("a…")


def test_text_exactly_at_the_limit_is_not_cut() -> None:
    assert safe_text("a" * FIELD_LIMIT, FIELD_LIMIT) == "a" * FIELD_LIMIT


@pytest.mark.parametrize("offset", range(4))
def test_the_cut_never_splits_an_escape(offset: int) -> None:
    # `*` escapes to two characters; sweep the cut across each alignment.
    limit = 20 + offset
    cut = safe_text("*" * 100, limit)
    body = cut[:-1]
    assert cut.endswith("…") and len(cut) <= limit
    assert body == "\\*" * (len(body) // 2)


def test_a_cut_after_an_escaped_backslash_keeps_it_whole() -> None:
    cut = safe_text("\\" * 50, 10)
    assert cut[:-1] == "\\\\" * (len(cut[:-1]) // 2)


async def test_long_text_in_every_embed_stays_inside_discords_limits(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    long = "*" * 4000
    await adminlog.on_message_delete(message(long, attachments=["*" * 300] * 10))
    await adminlog.on_message_edit(message(long), message(long + "x"))
    for embed in sent(guild):
        assert len(embed) <= 6000
        assert len(embed.description or "") <= DESCRIPTION_LIMIT
        assert all(len(f.value) <= FIELD_LIMIT for f in embed.fields)


# --- uncached edits seen through discord.py's real payload parsing ---

def _real_state(adminlog: AdminLog) -> Any:
    intents = discord.Intents.none()
    intents.guilds = intents.guild_messages = intents.members = True
    intents.message_content = True
    client = discord.Client(intents=intents)
    state = client._connection
    tasks: list[Any] = []

    def dispatch(event: str, *args: Any) -> None:
        handler = getattr(adminlog, "on_" + event, None)
        if handler is not None:
            tasks.append(asyncio.ensure_future(handler(*args)))

    state.dispatch = dispatch  # type: ignore[method-assign]
    state._add_guild_from_data(
        {
            "id": str(GUILD_ID), "name": "g", "owner_id": "1",
            "roles": [{"id": str(GUILD_ID), "name": "@everyone", "permissions": "0",
                       "position": 0, "color": 0, "hoist": False, "managed": False,
                       "mentionable": False}],
            "channels": [{"id": str(CHAT_ID), "type": 0, "name": "general",
                          "position": 0, "permission_overwrites": []}],
            "members": [], "emojis": [], "stickers": [], "features": [],
            "member_count": 1, "verification_level": 0,
            "default_message_notifications": 0, "explicit_content_filter": 0,
            "mfa_level": 0, "premium_tier": 0, "afk_timeout": 300,
            "system_channel_flags": 0, "preferred_locale": "en-US", "nsfw_level": 0,
            "premium_progress_bar_enabled": False,
        }
    )
    return state, tasks


def _update(message_id: int, content: str, edited: datetime | None, **extra: Any) -> dict[str, Any]:
    return {
        "id": str(message_id), "channel_id": str(CHAT_ID), "guild_id": str(GUILD_ID),
        "author": {"id": "42", "username": "alice", "discriminator": "0",
                   "avatar": None, "global_name": "Alice"},
        "member": {"roles": [], "joined_at": "2020-01-01T00:00:00+00:00",
                   "deaf": False, "mute": False, "flags": 0},
        "content": content, "timestamp": "2026-12-24T00:00:00+00:00",
        "edited_timestamp": edited.isoformat() if edited else None,
        "tts": False, "mention_everyone": False, "mentions": [], "mention_roles": [],
        "attachments": [], "embeds": extra.get("embeds", []),
        "pinned": extra.get("pinned", False), "type": 0, "flags": 0,
    }


async def test_one_uncached_edit_then_a_preview_and_a_pin_logs_one_entry(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    state, tasks = _real_state(adminlog)
    stamp = discord.utils.utcnow() - timedelta(seconds=2)
    link = [{"type": "link", "url": "https://x.y"}]
    state.parse_message_update(_update(1, "see https://x.y", stamp))
    state.parse_message_update(_update(1, "see https://x.y", stamp, embeds=link))
    state.parse_message_update(_update(1, "see https://x.y", stamp, embeds=link, pinned=True))
    await asyncio.gather(*tasks)
    (embed,) = sent(guild)
    assert fields(embed)["After"] == escape_text("see https://x.y")
    assert fields(embed)["Before"] == "(unknown: from before Panda's last restart)"


async def test_a_second_edit_of_the_same_message_is_logged_again(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    state, tasks = _real_state(adminlog)
    now = discord.utils.utcnow()
    state.parse_message_update(_update(1, "a", now - timedelta(seconds=5)))
    state.parse_message_update(_update(1, "b", now - timedelta(seconds=1)))
    await asyncio.gather(*tasks)
    assert len(sent(guild)) == 2


async def test_an_uncached_update_with_an_old_edit_stamp_logs_nothing(
    adminlog: AdminLog, guild: FakeGuild
) -> None:
    state, tasks = _real_state(adminlog)
    state.parse_message_update(_update(1, "a", discord.utils.utcnow() - timedelta(minutes=5)))
    await asyncio.gather(*tasks)
    assert sent(guild) == []


async def test_the_remembered_edits_are_bounded(adminlog: AdminLog, guild: FakeGuild) -> None:
    for i in range(LOGGED_EDITS_KEPT + 50):
        adminlog._remember_edit(i, "t")
    assert len(adminlog._logged_edits) == LOGGED_EDITS_KEPT
    assert adminlog._remember_edit(0, "t") is True  # the oldest was forgotten
    assert adminlog._remember_edit(LOGGED_EDITS_KEPT + 49, "t") is False


# --- Panda's own deletes ---

@pytest.mark.parametrize("channel_id", [BOARD_ID, VALORANT_ID, STOCK_ID, BLACKJACK_ID])
async def test_uncached_deletes_in_the_board_and_leaderboard_channels_are_not_logged(
    adminlog: AdminLog, guild: FakeGuild, db: Database, channel_id: int
) -> None:
    await adminlog.on_raw_message_delete(  # type: ignore[arg-type]
        SimpleNamespace(cached_message=None, guild_id=GUILD_ID, channel_id=channel_id)
    )
    await adminlog.on_raw_bulk_message_delete(  # type: ignore[arg-type]
        SimpleNamespace(guild_id=GUILD_ID, channel_id=channel_id, message_ids={1, 2}, cached_messages=[])
    )
    assert sent(guild) == []


@pytest.mark.parametrize("channel_id", [BOARD_ID, VALORANT_ID])
async def test_cached_deletes_in_the_board_and_leaderboard_channels_are_still_logged(
    adminlog: AdminLog, guild: FakeGuild, channel_id: int
) -> None:
    await adminlog.on_message_delete(message("x", channel_id=channel_id))
    await adminlog.on_raw_bulk_message_delete(  # type: ignore[arg-type]
        SimpleNamespace(
            guild_id=GUILD_ID, channel_id=channel_id, message_ids={1, 2},
            cached_messages=[message("y", channel_id=channel_id)],
        )
    )
    assert [e.description for e in sent(guild)] == ["x", "y"]


# --- the log refuses to post where everyone can read it ---

async def test_a_public_log_channel_is_never_posted_to(
    adminlog: AdminLog, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    assert guild.log_channel is not None
    guild.log_channel.public = True
    await adminlog.on_message_delete(message("x"))
    await adminlog.on_message_delete(message("y"))
    assert sent(guild) == []
    errors = [r for r in caplog.records if "visible beyond panda-admin" in r.getMessage()]
    assert len(errors) == 1


@pytest.mark.parametrize("state", ["sent", "fail", "public", "unknown"])
async def test_try_note_says_whether_the_line_was_sent(
    adminlog: AdminLog, guild: FakeGuild, state: str
) -> None:
    assert guild.log_channel is not None
    if state == "unknown":
        guild.log_channel = None
    elif state != "sent":
        setattr(guild.log_channel, state, True)
    assert await adminlog.try_note("a line") is (state == "sent")


# --- only channels panda-admins can see ---

@pytest.fixture
def admin_role(db: Database, guild: FakeGuild) -> FakeChannel:
    db.set_setting(ADMIN_ROLE_KEY, str(ADMIN_ROLE_ID))
    hidden = FakeChannel(CHAT_ID, admins_see=False)
    guild.channels[CHAT_ID] = hidden
    return hidden


async def test_messages_from_channels_admins_cannot_see_are_not_logged(
    adminlog: AdminLog, guild: FakeGuild, admin_role: FakeChannel
) -> None:
    await adminlog.on_message_delete(message("secret"))
    await adminlog.on_message_edit(message("a"), message("b"))
    await adminlog.on_raw_message_edit(edit_payload(message("c", message_id=9)))  # type: ignore[arg-type]
    await adminlog.on_raw_message_delete(  # type: ignore[arg-type]
        SimpleNamespace(cached_message=None, guild_id=GUILD_ID, channel_id=CHAT_ID)
    )
    await adminlog.on_raw_bulk_message_delete(  # type: ignore[arg-type]
        SimpleNamespace(guild_id=GUILD_ID, channel_id=CHAT_ID, message_ids={1, 2},
                        cached_messages=[message("d")])
    )
    assert sent(guild) == []


async def test_messages_from_channels_admins_can_see_are_logged(
    adminlog: AdminLog, guild: FakeGuild, admin_role: FakeChannel
) -> None:
    admin_role.admins_see = True
    await adminlog.on_message_delete(message("open"))
    assert len(sent(guild)) == 1


async def test_with_the_admin_role_unknown_everything_is_logged(
    adminlog: AdminLog, guild: FakeGuild, admin_role: FakeChannel
) -> None:
    guild.role_known = False
    await adminlog.on_message_delete(message("x"))
    assert len(sent(guild)) == 1


async def test_joins_and_leaves_ignore_channel_visibility(
    adminlog: AdminLog, guild: FakeGuild, admin_role: FakeChannel
) -> None:
    await adminlog.on_member_join(FakeMember(guild=guild))  # type: ignore[arg-type]
    assert len(sent(guild)) == 1
