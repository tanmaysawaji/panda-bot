"""Catching up after downtime: voice time, messages, welcomes, late posts and games."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import discord
import pytest

from panda import catchup
from panda.activity import PACIFIC
from panda.bamboo import (
    HISTORY_KEEP_S,
    MESSAGE_RANGES_KEY,
    VOICE_PAID_KEY,
    VOICE_RANGES_KEY,
    BambooService,
)
from panda.birthdays import SINCE_KEY as BIRTHDAY_SINCE
from panda.birthdays import BirthdayService
from panda.catchup import RETRY_TRIES, Retry, ranges, surely_unsent
from panda.checks import COMMANDS_CHANNEL_KEY
from panda.db import Database
from panda.events import EventReminders
from panda.quotes import SINCE_KEY as QUOTE_SINCE
from panda.recap import SINCE_KEY as RECAP_SINCE
from panda.recap import RecapService
from panda.setup import GENERAL_CHANNEL_KEY
from panda.valorant.api import HistoryEntry, MmrHistory
from panda.valorant.service import CHECKED_KEY
from panda.welcome import JOIN_RANGES_KEY, Welcome
from tests import test_birthdays as birthdays
from tests import test_events as events
from tests import test_quotes as quotes
from tests import test_recap as recap
from tests.interaction_fakes import forbidden, server_error
from tests.test_bamboo import (
    GUILD_ID,
    FakeClientBot,
    FakeGuild,
    FakeMember,
    FakeVoice,
    message,
    voice_room,
)
from tests.test_valorant_service import MAIN, MATE, MATCH, Env
from tests.valorant_fakes import Clock


@dataclass
class Gap:
    start: int
    end: int
    reason: str = "restart"


def pt(month: int, day: int, hour: int = 12, minute: int = 0, second: int = 0, year: int = 2026) -> int:
    return int(datetime(year, month, day, hour, minute, second, tzinfo=PACIFIC).timestamp())


def no_connection() -> Exception:
    key = SimpleNamespace(host="discord.com", port=443, ssl=True, is_ssl=True)
    return aiohttp.ClientConnectorError(key, OSError("no network"))  # type: ignore[arg-type]


def rate_limited() -> discord.HTTPException:
    return discord.HTTPException(SimpleNamespace(status=429, reason="Too Many"), "slow down")


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(COMMANDS_CHANNEL_KEY, "700")
    database.set_setting(GENERAL_CHANNEL_KEY, "800")
    yield database
    database.close()


def test_only_sure_failures_give_a_claim_back() -> None:
    assert surely_unsent(forbidden()) and surely_unsent(rate_limited())
    assert surely_unsent(no_connection())
    assert not surely_unsent(server_error())
    assert not surely_unsent(aiohttp.ServerDisconnectedError())
    assert not surely_unsent(OSError("reset"))


async def test_a_retry_runs_until_it_succeeds_and_gives_up_in_the_end() -> None:
    clock = Clock(0)
    answers = [False, False, True]

    async def attempt() -> bool:
        return answers.pop(0)

    retry = Retry("x", attempt, clock.sleep)
    retry.schedule()
    retry.schedule()
    await retry._task  # type: ignore[misc]
    assert answers == [] and clock.t == 3 * catchup.RETRY_S

    async def never() -> bool:
        return False

    retry = Retry("x", never, clock.sleep)
    retry.schedule()
    await retry._task  # type: ignore[misc]
    assert clock.t == (3 + RETRY_TRIES) * catchup.RETRY_S
    await retry.close()


# Voice


class Voice:
    """A bamboo service with two people in a voice channel."""

    def __init__(self, db: Database, start: int) -> None:
        self.db = db
        self.clock = Clock(start)
        self.guild = FakeGuild()
        self.guild.text_channels = []  # type: ignore[attr-defined]
        self.guild.stage_channels = []  # type: ignore[attr-defined]
        self.guild.threads = []  # type: ignore[attr-defined]
        self.guild.forums = []  # type: ignore[attr-defined]
        self.ann, self.bob = FakeMember(1), FakeMember(2)
        self.room = voice_room(self.guild, 50, self.ann, self.bob)
        self.service = self.restart()

    def restart(self) -> BambooService:
        bot = FakeClientBot(self.db, self.guild)
        self.service = BambooService(bot, clock=self.clock, sleep=self.clock.sleep)  # type: ignore[arg-type]
        self.guild.voice_channels = [self.room]
        return self.service

    async def tick(self, at: int) -> None:
        self.clock.t = at
        await self.service.tick()

    async def gap(self, start: int, end: int, *, caught_at: int | None = None) -> None:
        self.clock.t = caught_at or end + 1
        catchup.add_range(self.db, VOICE_RANGES_KEY, start, end)
        self.service._catch_up_voice()

    def paid(self, user_id: int = 1) -> int:
        """Voice minutes paid, from the ledger."""
        row = self.db._conn.execute(
            "SELECT COALESCE(SUM(delta), 0) FROM bamboo_ledger WHERE reason = 'voice' AND user_id = ?",
            (user_id,),
        ).fetchone()
        return row[0] // 10

    def seconds(self) -> dict[str, int]:
        rows = self.db._conn.execute(
            "SELECT day, voice_seconds FROM activity_daily WHERE user_id = 1 ORDER BY day"
        )
        return {r[0]: r[1] for r in rows}


T = pt(12, 26, 14)


@pytest.mark.parametrize(
    ("length", "minutes"), [(20, 0), (300, 5), (5 * 3600, 60), (3 * 86400, 60)]
)
async def test_a_gap_pays_voice_time_up_to_an_hour(db: Database, length: int, minutes: int) -> None:
    v = Voice(db, T)
    await v.tick(T)
    await v.gap(T, T + length)
    assert v.paid(1) == v.paid(2) == 1 + minutes
    assert v.seconds()["2026-12-26"] == 60 * (1 + minutes)


async def test_running_a_gap_again_pays_nothing_more(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    await v.gap(T, T + 5 * 3600)
    v.restart()
    await v.gap(T, T + 5 * 3600)
    assert v.paid() == 61


async def test_only_those_earning_before_and_after_are_paid(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    cat, dan = FakeMember(3), FakeMember(4)
    v.room.members = [v.ann, cat, dan]
    v.guild.members += [cat, dan]
    v.bob.voice = FakeVoice(self_deaf=True)
    await v.gap(T, T + 600)
    assert (v.paid(1), v.paid(2), v.paid(3)) == (11, 1, 0)


async def test_minutes_belong_to_the_day_they_happened_in(db: Database) -> None:
    start = pt(12, 26, 23, 55)
    v = Voice(db, start)
    await v.tick(start)
    await v.gap(start, start + 600)
    assert v.seconds() == {"2026-12-26": 60 * 5, "2026-12-27": 60 * 6}
    daily = db._conn.execute("SELECT day FROM bamboo_daily WHERE user_id = 1 ORDER BY day")
    assert [r[0] for r in daily] == ["2026-12-26", "2026-12-27"]
    assert v.paid() == 11


async def test_a_dst_change_inside_a_gap_counts_real_time(db: Database) -> None:
    # 1 November 2026: 01:30 comes twice, so 00:50 to 01:10 the second time is 80 minutes.
    start = pt(11, 1, 0, 50)
    end = int(datetime(2026, 11, 1, 1, 10, fold=1, tzinfo=PACIFIC).timestamp())
    assert end - start == 80 * 60
    v = Voice(db, start)
    await v.tick(start)
    await v.gap(start, end)
    assert v.seconds() == {"2026-11-01": 60 * 61}


async def test_a_tick_between_last_alive_and_the_crash_is_not_paid_again(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T + 20)
    await v.gap(T, T + 320)
    assert v.paid() == 1 + 5


async def test_a_tick_that_came_first_is_not_paid_again(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    await v.tick(T + 301)
    await v.gap(T + 10, T + 300, caught_at=T + 302)
    assert v.paid() == 2 + 3


async def test_the_tick_after_a_catch_up_skips_the_minute_already_paid(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    await v.gap(T, T + 300)
    await v.tick(T + 330)
    assert v.paid() == 6
    await v.tick(T + 390)
    assert v.paid() == 7


async def test_a_stale_tick_says_nothing_about_who_was_earning(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    await v.gap(T + 3600, T + 7200)
    assert v.paid() == 1


async def test_a_tick_with_nobody_earning_counts(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T - 60)
    v.room.members = [v.ann]
    await v.tick(T)
    v.room.members = [v.ann, v.bob]
    await v.gap(T, T + 600)
    assert v.paid() == 1


async def test_two_gaps_in_a_row_are_both_paid_once(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    await v.gap(T, T + 600)
    v.restart()
    # Down again before its first tick.
    await v.gap(T + 620, T + 1220)
    assert v.paid() == 1 + 10 + 10
    assert int(db.get_setting(VOICE_PAID_KEY) or 0) == T + 1220


async def test_a_crash_while_paying_leaves_nothing_half_paid(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = Voice(db, T)
    await v.tick(T)
    real = db._claim_daily
    calls = []

    def crash(*args: Any) -> bool:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("power cut")
        return real(*args)

    monkeypatch.setattr(db, "_claim_daily", crash)
    with pytest.raises(RuntimeError):
        await v.gap(T, T + 600)
    monkeypatch.undo()
    assert v.paid() == 1 and db.get_setting(VOICE_PAID_KEY) is None
    # The next start reports only its own gap.
    v.restart()
    texts_to_read = v.guild.text_channels  # type: ignore[attr-defined]
    assert texts_to_read == []
    v.clock.t = T + 661
    await v.service.catch_up(Gap(T + 640, T + 660))
    assert v.paid(1) == v.paid(2) == 11
    assert ranges(db, VOICE_RANGES_KEY) == []


async def test_voice_time_owed_for_too_long_is_dropped(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    await v.gap(T, T + 600, caught_at=T + 600 + 901)
    assert v.paid() == 1 and ranges(db, VOICE_RANGES_KEY) == []


async def test_the_services_subscribe_when_they_start(db: Database) -> None:
    listeners: list[Any] = []
    uptime = SimpleNamespace(subscribe=listeners.append)
    v = Voice(db, T)
    v.service._bot.uptime = uptime
    await v.service.start()
    await v.service.close()
    door = Door(db)
    door.bot.uptime = uptime
    door.welcome.start()
    assert listeners == [v.service.catch_up, door.welcome.catch_up]


# Messages


class History:
    """A channel or thread with a history, like discord.py's."""

    def __init__(self, channel_id: int, *messages: Any) -> None:
        self.id = channel_id
        self.messages = list(messages)
        self.error: Exception | None = None
        self.archived: list[History] = []
        self.archive_timestamp = datetime.fromtimestamp(0, timezone.utc)
        self.members: list[Any] = []
        self.type = discord.ChannelType.text

    async def history(
        self, *, limit: int, after: Any, before: Any, oldest_first: bool
    ) -> AsyncIterator[Any]:
        assert oldest_first
        if self.error is not None:
            raise self.error
        inside = [m for m in self.messages if after.id < m.id < before.id]
        for m in sorted(inside, key=lambda m: m.id)[:limit]:
            yield m

    async def archived_threads(self, *, limit: int | None) -> AsyncIterator[History]:
        for thread in self.archived:
            yield thread


