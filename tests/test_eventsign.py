"""eventsign.py: the event sign counts down to the closest upcoming event."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda.checks import GAMER_ROLE_KEY
from panda.db import Database
from panda.eventsign import (
    EVENT_SIGN_CHANNEL_KEY,
    MAX_SLEEP_S,
    MIN_RENAME_GAP_S,
    START_HOLD_S,
    EventSign,
    next_change,
    public_events,
    sign_text,
)
from tests.interaction_fakes import forbidden

GUILD_ID = 1234
NOW = 1_800_000_000.0
MIN, HOUR, DAY = 60, 3600, 86400
NONE = "\U0001f4c5 No events"


def event(
    name: str = "Game",
    in_seconds: float = HOUR,
    *,
    id: int = 1,
    status: discord.EventStatus = discord.EventStatus.scheduled,
    guild_id: int = GUILD_ID,
    channel_id: int | None = None,
) -> Any:
    start = datetime.fromtimestamp(NOW + in_seconds, UTC)
    return SimpleNamespace(
        id=id,
        name=name,
        start_time=start,
        status=status,
        guild_id=guild_id,
        channel_id=channel_id,
    )


def shown(time_text: str, name: str = "Game") -> str:
    return f"\U0001f4c5 {time_text}: {name}"


@pytest.mark.parametrize(
    ("remaining", "expected"),
    [
        (START_HOLD_S + 1, "5 min"),
        (5 * MIN, "5 min"),
        (5 * MIN + 1, "10 min"),
        (55 * MIN, "55 min"),
        (55 * MIN + 1, "1 hour"),
        (HOUR, "1 hour"),
        (HOUR + 30 * MIN - 1, "1 hour"),
        (HOUR + 30 * MIN, "2 hours"),
        (2 * HOUR + 30 * MIN, "3 hours"),  # round() would say 2
        (5 * HOUR, "5 hours"),
        (23 * HOUR + 30 * MIN - 1, "23 hours"),
        (23 * HOUR + 30 * MIN, "1 day"),
        (36 * HOUR - 1, "1 day"),
        (36 * HOUR, "2 days"),
        (2 * DAY + 12 * HOUR, "3 days"),  # round() would say 2
        (12 * DAY, "12 days"),
        (400 * DAY, "400 days"),
    ],
)
def test_the_countdown_at_every_boundary(remaining: float, expected: str) -> None:
    assert sign_text([event(in_seconds=remaining)], NOW) == shown(expected)


@pytest.mark.parametrize(
    "gone",
    [
        event(in_seconds=0),
        event(in_seconds=-HOUR),
        event(status=discord.EventStatus.active),
        event(status=discord.EventStatus.completed),
        event(status=discord.EventStatus.cancelled),
    ],
)
def test_started_passed_and_finished_events_are_dropped(gone: Any) -> None:
    assert sign_text([gone], NOW) == NONE
    assert sign_text([gone, event("Next", 2 * DAY, id=2)], NOW) == shown("2 days", "Next")
    assert next_change([gone], NOW) is None


@pytest.mark.parametrize("remaining", [1, START_HOLD_S])
def test_an_event_in_its_last_minutes_is_left_out(remaining: float) -> None:
    soon = event(in_seconds=remaining)
    assert sign_text([soon], NOW) == NONE
    assert sign_text([soon, event("Next", 2 * DAY, id=2)], NOW) == shown("2 days", "Next")
    assert next_change([soon], NOW) is None


def test_no_events() -> None:
    assert sign_text([], NOW) == NONE
    assert next_change([], NOW) is None


def test_the_earliest_wins_and_ties_go_to_the_lower_id() -> None:
    later = event("Later", 3 * DAY, id=1)
    high = event("High", DAY, id=9)
    low = event("Low", DAY, id=2)
    assert sign_text([later, high, low], NOW) == shown("1 day", "Low")


def test_whitespace_in_the_name_is_collapsed_and_markdown_left_alone() -> None:
    text = sign_text([event("  **Movie**\n\n  night_2 \t")], NOW)
    assert text == shown("1 hour", "**Movie** night_2")


def test_long_names_are_cut_to_discords_limit() -> None:
    room = 100 - len(shown("1 hour", ""))
    assert sign_text([event("x" * room)], NOW) == shown("1 hour", "x" * room)
    cut = sign_text([event("x" * (room + 1))], NOW)
    assert cut == shown("1 hour", "x" * (room - 1) + "\u2026")
    assert len(cut) == 100


@pytest.mark.parametrize(
    "remaining",
    [START_HOLD_S + 1, 5 * MIN, 7 * MIN, 55 * MIN, HOUR, 90 * MIN, 5 * HOUR, 23.5 * HOUR - 1,
     23.5 * HOUR, 36 * HOUR, 12 * DAY],
)
def test_next_change_is_just_past_the_moment_the_text_changes(remaining: float) -> None:
    events = [event(in_seconds=remaining)]
    at = next_change(events, NOW)
    assert at is not None and at > NOW
    assert sign_text(events, at) != sign_text(events, NOW)
    assert sign_text(events, max(NOW, at - 1)) == sign_text(events, NOW)


class FakeVoice(discord.VoiceChannel):
    """Passes `isinstance(..., discord.VoiceChannel)` without a connection."""

    def __init__(self, channel_id: int, name: str) -> None:  # super().__init__ is skipped on purpose
        self.id = channel_id
        self.name = name
        self.edits: list[str] = []
        self.fail: Exception | None = None
        self.stored_as: str | None = None

    async def edit(self, *, reason: str | None = None, **options: Any) -> Any:  # type: ignore[override]
        if self.fail is not None:
            raise self.fail
        self.edits.append(options["name"])
        self.name = self.stored_as or options["name"]
        return SimpleNamespace(name=self.name)


class FakeTime:
    """Time only passes when the test says so; sleepers wake when it reaches them."""

    def __init__(self) -> None:
        self.wall = NOW
        self.mono = 50.0
        self.sleepers: list[tuple[float, asyncio.Future[None]]] = []
        self.slept: list[float] = []

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self.sleepers.append((self.mono + seconds, future))
        await future

    async def advance(self, seconds: float) -> None:
        end = self.mono + seconds
        await settle()
        while True:
            due = [w for w, f in self.sleepers if not f.done() and w <= end]
            if not due:
                break
            step = max(0.0, min(due) - self.mono)
            self.mono += step
            self.wall += step
            for when, future in self.sleepers:
                if not future.done() and when <= self.mono:
                    future.set_result(None)
            await settle()
        self.wall += end - self.mono
        self.mono = end


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


class FakeGuild:
    def __init__(self) -> None:
        self.channel: FakeVoice | None = FakeVoice(9, NONE)
        self.scheduled_events: list[Any] = []
        self.default_role = "everyone"
        self.rooms: dict[int, Any] = {}

    def get_role(self, role_id: int) -> str | None:
        return "gamer" if role_id == 50 else None

    def get_channel(self, channel_id: int) -> Any:
        if channel_id in self.rooms:
            return self.rooms[channel_id]
        return self.channel if self.channel and self.channel.id == channel_id else None


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(EVENT_SIGN_CHANNEL_KEY, "9")
    yield database
    database.close()


@pytest.fixture
def guild() -> FakeGuild:
    return FakeGuild()


@pytest.fixture
def clock() -> FakeTime:
    return FakeTime()


def make_sign(db: Database, guild: FakeGuild, clock: FakeTime) -> EventSign:
    bot = SimpleNamespace(
        config=SimpleNamespace(guild_id=GUILD_ID),
        db=db,
        get_guild=lambda gid: guild if gid == GUILD_ID else None,
    )
    return EventSign(
        bot, clock=lambda: clock.wall, monotonic=lambda: clock.mono, sleep=clock.sleep
    )


@pytest.fixture
async def sign(db: Database, guild: FakeGuild, clock: FakeTime) -> AsyncIterator[EventSign]:
    service = make_sign(db, guild, clock)
    yield service
    await service.close()


def edits(guild: FakeGuild) -> list[str]:
    assert guild.channel is not None
    return guild.channel.edits


async def test_it_renames_at_each_boundary_and_drops_the_event_at_start(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    guild.scheduled_events = [event(in_seconds=15 * MIN), event("Next", 2 * DAY, id=2)]
    sign.start()
    await settle()
    assert edits(guild) == [shown("15 min")]
    await clock.advance(5 * MIN + 1)
    assert edits(guild)[-1] == shown("10 min")
    await clock.advance(5 * MIN)
    assert edits(guild)[-1] == shown("5 min")
    await clock.advance(5 * MIN - 2)
    assert edits(guild)[-1] == shown("5 min")
    await clock.advance(3)
    assert edits(guild)[-1] == shown("2 days", "Next")
    assert len(edits(guild)) == 4


def timed_edits(guild: FakeGuild, clock: FakeTime) -> list[tuple[float, str]]:
    """Makes each rename take a moment, and records when it landed."""
    channel = guild.channel
    assert channel is not None
    original = channel.edit
    landed: list[tuple[float, str]] = []

    async def edit(**kwargs: Any) -> Any:
        clock.wall += 0.4
        clock.mono += 0.4
        landed.append((clock.wall - NOW, kwargs["name"]))
        return await original(**kwargs)

    channel.edit = edit  # type: ignore[method-assign]
    return landed


async def run_until(clock: FakeTime, seconds: float) -> None:
    await clock.advance(NOW + seconds - clock.wall)


def assert_dropped_at(landed: list[tuple[float, str]], start: float) -> None:
    at, text = landed[-1]
    assert text == NONE
    # At worst a rename made just before the hold still occupies the slot.
    assert start <= at <= start + (MIN_RENAME_GAP_S - START_HOLD_S) + 1


@pytest.mark.parametrize("name", ["Game", "Raid: part 2", "x" * 150])
@pytest.mark.parametrize("minutes", [180, 58, 57, 12])
async def test_the_drop_lands_at_the_start_however_far_ahead_it_was_made(
    sign: EventSign, guild: FakeGuild, clock: FakeTime, minutes: int, name: str
) -> None:
    landed = timed_edits(guild, clock)
    guild.scheduled_events = [event(name, minutes * MIN)]
    sign.start()
    await run_until(clock, minutes * MIN + 10 * MIN)
    assert_dropped_at(landed, minutes * MIN)


async def test_the_drop_lands_at_the_start_after_a_late_edit(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    landed = timed_edits(guild, clock)
    guild.scheduled_events = [event(in_seconds=3 * HOUR)]
    sign.start()
    await run_until(clock, 3 * HOUR - 57 * MIN)
    guild.scheduled_events = [event("New name", 3 * HOUR)]
    sign.start()
    await run_until(clock, 3 * HOUR + 10 * MIN)
    assert_dropped_at(landed, 3 * HOUR)


async def test_an_event_made_minutes_ahead_is_never_shown(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    guild.scheduled_events = [event(in_seconds=4 * MIN)]
    sign.start()
    await run_until(clock, 10 * MIN)
    assert edits(guild) == []


@pytest.mark.parametrize("second", ["Second", "Game"])
async def test_a_new_event_does_not_pass_for_a_far_one_of_the_same_name(
    sign: EventSign, guild: FakeGuild, clock: FakeTime, second: str
) -> None:
    far = event("Game", 2 * DAY)
    guild.scheduled_events = [far]
    sign.start()
    await run_until(clock, 10 * MIN)
    guild.scheduled_events = [far, event(second, 14 * MIN, id=2)]
    sign.start()
    await settle()
    assert edits(guild) == [shown("2 days")]


async def test_two_events_close_together(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    landed = timed_edits(guild, clock)
    guild.scheduled_events = [event("A", HOUR), event("B", HOUR + 2 * MIN, id=2)]
    sign.start()
    await run_until(clock, HOUR + 10 * MIN)
    assert_dropped_at(landed, HOUR)
    assert not any(": B" in text for _, text in landed)


async def test_a_cancelled_event_gives_way_to_one_about_to_start_without_showing_it(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    first, second = event("A", HOUR), event("B", HOUR + MIN, id=2)
    guild.scheduled_events = [first, second]
    sign.start()
    await run_until(clock, HOUR - 2 * MIN)
    guild.scheduled_events = [second]
    sign.start()
    # The "5 min" rename still holds the slot, until about the start of "A".
    await run_until(clock, HOUR + 5)
    assert edits(guild)[-1] == NONE
    assert not any(": B" in text for text in edits(guild))


@pytest.mark.parametrize("name", ["Game", "Raid: part 2", "x" * 150])
async def test_a_restart_in_the_last_minutes_keeps_the_event_until_its_start(
    db: Database, guild: FakeGuild, clock: FakeTime, name: str
) -> None:
    guild.scheduled_events = [event(name, 3 * MIN)]
    assert guild.channel is not None
    before = sign_text([event(name, 5 * MIN)], NOW)
    guild.channel.name = before
    landed = timed_edits(guild, clock)
    restarted = make_sign(db, guild, clock)
    restarted.start()
    await run_until(clock, 3 * MIN - 1)
    assert landed == []
    await run_until(clock, 10 * MIN)
    await restarted.close()
    assert_dropped_at(landed, 3 * MIN)


async def test_a_name_discord_stores_differently_is_still_held_until_the_start(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    assert guild.channel is not None
    guild.channel.stored_as = "something else"
    guild.scheduled_events = [event(in_seconds=400), event("Next", 2 * DAY, id=2)]
    sign.start()
    await run_until(clock, 399)
    assert edits(guild) == [shown("10 min")]
    await run_until(clock, 402)
    assert edits(guild)[-1] == shown("2 days", "Next")


@pytest.mark.parametrize("how", ["by hand", "with events unchanged for hours"])
async def test_a_sign_renamed_by_hand_is_put_back(
    sign: EventSign, guild: FakeGuild, clock: FakeTime, how: str
) -> None:
    assert guild.channel is not None
    guild.scheduled_events = [event(in_seconds=10 * DAY)] if how != "by hand" else []
    guild.channel.name = "stale"
    sign.start()
    await clock.advance(MIN_RENAME_GAP_S + 1)
    wanted = guild.channel.name
    guild.channel.name = "lol"
    await clock.advance(MAX_SLEEP_S)
    assert guild.channel.name == wanted != "lol"


async def test_a_missing_channel_with_a_change_due_does_not_spin(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    guild.scheduled_events = [event(in_seconds=10 * DAY)]
    sign.start()
    await clock.advance(MIN_RENAME_GAP_S + 1)
    guild.channel = None
    clock.wall += 5 * DAY
    sign.start()
    await settle()
    # A wake-up time left in the past would make this a sleep of nothing.
    assert clock.slept[-1] == MAX_SLEEP_S


async def test_an_update_during_a_blocked_rename_is_not_lost(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    channel = guild.channel
    assert channel is not None
    original = channel.edit
    gate = asyncio.Event()

    async def blocked(**kwargs: Any) -> Any:
        await gate.wait()
        return await original(**kwargs)

    channel.edit = blocked  # type: ignore[method-assign]
    guild.scheduled_events = [event("A", 2 * DAY)]
    sign.start()
    await settle()
    guild.scheduled_events = [event("B", 2 * DAY)]
    await sign.on_scheduled_event_update(None, guild.scheduled_events[0])
    gate.set()
    await clock.advance(MIN_RENAME_GAP_S + 1)
    assert channel.name == shown("2 days", "B")


@pytest.mark.parametrize("jump", [-DAY, DAY])
async def test_a_wall_clock_jump_does_not_change_the_spacing(
    sign: EventSign, guild: FakeGuild, clock: FakeTime, jump: int
) -> None:
    guild.scheduled_events = [event("A", 5 * DAY)]
    sign.start()
    await settle()
    clock.wall += jump
    guild.scheduled_events = [event("B", 5 * DAY)]
    sign.start()
    await clock.advance(MIN_RENAME_GAP_S - 1)
    assert len(edits(guild)) == 1
    await clock.advance(2)
    assert len(edits(guild)) == 2


async def test_a_failed_rename_is_retried_at_the_next_change(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    channel = guild.channel
    assert channel is not None
    channel.fail = forbidden()
    guild.scheduled_events = [event(in_seconds=20 * MIN)]
    sign.start()
    await settle()
    channel.fail = None
    await clock.advance(5 * MIN + 1)
    assert channel.edits == [shown("15 min")]


async def test_it_wakes_by_itself_when_the_text_is_due(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    guild.scheduled_events = [event(in_seconds=15 * MIN + 400)]
    sign.start()
    await settle()
    assert edits(guild) == [shown("25 min")]
    await clock.advance(99)
    assert len(edits(guild)) == 1
    # Past the boundary at 100 s, but inside the gap.
    await clock.advance(MIN_RENAME_GAP_S)
    assert edits(guild)[-1] == shown("20 min")


async def test_a_sleep_is_never_longer_than_an_hour(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    guild.scheduled_events = [event(in_seconds=10 * DAY)]
    sign.start()
    await settle()
    assert clock.slept and set(clock.slept) == {MAX_SLEEP_S}
    # The wall clock jumping (a Pi syncing time) is noticed at the next check.
    clock.wall += 5 * DAY
    await clock.advance(MAX_SLEEP_S)
    assert edits(guild) == [shown("10 days"), shown("5 days")]


@pytest.mark.parametrize("how", ["create", "update", "delete", "start"])
async def test_changes_wake_it(sign: EventSign, guild: FakeGuild, how: str) -> None:
    sign.start()
    await settle()
    assert edits(guild) == []
    changed = event(in_seconds=2 * DAY)
    guild.scheduled_events = [changed]
    if how == "create":
        await sign.on_scheduled_event_create(changed)
    elif how == "update":
        await sign.on_scheduled_event_update(changed, changed)
    elif how == "delete":
        await sign.on_scheduled_event_delete(changed)
    else:
        sign.start()
    await settle()
    assert edits(guild) == [shown("2 days")]


async def test_other_guilds_are_ignored(sign: EventSign, guild: FakeGuild) -> None:
    sign.start()
    await settle()
    guild.scheduled_events = [event(in_seconds=2 * DAY)]
    other = event(guild_id=77)
    await sign.on_scheduled_event_create(other)
    await sign.on_scheduled_event_update(other, other)
    await sign.on_scheduled_event_delete(other)
    await settle()
    assert edits(guild) == []


async def test_changes_during_the_gap_fold_into_one_rename(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    guild.scheduled_events = [event("A", 2 * DAY)]
    sign.start()
    await settle()
    for name in ("B", "C", "D"):
        guild.scheduled_events = [event(name, 2 * DAY)]
        await sign.on_scheduled_event_update(None, guild.scheduled_events[0])
        await clock.advance(60)
    assert edits(guild) == [shown("2 days", "A")]
    await clock.advance(MIN_RENAME_GAP_S)
    assert edits(guild) == [shown("2 days", "A"), shown("2 days", "D")]


async def test_the_gap_runs_from_when_a_slow_rename_landed(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    channel = guild.channel
    assert channel is not None
    original = channel.edit

    async def slow_edit(**kwargs: Any) -> None:
        clock.mono += 540
        clock.wall += 540
        return await original(**kwargs)

    channel.edit = slow_edit  # type: ignore[method-assign]
    guild.scheduled_events = [event("A", 2 * DAY)]
    sign.start()
    await settle()
    channel.edit = original  # type: ignore[method-assign]
    guild.scheduled_events = [event("B", 2 * DAY)]
    sign.start()
    await clock.advance(MIN_RENAME_GAP_S - 1)
    assert len(channel.edits) == 1
    await clock.advance(2)
    assert len(channel.edits) == 2


@pytest.mark.parametrize("error", [forbidden(), RuntimeError("boom")])
async def test_a_failing_rename_is_logged_and_retried_at_the_next_wake_up(
    sign: EventSign,
    guild: FakeGuild,
    clock: FakeTime,
    caplog: pytest.LogCaptureFixture,
    error: Exception,
) -> None:
    channel = guild.channel
    assert channel is not None
    channel.fail = error
    guild.scheduled_events = [event(in_seconds=2 * DAY)]
    with caplog.at_level(logging.ERROR, logger="panda.eventsign"):
        sign.start()
        await settle()
        # No tight loop, and the failed attempt counts toward the spacing.
        sign.start()
        await clock.advance(MIN_RENAME_GAP_S - 1)
    assert caplog.text.count("could not update the channel") == 1
    channel.fail = None
    await clock.advance(2)
    assert channel.edits == [shown("2 days")]


async def test_a_failed_rename_is_retried_without_any_change(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    channel = guild.channel
    assert channel is not None
    channel.fail = forbidden()
    sign.start()
    channel.name = "stale"
    await settle()
    channel.fail = None
    await clock.advance(MAX_SLEEP_S)
    assert channel.edits == [NONE]


async def test_a_missing_channel_is_logged_and_retried_later(
    sign: EventSign, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    channel, guild.channel = guild.channel, None
    guild.scheduled_events = [event(in_seconds=2 * DAY)]
    with caplog.at_level(logging.ERROR, logger="panda.eventsign"):
        sign.start()
        await settle()
    assert "not known" in caplog.text
    guild.channel = channel
    sign.start()
    await settle()
    assert edits(guild) == [shown("2 days")]


async def test_a_name_discord_stores_differently_does_not_loop(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    assert guild.channel is not None
    guild.channel.stored_as = "something else"
    guild.scheduled_events = [event(in_seconds=2 * DAY)]
    sign.start()
    await settle()
    for _ in range(3):
        sign.start()
        await clock.advance(MIN_RENAME_GAP_S + 1)
    assert edits(guild) == [shown("2 days")]


async def test_the_last_name_set_does_not_block_going_back_to_it(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    channel = guild.channel
    assert channel is not None
    first, second = event("A", 2 * DAY), event("B", 2 * DAY)
    guild.scheduled_events = [first]
    sign.start()
    await clock.advance(MIN_RENAME_GAP_S + 1)
    # Someone renames it by hand to what is wanted next, then the events go back.
    channel.name = shown("2 days", "B")
    guild.scheduled_events = [second]
    sign.start()
    await clock.advance(1)
    guild.scheduled_events = [first]
    sign.start()
    await clock.advance(1)
    assert channel.edits == [shown("2 days", "A"), shown("2 days", "A")]


async def test_a_rename_that_failed_after_landing_is_put_back(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    channel = guild.channel
    assert channel is not None
    first, second = event("A", 2 * DAY), event("B", 2 * DAY)
    guild.scheduled_events = [first]
    sign.start()
    await clock.advance(MIN_RENAME_GAP_S + 1)
    original = channel.edit

    async def lands_then_fails(**kwargs: Any) -> None:
        await original(**kwargs)
        raise forbidden()

    channel.edit = lands_then_fails  # type: ignore[method-assign]
    guild.scheduled_events = [second]
    sign.start()
    await clock.advance(1)
    channel.edit = original  # type: ignore[method-assign]
    guild.scheduled_events = [first]
    sign.start()
    await clock.advance(MIN_RENAME_GAP_S + 1)
    assert channel.name == shown("2 days", "A")


async def test_start_twice_runs_one_task(sign: EventSign) -> None:
    sign.start()
    first = sign._task
    sign.start()
    assert sign._task is first


async def test_close_cancels_the_task_and_its_waiters(
    sign: EventSign, clock: FakeTime
) -> None:
    sign.start()
    await settle()
    task = sign._task
    assert task is not None
    await sign.close()
    assert task.cancelled()
    assert sign._task is None
    assert all(future.done() for _, future in clock.sleepers)


def test_the_gap_keeps_under_discords_two_renames_per_ten_minutes() -> None:
    assert MIN_RENAME_GAP_S >= 300


def room(*visible_to: str) -> Any:
    """A channel that only these roles can see."""
    return SimpleNamespace(
        permissions_for=lambda role: SimpleNamespace(view_channel=role in visible_to)
    )


@pytest.mark.parametrize(
    ("gamer_known", "visible_to", "listed"),
    [
        (True, ("everyone", "gamer"), True),
        (True, ("gamer",), True),  # opened to Gamer rather than @everyone
        (True, ("everyone",), False),  # hidden from Gamer, which every member has
        (True, (), False),
        (False, ("everyone",), True),
        (False, (), False),
    ],
)
def test_an_event_counts_only_if_everyone_can_see_its_channel(
    db: Database, guild: FakeGuild, gamer_known: bool, visible_to: tuple[str, ...], listed: bool
) -> None:
    if gamer_known:
        db.set_setting(GAMER_ROLE_KEY, "50")
    guild.rooms[70] = room(*visible_to)
    guild.scheduled_events = [event(channel_id=70)]
    assert public_events(guild, db) == (guild.scheduled_events if listed else [])  # type: ignore[arg-type]


def test_an_event_outside_discord_counts_and_one_in_an_unknown_channel_does_not(
    db: Database, guild: FakeGuild
) -> None:
    outside, unknown = event(), event(id=2, channel_id=71)
    guild.scheduled_events = [outside, unknown]
    assert public_events(guild, db) == [outside]  # type: ignore[arg-type]


def test_discords_own_permission_rules_decide(db: Database) -> None:
    # Real discord.py objects: the fakes above can't show what a Role argument does.
    state: Any = SimpleNamespace(
        self_id=2,
        shard_count=None,
        member_cache_flags=discord.MemberCacheFlags.none(),
        cache_guild_expressions=False,
    )
    view = str(discord.Permissions(view_channel=True).value)

    def role(role_id: int, permissions: str) -> dict[str, Any]:
        return {"id": str(role_id), "name": "r", "permissions": permissions, "position": 0,
                "color": 0, "colors": {"primary_color": 0}, "hoist": False, "managed": False,
                "mentionable": False, "flags": 0}

    def channel(channel_id: int, *overwrites: tuple[int, str, str]) -> dict[str, Any]:
        return {"id": str(channel_id), "type": 2, "name": "v", "position": 0, "bitrate": 64000,
                "user_limit": 0, "permission_overwrites": [
                    {"id": str(i), "type": 0, "allow": a, "deny": d} for i, a, d in overwrites]}

    real = discord.Guild(
        data={"id": str(GUILD_ID), "name": "g", "roles": [role(GUILD_ID, view), role(50, "0")],  # type: ignore[typeddict-item]
              "channels": [
                  channel(70),
                  channel(71, (GUILD_ID, "0", view)),
                  channel(72, (GUILD_ID, "0", view), (50, view, "0")),
              ]},
        state=state,
    )
    db.set_setting(GAMER_ROLE_KEY, "50")
    events = [event(id=n, channel_id=n) for n in (70, 71, 72)]
    real._scheduled_events = {e.id: e for e in events}
    assert [e.id for e in public_events(real, db)] == [70, 72]


async def test_a_private_event_never_reaches_the_sign(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    guild.rooms[70] = room()
    guild.scheduled_events = [
        event("Secret", DAY, channel_id=70), event("Open", 2 * DAY, id=2)
    ]
    sign.start()
    await settle()
    assert edits(guild) == [shown("2 days", "Open")]


async def test_hiding_an_events_channel_takes_it_off_the_sign(
    sign: EventSign, guild: FakeGuild, clock: FakeTime
) -> None:
    guild.rooms[70] = room("everyone")
    guild.scheduled_events = [event("Game", 2 * DAY, channel_id=70)]
    sign.start()
    await settle()
    assert edits(guild) == [shown("2 days")]
    guild.rooms[70] = room()

    def side(overwrites: Any, guild_id: int = GUILD_ID) -> Any:
        return SimpleNamespace(guild=SimpleNamespace(id=guild_id), overwrites=overwrites)

    # A rename, or another server's channel, is not a reason to look again.
    await sign.on_guild_channel_update(side({}), side({}))
    await sign.on_guild_channel_update(side({}, 999), side({"x": 1}, 999))
    await clock.advance(MIN_RENAME_GAP_S + 1)
    assert len(edits(guild)) == 1
    await sign.on_guild_channel_update(side({}), side({"x": 1}))
    await settle()
    assert edits(guild)[-1] == NONE
