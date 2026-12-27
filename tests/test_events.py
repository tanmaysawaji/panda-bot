"""events: migration 5, the reminder wording and the scheduling of event reminders."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import db as db_module
from panda.db import MIGRATIONS, Database
from panda.events import USERS_LIMIT, EventReminders, reminder_text
from tests.interaction_fakes import bad_request, forbidden
from tests.valorant_fakes import Clock

GUILD = 1
DISCORD_EPOCH_MS = 1_420_070_400_000
START = 1_800_000_000


def snowflake_at(unix_seconds: float, worker: int = 0) -> int:
    """An id whose embedded creation time is `unix_seconds`."""
    return (int(unix_seconds * 1000) - DISCORD_EPOCH_MS) << 22 | worker


# Created a day before it starts, so catch-up applies unless a test says otherwise.
EVENT_ID = snowflake_at(START - 86400)
VOICE = discord.EntityType.voice
STAGE = discord.EntityType.stage_instance
EXTERNAL = discord.EntityType.external
SCHEDULED = discord.EventStatus.scheduled


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


class FakeUser:
    def __init__(self, user_id: int, *, bot: bool = False, error: Exception | None = None) -> None:
        self.id = user_id
        self.bot = bot
        self.error = error
        self.sent: list[tuple[str, float]] = []
        self.clock: Clock | None = None

    async def send(self, content: str) -> None:
        if self.error is not None:
            raise self.error
        assert self.clock is not None
        self.sent.append((content, self.clock()))


class FakeEvent:
    def __init__(
        self,
        *,
        start: int = START,
        users: list[FakeUser] | None = None,
        name: str = "Valorant night",
        entity_type: discord.EntityType = VOICE,
        channel_name: str | None = "Gaming Lobby 1",
        location: str | None = None,
        status: discord.EventStatus = SCHEDULED,
        event_id: int = EVENT_ID,
        created: float | None = None,
        user_count: int = 0,
    ) -> None:
        self.id = snowflake_at(created) if created is not None else event_id
        event_id = self.id
        self.user_count = user_count
        self.guild_id = GUILD
        self.name = name
        self.entity_type = entity_type
        self.channel = SimpleNamespace(name=channel_name) if channel_name else None
        self.location = location
        self.status = status
        self.start_time = datetime.fromtimestamp(start, timezone.utc)
        self.fetch_error: Exception | None = None
        self.listed: list[FakeUser] = users if users is not None else []
        self.url = f"https://discord.com/events/{GUILD}/{event_id}"

    async def users(self, limit: int | None = None) -> AsyncIterator[FakeUser]:
        if self.fetch_error is not None:
            raise self.fetch_error
        # Like discord.py: no limit means "as many as the cached user_count says".
        if limit is None:
            limit = self.user_count or None
        for user in self.listed[:limit]:
            yield user

    def move(self, start: int) -> FakeEvent:
        """Change the start time in place and return a copy of the state before."""
        before = FakeEvent.__new__(FakeEvent)
        before.__dict__.update(self.__dict__)
        self.start_time = datetime.fromtimestamp(start, timezone.utc)
        return before


class FakeGuild:
    def __init__(self) -> None:
        self.events: dict[int, FakeEvent] = {}

    @property
    def scheduled_events(self) -> list[FakeEvent]:
        return list(self.events.values())

    def get_scheduled_event(self, event_id: int) -> FakeEvent | None:
        return self.events.get(event_id)


class Bot:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.guild = FakeGuild()
        self.config = SimpleNamespace(guild_id=GUILD)

    def get_guild(self, guild_id: int) -> FakeGuild:
        return self.guild


class Harness:
    def __init__(self, db: Database, now: float) -> None:
        self.clock = Clock(now)
        self.bot = Bot(db)
        self.service = EventReminders(self.bot, clock=self.clock, sleep=self.clock.sleep)

    def add(self, event: FakeEvent) -> FakeEvent:
        self.bot.guild.events[event.id] = event
        for user in event.listed:
            user.clock = self.clock
        return event

    async def spin(self, until: float) -> None:
        """Yield to the loop until virtual time reaches `until` (or give up)."""
        for _ in range(2000):
            if self.clock.t >= until:
                break
            await asyncio.sleep(0)
        for _ in range(20):
            await asyncio.sleep(0)


# Migration


def test_migration_5_on_a_database_at_version_4_with_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:4])
    old = Database(path)
    assert old.schema_version == 4
    sound = old.add_sound(name="kept", emoji="🔨", duration_ms=900, added_by=1)
    old.set_entrance(7, sound)
    old.link_valorant(7, puuid="p", name="N", tag="T", region="eu", linked_at=5, match_ids=["m1"])
    quote = old.add_quote(text="q", quoted_id=1, quoted_name="N", added_by=2, added_at=3)
    old.claim_quote_month("2026-12", quote, 1)
    old.close()
    monkeypatch.undo()
    upgraded = Database(path)
    assert upgraded.schema_version == len(MIGRATIONS) >= 5
    assert upgraded.get_entrance(7) is not None
    assert upgraded.get_valorant_link(7) is not None
    assert upgraded.has_valorant_match("m1")
    assert upgraded.get_quote(quote) is not None
    assert upgraded.has_quote_month("2026-12")
    assert not upgraded.has_event_reminder(1, 2)
    assert upgraded.claim_event_reminder(1, 2, 3)
    assert upgraded.has_event_reminder(1, 2)
    assert not upgraded.claim_event_reminder(1, 2, 4)
    assert upgraded.claim_event_reminder(1, 5, 4)
    upgraded.close()


# Wording


@pytest.mark.parametrize(
    ("kwargs", "line"),
    [
        ({}, "⏰ Valorant night starts in 10 minutes in 🔊 Gaming Lobby 1."),
        ({"entity_type": STAGE}, "⏰ Valorant night starts in 10 minutes in 🎙️ Gaming Lobby 1."),
        (
            {"entity_type": EXTERNAL, "channel_name": None, "location": "Donself's place"},
            "⏰ Valorant night starts in 10 minutes at Donself's place.",
        ),
        (
            {"entity_type": EXTERNAL, "channel_name": None},
            "⏰ Valorant night starts in 10 minutes.",
        ),
        ({"channel_name": None}, "⏰ Valorant night starts in 10 minutes."),
    ],
)
def test_wording_variants(kwargs: dict[str, Any], line: str) -> None:
    event = FakeEvent(**kwargs)
    assert reminder_text(event) == f"{line}\nhttps://discord.com/events/{GUILD}/{EVENT_ID}"


def test_name_channel_and_location_are_escaped() -> None:
    event = FakeEvent(name="**@everyone** _x_ <:pog:123>", channel_name="[a](b) @here")
    text = reminder_text(event)
    assert text.startswith("⏰ \\*\\*@\u200beveryone\\*\\* \\_x\\_ <:pog:123> starts in 10 minutes")
    assert "in 🔊 \\[a\\]\\(b\\) @\u200bhere." in text
    external = reminder_text(FakeEvent(entity_type=EXTERNAL, location="[x](y) @everyone"))
    assert "at \\[x\\]\\(y\\) @\u200beveryone." in external


# Scheduling


async def test_reminder_fires_at_start_minus_ten_minutes(db: Database) -> None:
    h = Harness(db, START - 3 * 3600)
    users = [FakeUser(1), FakeUser(2)]
    h.add(FakeEvent(users=users))
    await h.service.start()
    await h.spin(START)
    text = reminder_text(h.bot.guild.events[EVENT_ID])
    assert [u.sent for u in users] == [[(text, START - 600)]] * 2
    assert db.has_event_reminder(EVENT_ID, START)
    await h.service.close()


async def test_sleeps_are_capped_at_one_hour(db: Database) -> None:
    h = Harness(db, START - 5 * 3600)
    h.add(FakeEvent(users=[FakeUser(1)]))
    await h.service.start()
    await h.spin(START)
    assert max(h.clock.slept) <= 3600.0 and len(h.clock.slept) >= 5
    await h.service.close()


async def test_event_created_with_plenty_of_notice_is_reminded(db: Database) -> None:
    h = Harness(db, START - 7200)
    await h.service.start()
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.on_scheduled_event_create(event)
    await h.spin(START)
    assert len(user.sent) == 1 and user.sent[0][1] == START - 600
    await h.service.close()


@pytest.mark.parametrize("notice", [599, 300, 60, 1, 0, -30])
async def test_short_notice_create_gets_no_reminder(db: Database, notice: int) -> None:
    h = Harness(db, START - notice)
    await h.service.start()
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.on_scheduled_event_create(event)
    await h.spin(START + 3600)
    assert user.sent == [] and h.service._tasks == {}
    # Recorded, so that no later restart sends one.
    assert db.has_event_reminder(EVENT_ID, START) is (notice > 0)
    await h.service.close()


async def test_exactly_ten_minutes_notice_is_reminded_at_once(db: Database) -> None:
    h = Harness(db, START - 600)
    await h.service.start()
    user = FakeUser(1)
    await h.service.on_scheduled_event_create(h.add(FakeEvent(users=[user])))
    await h.spin(START)
    assert len(user.sent) == 1
    await h.service.close()


async def test_moving_an_event_reschedules_the_reminder(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.start()
    before = event.move(START + 3600)
    await h.service.on_scheduled_event_update(before, event)
    await h.spin(START + 3600)
    assert [t for _, t in user.sent] == [START + 3600 - 600]
    assert db.has_event_reminder(EVENT_ID, START + 3600)
    assert not db.has_event_reminder(EVENT_ID, START)
    await h.service.close()


async def test_moving_an_event_to_short_notice_cancels_the_reminder(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.start()
    before = event.move(START - 7200 + 300)
    await h.service.on_scheduled_event_update(before, event)
    await h.spin(START)
    assert user.sent == [] and h.service._tasks == {}
    await h.service.close()


async def test_an_unrelated_update_keeps_the_pending_reminder(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.start()
    task = h.service._tasks[EVENT_ID]
    await h.service.on_scheduled_event_update(event.move(START), event)
    assert h.service._tasks[EVENT_ID] is task
    await h.spin(START)
    assert len(user.sent) == 1
    await h.service.close()


@pytest.mark.parametrize("how", ["cancel", "delete"])
async def test_cancelling_or_deleting_an_event_cancels_the_reminder(db: Database, how: str) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.start()
    task = h.service._tasks[EVENT_ID]
    if how == "cancel":
        before = event.move(START)
        event.status = discord.EventStatus.cancelled
        await h.service.on_scheduled_event_update(before, event)
    else:
        del h.bot.guild.events[EVENT_ID]
        await h.service.on_scheduled_event_delete(event)
    await asyncio.sleep(0)
    assert task.cancelled() and h.service._tasks == {}
    await h.spin(START)
    assert user.sent == []
    await h.service.close()


@pytest.mark.parametrize("status", [discord.EventStatus.active, discord.EventStatus.completed])
async def test_active_and_ended_events_are_ignored(db: Database, status: discord.EventStatus) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    h.add(FakeEvent(users=[user], status=status))
    await h.service.start()
    assert h.service._tasks == {}
    await h.spin(START)
    assert user.sent == []
    await h.service.close()


async def test_status_is_rechecked_at_send_time(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.start()
    # No update event reached the service: the cache changed under it.
    event.status = discord.EventStatus.active
    await h.spin(START)
    assert user.sent == [] and not db.has_event_reminder(EVENT_ID, START)
    await h.service.close()


async def test_start_time_is_rechecked_at_send_time(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.start()
    event.move(START + 3600)
    await h.spin(START)
    assert user.sent == [] and not db.has_event_reminder(EVENT_ID, START)
    await h.service.close()


async def test_an_event_gone_from_the_cache_at_send_time_sends_nothing(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    h.add(FakeEvent(users=[user]))
    await h.service.start()
    del h.bot.guild.events[EVENT_ID]
    await h.spin(START)
    assert user.sent == []
    await h.service.close()


# Restart catch-up


@pytest.mark.parametrize(
    ("late", "says"),
    [(0, "10 minutes"), (60, "9 minutes"), (360, "4 minutes"), (540, "1 minute"), (599, "1 minute")],
)
async def test_a_restart_before_the_start_sends_with_the_time_left(
    db: Database, late: int, says: str
) -> None:
    h = Harness(db, START - 600 + late)
    user = FakeUser(1)
    h.add(FakeEvent(users=[user]))
    await h.service.start()
    await h.spin(START)
    [(text, _)] = user.sent
    assert f"starts in {says} in" in text
    await h.service.close()


@pytest.mark.parametrize(("notice", "sent"), [(599, 0), (540, 0), (1, 0), (600, 1), (601, 1)])
async def test_catch_up_skips_events_created_with_under_ten_minutes_notice(
    db: Database, notice: int, sent: int
) -> None:
    # A deploy lands 30 seconds after someone made an event starting in 9 minutes.
    h = Harness(db, START - 540 + 30)
    user = FakeUser(1)
    h.add(FakeEvent(users=[user], created=START - notice))
    await h.service.start()
    await h.spin(START)
    assert len(user.sent) == sent
    await h.service.close()


@pytest.mark.parametrize("late", [600, 601, 7200])
async def test_a_restart_once_the_event_should_have_started_does_not_send(
    db: Database, late: int
) -> None:
    h = Harness(db, START - 600 + late)
    user = FakeUser(1)
    h.add(FakeEvent(users=[user]))
    await h.service.start()
    assert h.service._tasks == {}
    assert user.sent == []
    await h.service.close()


async def test_a_task_that_wakes_after_the_start_does_not_send(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    h.add(FakeEvent(users=[user]))
    real_sleep = h.clock.sleep

    async def oversleep(seconds: float) -> None:
        await real_sleep(seconds + 1000)

    h.service = EventReminders(h.bot, clock=h.clock, sleep=oversleep)
    await h.service.start()
    await h.spin(START + 1000)
    assert user.sent == []
    await h.service.close()


async def test_never_twice_for_the_same_start_across_a_restart(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    h.add(FakeEvent(users=[user]))
    await h.service.start()
    await h.spin(START - 600)
    assert len(user.sent) == 1
    await h.service.close()
    # A deploy lands right after: the new process is inside the catch-up window.
    h.clock.t = START - 600 + 30
    again = EventReminders(h.bot, clock=h.clock, sleep=h.clock.sleep)
    await again.start()
    await h.spin(START)
    assert len(user.sent) == 1 and again._tasks == {}
    await again.close()


async def test_a_second_send_for_the_same_start_is_refused_by_the_table(db: Database) -> None:
    h = Harness(db, START - 700)
    user = FakeUser(1)
    h.add(FakeEvent(users=[user]))
    db.claim_event_reminder(EVENT_ID, START, 1)
    await h.service._send(EVENT_ID, START)
    assert user.sent == []


async def test_a_time_change_after_a_sent_reminder_reminds_again(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.start()
    await h.spin(START - 600)
    assert len(user.sent) == 1
    before = event.move(START + 7200)
    await h.service.on_scheduled_event_update(before, event)
    await h.spin(START + 7200)
    assert [t for _, t in user.sent] == [START - 600, START + 7200 - 600]
    await h.service.close()


async def test_reminder_is_recorded_before_any_dm_is_sent(db: Database) -> None:
    h = Harness(db, START - 700)
    seen: list[bool] = []

    class Spy(FakeUser):
        async def send(self, content: str) -> None:
            seen.append(db.has_event_reminder(EVENT_ID, START))

    event = h.add(FakeEvent(users=[Spy(1)]))
    await h.service._send(event.id, START)
    assert seen == [True]


async def test_a_crash_while_sending_is_not_retried_after_restart(db: Database) -> None:
    h = Harness(db, START - 700)
    event = h.add(FakeEvent(users=[FakeUser(1, error=RuntimeError("boom"))]))
    await h.service._send(event.id, START)
    assert db.has_event_reminder(EVENT_ID, START)


# Recipients


async def test_subscribers_are_fetched_with_an_explicit_limit(db: Database) -> None:
    h = Harness(db, START - 7200)
    # The cached count is stale: three people were interested when the event was cached.
    users = [FakeUser(i) for i in range(1, 41)]
    h.add(FakeEvent(users=users, user_count=3))
    await h.service.start()
    await h.spin(START)
    assert all(len(u.sent) == 1 for u in users)
    await h.service.close()


def test_the_fake_event_honours_limit_like_discord_py() -> None:
    async def collect(**kwargs: Any) -> list[int]:
        event = FakeEvent(users=[FakeUser(i) for i in range(10)], user_count=3)
        return [u.id async for u in event.users(**kwargs)]

    assert asyncio.run(collect()) == [0, 1, 2]
    assert len(asyncio.run(collect(limit=USERS_LIMIT))) == 10
    assert asyncio.run(collect(limit=5)) == [0, 1, 2, 3, 4]


async def test_a_user_listed_twice_gets_one_reminder(db: Database) -> None:
    h = Harness(db, START - 7200)
    twice, other = FakeUser(1), FakeUser(2)
    h.add(FakeEvent(users=[twice, other, twice]))
    await h.service.start()
    await h.spin(START)
    assert len(twice.sent) == 1 and len(other.sent) == 1
    await h.service.close()


async def test_bots_are_skipped(db: Database) -> None:
    h = Harness(db, START - 7200)
    human, bot = FakeUser(1), FakeUser(2, bot=True)
    h.add(FakeEvent(users=[bot, human]))
    await h.service.start()
    await h.spin(START)
    assert len(human.sent) == 1 and bot.sent == []
    await h.service.close()


async def test_a_user_who_cannot_be_dmed_does_not_stop_the_rest(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    h = Harness(db, START - 7200)
    first, blocked, odd, last = (
        FakeUser(1),
        FakeUser(2, error=forbidden()),
        FakeUser(3, error=bad_request()),
        FakeUser(4),
    )
    broken = FakeUser(5, error=RuntimeError("boom"))
    h.add(FakeEvent(users=[first, blocked, odd, broken, last]))
    await h.service.start()
    with caplog.at_level(logging.INFO, logger="panda.events"):
        await h.spin(START)
    assert len(first.sent) == 1 and len(last.sent) == 1
    infos = [r for r in caplog.records if r.levelno == logging.INFO and "could not DM" in r.message]
    assert len(infos) == 2
    await h.service.close()


async def test_failure_to_list_subscribers_sends_nothing_and_is_logged(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    h = Harness(db, START - 7200)
    event = h.add(FakeEvent(users=[FakeUser(1)]))
    event.fetch_error = bad_request()
    await h.service.start()
    with caplog.at_level(logging.ERROR, logger="panda.events"):
        await h.spin(START)
    assert any("could not list" in r.message for r in caplog.records)
    assert not db.has_event_reminder(EVENT_ID, START)
    await h.service.close()


async def test_an_event_with_nobody_interested_is_quietly_recorded(db: Database) -> None:
    h = Harness(db, START - 7200)
    h.add(FakeEvent(users=[]))
    await h.service.start()
    await h.spin(START)
    assert db.has_event_reminder(EVENT_ID, START)
    await h.service.close()


# Lifecycle


async def test_nothing_is_scheduled_before_start(db: Database) -> None:
    h = Harness(db, START - 7200)
    event = h.add(FakeEvent(users=[FakeUser(1)]))
    await h.service.on_scheduled_event_create(event)
    await h.service.on_scheduled_event_update(event.move(START), event)
    assert h.service._tasks == {}


async def test_events_of_other_guilds_are_ignored(db: Database) -> None:
    h = Harness(db, START - 7200)
    await h.service.start()
    event = h.add(FakeEvent(users=[FakeUser(1)]))
    event.guild_id = 99
    await h.service.on_scheduled_event_create(event)
    assert h.service._tasks == {}
    await h.service.close()


async def test_close_cancels_pending_tasks(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    h.add(FakeEvent(users=[user]))
    h.add(FakeEvent(users=[user], event_id=EVENT_ID + 1))
    await h.service.start()
    tasks = list(h.service._tasks.values())
    assert len(tasks) == 2
    await h.service.close()
    assert all(t.cancelled() for t in tasks) and h.service._tasks == {}
    await h.spin(START)
    assert user.sent == []


async def test_close_stops_a_send_that_was_orphaned_by_a_move(db: Database) -> None:
    h = Harness(db, START - 600)
    gate = asyncio.Event()

    class SlowUser(FakeUser):
        async def send(self, content: str) -> None:
            await gate.wait()
            await super().send(content)

    users = [SlowUser(i) for i in range(3)]
    event = h.add(FakeEvent(users=users))
    await h.service.start()
    await h.spin(START)
    old = [t for t in asyncio.all_tasks() if t.get_name().startswith("event-reminder")]
    assert len(old) == 1
    before = event.move(START + 7200)
    await h.service.on_scheduled_event_update(before, event)
    assert h.service._tasks[EVENT_ID] is not old[0] and not old[0].done()
    await h.service.close()
    assert old[0].done()
    gate.set()
    await h.spin(START + 7200)
    assert sum(len(u.sent) for u in users) == 0


async def test_close_stops_a_send_that_was_orphaned_by_a_delete(db: Database) -> None:
    h = Harness(db, START - 600)
    gate = asyncio.Event()

    class SlowUser(FakeUser):
        async def send(self, content: str) -> None:
            await gate.wait()
            await super().send(content)

    users = [SlowUser(i) for i in range(3)]
    event = h.add(FakeEvent(users=users))
    await h.service.start()
    await h.spin(START)
    old = [t for t in asyncio.all_tasks() if t.get_name().startswith("event-reminder")]
    await h.service.on_scheduled_event_delete(event)
    assert h.service._tasks == {} and not old[0].done()
    await h.service.close()
    assert old[0].done()
    gate.set()
    await h.spin(START)
    assert sum(len(u.sent) for u in users) == 0


# Resync after a reconnect


async def test_resync_schedules_an_event_created_during_a_gap(db: Database) -> None:
    h = Harness(db, START - 7200)
    await h.service.start()
    user = FakeUser(1)
    h.add(FakeEvent(users=[user]))
    assert h.service._tasks == {}
    h.service.resync()
    await h.spin(START)
    assert [t for _, t in user.sent] == [START - 600]
    await h.service.close()


async def test_resync_moves_the_reminder_of_an_event_moved_during_a_gap(db: Database) -> None:
    h = Harness(db, START - 7200)
    user = FakeUser(1)
    event = h.add(FakeEvent(users=[user]))
    await h.service.start()
    old = h.service._tasks[EVENT_ID]
    event.move(START + 3600)
    h.service.resync()
    await asyncio.sleep(0)
    assert old.cancelled() and h.service._tasks[EVENT_ID] is not old
    await h.spin(START + 3600)
    assert [t for _, t in user.sent] == [START + 3600 - 600]
    await h.service.close()


async def test_resync_leaves_matching_tasks_alone_and_drops_vanished_events(db: Database) -> None:
    h = Harness(db, START - 7200)
    kept, gone = FakeEvent(users=[FakeUser(1)]), FakeEvent(users=[FakeUser(2)], event_id=EVENT_ID + 1)
    h.add(kept)
    h.add(gone)
    await h.service.start()
    task, gone_task = h.service._tasks[EVENT_ID], h.service._tasks[EVENT_ID + 1]
    del h.bot.guild.events[EVENT_ID + 1]
    h.service.resync()
    await asyncio.sleep(0)
    assert h.service._tasks == {EVENT_ID: task} and gone_task.cancelled()
    await h.service.close()


async def test_resync_applies_the_catch_up_rules(db: Database) -> None:
    h = Harness(db, START - 540 + 30)
    await h.service.start()
    short, long = FakeUser(1), FakeUser(2)
    h.add(FakeEvent(users=[short], created=START - 540, event_id=0))
    h.add(FakeEvent(users=[long], event_id=EVENT_ID + 1))
    h.service.resync()
    await h.spin(START)
    assert short.sent == [] and len(long.sent) == 1
    await h.service.close()


async def test_resync_does_nothing_before_start_or_after_close(db: Database) -> None:
    h = Harness(db, START - 7200)
    h.add(FakeEvent(users=[FakeUser(1)]))
    h.service.resync()
    assert h.service._tasks == {}
    await h.service.start()
    await h.service.close()
    h.service.resync()
    assert h.service._tasks == {}


async def test_a_dead_reminder_task_is_logged(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    h = Harness(db, START - 7200)
    h.add(FakeEvent(users=[FakeUser(1)]))

    async def broken(seconds: float) -> None:
        raise RuntimeError("clock exploded")

    h.service = EventReminders(h.bot, clock=h.clock, sleep=broken)
    with caplog.at_level(logging.ERROR, logger="panda.events"):
        await h.service.start()
        await h.spin(START)
    assert any("a reminder for event" in r.message for r in caplog.records)