def sent(at: int, user: Any, **extra: Any) -> Any:
    when = datetime.fromtimestamp(at, timezone.utc)
    m = message(user, None, created_at=when, **extra)
    m.id = discord.utils.time_snowflake(when) + m.id
    return m


def texts(v: Voice, *channels: History) -> None:
    v.guild.text_channels = list(channels)  # type: ignore[attr-defined]
    v.guild.voice_channels = []


async def catch_up(v: Voice, start: int, end: int) -> None:
    v.clock.t = end + 1
    await v.service.catch_up(Gap(start, end))


def messages_paid(db: Database, user_id: int = 1) -> int:
    row = db._conn.execute(
        "SELECT COUNT(*) FROM bamboo_ledger WHERE reason = 'message' AND user_id = ?", (user_id,)
    ).fetchone()
    return row[0]


@pytest.mark.parametrize("length", [20, 300, 5 * 3600, 3 * 86400])
async def test_missed_messages_earn_by_the_live_rules(db: Database, length: int) -> None:
    v = Voice(db, T)
    ann = v.ann
    end = T + length
    texts(
        v,
        History(
            1,
            sent(T + 1, ann),
            sent(T + 11, ann),  # within a minute
            sent(T + 2, v.bob),
            sent(T + 3, FakeMember(9, bot=True)),
            sent(T + 4, FakeMember(8), type=discord.MessageType.pins_add),
            sent(T - 600, ann),  # before the gap
            sent(end + 600, ann),  # delivered live
        ),
        History(2, sent(T + 7, ann)),
    )
    await catch_up(v, T, end)
    assert (messages_paid(db, 1), messages_paid(db, 2)) == (1, 1)
    assert messages_paid(db, 9) == messages_paid(db, 8) == 0
    assert db.bamboo_balance(2) == 250 + 5
    assert db.activity_totals(1) == (0, 1)
    assert ranges(db, MESSAGE_RANGES_KEY) == []


