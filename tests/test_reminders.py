"""reminders: the time parser, the commands, the migration and the scheduler."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import discord
import pytest

from panda import db as db_module
from panda.birthdays import PACIFIC
from panda.checks import COMMANDS_CHANNEL_KEY
from panda.commands.remind import (
    NO_REMINDERS,
    OUT_OF_RANGE,
    TOO_MANY,
    UNREADABLE,
    Remind,
    list_text,
)
from panda.db import MIGRATIONS, Database, Reminder
from panda.reminders import (
    LATE_NOTE,
    MAX_AHEAD_S,
    MAX_SLEEP_S,
    OutOfRange,
    ReminderService,
    UnreadableTime,
    clean_reminder_text,
    parse_when,
)
from tests.interaction_fakes import FakeBot, FakeInteraction, FakeUser
from tests.valorant_fakes import Clock

PANDA_ID = 700
GUILD_ID = 1


def ts(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=PACIFIC).timestamp())


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(COMMANDS_CHANNEL_KEY, str(PANDA_ID))
    yield database
    database.close()


# Migration and database


def test_the_migration_adds_the_table_to_a_database_with_data(tmp_path: Path) -> None:
    path = tmp_path / "old.db"
    old = Database(path)
    old.set_setting("keep", "me")
    old.close()
    import sqlite3

    conn = sqlite3.connect(path)
    conn.execute("DROP INDEX reminders_by_due")
    conn.execute("DROP TABLE reminders")
    conn.execute("DROP TABLE activity_daily")
    conn.execute("DROP TABLE activity_last_message")
    conn.execute("DROP TABLE game_daily")
    conn.execute("DROP TABLE games_optout")
    conn.execute("DROP TABLE sound_clicks")
    conn.execute("DROP TABLE valorant_results")
    conn.execute("DROP TABLE recap_weeks")
    conn.execute("DROP TABLE bamboo_balances")
    conn.execute("DROP TABLE bamboo_ledger")
    conn.execute("DROP TABLE bamboo_daily")
    conn.execute("DROP TABLE bamboo_ranks")
    conn.execute("DROP TABLE blackjack_bets")
    conn.execute("DROP TABLE blackjack_results")
    for table in (
        "stocks", "stock_prices", "stock_holdings", "stock_trades", "stock_week_values",
        "stock_pending", "headline_uses", "stock_news",
        "stock_events", "bamboo_messages", "welcomes",
    ):
        conn.execute(f"DROP TABLE {table}")
    conn.execute(f"PRAGMA user_version = {len(MIGRATIONS) - 10}")
    conn.commit()
    conn.close()
    reopened = Database(path)
    assert reopened.get_setting("keep") == "me"
    assert reopened.add_reminder(1, 10, "x", 0, 25)
    assert reopened.schema_version == len(MIGRATIONS)
    reopened.close()


def test_list_is_pending_only_in_due_order_per_person(db: Database) -> None:
    db.add_reminder(1, 300, "c", 0, 25)
    db.add_reminder(1, 100, "a", 0, 25)
    db.add_reminder(1, 100, "b", 0, 25)
    db.add_reminder(2, 500, "other", 0, 25)
    assert [r.text for r in db.list_reminders(1)] == ["a", "b", "c"]
    db.claim_due_reminder(100)
    assert [r.text for r in db.list_reminders(1)] == ["b", "c"]


def test_the_cap_counts_pending_only(db: Database) -> None:
    for n in range(25):
        assert db.add_reminder(1, 100 + n, f"r{n}", 0, 25)
    assert not db.add_reminder(1, 500, "one too many", 0, 25)
    assert db.add_reminder(2, 500, "someone else", 0, 25)
    db.claim_due_reminder(100)
    assert db.add_reminder(1, 500, "room again", 0, 25)
    assert len(db.list_reminders(1)) == 25


def test_cancel_only_touches_your_own_pending_reminders(db: Database) -> None:
    db.add_reminder(1, 100, "mine", 0, 25)
    [mine] = db.list_reminders(1)
    assert not db.cancel_reminder(2, mine.id)
    assert db.cancel_reminder(1, mine.id)
    assert not db.cancel_reminder(1, mine.id)
    db.add_reminder(1, 100, "sent", 0, 25)
    [sent] = db.list_reminders(1)
    db.claim_due_reminder(100)
    assert not db.cancel_reminder(1, sent.id)


def test_claim_takes_the_earliest_due_and_marks_it(db: Database) -> None:
    db.add_reminder(1, 200, "later", 0, 25)
    db.add_reminder(1, 100, "first", 0, 25)
    db.add_reminder(1, 900, "future", 0, 25)
    assert db.claim_due_reminder(50) is None
    assert [db.claim_due_reminder(300).text, db.claim_due_reminder(300).text] == ["first", "later"]  # type: ignore[union-attr]
    assert db.claim_due_reminder(300) is None
    assert db.next_reminder_due() == 900


def test_next_due_with_nothing_pending(db: Database) -> None:
    assert db.next_reminder_due() is None


# Parser

NOW = ts(2026, 12, 24, 12)  # Thursday noon, PST


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("in 10m", NOW + 600),
        ("in 2h", NOW + 7200),
        ("in 3d", NOW + 3 * 86400),
        ("in 1w", NOW + 604800),
        ("in 2 hours", NOW + 7200),
        ("in 30 minutes", NOW + 1800),
        ("in 1 hour", NOW + 3600),
        ("in 5 mins", NOW + 300),
        ("in 2 days", NOW + 2 * 86400),
        ("in 2 weeks", NOW + 2 * 604800),
        ("7pm", ts(2026, 12, 24, 19)),
        ("7:30pm", ts(2026, 12, 24, 19, 30)),
        ("19:00", ts(2026, 12, 24, 19)),
        ("7:30 PM", ts(2026, 12, 24, 19, 30)),
        ("  IN   2H  ", NOW + 7200),
        ("tomorrow 7pm", ts(2026, 12, 25, 19)),
        ("Tomorrow 7:15am", ts(2026, 12, 25, 7, 15)),
        ("dec 31 9pm", ts(2026, 12, 31, 21)),
        ("dec 31", ts(2026, 12, 31, 9)),
        ("December 31", ts(2026, 12, 31, 9)),
        ("dec. 31 7pm", ts(2026, 12, 31, 19)),
        ("sept 5", ts(2027, 9, 5, 9)),
        ("12am", ts(2026, 12, 25, 0)),
        ("12pm", ts(2026, 12, 25, 12)),
        ("12:30am", ts(2026, 12, 25, 0, 30)),
        ("at 7pm", ts(2026, 12, 24, 19)),
        ("AT 7:30 pm", ts(2026, 12, 24, 19, 30)),
        ("tomorrow at 7pm", ts(2026, 12, 25, 19)),
        ("dec 31 at 9pm", ts(2026, 12, 31, 21)),
        ("dec 31 at 19:00", ts(2026, 12, 31, 19)),
        ("7:30", ts(2026, 12, 25, 7, 30)),
    ],
)
def test_parser_reads_every_format(text: str, expected: int) -> None:
    assert parse_when(text, NOW) == expected


def test_a_clock_time_is_the_next_time_it_comes_round() -> None:
    assert parse_when("7pm", ts(2026, 12, 24, 18, 59)) == ts(2026, 12, 24, 19)
    assert parse_when("7pm", ts(2026, 12, 24, 19, 0) - 1) == ts(2026, 12, 24, 19)
    assert parse_when("7pm", ts(2026, 12, 24, 19, 0)) == ts(2026, 12, 25, 19)
    assert parse_when("7pm", ts(2026, 12, 24, 19, 1)) == ts(2026, 12, 25, 19)


def test_dec_31_rolls_to_next_year_when_past() -> None:
    late = ts(2026, 12, 31, 9, 1)
    assert parse_when("dec 31", late) == ts(2027, 12, 31, 9)
    assert parse_when("dec 31", ts(2026, 12, 31, 8, 59)) == ts(2026, 12, 31, 9)
    assert parse_when("dec 31 9pm", ts(2026, 12, 31, 21, 30)) == ts(2027, 12, 31, 21)
    assert parse_when("jan 1", ts(2026, 12, 31, 23)) == ts(2027, 1, 1, 9)


def test_a_date_today_with_the_time_gone_goes_to_next_year() -> None:
    assert parse_when("dec 24 9am", NOW) == ts(2027, 12, 24, 9)


def test_dst_spring_forward_day() -> None:
    # 2027-03-14 has only 23 hours: noon to noon is 23 real hours, and the clock still reads noon.
    before = ts(2027, 3, 13, 12)
    due = parse_when("tomorrow 12pm", before)
    assert due - before == 23 * 3600
    assert datetime.fromtimestamp(due, PACIFIC).hour == 12
    assert parse_when("in 1d", before) == before + 86400


def test_dst_fall_back_day() -> None:
    # 2026-11-01 has 25 hours.
    before = ts(2026, 10, 31, 12)
    due = parse_when("tomorrow 12pm", before)
    assert due - before == 25 * 3600
    assert datetime.fromtimestamp(due, PACIFIC).hour == 12
    assert parse_when("in 1d", before) == before + 86400


def test_a_clock_time_across_the_spring_change_is_still_the_wall_clock_time() -> None:
    now = ts(2027, 3, 13, 20)
    due = parse_when("7pm", now)
    assert datetime.fromtimestamp(due, PACIFIC).hour == 19
    assert due - now == 22 * 3600


def test_the_repeated_fall_back_hour_is_read_by_the_real_moment() -> None:
    second_pass = int(datetime(2026, 11, 1, 1, 15, fold=1, tzinfo=PACIFIC).timestamp())
    due = parse_when("1:30am", second_pass)
    assert due - second_pass == 15 * 60
    assert parse_when("nov 1 1:30am", second_pass) - second_pass == 15 * 60
    first_pass = int(datetime(2026, 11, 1, 1, 45, fold=0, tzinfo=PACIFIC).timestamp())
    due = parse_when("1:30am", first_pass)
    assert due - first_pass == 45 * 60
    assert datetime.fromtimestamp(due, PACIFIC).tzname() == "PST"
    assert parse_when("1:50am", first_pass) - first_pass == 5 * 60


def test_a_nonexistent_clock_time_still_lands_after_now() -> None:
    now = ts(2027, 3, 14, 0, 30)
    due = parse_when("2:30am", now)
    assert due > now
    assert datetime.fromtimestamp(due, PACIFIC).date().day == 14


def test_feb_29_waits_for_a_leap_year() -> None:
    assert parse_when("feb 29", ts(2027, 6, 1)) == ts(2028, 2, 29, 9)


def test_feb_29_too_far_off_is_out_of_range() -> None:
    with pytest.raises(OutOfRange):
        parse_when("feb 29", ts(2028, 3, 1))


@pytest.mark.parametrize(
    "text",
    [
        "", "soon", "7", "25:00", "13pm", "0pm", "7:60pm", "7:5pm", "in", "in 2", "in two hours",
        "in 2x", "in -2h", "tomorrow", "tomorrow 7", "dec", "dec 32", "feb 30", "apr 31",
        "foo 3", "dec 31 9", "dec 31 25:00", "dec 31 2027", "next friday", "7pm tomorrow",
        "at", "at 7", "at at 7pm", "tomorrow at", "7pm!", "in \u0663h", "in \uff13h", "\u0667pm", "24:00", "7 : 30pm",
    ],
)
def test_junk_is_unreadable(text: str) -> None:
    with pytest.raises(UnreadableTime):
        parse_when(text, NOW)


@pytest.mark.parametrize("text", ["in 0m", "in 0 hours", "in 367d", "in 53w", "in 9999999999999999w", "in 100000h"])
def test_past_and_over_a_year_are_out_of_range(text: str) -> None:
    with pytest.raises(OutOfRange):
        parse_when(text, NOW)


def test_a_year_ahead_is_accepted_and_a_day_more_is_not() -> None:
    assert parse_when("in 365d", NOW) == NOW + 365 * 86400
    assert parse_when("in 366d", NOW) == NOW + MAX_AHEAD_S
    with pytest.raises(OutOfRange):
        parse_when("in 367d", NOW)


def test_a_rolled_date_never_exceeds_the_limit_in_a_leap_year_span() -> None:
    now = ts(2027, 3, 1, 9, 1)
    assert parse_when("mar 1", now) == ts(2028, 3, 1, 9)


def test_text_is_cleaned_like_a_single_line_and_keeps_its_quotes() -> None:
    assert clean_reminder_text('  "call\n  mum"  \r\nnow ') == '"call mum" now'


# Commands


def interaction(bot: Any, user_id: int = 5, at: int = NOW) -> FakeInteraction:
    inter = FakeInteraction(bot, user=FakeUser(id=user_id), channel_id=PANDA_ID)
    inter.created_at = datetime.fromtimestamp(at, timezone.utc)  # type: ignore[attr-defined]
    return inter


class WakeBot(FakeBot):
    def __init__(self, db: Database) -> None:
        super().__init__(db)
        self.woken = 0
        self.reminders = SimpleNamespace(wake=self._wake)

    def _wake(self) -> None:
        self.woken += 1


@pytest.fixture
def cog(db: Database) -> Remind:
    return Remind(WakeBot(db))  # type: ignore[arg-type]


def reply(inter: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = inter.response.sent
    return sent.content, sent.ephemeral


async def remind(cog: Remind, when: str, what: str, user_id: int = 5) -> FakeInteraction:
    inter = interaction(cog.bot, user_id)
    await cog.remind_me.callback(cog, inter, when, what)  # type: ignore[arg-type]
    return inter


async def test_me_saves_and_answers_privately(cog: Remind, db: Database) -> None:
    inter = await remind(cog, "in 2h", "stretch")
    due = NOW + 7200
    assert reply(inter) == (f"Got it. I'll remind you <t:{due}:F> (<t:{due}:R>).", True)
    assert [(r.user_id, r.due_at, r.text) for r in db.list_reminders(5)] == [(5, due, "stretch")]
    assert cog.bot.woken == 1


async def test_me_cleans_newlines(cog: Remind, db: Database) -> None:
    await remind(cog, "in 1h", "a\nb")
    assert db.list_reminders(5)[0].text == "a b"


async def test_me_refuses_text_that_is_only_whitespace(cog: Remind, db: Database) -> None:
    inter = await remind(cog, "in 1h", " \n ")
    assert reply(inter) == ("Say what to remind you about.", True)
    assert db.list_reminders(5) == []


async def test_unreadable_time_is_refused_and_not_saved(cog: Remind, db: Database) -> None:
    inter = await remind(cog, "whenever", "x")
    assert reply(inter) == (
        'I couldn\'t read that time. Try "in 2h", "7pm", "tomorrow 7pm" or "dec 31 9pm".',
        True,
    )
    assert UNREADABLE == reply(inter)[0]
    assert db.list_reminders(5) == []
    assert cog.bot.woken == 0


async def test_out_of_range_is_refused_and_not_saved(cog: Remind, db: Database) -> None:
    inter = await remind(cog, "in 400d", "x")
    assert reply(inter) == ("Pick a time within the next year.", True)
    assert OUT_OF_RANGE == "Pick a time within the next year."
    assert db.list_reminders(5) == []


async def test_the_25_cap(cog: Remind, db: Database) -> None:
    for n in range(25):
        await remind(cog, f"in {n + 1}m", f"r{n}")
    inter = await remind(cog, "in 1h", "26th")
    assert reply(inter) == ("You already have 25 reminders. Cancel one first.", True)
    assert TOO_MANY == reply(inter)[0]
    assert len(db.list_reminders(5)) == 25
    other = await remind(cog, "in 1h", "mine", user_id=6)
    assert reply(other)[0].startswith("Got it.")  # type: ignore[union-attr]


async def test_list_is_numbered_by_due_time(cog: Remind) -> None:
    await remind(cog, "in 3h", "third")
    await remind(cog, "in 1h", "first")
    await remind(cog, "in 2h", "second")
    inter = interaction(cog.bot)
    await cog.remind_list.callback(cog, inter)  # type: ignore[arg-type]
    assert reply(inter) == (
        f"**1.** <t:{NOW + 3600}:F>: first\n**2.** <t:{NOW + 7200}:F>: second\n"
        f"**3.** <t:{NOW + 10800}:F>: third",
        True,
    )


async def test_list_with_none(cog: Remind) -> None:
    inter = interaction(cog.bot)
    await cog.remind_list.callback(cog, inter)  # type: ignore[arg-type]
    assert reply(inter) == ("You have no reminders.", True)
    assert NO_REMINDERS == "You have no reminders."


async def test_list_shows_only_your_own(cog: Remind) -> None:
    await remind(cog, "in 1h", "theirs", user_id=6)
    inter = interaction(cog.bot)
    await cog.remind_list.callback(cog, inter)  # type: ignore[arg-type]
    assert reply(inter) == ("You have no reminders.", True)


async def test_list_escapes_the_text(cog: Remind) -> None:
    await remind(cog, "in 1h", "@everyone <@5> **hi**")
    inter = interaction(cog.bot)
    await cog.remind_list.callback(cog, inter)  # type: ignore[arg-type]
    text = reply(inter)[0]
    assert "@everyone" not in text and "<@5>" not in text and "**hi**" not in text


def test_a_full_list_of_long_reminders_fits_in_one_message() -> None:
    reminders = [Reminder(n, 1, NOW + n, "*" * 500) for n in range(1, 26)]
    text = list_text(reminders)
    assert len(text) <= 2000
    assert text.count("**1.**") == 1 and "**25.**" in text


def test_a_list_that_fits_is_not_shortened() -> None:
    reminders = [Reminder(1, 1, NOW, "x" * 100)]
    assert "x" * 100 in list_text(reminders)


async def test_cancel_by_number(cog: Remind, db: Database) -> None:
    await remind(cog, "in 2h", "second")
    await remind(cog, "in 1h", "first")
    cog.bot.woken = 0
    inter = interaction(cog.bot)
    await cog.remind_cancel.callback(cog, inter, 1)  # type: ignore[arg-type]
    assert reply(inter) == ("Cancelled reminder 1: first", True)
    assert [r.text for r in db.list_reminders(5)] == ["second"]
    assert cog.bot.woken == 1


async def test_cancel_a_number_you_dont_have(cog: Remind, db: Database) -> None:
    await remind(cog, "in 1h", "only")
    cog.bot.woken = 0
    inter = interaction(cog.bot)
    await cog.remind_cancel.callback(cog, inter, 2)  # type: ignore[arg-type]
    assert reply(inter) == ("You don't have a reminder 2.", True)
    assert len(db.list_reminders(5)) == 1
    assert cog.bot.woken == 0


async def test_cancel_cannot_reach_someone_elses(cog: Remind, db: Database) -> None:
    await remind(cog, "in 1h", "theirs", user_id=6)
    inter = interaction(cog.bot, 5)
    await cog.remind_cancel.callback(cog, inter, 1)  # type: ignore[arg-type]
    assert reply(inter) == ("You don't have a reminder 1.", True)
    assert len(db.list_reminders(6)) == 1


async def test_cancel_escapes_the_text(cog: Remind) -> None:
    await remind(cog, "in 1h", "@everyone")
    inter = interaction(cog.bot)
    await cog.remind_cancel.callback(cog, inter, 1)  # type: ignore[arg-type]
    assert "@everyone" not in reply(inter)[0]  # type: ignore[operator]


def test_the_group_is_wired_with_its_constraints() -> None:
    group = Remind.remind
    assert {c.name for c in group.commands} == {"me", "list", "cancel"}
    me = group.get_command("me")
    params = {p.name: p for p in me.parameters}  # type: ignore[union-attr]
    assert (params["what"].min_value, params["what"].max_value) == (1, 500)
    assert (params["when"].min_value, params["when"].max_value) == (1, 100)
    cancel = group.get_command("cancel")
    assert cancel.parameters[0].min_value == 1  # type: ignore[union-attr]


# Scheduler


class FakeUserObj:
    def __init__(self, user_id: int, error: Exception | None = None) -> None:
        self.id = user_id
        self.error = error
        self.dms: list[str] = []

    async def send(self, content: str, **kwargs: Any) -> None:
        assert not kwargs, "a send must not override the client-wide allowed mentions"
        if self.error is not None:
            raise self.error
        self.dms.append(content)


class Channel:
    def __init__(self) -> None:
        self.posts: list[str] = []

    async def send(self, content: str, **kwargs: Any) -> None:
        assert not kwargs, "a post must not override the client-wide allowed mentions"
        self.posts.append(content)


class Guild:
    def __init__(self, channel: Channel | None) -> None:
        self.channel = channel

    def get_channel(self, channel_id: int) -> Channel | None:
        return self.channel if channel_id == PANDA_ID else None


class Bot:
    def __init__(self, db: Database, channel: Channel | None = None) -> None:
        self.db = db
        self.channel = channel if channel is not None else Channel()
        self.config = SimpleNamespace(guild_id=GUILD_ID)
        self.cached: dict[int, FakeUserObj] = {}
        self.fetchable: dict[int, FakeUserObj] = {}
        self.fetched: list[int] = []

    def get_guild(self, guild_id: int) -> Guild:
        return Guild(self.channel)

    def get_user(self, user_id: int) -> FakeUserObj | None:
        return self.cached.get(user_id)

    async def fetch_user(self, user_id: int) -> FakeUserObj:
        self.fetched.append(user_id)
        if user_id not in self.fetchable:
            raise discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "Unknown User")
        return self.fetchable[user_id]


def closed_dms() -> discord.Forbidden:
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), {"code": 50007, "message": "x"})


async def spin(clock: Clock, until: float) -> None:
    for _ in range(20000):
        if clock.t >= until:
            return
        await asyncio.sleep(0)
    raise AssertionError("virtual time never reached `until`")


async def run(db: Database, bot: Bot, clock: Clock, until: float) -> None:
    service = ReminderService(bot, clock=clock, sleep=clock.sleep)
    await service.start()
    await spin(clock, until)
    await service.close()


async def test_sends_due_reminders_in_order_by_dm(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1)
    bot.cached[2] = FakeUserObj(2)
    db.add_reminder(1, 2000, "second", 0, 25)
    db.add_reminder(2, 1500, "first", 0, 25)
    db.add_reminder(1, 9000, "later", 0, 25)
    order: list[str] = []
    for user in bot.cached.values():
        original = user.send

        async def send(content: str, _o: Any = original, **kw: Any) -> None:
            order.append(content)
            await _o(content, **kw)

        user.send = send  # type: ignore[method-assign]
    clock = Clock(1000)
    await run(db, bot, clock, 3000)
    assert order == ["\u23f0 Reminder: first", "\u23f0 Reminder: second"]
    assert [r.text for r in db.list_reminders(1)] == ["later"]


async def test_it_wakes_at_the_due_time_not_a_minute_later(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    db.add_reminder(1, 1030, "soon", 0, 25)
    clock = Clock(1000)
    times: list[float] = []

    async def send(content: str, **kw: Any) -> None:
        times.append(clock.t)

    user.send = send  # type: ignore[method-assign]
    await run(db, bot, clock, 1100)
    assert times == [1030]


async def test_the_loop_rechecks_at_least_every_60_seconds(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1)
    clock = Clock(1000)
    db.add_reminder(1, 1000 + 10 * 3600, "far", 0, 25)
    await run(db, bot, clock, 1500)
    assert clock.slept and max(clock.slept) <= MAX_SLEEP_S == 60.0


async def test_the_loop_sleeps_at_most_a_minute_with_nothing_pending(db: Database) -> None:
    bot = Bot(db)
    clock = Clock(1000)
    await run(db, bot, clock, 1300)
    assert clock.slept and max(clock.slept) == 60.0


async def test_a_reminder_added_by_another_process_clock_is_found_within_a_minute(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    clock = Clock(1000)
    service = ReminderService(bot, clock=clock, sleep=clock.sleep)
    await service.start()
    await spin(clock, 1100)
    db.add_reminder(1, clock.t + 30, "added quietly", 0, 25)
    await spin(clock, 1300)
    await service.close()
    assert user.dms == ["\u23f0 Reminder: added quietly"]


async def test_the_mark_is_written_before_the_send(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    db.add_reminder(1, 1000, "once", 0, 25)
    seen: list[Any] = []

    async def send(content: str, **kw: Any) -> None:
        seen.append(db.claim_due_reminder(10**9))

    user.send = send  # type: ignore[method-assign]
    await run(db, bot, Clock(1000), 1200)
    assert seen == [None]


async def test_a_crash_between_mark_and_send_never_repeats(db: Database) -> None:
    db.add_reminder(1, 1000, "once", 0, 25)
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)

    class Crash(BaseException):
        pass

    async def die(content: str, **kw: Any) -> None:
        raise Crash

    user.send = die  # type: ignore[method-assign]
    service = ReminderService(bot, clock=Clock(1000), sleep=Clock(1000).sleep)
    with pytest.raises(Crash):
        await service._run_due()
    restarted = Bot(db)
    later = restarted.cached[1] = FakeUserObj(1)
    await run(db, restarted, Clock(1100), 1400)
    assert later.dms == []


async def test_a_late_reminder_says_so(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    db.add_reminder(1, 1000, "missed", 0, 25)
    await run(db, bot, Clock(1000 + 3600), 1000 + 3700)
    assert user.dms == ["\u23f0 Reminder: missed (late: Panda was offline)"]
    assert LATE_NOTE == " (late: Panda was offline)"


async def test_an_on_time_reminder_has_no_late_note(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    db.add_reminder(1, 1000, "fine", 0, 25)
    await run(db, bot, Clock(1060), 1200)
    assert user.dms == ["\u23f0 Reminder: fine"]


async def test_the_text_is_escaped_in_the_dm(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    db.add_reminder(1, 1000, "@everyone <@9> *x*", 0, 25)
    await run(db, bot, Clock(1000), 1200)
    [dm] = user.dms
    assert "@everyone" not in dm and "<@9>" not in dm and "*x*" not in dm


async def test_an_uncached_user_is_fetched(db: Database) -> None:
    bot = Bot(db)
    user = bot.fetchable[1] = FakeUserObj(1)
    db.add_reminder(1, 1000, "hi", 0, 25)
    await run(db, bot, Clock(1000), 1200)
    assert bot.fetched == [1]
    assert user.dms == ["\u23f0 Reminder: hi"]


async def test_closed_dms_fall_back_to_panda_with_a_mention(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, closed_dms())
    db.add_reminder(1, 1000, "hi *there*", 0, 25)
    await run(db, bot, Clock(1000), 1200)
    assert bot.channel.posts == ["\u23f0 <@1>, your reminder: hi \\*there\\*"]


async def test_the_fallback_has_the_late_note_and_escapes(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, closed_dms())
    db.add_reminder(1, 1000, "@everyone", 0, 25)
    await run(db, bot, Clock(1000 + 9999), 1000 + 10100)
    [post] = bot.channel.posts
    assert post.endswith(" (late: Panda was offline)")
    assert "@everyone" not in post


def http_error(status: int, code: int = 0) -> discord.HTTPException:
    cls = discord.DiscordServerError if status >= 500 else discord.HTTPException
    return cls(SimpleNamespace(status=status, reason="x"), {"code": code, "message": "x"})


def conn_error() -> aiohttp.ClientConnectorError:
    key = SimpleNamespace(ssl=None, host="discord.com", port=443)
    return aiohttp.ClientConnectorError(key, OSError(-3, "Temporary failure in name resolution"))


def pending(db: Database) -> list[str]:
    return [r.text for r in db.list_reminders(1)]


@pytest.mark.parametrize("error", [OSError("reset"), conn_error(), asyncio.TimeoutError(), http_error(500), http_error(503), http_error(429)])
async def test_a_blip_keeps_the_reminder_and_never_posts_the_text_in_panda(db: Database, error: Exception) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1, error)
    db.add_reminder(1, 1000, "private", 0, 25)
    await run(db, bot, Clock(1000), 1100)
    assert pending(db) == ["private"]
    assert bot.channel.posts == []
    user.error = None
    await run(db, bot, Clock(1300), 1400)
    assert user.dms == ["\u23f0 Reminder: private" + LATE_NOTE]
    assert pending(db) == []


async def test_a_blip_does_not_spin_and_leaves_later_reminders_for_the_next_pass(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1, OSError("down"))
    db.add_reminder(1, 1000, "a", 0, 25)
    db.add_reminder(1, 1001, "b", 0, 25)
    attempts: list[str] = []
    real = user.send

    async def counting(content: str, **kw: Any) -> None:
        attempts.append(content)
        await real(content, **kw)

    user.send = counting  # type: ignore[method-assign]
    service = ReminderService(bot, clock=Clock(1001), sleep=Clock(1001).sleep)
    await service._run_due()
    assert len(attempts) == 1
    assert pending(db) == ["a", "b"]


async def test_a_blip_waits_for_the_next_recheck(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, OSError("down"))
    db.add_reminder(1, 1000, "a", 0, 25)
    service = ReminderService(bot, clock=Clock(1000))
    assert await service._run_due() == MAX_SLEEP_S


async def test_closed_dms_code_50007_falls_back_not_retries(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, http_error(403, 50007))
    db.add_reminder(1, 1000, "hi", 0, 25)
    await run(db, bot, Clock(1000), 1200)
    assert len(bot.channel.posts) == 1
    assert pending(db) == []


@pytest.mark.parametrize("status", [400, 403, 401])
async def test_another_dm_failure_also_falls_back(db: Database, status: int) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, http_error(status, 50001))
    db.add_reminder(1, 1000, "hi", 0, 25)
    await run(db, bot, Clock(1000), 1200)
    assert len(bot.channel.posts) == 1


async def test_a_reminder_a_day_overdue_gives_up_on_the_dm_and_falls_back(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, OSError("down"))
    db.add_reminder(1, 1000, "hi", 0, 25)
    await run(db, bot, Clock(1000 + 86400 + 1), 1000 + 86400 + 100)
    assert len(bot.channel.posts) == 1
    assert pending(db) == []


async def test_just_under_a_day_overdue_still_retries(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, OSError("down"))
    db.add_reminder(1, 1000, "hi", 0, 25)
    await run(db, bot, Clock(1000 + 86000), 1000 + 86100)
    assert bot.channel.posts == []
    assert pending(db) == ["hi"]


@pytest.mark.parametrize("error", [OSError("down"), conn_error(), http_error(502), http_error(429)])
async def test_a_failed_fallback_post_is_retried(db: Database, error: Exception) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, closed_dms())
    posted: list[str] = []
    state = {"fail": True}

    async def send(content: str, **kw: Any) -> None:
        if state["fail"]:
            raise error
        posted.append(content)

    bot.channel.send = send  # type: ignore[method-assign]
    db.add_reminder(1, 1000, "hi", 0, 25)
    await run(db, bot, Clock(1000), 1100)
    assert pending(db) == ["hi"]
    state["fail"] = False
    await run(db, bot, Clock(1100), 1200)
    assert len(posted) == 1
    assert pending(db) == []


async def test_a_failed_fallback_a_day_overdue_is_given_up(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, closed_dms())

    async def send(content: str, **kw: Any) -> None:
        raise OSError("down")

    bot.channel.send = send  # type: ignore[method-assign]
    db.add_reminder(1, 1000, "hi", 0, 25)
    with caplog.at_level(logging.ERROR):
        await run(db, bot, Clock(1000 + 86401), 1000 + 86500)
    assert pending(db) == []
    assert "could not post reminder" in caplog.text
    assert db.claim_due_reminder(10**9) is None


async def test_a_fallback_post_refused_with_a_4xx_is_not_retried(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, closed_dms())

    async def send(content: str, **kw: Any) -> None:
        raise http_error(403, 50013)

    bot.channel.send = send  # type: ignore[method-assign]
    db.add_reminder(1, 1000, "hi", 0, 25)
    await run(db, bot, Clock(1000), 1200)
    assert pending(db) == []


async def test_an_overdue_burst_goes_out_in_due_order_with_the_late_note(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    for due, text in [(3000, "c"), (1000, "a"), (2000, "b"), (2000, "b2")]:
        db.add_reminder(1, due, text, 0, 25)
    await run(db, bot, Clock(9000), 9100)
    assert user.dms == [f"\u23f0 Reminder: {t}{LATE_NOTE}" for t in ("a", "b", "b2", "c")]


async def test_a_wake_set_during_a_pass_is_not_missed(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    real = db.next_reminder_due
    state = {"first": True}

    def read_then_add() -> int | None:
        value = real()
        if state["first"]:
            state["first"] = False
            db.add_reminder(1, 1000, "late arrival", 0, 25)
            service.wake()
        return value

    db.next_reminder_due = read_then_add  # type: ignore[method-assign]
    clock = Clock(1000)

    async def blocking_sleep(seconds: float) -> None:
        await asyncio.Event().wait()

    service = ReminderService(bot, clock=clock, sleep=blocking_sleep)
    await service.start()
    for _ in range(200):
        await asyncio.sleep(0)
    await service.close()
    assert user.dms == ["\u23f0 Reminder: late arrival"]


async def test_a_user_who_no_longer_exists_is_dropped(db: Database) -> None:
    bot = Bot(db)
    db.add_reminder(1, 1000, "hi", 0, 25)
    await run(db, bot, Clock(1000), 1200)
    assert bot.channel.posts == []
    assert db.list_reminders(1) == []


async def test_an_unknown_panda_channel_loses_the_reminder_but_not_the_loop(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, closed_dms())
    db.set_setting(COMMANDS_CHANNEL_KEY, "999")
    second = bot.cached[2] = FakeUserObj(2)
    db.add_reminder(1, 1000, "lost", 0, 25)
    db.add_reminder(2, 1100, "fine", 0, 25)
    with caplog.at_level(logging.ERROR):
        await run(db, bot, Clock(1000), 1300)
    assert second.dms == ["\u23f0 Reminder: fine"]
    assert "reminder" in caplog.text


async def test_a_failed_post_does_not_stop_the_next_reminder(db: Database) -> None:
    bot = Bot(db)
    bot.cached[1] = FakeUserObj(1, closed_dms())
    second = bot.cached[2] = FakeUserObj(2)

    async def boom(content: str, **kw: Any) -> None:
        raise discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")

    bot.channel.send = boom  # type: ignore[method-assign]
    db.add_reminder(1, 1000, "a", 0, 25)
    db.add_reminder(2, 1100, "b", 0, 25)
    await run(db, bot, Clock(1000), 1300)
    assert second.dms == ["\u23f0 Reminder: b"]


async def test_a_database_error_in_a_pass_does_not_kill_the_loop(
    db: Database, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    db.add_reminder(1, 1000, "hi", 0, 25)
    real = db.claim_due_reminder
    calls = {"n": 0}

    def flaky(now: int) -> Any:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database is locked")
        return real(now)

    monkeypatch.setattr(db, "claim_due_reminder", flaky)
    with caplog.at_level(logging.ERROR):
        await run(db, bot, Clock(1000), 1300)
    assert user.dms == ["\u23f0 Reminder: hi"]
    assert "a pass failed" in caplog.text


async def test_a_new_earlier_reminder_wakes_the_loop(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    db.add_reminder(1, 1000 + 3000, "far", 0, 25)
    started = asyncio.Event()
    release = asyncio.Event()
    clock = Clock(1000)
    slept: list[float] = []

    async def blocking_sleep(seconds: float) -> None:
        slept.append(seconds)
        started.set()
        await release.wait()

    service = ReminderService(bot, clock=clock, sleep=blocking_sleep)
    await service.start()
    await asyncio.wait_for(started.wait(), 2)
    assert slept == [60.0]
    started.clear()
    clock.t = 1010
    db.add_reminder(1, 1010, "now", 0, 25)
    service.wake()
    for _ in range(50):
        await asyncio.sleep(0)
        if user.dms:
            break
    assert user.dms == ["\u23f0 Reminder: now"]
    await service.close()


async def test_without_wake_a_blocked_sleep_stays_asleep(db: Database) -> None:
    bot = Bot(db)
    user = bot.cached[1] = FakeUserObj(1)
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_sleep(seconds: float) -> None:
        started.set()
        await release.wait()

    service = ReminderService(bot, clock=Clock(1000), sleep=blocking_sleep)
    await service.start()
    await asyncio.wait_for(started.wait(), 2)
    db.add_reminder(1, 1000, "now", 0, 25)
    for _ in range(50):
        await asyncio.sleep(0)
    assert user.dms == []
    await service.close()


async def test_a_cancel_wakes_the_loop_to_recompute(db: Database) -> None:
    bot = Bot(db)
    db.add_reminder(1, 1020, "x", 0, 25)
    waits: list[float] = []
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_sleep(seconds: float) -> None:
        waits.append(seconds)
        started.set()
        await release.wait()

    service = ReminderService(bot, clock=Clock(1000), sleep=blocking_sleep)
    await service.start()
    await asyncio.wait_for(started.wait(), 2)
    assert waits == [20.0]
    started.clear()
    [r] = db.list_reminders(1)
    db.cancel_reminder(1, r.id)
    service.wake()
    await asyncio.wait_for(started.wait(), 2)
    assert waits == [20.0, 60.0]
    await service.close()


async def test_close_stops_the_loop(db: Database) -> None:
    clock = Clock(1000)
    service = ReminderService(Bot(db), clock=clock, sleep=clock.sleep)
    await service.start()
    await service.close()
    assert service._task is None


async def test_a_dead_loop_is_logged(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    async def die(seconds: float) -> None:
        raise ValueError("clock exploded")

    service = ReminderService(Bot(db), clock=Clock(1000), sleep=die)
    with caplog.at_level(logging.ERROR):
        await service.start()
        for _ in range(20):
            await asyncio.sleep(0)
    assert "loop died" in caplog.text
    await service.close()


def test_migrations_list_has_reminders_before_activity_games_recap_bamboo_stocks_news_ranks_and_blackjack() -> None:
    assert "CREATE TABLE reminders" in MIGRATIONS[-10]
    assert db_module.MIGRATIONS is MIGRATIONS


async def test_one_wake_does_not_make_the_loop_spin(db: Database) -> None:
    bot = Bot(db)
    passes = {"n": 0}
    real = db.next_reminder_due

    def counting() -> int | None:
        passes["n"] += 1
        return real()

    db.next_reminder_due = counting  # type: ignore[method-assign]
    started = asyncio.Event()
    release = asyncio.Event()

    async def blocking_sleep(seconds: float) -> None:
        started.set()
        await release.wait()

    service = ReminderService(bot, clock=Clock(1000), sleep=blocking_sleep)
    service.wake()
    await service.start()
    await asyncio.wait_for(started.wait(), 2)
    for _ in range(100):
        await asyncio.sleep(0)
    assert passes["n"] <= 3
    await service.close()
