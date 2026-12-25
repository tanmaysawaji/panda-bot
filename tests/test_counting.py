"""counting.py: the count in #counting, its reactions and its state."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord.state import ConnectionState

from panda.counting import (
    COUNT_KEY,
    LAST_MESSAGE_KEY,
    LAST_USER_KEY,
    RECORD_KEY,
    Counting,
    broke_the_count_text,
)
from panda.db import Database
from panda.setup import COUNTING_CHANNEL_KEY
from tests.interaction_fakes import forbidden

CHANNEL_ID = 90


class FakeChannel:
    def __init__(self, channel_id: int = CHANNEL_ID, fail: bool = False) -> None:
        self.id = channel_id
        self.fail = fail
        self.sent: list[str] = []
        self.backlog: list[FakeMessage] = []
        self.history_calls: list[dict[str, Any]] = []
        self.history_error: Exception | None = None

    def history(self, **kwargs: Any) -> Any:
        self.history_calls.append(kwargs)
        after = kwargs["after"].id
        assert kwargs["oldest_first"] is True and kwargs["limit"] is None

        async def run() -> Any:
            if self.history_error is not None:
                raise self.history_error
            for message in sorted(self.backlog, key=lambda m: m.id):
                if message.id > after:
                    yield message

        return run()

    async def send(self, content: str, **kwargs: Any) -> None:
        assert not kwargs  # allowed_mentions is the client's default, never passed
        if self.fail:
            raise forbidden()
        self.sent.append(content)


class FakeMessage:
    _next_id = 1000

    def __init__(
        self,
        content: str,
        *,
        user: int = 5,
        bot: bool = False,
        channel: FakeChannel,
        guild: Any = True,
        fail: bool = False,
        gate: asyncio.Event | None = None,
        type: discord.MessageType = discord.MessageType.default,
        message_id: int | None = None,
    ) -> None:
        FakeMessage._next_id += 1
        self.id = message_id or FakeMessage._next_id
        self.type = type
        self.content = content
        self.author = SimpleNamespace(id=user, bot=bot, mention=f"<@{user}>")
        self.channel = channel
        self.guild = SimpleNamespace(id=1) if guild else None
        self.reactions: list[str] = []
        self.fail = fail
        self.gate = gate

    async def add_reaction(self, emoji: str) -> None:
        if self.gate is not None:
            await self.gate.wait()
        if self.fail:
            raise forbidden()
        self.reactions.append(emoji)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(COUNTING_CHANNEL_KEY, str(CHANNEL_ID))
    yield database
    database.close()


@pytest.fixture
def channel() -> FakeChannel:
    return FakeChannel()


def make(db: Database, *, background_jobs: bool = True) -> Counting:
    bot = SimpleNamespace(db=db, config=SimpleNamespace(background_jobs=background_jobs))
    return Counting(bot)


async def say(
    counting: Counting, channel: FakeChannel, text: str, user: int = 5, **kwargs: Any
) -> FakeMessage:
    message = FakeMessage(text, user=user, channel=channel, **kwargs)
    await counting.on_message(message)  # type: ignore[arg-type]
    return message


def state(db: Database) -> tuple[str | None, str | None, str | None]:
    return (
        db.get_setting(COUNT_KEY),
        db.get_setting(LAST_USER_KEY),
        db.get_setting(RECORD_KEY),
    )


async def test_a_correct_sequence_is_checked_and_stored(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    first = await say(counting, channel, "1", user=1)
    second = await say(counting, channel, "2", user=2)
    assert first.reactions == ["✅"] and second.reactions == ["✅"]
    assert state(db) == ("2", "2", "2")
    assert channel.sent == []


async def test_a_wrong_number_breaks_the_count_word_for_word(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    await say(counting, channel, "1", user=1)
    await say(counting, channel, "2", user=2)
    await say(counting, channel, "3", user=1)
    bad = await say(counting, channel, "7", user=2)
    assert bad.reactions == ["❌"]
    assert channel.sent == ["<@2> broke the count at **3**. Next number is **1**. Record: **3**."]
    assert broke_the_count_text("<@2>", 3, 3) == channel.sent[0]
    assert state(db) == ("0", None, "3")


async def test_the_same_person_twice_breaks_the_count(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    await say(counting, channel, "1", user=1)
    twice = await say(counting, channel, "2", user=1)
    assert twice.reactions == ["❌"]
    assert channel.sent == ["<@1> broke the count at **1**. Next number is **1**. Record: **1**."]
    assert state(db) == ("0", None, "1")


async def test_after_a_break_anyone_may_start_again_including_who_broke_it(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    await say(counting, channel, "1", user=1)
    await say(counting, channel, "5", user=1)
    again = await say(counting, channel, "1", user=1)
    assert again.reactions == ["✅"]


async def test_the_record_keeps_the_highest_count_and_only_rises(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    for n in range(1, 6):
        await say(counting, channel, str(n), user=n % 2)
    await say(counting, channel, "9", user=3)  # breaks at 5
    for n in range(1, 3):
        await say(counting, channel, str(n), user=n)
    assert db.get_setting(RECORD_KEY) == "5"
    await say(counting, channel, "9", user=3)  # breaks at 2, record stays 5
    assert channel.sent[-1] == "<@3> broke the count at **2**. Next number is **1**. Record: **5**."
    for n in range(1, 8):
        await say(counting, channel, str(n), user=n % 2)
    assert db.get_setting(RECORD_KEY) == "7"


async def test_a_wrong_number_at_the_very_start_gets_a_cross_and_no_message(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    bad = await say(counting, channel, "4")
    assert bad.reactions == ["❌"]
    assert channel.sent == []
    assert state(db) == (None, None, None)
    # And the count can still begin.
    ok = await say(counting, channel, "1")
    assert ok.reactions == ["✅"]


@pytest.mark.parametrize("text", ["hello", "1 2", "1.5", "-1", "one", "", "1a", "#1", "١", "1\n2", "1" * 13])
async def test_messages_that_are_not_a_plain_whole_number_are_ignored(
    db: Database, channel: FakeChannel, text: str
) -> None:
    counting = make(db)
    await say(counting, channel, "1", user=1)
    message = await say(counting, channel, text, user=2)
    assert message.reactions == []
    assert state(db) == ("1", "1", "1")
    assert channel.sent == []


async def test_spaces_and_leading_zeros_are_fine(db: Database, channel: FakeChannel) -> None:
    counting = make(db)
    one = await say(counting, channel, "  1 ", user=1)
    two = await say(counting, channel, "002", user=2)
    assert one.reactions == ["✅"] and two.reactions == ["✅"]
    assert db.get_setting(COUNT_KEY) == "2"


async def test_bots_dms_and_other_channels_are_ignored(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    bot = await say(counting, channel, "1", bot=True)
    dm = await say(counting, channel, "1", guild=False)
    elsewhere = await say(counting, FakeChannel(channel_id=91), "1")
    assert bot.reactions == dm.reactions == elsewhere.reactions == []
    assert state(db) == (None, None, None)


async def test_nothing_happens_before_the_channel_is_known(
    db: Database, channel: FakeChannel
) -> None:
    db.delete_setting(COUNTING_CHANNEL_KEY)
    message = await say(make(db), channel, "1")
    assert message.reactions == []


async def test_counting_is_off_when_background_jobs_are_off(
    db: Database, channel: FakeChannel
) -> None:
    message = await say(make(db, background_jobs=False), channel, "1")
    assert message.reactions == []
    assert state(db) == (None, None, None)


async def test_state_survives_a_restart(tmp_path: Path, channel: FakeChannel) -> None:
    path = tmp_path / "again.db"
    first = Database(path)
    first.set_setting(COUNTING_CHANNEL_KEY, str(CHANNEL_ID))
    await say(make(first), channel, "1", user=1)
    await say(make(first), channel, "2", user=2)
    first.close()
    second = Database(path)
    try:
        nxt = await say(make(second), channel, "3", user=1)
        same = await say(make(second), channel, "4", user=1)
        assert nxt.reactions == ["✅"] and same.reactions == ["❌"]
        assert channel.sent == ["<@1> broke the count at **3**. Next number is **1**. Record: **3**."]
    finally:
        second.close()


async def test_a_malformed_stored_count_is_treated_as_unset(
    db: Database, channel: FakeChannel, caplog: pytest.LogCaptureFixture
) -> None:
    db.set_setting(COUNT_KEY, "banana")
    db.set_setting(LAST_USER_KEY, "nobody")
    message = await say(make(db), channel, "1")
    assert message.reactions == ["✅"]
    assert state(db)[:2] == ("1", "5")
    assert any("not a number" in r.getMessage() for r in caplog.records)


async def test_a_failing_reaction_is_logged_and_the_count_still_counts(
    db: Database, channel: FakeChannel, caplog: pytest.LogCaptureFixture
) -> None:
    counting = make(db)
    with caplog.at_level(logging.ERROR):
        message = await say(counting, channel, "1", fail=True)
    assert message.reactions == []
    assert db.get_setting(COUNT_KEY) == "1"
    assert any("could not react" in r.getMessage() for r in caplog.records)


async def test_a_failing_cross_still_posts_the_line_and_a_failing_post_is_logged(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    channel = FakeChannel()
    counting = make(db)
    await say(counting, channel, "1", user=1)
    await say(counting, channel, "9", user=2, fail=True)
    assert len(channel.sent) == 1
    failing = FakeChannel(fail=True)
    await say(counting, failing, "1", user=1)
    with caplog.at_level(logging.ERROR):
        await say(counting, failing, "9", user=2)
    assert any("could not post" in r.getMessage() for r in caplog.records)
    assert db.get_setting(COUNT_KEY) == "0"


async def test_two_messages_arriving_together_are_judged_in_order(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    gate = asyncio.Event()
    # Both say "1" from different people; the first's reaction is held up, so a
    # handler that decided after its await would see the second one's state.
    first = FakeMessage("1", user=1, channel=channel, gate=gate)
    second = FakeMessage("1", user=2, channel=channel, gate=gate)
    tasks = [
        asyncio.create_task(counting.on_message(first)),  # type: ignore[arg-type]
        asyncio.create_task(counting.on_message(second)),  # type: ignore[arg-type]
    ]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)
    assert first.reactions == ["✅"]
    assert second.reactions == ["❌"]
    assert channel.sent == ["<@2> broke the count at **1**. Next number is **1**. Record: **1**."]
    assert state(db) == ("0", None, "1")


async def test_a_third_message_after_a_break_is_judged_against_the_reset_state(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    await say(counting, channel, "1", user=1)
    gate = asyncio.Event()
    # "9" breaks the count; its cross is held up. "1" from the same person comes
    # right behind it and must see the reset, so it starts a new count.
    breaker = FakeMessage("9", user=2, channel=channel, gate=gate)
    after = FakeMessage("1", user=2, channel=channel, gate=gate)
    tasks = [
        asyncio.create_task(counting.on_message(breaker)),  # type: ignore[arg-type]
        asyncio.create_task(counting.on_message(after)),  # type: ignore[arg-type]
    ]
    await asyncio.sleep(0)
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(*tasks)
    assert breaker.reactions == ["❌"]
    assert after.reactions == ["✅"]
    assert state(db) == ("1", "2", "1")


def _system_message(message_id: int, type_: int, content: str, user: str = "5") -> Any:
    """A real Message, parsed from a gateway payload as discord.py would."""
    got: list[Any] = []
    st = ConnectionState(
        dispatch=lambda event, *args: got.append(args),
        handlers={},
        hooks={},
        http=SimpleNamespace(),  # type: ignore[arg-type]
        intents=discord.Intents.all(),
    )
    st._get_guild_channel = lambda data, guild_id=None: (  # type: ignore[method-assign]
        SimpleNamespace(
            id=int(data["channel_id"]),
            guild=SimpleNamespace(id=1, get_member=lambda i: None, _state=st),
        ),
        None,
    )
    st.parse_message_create(
        {
            "id": str(message_id),
            "channel_id": str(CHANNEL_ID),
            "guild_id": "1",
            "type": type_,
            "content": content,
            "author": {"id": user, "username": "u", "discriminator": "0", "avatar": None},
            "attachments": [],
            "embeds": [],
            "mentions": [],
            "mention_roles": [],
            "pinned": False,
            "mention_everyone": False,
            "tts": False,
            "timestamp": "2026-12-24T00:00:00+00:00",
            "edited_timestamp": None,
        }
    )
    return got[0][0]


@pytest.mark.parametrize(
    "type_",
    [
        discord.MessageType.thread_created,
        discord.MessageType.channel_name_change,
        discord.MessageType.pins_add,
    ],
)
async def test_system_messages_are_not_judged(
    db: Database,
    channel: FakeChannel,
    type_: discord.MessageType,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    counting = make(db)
    await say(counting, channel, "1", user=1)
    message = _system_message(5000 + type_.value, type_.value, "2", user="6")
    assert message.type is type_ and message.content == "2" and not message.author.bot
    reactions: list[str] = []

    async def add_reaction(self: Any, emoji: str) -> None:
        reactions.append(emoji)

    monkeypatch.setattr(discord.Message, "add_reaction", add_reaction)
    await counting.on_message(message)
    assert reactions == []
    assert state(db) == ("1", "1", "1")


async def test_a_real_default_and_reply_payload_is_judged(
    db: Database, channel: FakeChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    counting = make(db)
    reactions: list[str] = []

    async def add_reaction(self: Any, emoji: str) -> None:
        reactions.append(emoji)

    monkeypatch.setattr(discord.Message, "add_reaction", add_reaction)
    for message_id, type_ in ((7000, 0), (7001, 19)):
        message = _system_message(message_id, type_, str(message_id - 6999), user=str(message_id))
        assert message.type.value == type_
        await counting.on_message(message)
    assert reactions == ["✅", "✅"]


# --- catch-up after a restart ---


async def start_with_state(db: Database, channel: FakeChannel, upto: int) -> Counting:
    """Count 1..upto live, as the previous run did."""
    counting = make(db)
    for n in range(1, upto + 1):
        await say(counting, channel, str(n), user=n % 2 + 1)
    return counting


def guild_of(channel: FakeChannel) -> Any:
    return SimpleNamespace(
        get_channel=lambda channel_id: channel if channel_id == channel.id else None
    )


def missed(channel: FakeChannel, text: str, user: int, **kwargs: Any) -> FakeMessage:
    message = FakeMessage(text, user=user, channel=channel, **kwargs)
    channel.backlog.append(message)
    return message


async def test_every_message_in_the_channel_stores_the_last_message_id(
    db: Database, channel: FakeChannel
) -> None:
    counting = make(db)
    right = await say(counting, channel, "1", user=1)
    assert db.get_setting(LAST_MESSAGE_KEY) == str(right.id)
    wrong = await say(counting, channel, "5", user=2)
    assert db.get_setting(LAST_MESSAGE_KEY) == str(wrong.id)
    start_wrong = await say(counting, channel, "4", user=2)  # count is 0 now
    assert db.get_setting(LAST_MESSAGE_KEY) == str(start_wrong.id)
    chat = await say(counting, channel, "hello", user=3)
    assert db.get_setting(LAST_MESSAGE_KEY) == str(chat.id)


async def test_missed_numbers_are_caught_up_and_the_next_live_number_is_right(
    db: Database, channel: FakeChannel
) -> None:
    counting = await start_with_state(db, channel, 2)
    a = missed(channel, "3", user=2)
    chat = missed(channel, "gg", user=3)
    b = missed(channel, "4", user=1)
    await counting.catch_up(guild_of(channel))  # type: ignore[arg-type]
    assert [a.reactions, chat.reactions, b.reactions] == [["✅"], [], ["✅"]]
    assert db.get_setting(LAST_MESSAGE_KEY) == str(b.id)
    live = await say(counting, channel, "5", user=2)
    assert live.reactions == ["✅"]
    assert channel.sent == []


async def test_a_break_during_downtime_gets_a_cross_and_the_line(
    db: Database, channel: FakeChannel
) -> None:
    counting = await start_with_state(db, channel, 2)
    bad = missed(channel, "9", user=3)
    await counting.catch_up(guild_of(channel))  # type: ignore[arg-type]
    assert bad.reactions == ["❌"]
    assert channel.sent == ["<@3> broke the count at **2**. Next number is **1**. Record: **2**."]
    assert state(db) == ("0", None, "2")


async def test_system_messages_in_the_backlog_are_not_judged(
    db: Database, channel: FakeChannel
) -> None:
    counting = await start_with_state(db, channel, 1)
    thread = missed(channel, "2", user=3, type=discord.MessageType.thread_created)
    await counting.catch_up(guild_of(channel))  # type: ignore[arg-type]
    assert thread.reactions == [] and state(db) == ("1", "2", "1")


async def test_with_no_stored_id_nothing_is_read(
    db: Database, channel: FakeChannel, caplog: pytest.LogCaptureFixture
) -> None:
    counting = make(db)
    missed(channel, "1", user=1)
    with caplog.at_level(logging.ERROR):
        await counting.catch_up(guild_of(channel))  # type: ignore[arg-type]
    assert channel.history_calls == []
    assert caplog.records == []
    assert state(db) == (None, None, None)


async def test_catch_up_is_off_when_background_jobs_are_off(
    db: Database, channel: FakeChannel
) -> None:
    await start_with_state(db, channel, 1)
    counting = make(db, background_jobs=False)
    missed(channel, "2", user=1)
    await counting.catch_up(guild_of(channel))  # type: ignore[arg-type]
    assert channel.history_calls == []


async def test_catch_up_reads_after_the_stored_id(db: Database, channel: FakeChannel) -> None:
    counting = await start_with_state(db, channel, 1)
    await counting.catch_up(guild_of(channel))  # type: ignore[arg-type]
    (call,) = channel.history_calls
    assert call["after"].id == int(db.get_setting(LAST_MESSAGE_KEY) or 0)


async def test_live_messages_wait_for_the_catch_up_and_are_judged_after_it_in_order(
    db: Database, channel: FakeChannel
) -> None:
    counting = await start_with_state(db, channel, 1)
    gate = asyncio.Event()
    old = missed(channel, "2", user=1, gate=gate)  # its reaction holds the catch-up
    counting.hold()
    catch = asyncio.create_task(counting.catch_up(guild_of(channel)))  # type: ignore[arg-type]
    live3 = FakeMessage("3", user=2, channel=channel)
    live4 = FakeMessage("4", user=1, channel=channel)
    tasks = [
        asyncio.create_task(counting.on_message(live3)),  # type: ignore[arg-type]
        asyncio.create_task(counting.on_message(live4)),  # type: ignore[arg-type]
    ]
    for _ in range(5):
        await asyncio.sleep(0)
    assert live3.reactions == [] and live4.reactions == []
    gate.set()
    await asyncio.gather(catch, *tasks)
    assert old.reactions == ["✅"]
    assert live3.reactions == ["✅"] and live4.reactions == ["✅"]
    assert state(db) == ("4", "1", "4")


async def test_a_message_already_judged_is_not_judged_twice(
    db: Database, channel: FakeChannel
) -> None:
    counting = await start_with_state(db, channel, 1)
    both = missed(channel, "2", user=1)
    # The same message arrives live while the catch-up is reading it.
    counting.hold()
    live = asyncio.create_task(counting.on_message(both))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    await counting.catch_up(guild_of(channel))  # type: ignore[arg-type]
    await live
    assert both.reactions == ["✅"]
    assert channel.sent == []
    assert state(db) == ("2", "1", "2")
    again = await say(counting, channel, "3", user=2)
    assert again.reactions == ["✅"]


async def test_a_history_failure_is_logged_and_live_counting_still_works(
    db: Database, channel: FakeChannel, caplog: pytest.LogCaptureFixture
) -> None:
    counting = await start_with_state(db, channel, 1)
    channel.history_error = forbidden()
    counting.hold()
    waiting = FakeMessage("2", user=1, channel=channel)
    task = asyncio.create_task(counting.on_message(waiting))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    with caplog.at_level(logging.ERROR):
        await counting.catch_up(guild_of(channel))  # type: ignore[arg-type]
    await task
    assert any("could not catch up" in r.getMessage() for r in caplog.records)
    assert waiting.reactions == ["✅"]
    later = await say(counting, channel, "3", user=2)
    assert later.reactions == ["✅"]
