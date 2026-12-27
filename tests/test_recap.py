"""recap.py: the week window, each section, and the Sunday evening post."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from datetime import date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import db as db_module
from panda.checks import COMMANDS_CHANNEL_KEY
from panda.db import MIGRATIONS, Database
from panda.quotes import format_quote
from panda.recap import (
    FIELD_LIMIT,
    PACIFIC,
    RecapService,
    build_recap,
    next_sunday,
    slot_for,
    week_bounds,
    week_days,
)
from panda.setup import GENERAL_CHANNEL_KEY
from tests.interaction_fakes import forbidden, server_error
from tests.valorant_fakes import Clock

GENERAL_ID = 800
GUILD_ID = 1
SUNDAY = date(2026, 12, 27)  # posted that Sunday, covering Sun Dec 20 to Sat Dec 26


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(COMMANDS_CHANNEL_KEY, "700")
    database.set_setting(GENERAL_CHANNEL_KEY, str(GENERAL_ID))
    yield database
    database.close()


def ts(year: int, month: int, day: int, hour: int = 12) -> int:
    return int(datetime(year, month, day, hour, tzinfo=PACIFIC).timestamp())


class FakeMember:
    def __init__(self, user_id: int, display_name: str) -> None:
        self.id = user_id
        self.display_name = display_name


class FakeChannel:
    def __init__(self) -> None:
        self.embeds: list[discord.Embed] = []
        self.times: list[float] = []
        self.error: Exception | None = None
        self.clock: Clock | None = None
        self.on_send: Any = None

    async def send(self, **kwargs: Any) -> None:
        assert set(kwargs) == {"embed"}, "a post must not override the client-wide allowed mentions"
        if self.on_send is not None:
            self.on_send()
        if self.error is not None:
            raise self.error
        self.embeds.append(kwargs["embed"])
        assert self.clock is not None
        self.times.append(self.clock())


class FakeGuild:
    name = "The Boys"

    def __init__(self, channel: Any, *members: FakeMember) -> None:
        self.channel = channel
        self._members = {m.id: m for m in members}

    def get_member(self, user_id: int) -> FakeMember | None:
        return self._members.get(user_id)

    def get_channel(self, channel_id: int) -> Any:
        return self.channel if channel_id == GENERAL_ID else None


def guild_of(*people: tuple[int, str]) -> FakeGuild:
    return FakeGuild(FakeChannel(), *(FakeMember(i, n) for i, n in people))


def fields(embed: discord.Embed | None) -> dict[str, str]:
    assert embed is not None
    return {f.name or "": f.value or "" for f in embed.fields}


def sound(db: Database, name: str = "bonk", emoji: str = "\U0001f528") -> int:
    sound_id = db.add_sound(name=name, emoji=emoji, duration_ms=900, added_by=1)
    db.activate(sound_id, "memes")
    return sound_id


def clicks(db: Database, sound_id: int, day: str, n: int) -> None:
    for _ in range(n):
        db.add_sound_click(sound_id, day)


# Migration


def test_the_migration_adds_the_tables_to_a_database_with_data(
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
    upgraded.add_sound_click(1, "2026-12-21")
    assert upgraded.add_valorant_result("m", 1, True, 5)
    assert upgraded.claim_recap_week("2026-12-27", 5)
    upgraded.close()


# The week


def test_the_week_is_the_sunday_to_saturday_before_the_post() -> None:
    assert week_days(SUNDAY) == ("2026-12-20", "2026-12-26")


def test_the_slot_is_eight_pm_pacific() -> None:
    assert slot_for(SUNDAY).hour == 20
    assert slot_for(SUNDAY).timestamp() == ts(2026, 12, 27, 20)


def test_next_sunday() -> None:
    assert next_sunday(date(2026, 12, 27)) == date(2027, 1, 3)
    assert next_sunday(date(2026, 12, 28)) == date(2027, 1, 3)
    assert next_sunday(date(2026, 12, 24)) == date(2026, 12, 27)


@pytest.mark.parametrize(
    ("sunday", "hours"),
    [
        (date(2026, 12, 27), 168),
        (date(2027, 3, 21), 167),  # clocks went forward on the week's first Sunday
        (date(2026, 11, 8), 169),  # clocks went back on the week's first Sunday
    ],
)
def test_the_window_follows_pacific_midnights_across_dst(sunday: date, hours: int) -> None:
    start, end = week_bounds(sunday)
    assert (end - start) == hours * 3600
    assert datetime.fromtimestamp(start, PACIFIC).date() == sunday - timedelta(days=7)
    assert datetime.fromtimestamp(start, PACIFIC).hour == 0
    assert datetime.fromtimestamp(end, PACIFIC).date() == sunday
    assert datetime.fromtimestamp(end, PACIFIC).hour == 0
    assert datetime.fromtimestamp(end - 1, PACIFIC).date() == sunday - timedelta(days=1)


# Sections


def test_voice_has_the_total_and_the_top_three(db: Database) -> None:
    for user_id, hours in ((1, 5), (2, 10), (3, 2), (4, 7), (5, 1)):
        db.add_voice_seconds([user_id], "2026-12-23", hours * 3600)
    guild = guild_of((1, "Ann"), (2, "Bob"), (3, "Cy"), (4, "Di"), (5, "Ed"))
    value = fields(build_recap(db, guild, SUNDAY))["Voice"]  # type: ignore[arg-type]
    assert value.splitlines() == [
        "**25.0 h** in voice",
        "**1.** Bob: 10.0 h",
        "**2.** Di: 7.0 h",
        "**3.** Ann: 5.0 h",
    ]


def test_voice_counts_members_who_left_in_the_total_but_does_not_name_them(db: Database) -> None:
    db.add_voice_seconds([9], "2026-12-23", 20 * 3600)
    db.add_voice_seconds([1], "2026-12-23", 3600)
    value = fields(build_recap(db, guild_of((1, "Ann")), SUNDAY))["Voice"]  # type: ignore[arg-type]
    assert value.splitlines() == ["**21.0 h** in voice", "**1.** Ann: 1.0 h"]


def test_voice_ties_go_to_the_lower_user_id(db: Database) -> None:
    db.add_voice_seconds([5, 2], "2026-12-22", 3600)
    value = fields(build_recap(db, guild_of((2, "Two"), (5, "Five")), SUNDAY))["Voice"]  # type: ignore[arg-type]
    assert value.splitlines()[1:] == ["**1.** Two: 1.0 h", "**2.** Five: 1.0 h"]


def test_names_are_escaped(db: Database) -> None:
    db.add_voice_seconds([1], "2026-12-22", 3600)
    value = fields(build_recap(db, guild_of((1, "**@everyone**")), SUNDAY))["Voice"]  # type: ignore[arg-type]
    assert "**1.** \\*\\*@\u200beveryone\\*\\*: 1.0 h" in value


def test_only_the_seven_days_count(db: Database) -> None:
    # The Saturday before the week, and the Sunday of the post itself.
    for day in ("2026-12-19", "2026-12-27"):
        db.add_voice_seconds([1], day, 3600)
        db.add_game_seconds([(1, "Old")], day, 3600)
        clicks(db, sound(db, f"s{day}"), day, 5)
    assert build_recap(db, guild_of((1, "Ann")), SUNDAY) is None  # type: ignore[arg-type]
    db.add_voice_seconds([1], "2026-12-20", 1800)
    db.add_voice_seconds([1], "2026-12-26", 1800)
    value = fields(build_recap(db, guild_of((1, "Ann")), SUNDAY))["Voice"]  # type: ignore[arg-type]
    assert value.splitlines()[0] == "**1.0 h** in voice"


def test_top_sound_is_the_most_clicked_with_its_clicks(db: Database) -> None:
    bonk, honk = sound(db, "bonk"), sound(db, "honk", "\U0001f4ef")
    clicks(db, bonk, "2026-12-20", 2)
    clicks(db, bonk, "2026-12-26", 3)
    clicks(db, honk, "2026-12-24", 4)
    value = fields(build_recap(db, guild_of(), SUNDAY))["Top sound"]  # type: ignore[arg-type]
    assert value == "\U0001f528 bonk: 5 clicks"


def test_top_sound_says_click_for_one(db: Database) -> None:
    clicks(db, sound(db, "bonk"), "2026-12-24", 1)
    value = fields(build_recap(db, guild_of(), SUNDAY))["Top sound"]  # type: ignore[arg-type]
    assert value == "\U0001f528 bonk: 1 click"


def test_top_sound_skips_sounds_taken_off_the_board_or_deleted(db: Database) -> None:
    gone, off, kept = sound(db, "gone"), sound(db, "off"), sound(db, "kept")
    clicks(db, gone, "2026-12-24", 9)
    clicks(db, off, "2026-12-24", 8)
    clicks(db, kept, "2026-12-24", 1)
    db.delete_sound(gone)
    db.deactivate(off)
    value = fields(build_recap(db, guild_of(), SUNDAY))["Top sound"]  # type: ignore[arg-type]
    assert value == "\U0001f528 kept: 1 click"


def test_top_sound_alone_removed_leaves_the_section_out(db: Database) -> None:
    only = sound(db)
    clicks(db, only, "2026-12-24", 3)
    db.deactivate(only)
    assert build_recap(db, guild_of(), SUNDAY) is None  # type: ignore[arg-type]


def test_quote_of_the_week_is_one_saved_that_week_in_the_quotes_format(db: Database) -> None:
    def add(text: str, at: int) -> int:
        return db.add_quote(text=text, quoted_id=1, quoted_name="Old Name", added_by=2, added_at=at)

    add("before", ts(2026, 12, 19, 23))
    add("after", ts(2026, 12, 27, 0))
    inside = add("what a save", ts(2026, 12, 20, 0))
    guild = guild_of((1, "Ann"))
    value = fields(build_recap(db, guild, SUNDAY))["Quote of the week"]  # type: ignore[arg-type]
    quote = db.get_quote(inside)
    assert quote is not None
    assert value == format_quote(quote, "Ann") == '"what a save" - Ann, 2026'


def test_quote_of_the_week_is_chosen_among_the_weeks_quotes(db: Database) -> None:
    ids = [
        db.add_quote(text=t, quoted_id=1, quoted_name="Ann", added_by=2, added_at=ts(2026, 12, 23))
        for t in ("one", "two", "three")
    ]
    seen: list[Any] = []

    def choose(options: Any) -> int:
        seen.append(list(options))
        return options[1]

    value = fields(build_recap(db, guild_of((1, "Ann")), SUNDAY, choose))["Quote of the week"]  # type: ignore[arg-type]
    assert seen == [ids]
    assert value.startswith('"two"')


def test_quote_of_the_week_is_kept_inside_the_field_limit(db: Database) -> None:
    db.add_quote(text="*" * 500, quoted_id=1, quoted_name="x", added_by=2, added_at=ts(2026, 12, 23))
    value = fields(build_recap(db, guild_of((1, "*" * 32)), SUNDAY))["Quote of the week"]  # type: ignore[arg-type]
    assert len(format_quote(db.get_quote(1), "*" * 32)) > FIELD_LIMIT  # type: ignore[arg-type]
    assert len(value) == FIELD_LIMIT


def test_valorant_lists_wins_most_first_with_singular_forms(db: Database) -> None:
    start = ts(2026, 12, 22)
    for n, (user_id, wins, losses) in enumerate(((1, 1, 3), (2, 3, 0), (3, 2, 1), (4, 0, 2))):
        for i in range(wins):
            db.add_valorant_result(f"w{n}{i}", user_id, True, start + i)
        for i in range(losses):
            db.add_valorant_result(f"l{n}{i}", user_id, False, start + i)
    guild = guild_of((1, "Ann"), (2, "Bob"), (3, "Cy"), (4, "Di"))
    value = fields(build_recap(db, guild, SUNDAY))["Valorant"]  # type: ignore[arg-type]
    assert value.splitlines() == ["Bob: 3 wins", "Cy: 2 wins", "Ann: 1 win"]


def test_valorant_ignores_matches_outside_the_week_and_members_who_left(db: Database) -> None:
    db.add_valorant_result("a", 1, True, ts(2026, 12, 19, 23))
    # Sunday evening after the post: counted next week, not this one.
    db.add_valorant_result("b", 1, True, ts(2026, 12, 27, 21))
    db.add_valorant_result("c", 9, True, ts(2026, 12, 24))
    assert build_recap(db, guild_of((1, "Ann")), SUNDAY) is None  # type: ignore[arg-type]


def test_valorant_list_is_cut_to_fit_the_field(db: Database) -> None:
    people = [(i, "N" * 32) for i in range(1, 60)]
    for user_id, _ in people:
        db.add_valorant_result(f"m{user_id}", user_id, True, ts(2026, 12, 24))
    value = fields(build_recap(db, guild_of(*people), SUNDAY))["Valorant"]  # type: ignore[arg-type]
    assert 0 < len(value) <= FIELD_LIMIT
    assert all(line.startswith("N") for line in value.splitlines())


def test_most_played_is_the_top_game_and_its_hours(db: Database) -> None:
    db.add_game_seconds([(1, "Valorant"), (2, "Valorant"), (1, "Chess")], "2026-12-25", 3600)
    db.add_game_seconds([(1, "Valorant")], "2026-12-26", 1800)
    value = fields(build_recap(db, guild_of(), SUNDAY))["Most played"]  # type: ignore[arg-type]
    assert value == "Valorant: 2.5 h"


def test_most_played_escapes_the_game_name(db: Database) -> None:
    db.add_game_seconds([(1, "*Bold*")], "2026-12-25", 3600)
    assert fields(build_recap(db, guild_of(), SUNDAY))["Most played"] == "\\*Bold\\*: 1.0 h"  # type: ignore[arg-type]


def test_the_sections_come_in_order_and_empty_ones_are_left_out(db: Database) -> None:
    guild = guild_of((1, "Ann"))
    db.add_game_seconds([(1, "Chess")], "2026-12-25", 3600)
    embed = build_recap(db, guild, SUNDAY)  # type: ignore[arg-type]
    assert embed is not None
    assert embed.title == "\U0001f4c5 This week in The Boys"
    assert list(fields(embed)) == ["Most played"]

    db.add_voice_seconds([1], "2026-12-25", 3600)
    clicks(db, sound(db), "2026-12-25", 1)
    db.add_quote(text="q", quoted_id=1, quoted_name="Ann", added_by=2, added_at=ts(2026, 12, 25))
    db.add_valorant_result("m", 1, True, ts(2026, 12, 25))
    embed = build_recap(db, guild, SUNDAY)  # type: ignore[arg-type]
    assert list(fields(embed)) == ["Voice", "Top sound", "Quote of the week", "Valorant", "Most played"]
    assert embed is not None
    assert len(embed) <= 6000
    assert all(len(f.value or "") <= FIELD_LIMIT for f in embed.fields)


def test_nothing_at_all_gives_no_recap(db: Database) -> None:
    assert build_recap(db, guild_of((1, "Ann")), SUNDAY) is None  # type: ignore[arg-type]


# The Sunday evening post


class Bot:
    def __init__(self, db: Database, guild: FakeGuild | None) -> None:
        self.db = db
        self.guild = guild
        self.config = SimpleNamespace(guild_id=GUILD_ID)
        self.stocks = SimpleNamespace(week_profits=lambda sunday: [], current_tick=10**9)

    def get_guild(self, guild_id: int) -> FakeGuild | None:
        return self.guild


class Harness:
    def __init__(self, db: Database, start: float, *people: tuple[int, str]) -> None:
        self.db = db
        self.clock = Clock(start)
        self.channel = FakeChannel()
        self.channel.clock = self.clock
        self.guild = FakeGuild(self.channel, *(FakeMember(i, n) for i, n in people))
        self.bot = Bot(db, self.guild)

    async def run(self, until: float) -> None:
        """Run a fresh service, as after a restart, until virtual time reaches `until`."""
        service = RecapService(self.bot, clock=self.clock, sleep=self.clock.sleep)
        await service.start()
        for _ in range(20000):
            if self.clock.t >= until:
                break
            await asyncio.sleep(0)
        await service.close()
        assert self.clock.t >= until, "virtual time never reached `until`: the loop is dead"


def some_activity(db: Database) -> None:
    db.add_voice_seconds([1], "2026-12-25", 3600)


async def test_posts_on_sunday_at_eight_pacific(db: Database) -> None:
    some_activity(db)
    h = Harness(db, ts(2026, 12, 27, 0), (1, "Ann"))
    await h.run(ts(2026, 12, 27, 21))
    assert h.channel.times == [slot_for(SUNDAY).timestamp()]
    assert list(fields(h.channel.embeds[0])) == ["Voice"]


async def test_waits_through_the_week_for_sunday(db: Database) -> None:
    some_activity(db)
    h = Harness(db, ts(2026, 12, 24, 9), (1, "Ann"))
    await h.run(ts(2026, 12, 26, 23))
    assert h.channel.embeds == []
    await h.run(ts(2026, 12, 27, 21))
    assert len(h.channel.embeds) == 1


async def test_a_restart_the_same_evening_does_not_post_twice(db: Database) -> None:
    some_activity(db)
    h = Harness(db, ts(2026, 12, 27, 19), (1, "Ann"))
    await h.run(ts(2026, 12, 27, 20, ) + 600)
    assert len(h.channel.embeds) == 1
    await h.run(ts(2026, 12, 27, 23))
    assert len(h.channel.embeds) == 1


async def test_catches_up_when_started_later_the_same_evening(db: Database) -> None:
    some_activity(db)
    h = Harness(db, ts(2026, 12, 27, 22), (1, "Ann"))
    await h.run(ts(2026, 12, 27, 23))
    assert len(h.channel.embeds) == 1
    assert h.channel.times == [ts(2026, 12, 27, 22)]


async def test_does_not_catch_up_after_midnight(db: Database) -> None:
    some_activity(db)
    h = Harness(db, ts(2026, 12, 28, 0) + 60, (1, "Ann"))
    await h.run(ts(2026, 12, 29, 12))
    assert h.channel.embeds == []
    assert not db.has_recap_week("2026-12-27")


async def test_the_next_sunday_posts_its_own_week(db: Database) -> None:
    some_activity(db)
    db.add_game_seconds([(1, "Chess")], "2027-01-02", 3600)
    h = Harness(db, ts(2026, 12, 27, 19), (1, "Ann"))
    await h.run(ts(2027, 1, 3, 21))
    assert [list(fields(e)) for e in h.channel.embeds] == [["Voice"], ["Most played"]]
    assert db.has_recap_week("2027-01-03")


async def test_the_week_is_recorded_before_the_post_is_attempted(db: Database) -> None:
    some_activity(db)
    h = Harness(db, ts(2026, 12, 27, 20) + 1, (1, "Ann"))
    seen: list[bool] = []
    h.channel.on_send = lambda: seen.append(db.has_recap_week("2026-12-27"))
    await h.run(ts(2026, 12, 27, 21))
    assert seen == [True]


async def test_a_failed_post_loses_the_recap_but_never_repeats_it(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    some_activity(db)
    h = Harness(db, ts(2026, 12, 27, 20) + 1, (1, "Ann"))
    h.channel.error = server_error()
    with caplog.at_level(logging.ERROR):
        await h.run(ts(2026, 12, 27, 21))
    assert "could not post the recap" in caplog.text
    h.channel.error = None
    await h.run(ts(2026, 12, 27, 23))
    assert h.channel.embeds == []


async def test_a_recorded_week_is_not_even_built_again(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from panda import recap

    some_activity(db)
    db.claim_recap_week("2026-12-27", 1)
    built: list[Any] = []
    monkeypatch.setattr(recap, "build_recap", lambda *a, **k: built.append(a))
    h = Harness(db, ts(2026, 12, 27, 21), (1, "Ann"))
    await h.run(ts(2026, 12, 27, 22))
    assert built == []
    assert h.channel.embeds == []


async def test_a_week_with_nothing_posts_nothing_and_is_recorded(db: Database) -> None:
    h = Harness(db, ts(2026, 12, 27, 20) + 1, (1, "Ann"))
    await h.run(ts(2026, 12, 27, 21))
    assert h.channel.embeds == []
    assert db.has_recap_week("2026-12-27")
    # What happens after the slot is not posted by a later restart.
    some_activity(db)
    await h.run(ts(2026, 12, 27, 23))
    assert h.channel.embeds == []


async def test_an_unknown_general_posts_nothing_and_leaves_the_week_open(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    some_activity(db)
    db.delete_setting(GENERAL_CHANNEL_KEY)
    h = Harness(db, ts(2026, 12, 27, 20) + 1, (1, "Ann"))
    with caplog.at_level(logging.ERROR):
        await h.run(ts(2026, 12, 27, 21))
    assert "#general is not known" in caplog.text
    assert h.channel.embeds == []
    assert not db.has_recap_week("2026-12-27")


async def test_an_unknown_server_posts_nothing(db: Database) -> None:
    some_activity(db)
    h = Harness(db, ts(2026, 12, 27, 20) + 1, (1, "Ann"))
    h.bot.guild = None
    await h.run(ts(2026, 12, 27, 21))
    assert not db.has_recap_week("2026-12-27")


async def test_a_failure_building_the_recap_does_not_kill_the_loop(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from panda import recap

    some_activity(db)

    def boom(*_: Any, **__: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(recap, "build_recap", boom)
    h = Harness(db, ts(2026, 12, 27, 20) + 1, (1, "Ann"))
    with caplog.at_level(logging.ERROR):
        await h.run(ts(2027, 1, 3, 12))
    assert "failed" in caplog.text


def test_sunday_evening_after_the_post_goes_in_the_next_recap(db: Database) -> None:
    db.add_voice_seconds([1], "2026-12-27", 3600)
    db.add_valorant_result("late", 1, True, ts(2026, 12, 27, 23))
    guild = guild_of((1, "Ann"))
    assert build_recap(db, guild, SUNDAY) is None  # type: ignore[arg-type]
    later = fields(build_recap(db, guild, date(2027, 1, 3)))  # type: ignore[arg-type]
    assert later["Voice"].splitlines()[0] == "**1.0 h** in voice"
    assert later["Valorant"] == "Ann: 1 win"


def test_sound_ties_go_to_the_older_sound(db: Database) -> None:
    older, newer = sound(db, "older"), sound(db, "newer")
    clicks(db, newer, "2026-12-24", 2)
    clicks(db, older, "2026-12-24", 2)
    value = fields(build_recap(db, guild_of(), SUNDAY))["Top sound"]  # type: ignore[arg-type]
    assert "older" in value


def test_game_ties_go_to_the_name_first_in_order(db: Database) -> None:
    db.add_game_seconds([(1, "Zelda"), (1, "Apex")], "2026-12-24", 3600)
    assert fields(build_recap(db, guild_of(), SUNDAY))["Most played"] == "Apex: 1.0 h"  # type: ignore[arg-type]


@pytest.mark.parametrize(("ready_after", "traders"), [(180, True), (3600, False)])
async def test_after_an_outage_the_recap_waits_a_while_for_the_market(
    db: Database, ready_after: int, traders: bool
) -> None:
    some_activity(db)
    start = ts(2026, 12, 27, 20)
    h = Harness(db, start, (1, "Ann"))

    class Stocks:
        @property
        def current_tick(self) -> int:
            ready = h.clock.t >= start + ready_after
            return int(ts(2026, 12, 27, 20) if ready else ts(2026, 12, 25)) // 3600

        def week_profits(self, sunday: date) -> list[tuple[int, int]]:
            return [(1, 5)] if self.current_tick * 3600 >= start else []

    h.bot.stocks = Stocks()  # type: ignore[assignment]
    await h.run(start + 1800)
    [embed] = h.channel.embeds
    assert ("Traders" in fields(embed)) is traders


# Blackjack


def hand_of(db: Database, user_id: int, at: int, staked: int, paid: int) -> None:
    db.add_blackjack_result(user_id, at, staked, paid)


def test_the_blackjack_field_is_net_over_the_week_and_follows_traders(db: Database) -> None:
    inside = ts(2026, 12, 22)
    hand_of(db, 1, inside, 10_000, 25_000)
    hand_of(db, 1, inside, 500, 0)
    hand_of(db, 2, inside, 9_000, 18_000)
    hand_of(db, 2, inside, 36_000, 0)
    hand_of(db, 3, inside, 100, 100)
    # Outside the week on both sides.
    hand_of(db, 3, ts(2026, 12, 19), 0, 90_000)
    hand_of(db, 3, ts(2026, 12, 27), 0, 90_000)
    guild = guild_of((1, "Ann"), (2, "Bob_"), (3, "Cat"))
    embed = build_recap(db, guild, SUNDAY, profits=[(1, 5)])
    assert embed is not None
    assert [f.name for f in embed.fields] == ["Traders", "Blackjack"]
    assert fields(embed)["Blackjack"] == (
        "Biggest winner: **Ann**, +14,500 \U0001f38b\n"
        "Biggest loser: **Bob\\_**, -27,000 \U0001f38b"
    )


@pytest.mark.parametrize(
    ("paid", "line"),
    [(2000, "Biggest winner: **Ann**"), (0, "Biggest loser: **Ann**"), (1000, None)],
)
def test_blackjack_names_a_winner_only_above_zero_and_a_loser_only_below(
    db: Database, paid: int, line: str | None
) -> None:
    hand_of(db, 1, ts(2026, 12, 22), 1000, paid)
    embed = build_recap(db, guild_of((1, "Ann")), SUNDAY)
    if line is None:
        assert embed is None
    else:
        value = fields(embed)["Blackjack"]
        assert value.startswith(line) and "\n" not in value


def test_blackjack_skips_members_who_have_left(db: Database) -> None:
    hand_of(db, 9, ts(2026, 12, 22), 0, 5_000)
    hand_of(db, 1, ts(2026, 12, 22), 0, 10)
    assert "Ann" in fields(build_recap(db, guild_of((1, "Ann")), SUNDAY))["Blackjack"]
