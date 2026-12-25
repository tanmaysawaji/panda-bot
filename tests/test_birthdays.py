"""birthdays: the date rules, the commands, the migration and the daily post."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord import app_commands

from panda import db as db_module
from panda.birthdays import (
    LAST_RUN_KEY,
    MAX_SLEEP_S,
    PACIFIC,
    BirthdayService,
    celebrated_on,
    delay_until,
    is_real_date,
    next_celebration,
    slot_for,
)
from panda.checks import COMMANDS_CHANNEL_KEY
from panda.commands.birthday import MONTHS, NOBODY, NOT_SET, NO_SUCH_DATE, REMOVED, Birthday
from panda.db import MIGRATIONS, Database
from panda.setup import GENERAL_CHANNEL_KEY
from tests.interaction_fakes import FakeBot, FakeInteraction, FakeUser, forbidden
from tests.valorant_fakes import Clock

GENERAL_ID = 800
GUILD_ID = 1


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(COMMANDS_CHANNEL_KEY, "700")
    database.set_setting(GENERAL_CHANNEL_KEY, str(GENERAL_ID))
    yield database
    database.close()


def ts(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=PACIFIC).timestamp())


def slot_ts(year: int, month: int, day: int) -> float:
    return slot_for(date(year, month, day)).timestamp()


class FakeMember:
    def __init__(self, user_id: int, display_name: str = "Name") -> None:
        self.id = user_id
        self.display_name = display_name

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"


class FakeGuild:
    def __init__(self, channel: Any = None, *members: FakeMember) -> None:
        self.channel = channel
        self._members = {m.id: m for m in members}

    def get_member(self, user_id: int) -> FakeMember | None:
        return self._members.get(user_id)

    def get_channel(self, channel_id: int) -> Any:
        return self.channel if self.channel is not None and channel_id == GENERAL_ID else None


# Migration


def test_the_migration_adds_both_tables_to_a_database_with_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:-1])
    old = Database(path)
    before = old.schema_version
    old.set_setting("keep", "me")
    old.close()
    monkeypatch.undo()

    upgraded = Database(path)
    assert upgraded.schema_version == before + 1 == len(MIGRATIONS)
    assert upgraded.get_setting("keep") == "me"
    upgraded.set_birthday(7, 3, 9, 100)
    assert upgraded.get_birthday(7) == (3, 9)
    assert upgraded.claim_birthday_post("2026-03-09", 7, 1)
    upgraded.close()


def test_a_birthday_can_be_changed_and_removed(db: Database) -> None:
    db.set_birthday(7, 3, 9, 100)
    db.set_birthday(7, 4, 10, 200)
    assert db.list_birthdays() == [(7, 4, 10)]
    assert db.delete_birthday(7) is True
    assert db.delete_birthday(7) is False
    assert db.get_birthday(7) is None


def test_a_post_can_be_claimed_once_per_person_and_date(db: Database) -> None:
    assert db.claim_birthday_post("2026-03-09", 7, 1) is True
    assert db.claim_birthday_post("2026-03-09", 7, 2) is False
    assert db.claim_birthday_post("2027-03-09", 7, 3) is True
    assert db.claim_birthday_post("2026-03-09", 8, 4) is True
    assert db.claim_birthday_post("2026-03-10", 7, 5) is True


# Date rules


@pytest.mark.parametrize(
    ("month", "day", "real"),
    [(2, 29, True), (2, 30, False), (4, 31, False), (4, 30, True), (1, 31, True), (12, 31, True), (13, 1, False)],
)
def test_which_dates_exist(month: int, day: int, real: bool) -> None:
    assert is_real_date(month, day) is real


def test_february_29_is_celebrated_on_the_28th_in_other_years() -> None:
    assert celebrated_on(2, 29, 2028) == date(2028, 2, 29)
    assert celebrated_on(2, 29, 2027) == date(2027, 2, 28)
    assert celebrated_on(2, 29, 2100) == date(2100, 2, 28)
    assert celebrated_on(2, 28, 2027) == date(2027, 2, 28)


def test_next_celebration_wraps_the_year_end_and_counts_today() -> None:
    assert next_celebration(1, 2, date(2026, 12, 30)) == date(2027, 1, 2)
    assert next_celebration(12, 30, date(2026, 12, 30)) == date(2026, 12, 30)
    assert next_celebration(12, 29, date(2026, 12, 30)) == date(2027, 12, 29)
    assert next_celebration(2, 29, date(2027, 3, 1)) == date(2028, 2, 29)
    assert next_celebration(2, 29, date(2026, 12, 1)) == date(2027, 2, 28)


# Commands


def interaction(bot: Any, user_id: int = 5, *, guild: Any = None, at: int | None = None) -> FakeInteraction:
    inter = FakeInteraction(bot, user=FakeUser(id=user_id), channel_id=700)
    inter.guild = guild  # type: ignore[attr-defined]
    inter.created_at = datetime.fromtimestamp(  # type: ignore[attr-defined]
        at if at is not None else ts(2026, 12, 24), timezone.utc
    )
    return inter


@pytest.fixture
def cog(db: Database) -> Birthday:
    return Birthday(FakeBot(db))  # type: ignore[arg-type]


def reply(inter: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = inter.response.sent
    return sent.content, sent.ephemeral


def month_choice(month: int) -> app_commands.Choice[int]:
    return MONTHS[month - 1]


async def set_it(cog: Birthday, month: int, day: int, **kw: Any) -> FakeInteraction:
    inter = interaction(cog.bot, **kw)
    await cog.set_birthday.callback(cog, inter, month_choice(month), day)  # type: ignore[arg-type]
    return inter


def test_the_month_choices_are_the_twelve_names() -> None:
    assert [(c.name, c.value) for c in MONTHS] == [
        (name, i + 1)
        for i, name in enumerate(
            "January February March April May June July August September October November December".split()
        )
    ]


async def test_set(cog: Birthday, db: Database) -> None:
    inter = await set_it(cog, 3, 9, at=ts(2026, 6, 1))
    assert reply(inter) == ("Your birthday is set to March 9.", True)
    assert db.get_birthday(5) == (3, 9)


async def test_set_again_replaces(cog: Birthday, db: Database) -> None:
    await set_it(cog, 3, 9)
    inter = await set_it(cog, 11, 30)
    assert reply(inter) == ("Your birthday is set to November 30.", True)
    assert db.list_birthdays() == [(5, 11, 30)]


@pytest.mark.parametrize(("month", "day"), [(4, 31), (6, 31), (9, 31), (11, 31), (2, 30), (2, 31)])
async def test_an_impossible_date_is_refused_and_not_saved(
    cog: Birthday, db: Database, month: int, day: int
) -> None:
    inter = await set_it(cog, month, day)
    assert reply(inter) == (NO_SUCH_DATE, True)
    assert NO_SUCH_DATE == "That date doesn't exist."
    assert db.get_birthday(5) is None


async def test_an_impossible_date_leaves_an_existing_birthday_alone(cog: Birthday, db: Database) -> None:
    await set_it(cog, 3, 9)
    await set_it(cog, 4, 31)
    assert db.get_birthday(5) == (3, 9)


async def test_february_29_is_accepted(cog: Birthday, db: Database) -> None:
    inter = await set_it(cog, 2, 29)
    assert reply(inter) == ("Your birthday is set to February 29.", True)
    assert db.get_birthday(5) == (2, 29)


async def test_remove(cog: Birthday, db: Database) -> None:
    await set_it(cog, 3, 9)
    inter = interaction(cog.bot)
    await cog.remove_birthday.callback(cog, inter)  # type: ignore[arg-type]
    assert reply(inter) == ("Your birthday is removed.", True)
    assert REMOVED == "Your birthday is removed."
    assert db.get_birthday(5) is None


async def test_remove_with_none_set(cog: Birthday) -> None:
    inter = interaction(cog.bot)
    await cog.remove_birthday.callback(cog, inter)  # type: ignore[arg-type]
    assert reply(inter) == ("You haven't set a birthday.", True)
    assert NOT_SET == "You haven't set a birthday."


async def test_remove_only_touches_the_caller(cog: Birthday, db: Database) -> None:
    db.set_birthday(6, 1, 1, 0)
    inter = interaction(cog.bot)
    await cog.remove_birthday.callback(cog, inter)  # type: ignore[arg-type]
    assert db.get_birthday(6) == (1, 1)


async def test_show(cog: Birthday, db: Database) -> None:
    db.set_birthday(6, 8, 15, 0)
    inter = interaction(cog.bot)
    await cog.show_birthday.callback(cog, inter, FakeMember(6, "Don"))  # type: ignore[arg-type]
    assert reply(inter) == ("Don's birthday is August 15.", True)


async def test_show_for_someone_without_one(cog: Birthday) -> None:
    inter = interaction(cog.bot)
    await cog.show_birthday.callback(cog, inter, FakeMember(6, "Don"))  # type: ignore[arg-type]
    assert reply(inter) == ("Don hasn't set a birthday.", True)


async def test_show_escapes_the_name(cog: Birthday, db: Database) -> None:
    db.set_birthday(6, 8, 15, 0)
    inter = interaction(cog.bot)
    await cog.show_birthday.callback(cog, inter, FakeMember(6, "**@everyone** _x_"))  # type: ignore[arg-type]
    assert reply(inter) == ("\\*\\*@\u200beveryone\\*\\* \\_x\\_'s birthday is August 15.", True)


def upcoming_guild(*members: FakeMember) -> FakeGuild:
    return FakeGuild(None, *members)


async def upcoming(cog: Birthday, guild: FakeGuild, at: int) -> FakeInteraction:
    inter = interaction(cog.bot, guild=guild, at=at)
    await cog.upcoming.callback(cog, inter)  # type: ignore[arg-type]
    return inter


async def test_upcoming_with_nobody(cog: Birthday) -> None:
    inter = await upcoming(cog, upcoming_guild(), ts(2026, 12, 24))
    assert reply(inter) == ("Nobody has set a birthday yet.", True)
    assert NOBODY == "Nobody has set a birthday yet."


async def test_upcoming_orders_by_the_next_occurrence_across_the_year_end(cog: Birthday, db: Database) -> None:
    people = {1: ("Ann", 12, 30), 2: ("Bob", 1, 2), 3: ("Cy", 12, 25), 4: ("Di", 12, 24), 5: ("Ed", 12, 23)}
    for uid, (_, m, d) in people.items():
        db.set_birthday(uid, m, d, 0)
    guild = upcoming_guild(*(FakeMember(u, n) for u, (n, _, _) in people.items()))
    inter = await upcoming(cog, guild, ts(2026, 12, 24))
    assert reply(inter) == (
        "**Di**: December 24 (today)\n"
        "**Cy**: December 25\n"
        "**Ann**: December 30\n"
        "**Bob**: January 2\n"
        "**Ed**: December 23",
        True,
    )


async def test_upcoming_shows_only_five(cog: Birthday, db: Database) -> None:
    for uid in range(1, 9):
        db.set_birthday(uid, 1, uid, 0)
    guild = upcoming_guild(*(FakeMember(u, f"P{u}") for u in range(1, 9)))
    inter = await upcoming(cog, guild, ts(2026, 12, 24))
    content, _ = reply(inter)
    assert content is not None and content.splitlines() == [f"**P{u}**: January {u}" for u in range(1, 6)]


async def test_upcoming_skips_people_who_left(cog: Birthday, db: Database) -> None:
    db.set_birthday(1, 12, 25, 0)
    db.set_birthday(2, 12, 26, 0)
    inter = await upcoming(cog, upcoming_guild(FakeMember(2, "Bob")), ts(2026, 12, 24))
    assert reply(inter) == ("**Bob**: December 26", True)


async def test_upcoming_with_only_people_who_left_is_empty(cog: Birthday, db: Database) -> None:
    db.set_birthday(1, 12, 25, 0)
    inter = await upcoming(cog, upcoming_guild(), ts(2026, 12, 24))
    assert reply(inter) == (NOBODY, True)


async def test_upcoming_uses_the_pacific_day(cog: Birthday, db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    guild = upcoming_guild(FakeMember(1, "Ann"))
    # 02:00 UTC on the 25th is still the 24th in Pacific time.
    late = int(datetime(2026, 12, 25, 2, tzinfo=timezone.utc).timestamp())
    assert reply(await upcoming(cog, guild, late)) == ("**Ann**: December 24 (today)", True)


async def test_upcoming_escapes_names(cog: Birthday, db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    inter = await upcoming(cog, upcoming_guild(FakeMember(1, "a*b")), ts(2026, 12, 24))
    assert reply(inter) == ("**a\\*b**: December 24 (today)", True)


async def test_upcoming_puts_february_29_on_the_28th_in_other_years(cog: Birthday, db: Database) -> None:
    db.set_birthday(1, 2, 29, 0)
    db.set_birthday(2, 2, 28, 0)
    db.set_birthday(3, 3, 1, 0)
    guild = upcoming_guild(FakeMember(1, "Leap"), FakeMember(2, "Plain"), FakeMember(3, "Mar"))
    inter = await upcoming(cog, guild, ts(2027, 2, 28))
    assert reply(inter) == (
        "**Leap**: February 29 (today)\n**Plain**: February 28 (today)\n**Mar**: March 1",
        True,
    )
    # In a leap year it is a day later than the 28th.
    inter = await upcoming(cog, guild, ts(2028, 2, 28))
    assert reply(inter) == (
        "**Plain**: February 28 (today)\n**Leap**: February 29\n**Mar**: March 1",
        True,
    )


def test_the_group_is_wired_with_its_constraints() -> None:
    group = Birthday.birthday
    assert group.name == "birthday"
    day = next(p for p in group.get_command("set").parameters if p.name == "day")  # type: ignore[union-attr]
    assert (day.min_value, day.max_value) == (1, 31)
    assert {c.name for c in group.commands} == {"set", "remove", "show", "upcoming"}


# The daily post


class Channel:
    def __init__(self) -> None:
        self.posts: list[tuple[str, float]] = []
        self.error: Exception | None = None
        self.clock: Clock | None = None

    async def send(self, content: str, **kwargs: Any) -> None:
        assert not kwargs, "a post must not override the client-wide allowed mentions"
        if self.error is not None:
            raise self.error
        assert self.clock is not None
        self.posts.append((content, self.clock()))


class Bot:
    def __init__(self, db: Database, guild: FakeGuild) -> None:
        self.db = db
        self.guild = guild
        self.config = SimpleNamespace(guild_id=GUILD_ID)

    def get_guild(self, guild_id: int) -> FakeGuild:
        return self.guild


class Harness:
    def __init__(self, db: Database, start: float, *members: FakeMember) -> None:
        self.db = db
        self.clock = Clock(start)
        self.channel = Channel()
        self.channel.clock = self.clock
        self.bot = Bot(db, FakeGuild(self.channel, *members))

    async def run(self, until: float) -> None:
        """Run a fresh service, as after a restart, until virtual time reaches `until`."""
        service = BirthdayService(self.bot, clock=self.clock, sleep=self.clock.sleep)
        await service.start()
        await self.spin(until)
        await service.close()
        assert self.clock.t >= until, "virtual time never reached `until`: the loop is dead"

    async def spin(self, until: float) -> None:
        for _ in range(20000):
            if self.clock.t >= until:
                break
            await asyncio.sleep(0)

    @property
    def texts(self) -> list[str]:
        return [text for text, _ in self.channel.posts]


async def test_posts_at_nine_pacific_for_the_right_people_only(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    db.set_birthday(2, 12, 24, 0)
    db.set_birthday(3, 12, 25, 0)
    h = Harness(db, ts(2026, 12, 24, 0, 0), FakeMember(1), FakeMember(2), FakeMember(3))
    await h.run(slot_ts(2026, 12, 24) + 3600)
    assert h.texts == ["\U0001f382 Happy birthday <@1>!", "\U0001f382 Happy birthday <@2>!"]
    assert [t for _, t in h.channel.posts] == [slot_ts(2026, 12, 24)] * 2
    assert slot_for(date(2026, 12, 24)).hour == 9


async def test_nothing_before_nine(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 0, 0), FakeMember(1))
    await h.run(slot_ts(2026, 12, 24) - 60)
    assert h.texts == []


async def test_keeps_going_day_after_day(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    db.set_birthday(2, 12, 26, 0)
    h = Harness(db, ts(2026, 12, 24, 0, 0), FakeMember(1), FakeMember(2))
    await h.run(slot_ts(2026, 12, 26) + 60)
    assert [t for _, t in h.channel.posts] == [slot_ts(2026, 12, 24), slot_ts(2026, 12, 26)]


async def test_a_birthday_posts_again_the_next_year(db: Database) -> None:
    db.set_birthday(1, 1, 1, 0)
    h = Harness(db, ts(2026, 12, 31, 0, 0), FakeMember(1))
    await h.run(slot_ts(2028, 1, 1) + 60)
    assert [t for _, t in h.channel.posts] == [slot_ts(2027, 1, 1), slot_ts(2028, 1, 1)]


async def test_the_post_is_recorded_before_it_is_sent(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 10), FakeMember(1))
    seen: list[bool] = []
    original = h.channel.send

    async def check(content: str, **kw: Any) -> None:
        seen.append(db.claim_birthday_post("2026-12-24", 1, 0) is False)
        await original(content, **kw)

    h.channel.send = check  # type: ignore[method-assign]
    await h.run(slot_ts(2026, 12, 24) + 7200)
    assert seen == [True]


async def test_a_failed_send_is_not_retried_after_a_restart(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 10), FakeMember(1))
    h.channel.error = forbidden()
    await h.run(slot_ts(2026, 12, 24) + 7200)
    h.channel.error = None
    h.clock.t = ts(2026, 12, 24, 11)
    await h.run(slot_ts(2026, 12, 24) + 14400)
    assert h.texts == []


async def test_a_failed_send_does_not_stop_the_next_person(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    db.set_birthday(2, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 10), FakeMember(1), FakeMember(2))
    original = h.channel.send
    failed: list[str] = []

    async def flaky(content: str, **kw: Any) -> None:
        if "<@1>" in content:
            failed.append(content)
            raise forbidden()
        await original(content, **kw)

    h.channel.send = flaky  # type: ignore[method-assign]
    await h.run(slot_ts(2026, 12, 24) + 7200)
    assert failed and h.texts == ["\U0001f382 Happy birthday <@2>!"]


async def test_no_repeat_after_a_restart(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 0), FakeMember(1))
    await h.run(slot_ts(2026, 12, 24) + 60)
    assert len(h.texts) == 1
    h.clock.t = slot_ts(2026, 12, 24) + 1800
    await h.run(slot_ts(2026, 12, 24) + 7200)
    assert len(h.texts) == 1


async def test_a_start_after_nine_the_same_day_catches_up(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 15), FakeMember(1))
    await h.run(slot_ts(2026, 12, 24) + 24 * 3600 - 7200)
    assert h.texts == ["\U0001f382 Happy birthday <@1>!"]
    assert h.channel.posts[0][1] == ts(2026, 12, 24, 15)


async def test_a_start_the_next_day_does_not_post_yesterdays(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 25, 15), FakeMember(1))
    await h.run(slot_ts(2026, 12, 26) - 60)
    assert h.texts == []


async def test_february_29_posts_on_the_28th_in_a_non_leap_year(db: Database) -> None:
    db.set_birthday(1, 2, 29, 0)
    h = Harness(db, ts(2027, 2, 27, 0), FakeMember(1))
    await h.run(slot_ts(2027, 3, 1) + 60)
    assert [t for _, t in h.channel.posts] == [slot_ts(2027, 2, 28)]


async def test_february_29_posts_on_the_29th_in_a_leap_year_and_only_then(db: Database) -> None:
    db.set_birthday(1, 2, 29, 0)
    h = Harness(db, ts(2028, 2, 27, 0), FakeMember(1))
    await h.run(slot_ts(2028, 3, 1) + 60)
    assert [t for _, t in h.channel.posts] == [slot_ts(2028, 2, 29)]


async def test_a_member_who_left_is_skipped_and_not_recorded(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    db.set_birthday(2, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 0), FakeMember(2))
    await h.run(slot_ts(2026, 12, 24) + 3600)
    assert h.texts == ["\U0001f382 Happy birthday <@2>!"]
    assert db.claim_birthday_post("2026-12-24", 1, 0) is True


async def test_a_skipped_member_is_logged_at_info(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 0), FakeMember(2))
    with caplog.at_level(logging.INFO, logger="panda.birthdays"):
        await h.run(slot_ts(2026, 12, 24) + 3600)
    assert [r.levelno for r in caplog.records if "1 is not in the server" in r.message] == [logging.INFO]


async def test_the_post_mentions_by_id_not_by_name(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 10), FakeMember(1, "@everyone"))
    await h.run(slot_ts(2026, 12, 24) + 7200)
    assert h.texts == ["\U0001f382 Happy birthday <@1>!"]


async def test_an_unknown_general_posts_nothing_and_records_nothing(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    db.set_birthday(1, 12, 24, 0)
    db.set_setting(GENERAL_CHANNEL_KEY, "999")
    h = Harness(db, ts(2026, 12, 24, 10), FakeMember(1))
    with caplog.at_level(logging.ERROR):
        await h.run(slot_ts(2026, 12, 24) + 7200)
    assert h.texts == [] and any("#general is not known" in r.message for r in caplog.records)
    assert db.claim_birthday_post("2026-12-24", 1, 0) is True


async def test_a_failure_in_one_day_does_not_kill_the_loop(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    db.set_birthday(1, 12, 25, 0)
    h = Harness(db, ts(2026, 12, 24, 0), FakeMember(1))
    real = db.list_birthdays
    calls = []

    def flaky() -> Any:
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("db hiccup")
        return real()

    monkeypatch.setattr(db, "list_birthdays", flaky)
    with caplog.at_level(logging.ERROR):
        await h.run(slot_ts(2026, 12, 25) + 60)
    assert h.texts == ["\U0001f382 Happy birthday <@1>!"]
    assert any("the posts for" in r.message for r in caplog.records)


def test_the_delay_across_a_dst_change_is_real_elapsed_time() -> None:
    # Clocks went forward on 8 March 2026: noon on the 7th to 09:00 on the 8th is 21 wall
    # hours but only 20 real ones.
    assert delay_until(slot_for(date(2026, 3, 8)), ts(2026, 3, 7, 12)) == 20 * 3600
    # And back on 1 November 2026: 22 real hours of wall-clock 21.
    assert delay_until(slot_for(date(2026, 11, 1)), ts(2026, 10, 31, 12)) == 22 * 3600


async def test_a_birthday_on_the_dst_change_day_posts_at_nine(db: Database) -> None:
    db.set_birthday(1, 3, 8, 0)
    h = Harness(db, ts(2026, 3, 7, 12), FakeMember(1))
    await h.run(slot_ts(2026, 3, 8) + 60)
    assert [t for _, t in h.channel.posts] == [slot_ts(2026, 3, 8)]


async def test_the_loop_never_sleeps_longer_than_an_hour(db: Database) -> None:
    h = Harness(db, ts(2026, 12, 24, 0))
    await h.run(ts(2026, 12, 26))
    assert max(h.clock.slept) <= MAX_SLEEP_S


async def test_a_clock_that_jumps_back_after_a_post_does_not_post_again(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 0), FakeMember(1))
    service = BirthdayService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    await service.start()
    await h.spin(slot_ts(2026, 12, 24) + 60)
    assert len(h.texts) == 1
    # Even with the record gone, the running loop remembers it handled the day.
    db._conn.execute("DELETE FROM birthday_posts")
    h.clock.t = slot_ts(2026, 12, 24) - 7200
    await h.spin(slot_ts(2026, 12, 24) + 7200)
    await service.close()
    assert len(h.texts) == 1


async def test_a_dead_loop_is_logged_at_error(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def dead(self: BirthdayService) -> None:
        raise RuntimeError("loop died")

    monkeypatch.setattr(BirthdayService, "_loop", dead)
    h = Harness(db, ts(2026, 12, 24))
    service = BirthdayService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    with caplog.at_level(logging.ERROR):
        await service.start()
        for _ in range(3):
            await asyncio.sleep(0)
    assert any("daily loop died" in r.message for r in caplog.records)
    await service.close()


async def test_a_cancelled_loop_is_not_logged_as_dead(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    h = Harness(db, ts(2026, 12, 24))
    service = BirthdayService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    with caplog.at_level(logging.ERROR):
        await service.start()
        await asyncio.sleep(0)
        await service.close()
    assert caplog.records == []


async def test_a_corrected_date_posts_on_the_new_date_in_the_same_year(db: Database) -> None:
    db.set_birthday(1, 3, 1, 0)
    h = Harness(db, ts(2027, 3, 1, 0), FakeMember(1))
    await h.run(slot_ts(2027, 3, 1) + 60)
    assert len(h.texts) == 1
    db.set_birthday(1, 3, 2, 0)
    await h.run(slot_ts(2027, 3, 2) + 60)
    assert [t for _, t in h.channel.posts] == [slot_ts(2027, 3, 1), slot_ts(2027, 3, 2)]


async def test_a_birthday_set_for_today_after_the_run_is_not_posted_by_a_restart(db: Database) -> None:
    h = Harness(db, ts(2026, 12, 24, 0), FakeMember(1))
    await h.run(slot_ts(2026, 12, 24) + 60)
    db.set_birthday(1, 12, 24, 0)
    h.clock.t = ts(2026, 12, 24, 23, 50)
    await h.run(ts(2026, 12, 24, 23, 55))
    assert h.texts == []
    assert db.get_setting(LAST_RUN_KEY) == "2026-12-24"


async def test_downtime_across_nine_still_catches_up_the_same_day(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 23, 0), FakeMember(1))
    await h.run(slot_ts(2026, 12, 23) + 60)
    h.clock.t = ts(2026, 12, 24, 8, 59)
    await h.run(ts(2026, 12, 24, 8, 59) + 1)
    h.clock.t = ts(2026, 12, 24, 14)
    await h.run(ts(2026, 12, 24, 14, 5))
    assert [t for _, t in h.channel.posts] == [ts(2026, 12, 24, 14)]


async def test_a_restart_before_nine_waits_for_nine(db: Database) -> None:
    db.set_birthday(1, 12, 24, 0)
    h = Harness(db, ts(2026, 12, 24, 7), FakeMember(1))
    await h.run(ts(2026, 12, 24, 8))
    assert h.texts == [] and db.get_setting(LAST_RUN_KEY) is None
    await h.run(slot_ts(2026, 12, 24) + 60)
    assert [t for _, t in h.channel.posts] == [slot_ts(2026, 12, 24)]