async def test_missed_messages_keep_their_day_and_bonus(db: Database) -> None:
    v = Voice(db, T)
    start = pt(12, 26, 23, 58)
    texts(v, History(1, sent(start + 60, v.ann), sent(start + 180, v.ann), sent(start + 300, v.ann)))
    await catch_up(v, start, start + 600)
    assert db.bamboo_balance(1) == 2 * 250 + 3 * 5


async def test_the_bonus_is_given_once_whichever_path_is_first(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    texts(v, History(1, sent(T + 30, v.ann)))
    v.room.history = History(50).history  # type: ignore[attr-defined]
    v.guild.voice_channels = [v.room]
    await catch_up(v, T, T + 300)
    assert db.bamboo_balance(1) == 250 + 5 + 10 * (1 + 5)


@pytest.mark.parametrize("live_first", [True, False])
async def test_catch_up_and_live_messages_never_count_twice(db: Database, live_first: bool) -> None:
    v = Voice(db, T)
    guild = SimpleNamespace(id=GUILD_ID)
    early = sent(T + 10, v.ann)  # counted live before the crash
    late = sent(T + 290, v.ann)  # delivered live and also in the history
    after = sent(T + 320, v.ann)  # 30 seconds after `late`
    early.guild = late.guild = after.guild = guild
    v.clock.t = T + 10
    await v.service.on_message(early)
    texts(v, History(1, early, late))

    async def live() -> None:
        v.clock.t = T + 320
        await v.service.on_message(late)
        await v.service.on_message(after)

    async def gap() -> None:
        await catch_up(v, T + 5, T + 300)

    for step in (live, gap) if live_first else (gap, live):
        await step()
    await gap()
    assert messages_paid(db) == 2
    assert db.activity_totals(1) == (0, 2)


async def test_a_message_delivered_late_is_not_paid_again_from_history(db: Database) -> None:
    v = Voice(db, T)
    late = sent(T + 100, v.ann)
    late.guild = SimpleNamespace(id=GUILD_ID)
    v.clock.t = T + 320
    await v.service.on_message(late)
    texts(v, History(1, late))
    await catch_up(v, T, T + 300)
    assert messages_paid(db) == 1


async def test_messages_from_just_before_a_late_noticed_gap_are_read(db: Database) -> None:
    v = Voice(db, T)
    texts(v, History(1, sent(T - 90, v.ann)))
    await catch_up(v, T, T + 300)
    assert messages_paid(db) == 1


async def test_a_crash_half_way_through_messages_runs_again(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    v = Voice(db, T)
    texts(v, History(1, sent(T + 1, v.ann), sent(T + 2, v.bob)))
    real = db._add_message
    calls = []

    def crash(conn: Any, user_id: int, day: str) -> None:
        calls.append(1)
        if len(calls) == 2:
            raise RuntimeError("power cut")
        real(conn, user_id, day)

    monkeypatch.setattr(db, "_add_message", crash)
    with pytest.raises(RuntimeError):
        await catch_up(v, T, T + 300)
    monkeypatch.undo()
    assert messages_paid(db, 1) == 0 and ranges(db, MESSAGE_RANGES_KEY) == [(T, T + 300)]
    # The next start reports only its own gap.
    v.restart()
    texts(v, History(1, sent(T + 1, v.ann), sent(T + 2, v.bob)))
    await catch_up(v, T + 400, T + 420)
    assert messages_paid(db, 1) == messages_paid(db, 2) == 1
    assert ranges(db, MESSAGE_RANGES_KEY) == []


async def test_one_failing_channel_is_tried_again(db: Database) -> None:
    v = Voice(db, T)
    good, bad = History(1, sent(T + 1, v.ann)), History(2, sent(T + 200, v.ann))
    bad.error = server_error()
    texts(v, bad, good)
    await catch_up(v, T, T + 300)
    assert messages_paid(db) == 1 and ranges(db, MESSAGE_RANGES_KEY) == [(T, T + 300)]
    assert v.service._history_retry._task is not None
    bad.error = None
    assert await v.service._catch_up_messages() is True
    assert messages_paid(db) == 2 and ranges(db, MESSAGE_RANGES_KEY) == []
    await v.service.close()


async def test_a_channel_panda_cannot_read_is_not_tried_again(db: Database) -> None:
    v = Voice(db, T)
    bad = History(2)
    bad.error = forbidden()
    texts(v, bad)
    await catch_up(v, T, T + 300)
    assert ranges(db, MESSAGE_RANGES_KEY) == []


async def test_threads_voice_chats_and_archived_threads_are_read(db: Database) -> None:
    v = Voice(db, T)
    people = [FakeMember(n) for n in range(11, 17)]
    old, new = History(5, sent(T + 1, people[4])), History(4, sent(T + 1, people[3]))
    new.archive_timestamp = datetime.fromtimestamp(T + 100, timezone.utc)
    old.archive_timestamp = datetime.fromtimestamp(T - 100, timezone.utc)
    text = History(1, sent(T + 1, people[0]))
    text.archived = [new, old]
    texts(v, text)
    v.guild.voice_channels = [History(2, sent(T + 1, people[1]))]  # type: ignore[list-item]
    v.guild.threads = [History(3, sent(T + 1, people[2]))]  # type: ignore[attr-defined]
    forum = History(6)
    forum.archived = [History(7, sent(T + 1, people[5]))]
    forum.archived[0].archive_timestamp = new.archive_timestamp
    v.guild.forums = [forum]  # type: ignore[attr-defined]
    await catch_up(v, T, T + 300)
    assert [messages_paid(db, p.id) for p in people] == [1, 1, 1, 1, 0, 1]


async def test_history_is_bounded(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("panda.bamboo.HISTORY_LIMIT", 2)
    v = Voice(db, T)
    people = [FakeMember(n) for n in (11, 12, 13)]
    texts(v, History(1, sent(T + 1, people[0]), sent(T + 2, people[1])), History(2, sent(T + 3, people[2])))
    await catch_up(v, T, T + 300)
    assert [messages_paid(db, p.id) for p in people] == [1, 1, 0]
    assert ranges(db, MESSAGE_RANGES_KEY) == []


async def test_a_very_old_range_is_dropped(db: Database) -> None:
    v = Voice(db, T)
    catchup.add_range(db, MESSAGE_RANGES_KEY, T - 10, T)
    texts(v, History(1, sent(T - 5, v.ann)))
    v.clock.t = T + HISTORY_KEEP_S + 1
    assert await v.service._catch_up_messages() is True
    assert messages_paid(db) == 0 and ranges(db, MESSAGE_RANGES_KEY) == []


# Welcomes


class Joiner:
    def __init__(self, user_id: int, joined_at: int, guild: Any, *, bot: bool = False) -> None:
        self.id = user_id
        self.bot = bot
        self.pending = False
        self.guild = guild
        self.mention = f"<@{user_id}>"
        self.roles: list[Any] = []
        self.joined_at = datetime.fromtimestamp(joined_at, timezone.utc)

    async def add_roles(self, role: Any, **_: Any) -> None:
        self.roles.append(role)


class Door:
    def __init__(self, db: Database) -> None:
        db.set_setting("gamer_role_id", "20")
        self.db = db
        self.clock = Clock(T + 1000)
        self.posts: list[str] = []
        self.error: Exception | None = None
        self.role = SimpleNamespace(id=20)
        self.guild = SimpleNamespace(
            id=GUILD_ID,
            name="Boys",
            unavailable=False,
            chunked=True,
            members=[],
            get_channel=lambda cid: SimpleNamespace(send=self.send) if cid == 800 else None,
            get_role=lambda rid: self.role,
        )
        self.bot = SimpleNamespace(
            db=db,
            config=SimpleNamespace(guild_id=GUILD_ID, background_jobs=True),
            get_guild=lambda gid: self.guild,
        )
        self.welcome = self.restart()

    def restart(self) -> Welcome:
        self.welcome = Welcome(self.bot, clock=self.clock, sleep=self.never)
        return self.welcome

    async def never(self, seconds: float) -> None:
        await asyncio.Event().wait()

    async def send(self, text: str, **_: Any) -> None:
        if self.error is not None:
            raise self.error
        self.posts.append(text.split("!")[0])

    def join(self, user_id: int, at: int, **kwargs: Any) -> Joiner:
        member = Joiner(user_id, at, self.guild, **kwargs)
        self.guild.members.append(member)
        return member


async def test_those_who_joined_in_the_gap_are_welcomed_once(db: Database) -> None:
    door = Door(db)
    early = door.join(1, T - 600)
    one = door.join(2, T + 10)
    door.join(3, T + 20, bot=True)
    two = door.join(4, T + 30)
    await door.welcome.catch_up(Gap(T, T + 300))
    door.restart()
    await door.welcome.catch_up(Gap(T, T + 300))
    assert door.posts == ["Welcome <@2> to **Boys**", "Welcome <@4> to **Boys**"]
    assert one.roles == two.roles == [door.role] and early.roles == []
    assert ranges(db, JOIN_RANGES_KEY) == []


@pytest.mark.parametrize("live_first", [True, False])
async def test_a_live_welcome_and_catch_up_never_both_post(db: Database, live_first: bool) -> None:
    door = Door(db)
    member = door.join(2, T + 10)

    async def live() -> None:
        await door.welcome.on_member_join(member)  # type: ignore[arg-type]

    async def gap() -> None:
        await door.welcome.catch_up(Gap(T, T + 300))

    for step in (live, gap) if live_first else (gap, live):
        await step()
    assert len(door.posts) == 1 and member.roles == [door.role]


async def test_a_gamer_taken_away_is_not_given_back(db: Database) -> None:
    door = Door(db)
    member = door.join(2, T + 10)
    await door.welcome.catch_up(Gap(T, T + 300))
    member.roles.clear()
    await door.welcome.catch_up(Gap(T, T + 300))
    assert member.roles == []


async def test_a_welcome_that_surely_failed_is_sent_later(db: Database) -> None:
    door = Door(db)
    door.join(2, T + 10)
    door.error = no_connection()
    await door.welcome.catch_up(Gap(T, T + 300))
    assert ranges(db, JOIN_RANGES_KEY) != []
    door.error = None
    assert await door.welcome._welcome_owed() is True
    assert len(door.posts) == 1
    await door.welcome.close()


async def test_a_live_welcome_that_surely_failed_is_owed(db: Database) -> None:
    door = Door(db)
    member = door.join(2, T + 10)
    door.error = rate_limited()
    await door.welcome.on_member_join(member)  # type: ignore[arg-type]
    door.error = None
    assert await door.welcome._welcome_owed() is True
    assert len(door.posts) == 1
    await door.welcome.close()


async def test_an_unclear_failure_is_not_sent_again(db: Database) -> None:
    door = Door(db)
    door.join(2, T + 10)
    door.error = server_error()
    await door.welcome.catch_up(Gap(T, T + 300))
    door.error = None
    await door.welcome.catch_up(Gap(T, T + 300))
    assert door.posts == []


async def test_welcomes_wait_for_the_member_list(db: Database) -> None:
    door = Door(db)
    door.join(2, T + 10)
    door.guild.chunked = False
    await door.welcome.catch_up(Gap(T, T + 300))
    assert door.posts == [] and ranges(db, JOIN_RANGES_KEY) != []
    await door.welcome.close()


async def test_a_crash_half_way_through_welcomes_is_finished_by_the_next_start(
    db: Database,
) -> None:
    door = Door(db)
    for n in (2, 3, 4):
        door.join(n, T + n)
    real = door.send

    async def crash(text: str, **kwargs: Any) -> None:
        if "<@3>" in text:
            raise asyncio.CancelledError
        await real(text)

    door.send = crash  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await door.welcome.catch_up(Gap(T, T + 300))
    door.send = real  # type: ignore[method-assign]
    door.restart()
    # This start's gap holds none of them.
    await door.welcome.catch_up(Gap(T + 500, T + 520))
    # 3 was claimed when the crash came: lost rather than risked twice.
    assert door.posts == ["Welcome <@2> to **Boys**", "Welcome <@4> to **Boys**"]
    assert ranges(db, JOIN_RANGES_KEY) == []


# Event reminders


async def test_a_reminder_that_surely_reached_nobody_is_retried(db: Database) -> None:
    h = events.Harness(db, events.START - 600)
    user = events.FakeUser(1, error=no_connection())
    h.add(events.FakeEvent(users=[user]))
    real_sleep = h.clock.sleep

    async def sleep(seconds: float) -> None:
        await real_sleep(seconds)
        if h.clock.t >= events.START - 360:
            user.error = None

    h.service = EventReminders(h.bot, clock=h.clock, sleep=sleep)
    await h.service.start()
    await h.spin(events.START)
    [(text, _)] = user.sent
    assert "starts in 6 minutes" in text
    assert db.has_event_reminder(events.EVENT_ID, events.START)
    await h.service.close()


async def test_a_failing_guest_list_is_retried_until_the_start(db: Database) -> None:
    h = events.Harness(db, events.START - 600)
    event = h.add(events.FakeEvent(users=[events.FakeUser(1)]))
    event.fetch_error = no_connection()
    await h.service.start()
    await h.spin(events.START)
    assert h.clock.t >= events.START and not db.has_event_reminder(events.EVENT_ID, events.START)
    await h.service.close()


@pytest.mark.parametrize("error", [forbidden(), server_error()])
async def test_closed_dms_and_unclear_failures_are_not_retried(db: Database, error: Exception) -> None:
    h = events.Harness(db, events.START - 600)
    h.add(events.FakeEvent(users=[events.FakeUser(1, error=error)]))
    await h.service.start()
    await h.spin(events.START)
    assert db.has_event_reminder(events.EVENT_ID, events.START)
    await h.service.close()


async def test_a_partly_sent_reminder_is_not_retried(db: Database) -> None:
    h = events.Harness(db, events.START - 600)
    ok, bad = events.FakeUser(1), events.FakeUser(2, error=no_connection())
    h.add(events.FakeEvent(users=[ok, bad]))
    await h.service.start()
    await h.spin(events.START)
    assert len(ok.sent) == 1 and db.has_event_reminder(events.EVENT_ID, events.START)
    await h.service.close()


async def test_an_event_moved_to_short_notice_stays_unreminded_after_a_restart(db: Database) -> None:
    h = events.Harness(db, events.START - 3600)
    user = events.FakeUser(1)
    event = h.add(events.FakeEvent(users=[user], created=events.START - 86400))
    await h.service.start()
    before = event.move(events.START - 3300)
    await h.service.on_scheduled_event_update(before, event)
    await h.service.close()
    again = EventReminders(h.bot, clock=h.clock, sleep=h.clock.sleep)
    await again.start()
    assert again._tasks == {} and user.sent == []
    await again.close()


# Birthdays


BIRTHDAY = "\U0001f382 Happy birthday <@1>!"
BELATED = "\U0001f382 Happy belated birthday <@1>!"


def birthday_harness(db: Database, start: int, *, since: str = "2026-12-01") -> Any:
    db.set_setting(BIRTHDAY_SINCE, since)
    return birthdays.Harness(db, start, birthdays.FakeMember(1))


@pytest.mark.parametrize(
    ("day", "expected"),
    [(24, [BIRTHDAY]), (25, [BELATED]), (31, [BELATED])],
)
async def test_birthdays_are_posted_up_to_a_week_late(
    db: Database, day: int, expected: list[str]
) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = birthday_harness(db, pt(12, day, 15))
    await h.run(pt(12, day, 16))
    await h.run(pt(12, day, 17))
    assert h.texts == expected


async def test_eight_days_late_is_too_late(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = birthday_harness(db, pt(1, 1, 15, year=2027))
    await h.run(pt(1, 1, 16, year=2027))
    assert h.texts == []


async def test_a_birthday_set_after_its_day_is_not_posted(db: Database) -> None:
    db.set_birthday(1, 12, 24, pt(12, 24, 10))
    h = birthday_harness(db, pt(12, 26, 15))
    await h.run(pt(12, 26, 16))
    assert h.texts == []


async def test_the_first_run_posts_nothing_from_earlier_days(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = birthdays.Harness(db, pt(12, 26, 15), birthdays.FakeMember(1))
    await h.run(pt(12, 28, 16))
    assert h.texts == [] and db.get_setting(BIRTHDAY_SINCE) == "2026-12-26"


@pytest.mark.parametrize("error", [forbidden(), rate_limited(), no_connection()])
async def test_a_birthday_that_surely_failed_is_sent_later(db: Database, error: Exception) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = birthday_harness(db, pt(12, 24, 9))
    h.channel.error = error
    service = BirthdayService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    await service.start()
    await h.spin(pt(12, 24, 9, 4))
    h.channel.error = None
    await h.spin(pt(12, 24, 10))
    await service.close()
    assert h.texts == [BIRTHDAY]
    assert h.channel.posts[0][1] <= pt(12, 24, 9, 10)


async def test_a_crash_half_way_through_birthdays_posts_the_rest(db: Database) -> None:
    db.set_setting(BIRTHDAY_SINCE, "2026-12-01")
    for n in (1, 2, 3):
        db.set_birthday(n, 12, 24, 0)
    h = birthdays.Harness(db, pt(12, 24, 9), *(birthdays.FakeMember(n) for n in (1, 2, 3)))
    real = h.channel.send
    crashed = []

    async def crash(content: str, **kwargs: Any) -> None:
        if "<@2>" in content and not crashed:
            crashed.append(1)
            raise asyncio.CancelledError
        await real(content)

    h.channel.send = crash  # type: ignore[method-assign]
    service = BirthdayService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    await service.start()
    for _ in range(10):
        await asyncio.sleep(0)
    await service.close()
    await h.run(pt(12, 24, 12))
    assert h.texts == [BIRTHDAY, BIRTHDAY.replace("<@1>", "<@3>")]


# Recap and quote of the month

SUNDAY_SLOT = pt(12, 27, 20)


def recap_harness(db: Database, start: int, since: str = "2026-12-01") -> Any:
    db.set_setting(RECAP_SINCE, since)
    db.add_voice_seconds([1], "2026-12-25", 3600)
    return recap.Harness(db, start, (1, "Ann"))


@pytest.mark.parametrize("start", [pt(12, 28, 9), pt(1, 3, 19, year=2027)])
async def test_a_missed_recap_is_posted_late_for_its_own_week(db: Database, start: int) -> None:
    h = recap_harness(db, start)
    db.add_voice_seconds([1], "2026-12-28", 7200)
    await h.run(start + 3600)
    [embed] = h.channel.embeds[:1]
    assert "**1.0 h** in voice" in recap.fields(embed)["Voice"]
    assert len(h.channel.embeds) == 1
    assert db.has_recap_week("2026-12-27")


async def test_an_old_recap_is_not_posted_on_the_first_run(db: Database) -> None:
    db.add_voice_seconds([1], "2026-12-25", 3600)
    h = recap.Harness(db, pt(12, 28, 9), (1, "Ann"))
    await h.run(pt(12, 28, 12))
    assert h.channel.embeds == []


async def test_a_recap_that_surely_failed_is_sent_later(db: Database) -> None:
    h = recap_harness(db, SUNDAY_SLOT)
    h.channel.error = no_connection()
    service = RecapService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    await service.start()
    for _ in range(20):
        await asyncio.sleep(0)
        if h.clock.t > SUNDAY_SLOT:
            break
    h.channel.error = None
    for _ in range(50):
        await asyncio.sleep(0)
    await service.close()
    assert len(h.channel.embeds) == 1


@pytest.mark.parametrize("ready_after", [3, None])
async def test_a_late_recap_waits_a_while_for_missed_games(
    db: Database, ready_after: int | None
) -> None:
    h = recap_harness(db, pt(12, 28, 9))
    valorant = SimpleNamespace(caught_up=False)
    h.bot.valorant = valorant
    real_sleep = h.clock.sleep

    async def sleep(seconds: float) -> None:
        await real_sleep(seconds)
        if ready_after and h.clock.t >= pt(12, 28, 9) + ready_after * 60:
            valorant.caught_up = True

    h.clock.sleep = sleep  # type: ignore[method-assign]
    await h.run(pt(12, 28, 12))
    assert h.channel.times == [pt(12, 28, 9) + 60 * (ready_after or 15)]


async def test_a_recap_interrupted_while_waiting_is_posted_after_the_restart(
    db: Database,
) -> None:
    h = recap_harness(db, pt(12, 28, 9))
    h.bot.valorant = SimpleNamespace(caught_up=False)
    service = RecapService(h.bot, clock=h.clock, sleep=asyncio.sleep)
    await service.start()
    await asyncio.sleep(0)
    await service.close()
    assert h.channel.embeds == []
    await h.run(pt(12, 28, 12))
    assert len(h.channel.embeds) == 1


def quote_harness(db: Database, start: int, since: str | None = "2026-10-01") -> Any:
    if since:
        db.set_setting(QUOTE_SINCE, since)
    quotes.save(db)
    return quotes.Harness(db, start)


async def test_a_missed_quote_is_posted_until_the_next_is_due(db: Database) -> None:
    h = quote_harness(db, pt(12, 20))
    await h.run(pt(12, 20) + 3600)
    await h.run(pt(12, 20) + 7200)
    assert len(h.texts) == 1 and list(db.list_quote_months()) == ["2026-11"]


async def test_an_old_quote_is_not_posted_on_the_first_run(db: Database) -> None:
    h = quote_harness(db, pt(12, 20), since=None)
    await h.run(pt(12, 20) + 3600)
    assert h.texts == []


async def test_a_quote_that_surely_failed_is_sent_later(db: Database) -> None:
    h = quote_harness(db, pt(12, 20))
    h.channel.error = forbidden()
    await h.run(pt(12, 20) + 400)
    assert db.list_quote_months() == {}
    h.channel.error = None
    await h.run(pt(12, 20) + 800)
    assert len(h.texts) == 1


async def test_a_quote_interrupted_before_it_was_claimed_is_posted_after_the_restart(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    h = quote_harness(db, pt(12, 20))

    def crash(*_: Any) -> bool:
        raise RuntimeError("power cut")

    monkeypatch.setattr(db, "claim_quote_month", crash)
    await h.run(pt(12, 20) + 60)
    monkeypatch.undo()
    assert h.texts == []
    await h.run(pt(12, 20) + 7200)
    assert len(h.texts) == 1


# Valorant

DAY = 86400


def game(match_id: str, started_at: int) -> HistoryEntry:
    return HistoryEntry(match_id, "Sunset", started_at, 10, 27, "Radiant", 1000, 3000)


class Stored:
    """A `FakeClient` environment in which every game can be fetched."""

    def __init__(self, env: Env) -> None:
        self.env = env
        env.link(10, MAIN, "Main", linked_at=MATCH.started_at - DAY)
        self.games: dict[str, HistoryEntry] = {}

    def add(self, match_id: str, started_at: int) -> HistoryEntry:
        self.env.client.matches[match_id] = replace(
            MATCH, match_id=match_id, started_at=started_at, map_name=match_id
        )
        self.games[match_id] = game(match_id, started_at)
        return self.games[match_id]

    def pages(self, live: list[str], stored: list[str] | None = None) -> None:
        def history(ids: list[str]) -> MmrHistory:
            newest_first = sorted(ids, key=lambda i: -self.games[i].started_at)
            return MmrHistory("Main", "TAG", tuple(self.games[i] for i in newest_first))

        self.env.client.histories[MAIN] = history(live)
        self.env.client.stored[MAIN] = history(stored if stored is not None else live)

    @property
    def maps(self) -> list[str]:
        return [e.title.split(" on ")[1] for e in self.env.recaps]  # type: ignore[union-attr]


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = Env(tmp_path)
    yield e
    e.db.close()


def checked(env: Env, user_id: int = 10) -> int:
    return int(env.db.get_setting(CHECKED_KEY.format(user_id)) or 0)


def outage(env: Env) -> Stored:
    """Five games played while off, of which the live page holds the newest two."""
    s = Stored(env)
    base = MATCH.started_at
    env.db.set_setting(CHECKED_KEY.format(10), str(base - 3 * 3600))
    for n in range(1, 6):
        s.add(f"g{n}", base + n * 3600)
    s.pages(["g4", "g5"], ["g1", "g2", "g3", "g4", "g5"])
    env.clock.t = base + 3 * DAY
    return s


async def test_every_missed_game_is_posted_oldest_first(env: Env) -> None:
    s = outage(env)
    await env.service.run_cycle()
    assert s.maps == ["g1", "g2", "g3", "g4", "g5"]
    assert checked(env) == env.clock.t
    await env.service.run_cycle()
    assert len(env.recaps) == 5 and env.service.caught_up


async def test_games_are_oldest_first_across_players(env: Env) -> None:
    s = Stored(env)
    env.link(11, MATE, "Mate", linked_at=MATCH.started_at - DAY)
    base = MATCH.started_at
    for n in range(1, 5):
        s.add(f"g{n}", base + n * 3600)
    # Each list is one player's, and the matches name only one linked player.
    env.client.histories[MAIN] = MmrHistory("a", "b", (s.games["g4"], s.games["g2"]))
    env.client.histories[MATE] = MmrHistory("c", "d", (s.games["g3"], s.games["g1"]))
    await env.service.run_cycle()
    assert s.maps == ["g1", "g2", "g3", "g4"]


async def test_a_crash_half_way_posts_the_rest_once(env: Env) -> None:
    s = outage(env)
    real = env.channel.send
    count = []

    async def crash(*args: Any, **kwargs: Any) -> Any:
        if kwargs["embed"].title != "Valorant leaderboard":
            count.append(1)
            if len(count) == 3:
                raise asyncio.CancelledError
        return await real(*args, **kwargs)

    env.channel.send = crash  # type: ignore[method-assign]
    with pytest.raises(asyncio.CancelledError):
        await env.service.run_cycle()
    env.channel.send = real  # type: ignore[method-assign]
    await env.service.run_cycle()
    # g3 was claimed when the crash came: lost rather than risked twice.
    assert s.maps == ["g1", "g2", "g4", "g5"]


async def test_a_surely_failed_recap_holds_back_the_later_ones(env: Env) -> None:
    s = outage(env)
    await env.service.publish_leaderboard(force=True)
    before = checked(env)
    env.channel.send_error = no_connection()
    await env.service.run_cycle()
    assert env.client.called("match") == ["g1"]
    assert not env.db.has_valorant_match("g1") and checked(env) == before
    env.channel.send_error = None
    await env.service.run_cycle()
    assert s.maps == ["g1", "g2", "g3", "g4", "g5"]


async def test_an_unclear_recap_failure_stays_claimed(env: Env) -> None:
    s = outage(env)
    await env.service.publish_leaderboard(force=True)
    env.channel.send_error = server_error()
    await env.service.run_cycle()
    env.channel.send_error = None
    await env.service.run_cycle()
    assert s.maps == []


async def test_games_from_before_linking_stay_history(env: Env) -> None:
    s = outage(env)
    env.db._conn.execute("UPDATE valorant_links SET linked_at = ?", (MATCH.started_at + 3 * 3600 - 1,))
    await env.service.run_cycle()
    assert s.maps == ["g3", "g4", "g5"]


async def test_older_stored_games_from_before_the_last_check_are_left_alone(env: Env) -> None:
    s = outage(env)
    s.add("ancient", MATCH.started_at - 10 * 3600)
    s.pages(["g4", "g5"], ["ancient", "g1", "g4", "g5"])
    await env.service.run_cycle()
    assert s.maps == ["g1", "g4", "g5"]


async def test_the_stored_copy_is_only_read_after_a_long_gap(env: Env) -> None:
    s = outage(env)
    env.db.delete_setting(CHECKED_KEY.format(10))
    await env.service.run_cycle()
    assert env.client.called("stored_history") == [] and s.maps == ["g4", "g5"]
    await env.service.run_cycle()
    assert env.client.called("stored_history") == []


async def test_a_failing_stored_copy_is_asked_again(env: Env) -> None:
    s = outage(env)
    before = checked(env)
    env.client.fail.add("stored_history")
    await env.service.run_cycle()
    assert s.maps == ["g4", "g5"] and checked(env) == before
    env.client.fail.clear()
    await env.service.run_cycle()
    assert s.maps == ["g4", "g5", "g1", "g2", "g3"]


async def test_a_failing_match_holds_the_last_check(env: Env) -> None:
    s = outage(env)
    before = checked(env)
    held = env.client.matches.pop("g1")
    await env.service.run_cycle()
    assert checked(env) == before
    env.client.matches["g1"] = held
    await env.service.run_cycle()
    assert s.maps == ["g2", "g3", "g4", "g5", "g1"]


async def test_a_shared_game_is_judged_by_whoever_was_linked_when_it_was_played(env: Env) -> None:
    s = Stored(env)
    base = MATCH.started_at
    env.link(11, MATE, "Mate", linked_at=base + 7200)
    s.add("g1", base + 3600)
    for puuid in (MAIN, MATE):
        env.client.histories[puuid] = MmrHistory("a", "b", (s.games["g1"],))
    await env.service.run_cycle()
    assert s.maps == ["g1"]
