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
    RANK_DAY_KEY,
    RANK_WAIT_S,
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
from panda.stocks import StockService
from panda.valorant.api import HistoryEntry, MmrHistory, ValorantUnavailable
from panda.valorant.service import CHECKED_KEY, FAILURES_KEY, MAX_FAILURES
from panda.welcome import JOIN_MARGIN_S, JOIN_RANGES_KEY, Welcome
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
    # Ticks at T, T + 60 ... T + 300 is what an always-on Panda would have paid.
    assert v.paid() == 6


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
    assert int(db.get_setting(VOICE_PAID_KEY) or 0) == T + 1200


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
    assert v.paid(1) == v.paid(2) == 12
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
            get_member=lambda uid: next((m for m in self.guild.members if m.id == uid), None),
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


async def test_a_recap_minutes_after_its_slot_waits_for_missed_games(db: Database) -> None:
    h = recap_harness(db, SUNDAY_SLOT + 300)
    h.bot.valorant = SimpleNamespace(caught_up=False)
    await h.run(SUNDAY_SLOT + 7200)
    assert h.channel.times == [SUNDAY_SLOT + 300 + 15 * 60]


async def test_a_recap_on_time_does_not_wait(db: Database) -> None:
    h = recap_harness(db, SUNDAY_SLOT - 60)
    h.bot.valorant = SimpleNamespace(caught_up=True)
    await h.run(SUNDAY_SLOT + 60)
    assert h.channel.times == [SUNDAY_SLOT]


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


# After a rollback


