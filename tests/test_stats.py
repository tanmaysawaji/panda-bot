"""stats.py: the "Members: N" channel follows joins and leaves, spaced out."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda.db import Database
from panda.setup import STATS_CHANNEL_KEY
from panda.stats import MIN_RENAME_GAP_S, ServerStats
from tests.interaction_fakes import forbidden

GUILD_ID = 1234


class FakeVoice(discord.VoiceChannel):
    """Passes `isinstance(..., discord.VoiceChannel)` without a connection."""

    def __init__(self, channel_id: int, name: str) -> None:  # super().__init__ is skipped on purpose
        self.id = channel_id
        self.name = name
        self.edits: list[tuple[str, str | None]] = []
        self.fail: Exception | None = None

    async def edit(self, *, reason: str | None = None, **options: Any) -> None:  # type: ignore[override]
        if self.fail is not None:
            raise self.fail
        self.edits.append((options["name"], reason))
        self.name = options["name"]


@dataclass
class FakeGuild:
    channel: FakeVoice | None = field(default_factory=lambda: FakeVoice(9, "Members: 2"))
    members: list[Any] = field(default_factory=list)
    id: int = GUILD_ID

    def get_channel(self, channel_id: int) -> FakeVoice | None:
        return self.channel if self.channel and self.channel.id == channel_id else None


class FakeClock:
    """Sleeping advances the clock instead of waiting."""

    def __init__(self) -> None:
        self.now = 1000.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += seconds
        await asyncio.sleep(0)


def human(n: int) -> list[Any]:
    return [SimpleNamespace(bot=False, id=i) for i in range(n)]


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(STATS_CHANNEL_KEY, "9")
    yield database
    database.close()


@pytest.fixture
def guild() -> FakeGuild:
    g = FakeGuild()
    g.members = human(2) + [SimpleNamespace(bot=True, id=500)]
    return g


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
async def stats(db: Database, guild: FakeGuild, clock: FakeClock) -> AsyncIterator[ServerStats]:
    bot = SimpleNamespace(
        config=SimpleNamespace(guild_id=GUILD_ID),
        db=db,
        get_guild=lambda gid: guild if gid == GUILD_ID else None,
    )
    service = ServerStats(bot, sleep=clock.sleep, clock=clock)
    yield service
    await service.close()


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


def join(guild_id: int = GUILD_ID, bot: bool = False) -> Any:
    return SimpleNamespace(bot=bot, guild=SimpleNamespace(id=guild_id))


def leave(guild_id: int = GUILD_ID, bot: bool = False) -> Any:
    return SimpleNamespace(guild_id=guild_id, user=SimpleNamespace(bot=bot))


async def test_no_rename_when_the_name_already_matches(
    stats: ServerStats, guild: FakeGuild
) -> None:
    stats.start()
    await settle()
    assert guild.channel.edits == []  # type: ignore[union-attr]


async def test_the_count_excludes_bots(stats: ServerStats, guild: FakeGuild) -> None:
    guild.members = human(3) + [SimpleNamespace(bot=True, id=n) for n in (600, 601, 602)]
    stats.start()
    await settle()
    assert guild.channel.edits == [("Members: 3", "Panda member count")]  # type: ignore[union-attr]


async def test_a_burst_inside_five_minutes_makes_one_rename(
    stats: ServerStats, guild: FakeGuild, clock: FakeClock
) -> None:
    guild.members = human(5)
    stats.start()
    await settle()
    assert guild.channel.edits == [("Members: 5", "Panda member count")]  # type: ignore[union-attr]
    for n in (6, 7, 8):
        guild.members = human(n)
        await stats.on_member_join(join())
    await settle()
    # Held back until the gap is over, then renamed once with the latest count.
    assert guild.channel.edits[-1][0] == "Members: 8"  # type: ignore[union-attr]
    assert len(guild.channel.edits) == 2  # type: ignore[union-attr]
    assert clock.slept == [MIN_RENAME_GAP_S]


async def test_a_change_after_the_gap_renames_without_waiting(
    stats: ServerStats, guild: FakeGuild, clock: FakeClock
) -> None:
    guild.members = human(5)
    stats.start()
    await settle()
    clock.now += MIN_RENAME_GAP_S + 1
    guild.members = human(6)
    await stats.on_raw_member_remove(leave())
    await settle()
    assert [e[0] for e in guild.channel.edits] == ["Members: 5", "Members: 6"]  # type: ignore[union-attr]
    assert clock.slept == []


async def test_a_failing_rename_is_logged_and_the_next_change_retries(
    stats: ServerStats, guild: FakeGuild, clock: FakeClock, caplog: pytest.LogCaptureFixture
) -> None:
    guild.members = human(5)
    guild.channel.fail = forbidden()  # type: ignore[union-attr]
    with caplog.at_level(logging.ERROR, logger="panda.stats"):
        stats.start()
        await settle()
    assert "could not update the member count channel" in caplog.text
    assert guild.channel.edits == []  # type: ignore[union-attr]
    guild.channel.fail = None  # type: ignore[union-attr]
    await stats.on_member_join(join())
    await settle()
    assert guild.channel.edits == [("Members: 5", "Panda member count")]  # type: ignore[union-attr]
    # The failed attempt counted toward the spacing.
    assert clock.slept == [MIN_RENAME_GAP_S]


async def test_a_failure_does_not_stop_the_task(
    stats: ServerStats, guild: FakeGuild, clock: FakeClock
) -> None:
    guild.members = human(5)
    guild.channel.fail = RuntimeError("boom")  # type: ignore[union-attr]
    stats.start()
    await settle()
    assert stats._task is not None and not stats._task.done()


async def test_a_missing_channel_is_logged_and_retried_later(
    stats: ServerStats, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    channel = guild.channel
    guild.channel = None
    with caplog.at_level(logging.ERROR, logger="panda.stats"):
        stats.start()
        await settle()
    assert "not known" in caplog.text
    guild.channel = channel
    guild.members = human(4)
    await stats.on_member_join(join())
    await settle()
    assert channel.edits[-1][0] == "Members: 4"  # type: ignore[union-attr]


async def test_bots_and_other_guilds_do_not_trigger_a_rename(
    stats: ServerStats, guild: FakeGuild
) -> None:
    stats.start()
    await settle()
    guild.members = human(9)
    await stats.on_member_join(join(bot=True))
    await stats.on_member_join(join(guild_id=77))
    await stats.on_raw_member_remove(leave(bot=True))
    await stats.on_raw_member_remove(leave(guild_id=77))
    await settle()
    assert guild.channel.edits == []  # type: ignore[union-attr]


async def test_start_twice_runs_one_task(stats: ServerStats) -> None:
    stats.start()
    first = stats._task
    stats.start()
    assert stats._task is first


async def test_close_cancels_the_task_even_while_it_waits(
    db: Database, guild: FakeGuild, clock: FakeClock
) -> None:
    started = asyncio.Event()

    async def hang(_: float) -> None:
        started.set()
        await asyncio.Event().wait()

    bot = SimpleNamespace(
        config=SimpleNamespace(guild_id=GUILD_ID), db=db, get_guild=lambda _: guild
    )
    service = ServerStats(bot, sleep=hang, clock=clock)
    guild.members = human(5)
    service.start()
    await settle()  # first rename done
    guild.members = human(6)
    await service.on_member_join(join())
    await asyncio.wait_for(started.wait(), 5)
    task = service._task
    assert task is not None
    await service.close()
    assert task.cancelled()
    assert service._task is None


async def test_a_stored_id_that_is_not_a_voice_channel_is_not_renamed(
    stats: ServerStats, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    text = SimpleNamespace(id=9, name="Members: 2", edits=[])

    async def edit(**kwargs: Any) -> None:
        text.edits.append(kwargs)

    text.edit = edit  # type: ignore[attr-defined]
    guild.channel = text  # type: ignore[assignment]
    guild.members = human(5)
    with caplog.at_level(logging.ERROR, logger="panda.stats"):
        stats.start()
        await settle()
    assert text.edits == []
    assert "not known" in caplog.text


def test_the_gap_keeps_under_discords_two_renames_per_ten_minutes() -> None:
    assert MIN_RENAME_GAP_S >= 300


async def test_the_gap_runs_from_when_a_slow_rename_landed(
    stats: ServerStats, guild: FakeGuild, clock: FakeClock
) -> None:
    # discord.py waits out a rate limit inside edit; the next rename must still
    # be spaced from when that one finished.
    channel = guild.channel
    assert channel is not None
    original = channel.edit

    async def slow_edit(**kwargs: Any) -> None:
        clock.now += 540
        await original(**kwargs)

    channel.edit = slow_edit  # type: ignore[method-assign]
    guild.members = human(3)
    stats.start()
    await settle()
    landed = clock.now
    guild.members = human(4)
    await stats.on_member_join(join())  # type: ignore[arg-type]
    await settle()
    assert [name for name, _ in channel.edits] == ["Members: 3", "Members: 4"]
    # The second call started a full gap after the first one landed.
    assert clock.slept == [MIN_RENAME_GAP_S]
    assert clock.now - landed == MIN_RENAME_GAP_S + 540