class Rolled:
    """A database that an older version, which leaves no marks of its own, also writes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.db = Database(path)
        self.db.set_setting(COMMANDS_CHANNEL_KEY, "700")
        self.db.set_setting(GENERAL_CHANNEL_KEY, "800")

    def old_ledger_row(self, at: int, reason: str = "voice") -> None:
        self.db._conn.execute(
            "INSERT INTO bamboo_ledger (user_id, delta, reason, at) VALUES (1, 10, ?, ?)",
            (reason, at),
        )

    def reopen(self) -> Database:
        self.db.close()
        self.db = Database(self.path)
        return self.db


@pytest.fixture
def rolled(tmp_path: Path) -> Iterator[Rolled]:
    r = Rolled(tmp_path / "rolled.db")
    yield r
    r.db.close()


async def test_a_crash_or_restart_is_not_taken_for_a_rollback(rolled: Rolled) -> None:
    v = Voice(rolled.db, T)
    await v.tick(T)
    await v.gap(T, T + 600)
    await v.service.on_message(message(v.ann, v.guild, at=v.clock.t))  # type: ignore[arg-type]
    await v.service.add(1, 5, "grant")
    market = StockService(FakeClientBot(rolled.db, v.guild), clock=v.clock)
    assert market.seed()
    v.clock.t += 3 * 3600
    assert market.tick() is not None
    for _ in range(2):
        db = rolled.reopen()
        assert catchup.older_version_until(db) == 0
        assert catchup.ran_until(db, T, T + 90000) == T


@pytest.mark.parametrize("reason", ["voice", "message", "daily"])
def test_what_an_older_version_paid_shows_how_long_it_ran(rolled: Rolled, reason: str) -> None:
    rolled.db.bamboo_add(1, 5, "grant", T - 100)
    rolled.old_ledger_row(T + 1800, reason)
    db = rolled.reopen()
    assert catchup.ran_until(db, T, T + 7200) == T + 1800
    assert catchup.ran_until(db, T, T + 900) == T + 900
    assert catchup.ran_until(db, T + 3600, T + 7200) == T + 3600
    # Remembered, though nothing new was written since.
    assert catchup.older_version_until(rolled.reopen()) == T + 1800


async def test_a_quiet_rollback_shows_in_the_market(rolled: Rolled) -> None:
    guild = FakeGuild()
    clock = Clock(T)
    market = StockService(FakeClientBot(rolled.db, guild), clock=clock)
    market.seed()
    hour = (T + 3 * 3600) // 3600
    # The older version moves the market's hour, and only that.
    rolled.db.set_setting("stock_last_hour", str(hour))
    assert catchup.older_version_until(rolled.reopen()) == hour * 3600


async def test_a_rollback_is_not_paid_again(rolled: Rolled) -> None:
    v = Voice(rolled.db, T)
    await v.tick(T)
    for n in range(1, 61):
        rolled.old_ledger_row(T + 30 + n * 60)
    v.db = rolled.reopen()
    v.restart()
    before = v.paid()
    # The tick from before the rollback says nothing about who was earning after it.
    await v.gap(T + 30, T + 3900)
    assert v.paid() == before


async def test_a_short_rollback_is_skipped_and_the_rest_paid(rolled: Rolled) -> None:
    v = Voice(rolled.db, T)
    await v.tick(T)
    rolled.old_ledger_row(T + 100)
    v.db = rolled.reopen()
    v.restart()
    before = v.paid()
    await v.gap(T, T + 600)
    # From the last thing the older version did to now.
    assert v.paid() == before + 8


async def test_a_range_from_before_a_rollback_pays_nothing(rolled: Rolled) -> None:
    v = Voice(rolled.db, T)
    await v.tick(T)
    rolled.old_ledger_row(T + 110)
    v.db = rolled.reopen()
    v.restart()
    before = v.paid()
    await v.gap(T, T + 100, caught_at=T + 400)
    assert v.paid() == before


async def test_messages_an_older_version_counted_are_not_read_again(rolled: Rolled) -> None:
    v = Voice(rolled.db, T)
    rolled.db.bamboo_add(1, 5, "grant", T - 100)
    rolled.old_ledger_row(T + 600, "message")
    v.db = rolled.reopen()
    v.restart()
    cat, dan, eve = FakeMember(11), FakeMember(12), FakeMember(13)
    texts(v, History(1, sent(T + 500, cat), sent(T + 630, dan), sent(T + 700, eve)))
    await catch_up(v, T + 30, T + 3650)
    assert [messages_paid(v.db, m.id) for m in (cat, dan, eve)] == [0, 0, 1]
    # A range that ended before then has nothing left to read.
    texts(v, History(1, sent(T + 20, cat)))
    await catch_up(v, T, T + 100)
    assert messages_paid(v.db, cat.id) == 0


async def test_those_an_older_version_welcomed_are_not_welcomed_again(rolled: Rolled) -> None:
    door = Door(rolled.db)
    rolled.db.bamboo_add(1, 5, "grant", T - 100)
    rolled.old_ledger_row(T + 600)
    door.bot.db = door.db = rolled.reopen()
    door.restart()
    door.join(2, T + 300)
    # It can have run for up to an hour more without leaving a sign.
    door.join(3, T + 600 + 3600)
    door.join(4, T + 600 + 3601)
    await door.welcome.catch_up(Gap(T, T + 4500))
    assert door.posts == ["Welcome <@4> to **Boys**"]


# Voice: from the last tick, and after a connection that resumes


async def test_voice_is_paid_from_the_last_tick_until_they_are_seen(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    await v.gap(T + 40, T + 100, caught_at=T + 130)
    assert v.paid() == 1 + 2


@pytest.mark.parametrize("after", [31, 75])
async def test_a_tick_since_discord_was_last_heard_still_counts_as_before_the_gap(
    db: Database, after: int
) -> None:
    v = Voice(db, T)
    await v.tick(T + after)
    await v.gap(T, T + after + 600)
    assert v.paid() == 1 + 10


async def test_messages_delivered_at_once_are_paid_by_when_they_were_sent(db: Database) -> None:
    v = Voice(db, pt(12, 21, 0, 5))
    for at in (pt(12, 20, 23, 58), pt(12, 20, 23, 59, 30), pt(12, 21, 0, 2)):
        await v.service.on_message(message(v.ann, v.guild, at=at))  # type: ignore[arg-type]
    assert messages_paid(db) == 3
    days = db._conn.execute("SELECT day FROM bamboo_daily ORDER BY day").fetchall()
    assert [d[0] for d in days] == ["2026-12-20", "2026-12-21"]


async def test_a_dev_session_leaves_welcomes_to_prod(db: Database) -> None:
    door = Door(db)
    member = door.join(2, T + 10)
    door.bot.config.background_jobs = False
    await door.welcome.on_member_join(member)  # type: ignore[arg-type]
    assert door.posts == [] and member.roles == []
    door.bot.config.background_jobs = True
    await door.welcome.catch_up(Gap(T, T + 300))
    assert len(door.posts) == 1


async def test_a_tick_before_on_ready_is_not_paid_again(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    await v.tick(T + 299)
    await v.gap(T + 10, T + 300)
    assert v.paid() == 2 + 3


@pytest.mark.parametrize("gap_first", [None, False, True])
async def test_ticks_lost_to_a_dropped_connection_are_paid_once(
    db: Database, gap_first: bool | None
) -> None:
    v = Voice(db, T)
    await v.tick(T)
    v.service._bot.ws.open = False
    for n in range(1, 5):
        await v.tick(T + 60 * n)
    v.service._bot.ws.open = True
    if gap_first:
        await v.gap(T, T + 290)
    await v.tick(T + 300)
    if gap_first is False:
        await v.gap(T, T + 290, caught_at=T + 301)
    await v.tick(T + 360)
    assert v.paid() == 7
    # Back to normal: someone who has just come in earns their first minute.
    cat = FakeMember(3)
    v.room.members.append(cat)
    await v.tick(T + 420)
    assert v.paid(3) == 1


async def test_a_long_dropped_connection_pays_an_hour(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    v.service._bot.ws.open = False
    await v.tick(T + 60)
    v.service._bot.ws.open = True
    await v.tick(T + 3 * 3600)
    assert v.paid() == 61


async def test_voice_time_waits_for_the_server_however_long(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    texts(v)
    v.guild.voice_channels = [v.room]
    v.room.history = History(50).history  # type: ignore[attr-defined]

    async def never(seconds: float) -> None:
        await asyncio.Event().wait()

    v.service._voice_retry = Retry("x", v.service._retry_voice, never)
    v.guild.unavailable = True
    await catch_up(v, T, T + 600)
    assert v.service._voice_retry._task is not None
    assert v.paid() == 1 and ranges(db, VOICE_RANGES_KEY) != []
    assert await v.service._retry_voice() is False
    v.guild.unavailable = False
    v.clock.t = T + 2400
    assert await v.service._retry_voice() is True
    assert v.paid() == 41 and ranges(db, VOICE_RANGES_KEY) == []
    await v.service.close()


async def test_joining_voice_during_a_gap_earns_the_days_bonus(db: Database) -> None:
    v = Voice(db, T)
    v.room.members = [v.ann, v.bob]
    v.ann.voice = FakeVoice(self_deaf=True)
    await v.tick(T - 86400)
    await v.tick(T)
    cat = FakeMember(3)
    v.guild.members.append(cat)
    v.room.members = [v.ann, cat]
    db._conn.execute("DELETE FROM bamboo_daily")
    before = db.bamboo_balance(1)
    await v.gap(T, T + 30)
    # Cat is new in voice; Ann was there all along, so no live join would have paid.
    assert (db.bamboo_balance(3), db.bamboo_balance(1)) == (250, before)


async def test_joining_voice_alone_after_a_long_gap_earns_the_bonus(db: Database) -> None:
    v = Voice(db, T)
    v.room.members = [v.ann]
    await v.gap(T - 7200, T)
    assert db.bamboo_balance(1) == 250


# Gamer


def failing(error: Exception) -> Any:
    async def add_roles(*args: Any, **kwargs: Any) -> None:
        raise error

    return add_roles


@pytest.mark.parametrize(("error", "owed"), [(server_error(), True), (forbidden(), False)])
async def test_gamer_that_failed_stays_owed_unless_forbidden(
    db: Database, error: Exception, owed: bool
) -> None:
    door = Door(db)
    member = door.join(2, T + 10)
    real = member.add_roles
    member.add_roles = failing(error)  # type: ignore[method-assign]
    await door.welcome.catch_up(Gap(T, T + 300))
    assert bool(ranges(db, JOIN_RANGES_KEY)) is owed
    member.add_roles = real  # type: ignore[method-assign]
    assert await door.welcome._welcome_owed() is True
    assert bool(member.roles) is owed and len(door.posts) == 1
    await door.welcome.close()


async def test_a_live_joiner_whose_gamer_failed_is_owed_it(db: Database) -> None:
    door = Door(db)
    member = door.join(2, T + 10)
    real = member.add_roles
    member.add_roles = failing(server_error())  # type: ignore[method-assign]
    await door.welcome.on_member_join(member)  # type: ignore[arg-type]
    member.add_roles = real  # type: ignore[method-assign]
    assert await door.welcome._welcome_owed() is True
    assert member.roles == [door.role]
    await door.welcome.close()


async def test_screening_passed_during_a_gap_still_gives_gamer(db: Database) -> None:
    door = Door(db)
    member = door.join(2, T - 600)
    member.pending = True
    await door.welcome.on_member_join(member)  # type: ignore[arg-type]
    await door.welcome.catch_up(Gap(T, T + 100))
    assert member.roles == [] and db.screening_joiners() != []
    door.restart()
    member.pending = False
    await door.welcome.catch_up(Gap(T + 200, T + 300))
    assert member.roles == [door.role] and db.screening_joiners() == []
    member.roles.clear()
    await door.welcome.catch_up(Gap(T + 400, T + 500))
    assert member.roles == []


async def test_gamer_after_screening_that_failed_is_tried_again(db: Database) -> None:
    door = Door(db)
    member = door.join(2, T - 600)
    member.pending = True
    await door.welcome.on_member_join(member)  # type: ignore[arg-type]
    member.pending = False
    real = member.add_roles
    member.add_roles = failing(server_error())  # type: ignore[method-assign]
    await door.welcome.catch_up(Gap(T, T + 100))
    member.add_roles = real  # type: ignore[method-assign]
    assert db.screening_joiners() != []
    assert await door.welcome._welcome_owed() is True
    assert member.roles == [door.role]
    await door.welcome.close()


async def test_a_screening_row_left_by_a_crash_does_not_return_gamer(db: Database) -> None:
    door = Door(db)
    member = door.join(2, T - 600)
    for what in ("screening", "gamer"):
        db.claim_welcome(member.id, T - 600, what)
    await door.welcome.catch_up(Gap(T, T + 100))
    assert member.roles == [] and db.screening_joiners() == []


async def test_a_screening_joiner_who_left_is_forgotten(db: Database) -> None:
    door = Door(db)
    member = door.join(2, T - 600)
    member.pending = True
    await door.welcome.on_member_join(member)  # type: ignore[arg-type]
    door.guild.members.clear()
    await door.welcome.catch_up(Gap(T, T + 100))
    assert db.screening_joiners() == []


@pytest.mark.parametrize("fails", [False, True])
async def test_passing_screening_live(db: Database, fails: bool) -> None:
    door = Door(db)
    member = door.join(2, T - 600)
    member.pending = True
    await door.welcome.on_member_join(member)  # type: ignore[arg-type]
    before = SimpleNamespace(pending=True)
    member.pending = False
    real = member.add_roles
    if fails:
        db._conn.execute("DELETE FROM welcomes WHERE what = 'screening'")
        member.add_roles = failing(server_error())  # type: ignore[method-assign]
    await door.welcome.on_member_update(before, member)  # type: ignore[arg-type]
    member.add_roles = real  # type: ignore[method-assign]
    assert bool(db.screening_joiners()) is fails
    assert await door.welcome._welcome_owed() is True
    assert member.roles == [door.role] and db.screening_joiners() == []
    await door.welcome.close()


# Guards


async def test_with_background_jobs_off_nothing_is_caught_up(db: Database) -> None:
    v = Voice(db, T)
    await v.tick(T)
    v.service._bot.config.background_jobs = False
    await v.service.catch_up(Gap(T, T + 600))
    assert ranges(db, VOICE_RANGES_KEY) == ranges(db, MESSAGE_RANGES_KEY) == []
    door = Door(db)
    door.join(2, T + 10)
    door.bot.config.background_jobs = False
    await door.welcome.catch_up(Gap(T, T + 300))
    assert door.posts == [] and ranges(db, JOIN_RANGES_KEY) == []


async def test_a_join_just_before_the_gap_was_noticed_is_welcomed(db: Database) -> None:
    door = Door(db)
    door.join(2, T - JOIN_MARGIN_S + 1)
    door.join(3, T - JOIN_MARGIN_S - 1)
    await door.welcome.catch_up(Gap(T, T + 300))
    assert door.posts == ["Welcome <@2> to **Boys**"]


async def test_missed_messages_are_paid_oldest_first_across_channels(db: Database) -> None:
    v = Voice(db, T)
    cat = FakeMember(11)
    texts(v, History(1, sent(T + 100, cat)), History(2, sent(T + 50, cat), sent(T + 140, cat)))
    await catch_up(v, T, T + 300)
    # 50 and 140 are far enough apart; taking 100 first would leave only that one.
    assert messages_paid(db, cat.id) == 2


# The 8pm ranks


def evening(db: Database, minute: int = 0, hour: int = 20) -> tuple[BambooService, Clock]:
    guild = FakeGuild()
    clock = Clock(pt(12, 26, hour, minute))
    bot = FakeClientBot(db, guild)
    bot.follow(clock)
    db.set_setting(RANK_DAY_KEY, "2026-12-25")
    return BambooService(bot, clock=clock, sleep=clock.sleep), clock  # type: ignore[arg-type]


@pytest.mark.parametrize("key", [VOICE_RANGES_KEY, MESSAGE_RANGES_KEY])
async def test_the_ranks_wait_for_the_catch_up_but_not_for_ever(db: Database, key: str) -> None:
    service, clock = evening(db)
    catchup.add_range(db, key, 1, 2)
    await service.daily_ranks()
    clock.t += RANK_WAIT_S - 1
    await service.daily_ranks()
    assert db.get_setting(RANK_DAY_KEY) == "2026-12-25"
    clock.t += 1
    await service.daily_ranks()
    assert db.get_setting(RANK_DAY_KEY) == "2026-12-26"


async def test_the_ranks_run_as_soon_as_the_catch_up_is_done(db: Database) -> None:
    service, _ = evening(db)
    catchup.add_range(db, VOICE_RANGES_KEY, 1, 2)
    await service.daily_ranks()
    catchup.drop_range(db, VOICE_RANGES_KEY, 1, 2)
    await service.daily_ranks()
    assert db.get_setting(RANK_DAY_KEY) == "2026-12-26"


async def test_the_ranks_wait_while_a_gap_may_still_be_coming(db: Database) -> None:
    service, _ = evening(db)
    service._bot.uptime = SimpleNamespace(connected=False)
    await service.daily_ranks()
    assert db.get_setting(RANK_DAY_KEY) == "2026-12-25"
    service._bot.uptime.connected = True
    await service.daily_ranks()
    assert db.get_setting(RANK_DAY_KEY) == "2026-12-26"


async def test_the_ranks_never_wait_into_the_next_day(db: Database) -> None:
    service, _ = evening(db, 51, hour=23)
    catchup.add_range(db, VOICE_RANGES_KEY, 1, 2)
    await service.daily_ranks()
    assert db.get_setting(RANK_DAY_KEY) == "2026-12-26"


# Valorant: before linking, and a match endpoint that is down


async def test_a_game_is_not_written_off_while_an_older_member_cannot_be_polled(
    env: Env,
) -> None:
    s = Stored(env)
    base = MATCH.started_at
    env.link(11, MATE, "Mate", linked_at=base + 4000)
    s.add("g1", base + 3600)
    s.pages(["g1"])
    main = env.client.histories[MAIN]
    env.client.histories[MATE] = main
    real = env.client.history
    down = [True]

    async def history(region: str, puuid: str, priority: Any) -> MmrHistory:
        if puuid == MAIN and down:
            raise ValorantUnavailable("x")
        return await real(region, puuid, priority)

    env.client.history = history  # type: ignore[method-assign]
    await env.service.run_cycle()
    assert not env.db.has_valorant_match("g1")
    down.clear()
    await env.service.run_cycle()
    assert s.maps == ["g1"]


async def test_a_game_an_older_member_played_is_posted_though_their_list_misses_it(
    env: Env,
) -> None:
    s = Stored(env)
    base = MATCH.started_at
    env.link(11, MATE, "Mate", linked_at=base + 4000)
    s.add("g1", base + 3600)
    env.client.histories[MAIN] = MmrHistory("a", "b", ())
    env.client.histories[MATE] = MmrHistory("a", "b", (s.games["g1"],))
    await env.service.run_cycle()
    assert s.maps == ["g1"]


async def test_a_game_from_before_everyone_in_it_linked_is_written_off(env: Env) -> None:
    s = Stored(env)
    base = MATCH.started_at
    env.link(11, MATE, "Mate", linked_at=base + 4000)
    s.add("g1", base + 3600)
    # The member linked by then did not play it.
    env.client.matches["g1"] = replace(
        env.client.matches["g1"],
        players=tuple(p for p in MATCH.players if p.puuid != MAIN),
    )
    env.client.histories[MAIN] = MmrHistory("a", "b", ())
    env.client.histories[MATE] = MmrHistory("a", "b", (s.games["g1"],))
    await env.service.run_cycle()
    assert env.db.has_valorant_match("g1") and s.maps == []


async def test_an_outage_of_the_match_endpoint_uses_up_no_tries(env: Env) -> None:
    s = Stored(env)
    s.add("g1", MATCH.started_at + 60)
    s.pages(["g1"])
    await env.service.run_cycle()
    s.add("g2", MATCH.started_at + 120)
    s.add("g3", MATCH.started_at + 180)
    s.pages(["g1", "g2", "g3"])
    served = dict(env.client.matches)
    env.client.matches.clear()
    env.db.set_setting(FAILURES_KEY.format("g2"), str(MAX_FAILURES - 1))
    await env.service.run_cycle()
    assert not env.db.has_valorant_match("g2")
    assert env.db.get_setting(FAILURES_KEY.format("g2")) == str(MAX_FAILURES - 1)
    assert env.db.get_setting(FAILURES_KEY.format("g3")) is None
    # With the endpoint answering, a game that stays missing is given up on.
    env.client.matches["g1"] = served["g1"]
    await env.service.run_cycle()
    assert env.db.has_valorant_match("g2") and not env.db.has_valorant_match("g3")
    assert env.db.get_setting(FAILURES_KEY.format("g3")) == "1"
