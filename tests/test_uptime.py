"""uptime.py: gaps and their reasons, the watchdog, giving up, and supervise."""

from __future__ import annotations

import asyncio
import logging
import socket
import time
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import uptime as up
from panda.db import OLDER_UNTIL_KEY, Database
from panda.uptime import Gap, Uptime, supervise

NOW = 1_800_000_000


class Bot:
    def __init__(self, data_dir: Path, db: Database) -> None:
        self.db = db
        self.config = SimpleNamespace(data_dir=data_dir, background_jobs=True)
        self.ws: Any = SimpleNamespace(open=True)
        self.posts: list[str] = []
        self.adminlog = SimpleNamespace(note=self._note)
        self.closed = 0

    async def _note(self, text: str) -> None:
        self.posts.append(text)

    async def close(self) -> None:
        self.closed += 1


class World:
    """One database and data folder shared by successive runs of Panda."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.db = Database(":memory:")
        self.bot = Bot(path, self.db)
        self.now = float(NOW)
        self.mono = 1000.0
        self.version = path / "VERSION"
        self.boot = path / "boot_id"
        self.version.write_text("abc 2026-01-01")
        self.boot.write_text("boot-1")
        self.marker = path / up.WATCHDOG_MARKER
        self.gaps: list[Gap] = []
        self.runs: list[Uptime] = []
        self.left = 0
        self.answers = True
        # What Discord's clock reads beyond ours.
        self.discord_ahead = 0.0
        self.discord_down = False

    async def sleep(self, seconds: float) -> None:
        # Background loops stay parked unless a test drives them.
        await asyncio.Event().wait()

    def pass_time(self, seconds: float) -> None:
        self.now += seconds
        self.mono += seconds

    def make(self, **kwargs: Any) -> Uptime:
        async def probe() -> bool:
            return self.answers

        def leave() -> None:
            self.left += 1

        async def discord_time() -> float:
            if self.discord_down:
                raise OSError("offline")
            return self.now + self.discord_ahead

        options: dict[str, Any] = dict(
            discord_time=discord_time,
            perf_counter=lambda: self.mono,
            clock=lambda: self.now,
            monotonic=lambda: self.mono,
            sleep=self.sleep,
            version_file=self.version,
            boot_id_file=self.boot,
            probe=probe,
            leave=leave,
        )
        options.update(kwargs)
        run = Uptime(self.bot, **options)

        async def listener(gap: Gap) -> None:
            self.gaps.append(gap)

        run.subscribe(listener)
        self.runs.append(run)
        return run

    async def start(self, **kwargs: Any) -> Uptime:
        """A whole start: begin, ready, prepared."""
        run = self.make(**kwargs)
        run.begin()
        await run.on_connect()
        await run.on_ready()
        run.server_prepared()
        await settle()
        return run

    def stored(self, key: str) -> str | None:
        return self.db.get_setting(key)


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


@pytest.fixture(autouse=True)
def no_socket(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NOTIFY_SOCKET", raising=False)


@pytest.fixture
async def world(tmp_path: Path) -> AsyncIterator[World]:
    w = World(tmp_path)
    yield w
    for run in w.runs:
        await run.close()
    w.db.close()


async def restart(world: World, *, clean: bool = True, after: int = 240) -> Uptime:
    """Run once, stop, wait, and start again."""
    first = await world.start()
    if clean:
        first.stopping()
    await first.close()
    world.gaps.clear()
    world.bot.posts.clear()
    world.pass_time(after)
    return first


async def test_the_first_start_ever_has_no_gap(world: World) -> None:
    await world.start()
    assert world.gaps == [] and world.bot.posts == []
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW)


async def test_a_clean_stop_is_a_restart(world: World) -> None:
    await restart(world)
    await world.start()
    assert world.gaps == [Gap(NOW, NOW + 240, up.RESTART)]
    assert world.bot.posts == ["Panda was off for 4 minutes (restart)."]


async def test_no_clean_stop_is_a_crash(world: World) -> None:
    await restart(world, clean=False, after=5)
    await world.start()
    assert world.gaps == [Gap(NOW, NOW + 5, up.CRASH)]
    assert world.bot.posts == ["Panda was off for 5 seconds (crash)."]


async def test_a_new_version_is_an_update(world: World) -> None:
    await restart(world)
    world.version.write_text("def 2026-01-02")
    world.boot.write_text("boot-2")
    await world.start()
    assert world.gaps[0].reason == up.UPDATE


async def test_a_new_boot_id_means_the_pi_restarted(world: World) -> None:
    await restart(world)
    world.boot.write_text("boot-2")
    world.marker.touch()
    await world.start()
    assert world.bot.posts == ["Panda was off for 4 minutes (the Pi restarted)."]


async def test_the_watchdog_marker_means_froze_and_is_used_once(world: World) -> None:
    await restart(world, clean=False)
    world.marker.touch()
    third = await world.start()
    assert world.gaps[0].reason == up.FROZE
    assert not world.marker.exists()
    await third.close()
    world.gaps.clear()
    await world.start()
    assert world.gaps[0].reason == up.CRASH


async def test_state_without_a_stop_flag_is_unknown(world: World) -> None:
    world.db.set_setting(up.LAST_ALIVE_KEY, str(NOW - 100))
    await world.start()
    assert world.bot.posts == ["Panda was off for 1 minute (unknown)."]


async def test_a_start_that_dies_before_ready_keeps_the_reason_due(world: World) -> None:
    await restart(world)
    world.version.write_text("def")
    failed = world.make()
    failed.begin()
    await failed.close()
    world.marker.touch()
    await world.start()
    assert world.gaps == [Gap(NOW, NOW + 240, up.UPDATE)]


async def test_a_start_that_crashed_turns_a_restart_into_a_crash(world: World) -> None:
    await restart(world)
    failed = world.make()
    failed.begin()
    await failed.close()
    await world.start()
    assert world.gaps[0].reason == up.CRASH


async def test_a_stop_while_starting_keeps_how_the_last_run_ended(world: World) -> None:
    await restart(world)
    stopped = world.make()
    stopped.begin()
    stopped.stopping()
    await stopped.close()
    await world.start()
    assert world.gaps[0].reason == up.RESTART


async def test_a_crash_while_closing_is_not_clean(world: World) -> None:
    first = await world.start()
    try:
        raise ValueError("boom")
    except ValueError:
        first.stopping()
    assert world.stored(up.CLEAN_KEY) == "0"


async def test_a_cancelled_close_is_clean(world: World) -> None:
    first = await world.start()
    try:
        raise asyncio.CancelledError
    except asyncio.CancelledError:
        first.stopping()
    assert world.stored(up.CLEAN_KEY) == "1"


@pytest.mark.parametrize("after", [-5, up.MAX_GAP_S + 1])
async def test_an_untrusted_gap_is_not_caught_up(world: World, after: int) -> None:
    await restart(world, after=after)
    await world.start()
    assert world.gaps == []
    assert world.bot.posts == ["Panda was off for an unknown time (restart)."]
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + after)


async def test_the_longest_trusted_gap(world: World) -> None:
    await restart(world, after=up.MAX_GAP_S)
    await world.start()
    assert len(world.gaps) == 1


async def test_nothing_goes_out_until_the_server_is_prepared(world: World) -> None:
    await restart(world)
    run = world.make()
    run.begin()
    await run.on_ready()
    await settle()
    assert world.gaps == [] and world.bot.posts == []
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW)
    assert not run.connected
    world.pass_time(30)
    run.server_prepared()
    await settle()
    assert world.gaps == [Gap(NOW, NOW + 240, up.RESTART)]
    assert run.connected


async def test_background_jobs_off_fires_and_posts_nothing(world: World) -> None:
    await restart(world)
    world.bot.config.background_jobs = False
    run = await world.start()
    assert world.gaps == [] and world.bot.posts == []
    await run.on_disconnect()
    world.pass_time(120)
    await run.on_resumed()
    assert world.bot.posts == []


async def test_a_resumed_session_has_no_gap(world: World) -> None:
    run = await world.start()
    await run.on_disconnect()
    assert not run.connected
    world.pass_time(20)
    await run.on_resumed()
    await settle()
    assert world.gaps == [] and world.bot.posts == []
    assert run.connected
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + 20)


async def test_a_long_resumed_outage_is_only_logged(world: World) -> None:
    run = await world.start()
    await run.on_disconnect()
    world.pass_time(100)
    await run.on_disconnect()
    world.pass_time(80)
    await run.on_resumed()
    await settle()
    assert world.gaps == []
    assert world.bot.posts == ["Panda was off for 3 minutes (no connection to Discord)."]


async def reconnect(world: World, run: Uptime, seconds: int) -> None:
    await run.on_disconnect()
    world.pass_time(seconds)
    await run.on_connect()
    await run.on_ready()
    await settle()


async def test_a_new_session_is_a_gap(world: World) -> None:
    run = await world.start()
    await reconnect(world, run, 90)
    assert world.gaps == [Gap(NOW, NOW + 90, up.NO_CONNECTION)]
    assert world.bot.posts == ["Panda was off for 1 minute (no connection to Discord)."]


async def test_two_reconnects_in_a_row(world: World) -> None:
    run = await world.start()
    await reconnect(world, run, 10)
    world.pass_time(5)
    await reconnect(world, run, 20)
    assert world.gaps == [
        Gap(NOW, NOW + 10, up.NO_CONNECTION),
        Gap(NOW + 15, NOW + 35, up.NO_CONNECTION),
    ]
    # Both were too short to be worth a line.
    assert world.bot.posts == []


async def test_a_resume_of_a_new_session_before_ready_keeps_the_gap(world: World) -> None:
    run = await world.start()
    await run.on_disconnect()
    await run.on_connect()
    await run.on_disconnect()
    await run.on_resumed()
    assert not run.connected
    world.pass_time(70)
    await run.on_ready()
    await settle()
    assert world.gaps == [Gap(NOW, NOW + 70, up.NO_CONNECTION)]
    assert world.bot.posts == ["Panda was off for 1 minute (no connection to Discord)."]


async def test_a_second_session_before_delivery_extends_the_gap(world: World) -> None:
    await restart(world)
    run = world.make()
    run.begin()
    await run.on_ready()
    world.pass_time(30)
    await run.on_connect()
    await run.on_ready()
    run.server_prepared()
    await settle()
    assert world.gaps == [Gap(NOW, NOW + 270, up.RESTART)]


async def test_cut_off_at_delivery_the_next_gap_starts_at_this_ones_end(world: World) -> None:
    await restart(world)
    run = world.make()
    run.begin()
    await run.on_ready()
    await run.on_disconnect()
    world.pass_time(50)
    run.server_prepared()
    await settle()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + 240)


async def test_a_failing_listener_does_not_stop_the_others(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    await restart(world)
    run = world.make()

    async def bad(gap: Gap) -> None:
        raise RuntimeError("no")

    run._listeners.insert(0, bad)
    run.begin()
    await run.on_ready()
    run.server_prepared()
    await settle()
    assert len(world.gaps) == 1
    assert "catching up failed" in caplog.text


def heard(world: World) -> None:
    """Discord sends something now, as discord.py records it."""
    world.bot.ws._keep_alive = SimpleNamespace(_last_recv=world.mono)


async def test_the_gap_is_stored_only_after_every_listeners_first_step(world: World) -> None:
    await restart(world)
    world.version.write_text("def")
    world.marker.touch()
    run = world.make()
    seen: list[tuple[str | None, str | None, bool]] = []

    async def listener(gap: Gap) -> None:
        seen.append(
            (world.stored(up.LAST_ALIVE_KEY), world.stored(up.VERSION_KEY), world.marker.exists())
        )
        await asyncio.Event().wait()

    async def another(gap: Gap) -> None:
        await listener(gap)

    run.subscribe(listener)
    run.subscribe(another)
    run.begin()
    await run.on_ready()
    run.server_prepared()
    await settle()
    assert seen == [(str(NOW), "abc 2026-01-01", True)] * 2
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + 240)


async def test_a_listener_subscribed_twice_is_told_once(world: World) -> None:
    await restart(world)
    run = world.make()
    seen: list[Gap] = []

    async def listener(gap: Gap) -> None:
        seen.append(gap)

    run.subscribe(listener)
    run.subscribe(listener)
    run.begin()
    await run.on_ready()
    run.server_prepared()
    await settle()
    assert len(seen) == 1


async def test_time_an_older_version_ran_is_not_time_off(world: World) -> None:
    await restart(world, after=7200)
    world.db.set_setting(OLDER_UNTIL_KEY, str(NOW + 7080))
    await world.start()
    assert world.bot.posts == ["Panda was off for 2 minutes (restart)."]
    assert world.gaps == [Gap(NOW, NOW + 7200, up.RESTART)]


@pytest.mark.parametrize("silence, stored", [(40, 40), (50, 0)])
async def test_a_clean_stop_on_a_quiet_link_is_dated_now(
    world: World, silence: int, stored: int
) -> None:
    heard(world)
    run = await world.start()
    world.pass_time(silence)
    run.stopping()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + stored)


async def test_delivery_on_a_quiet_link_stores_the_time_of_ready(world: World) -> None:
    await restart(world)
    run = world.make()
    run.begin()
    heard(world)
    await run.on_ready()
    world.pass_time(30)
    run.server_prepared()
    await settle()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + 240)


async def test_a_silent_loss_is_dated_from_the_last_thing_heard(world: World) -> None:
    ticks = Ticks()
    heard(world)
    run = await world.start(sleep=ticks)
    world.pass_time(100)
    heard(world)
    world.pass_time(29)
    await ticks.tick()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + 100)
    world.pass_time(31)
    # discord.py has dropped the connection, and its record, by now.
    world.bot.ws._keep_alive = None
    await run.on_disconnect()
    world.pass_time(600)
    await run.on_connect()
    await run.on_ready()
    await settle()
    assert world.gaps == [Gap(NOW + 100, NOW + 760, up.NO_CONNECTION)]
    assert world.bot.posts == ["Panda was off for 11 minutes (no connection to Discord)."]


async def test_a_disconnect_stores_what_was_heard_since_the_last_tick(world: World) -> None:
    heard(world)
    run = await world.start()
    world.pass_time(20)
    heard(world)
    world.pass_time(60)
    await run.on_disconnect()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + 20)


async def test_the_length_of_a_resumed_outage_includes_the_silence(world: World) -> None:
    heard(world)
    run = await world.start()
    world.pass_time(60)
    await run.on_disconnect()
    world.pass_time(60)
    heard(world)
    await run.on_resumed()
    assert world.bot.posts == ["Panda was off for 2 minutes (no connection to Discord)."]


async def test_a_clean_stop_on_a_dead_link_stores_what_was_heard(world: World) -> None:
    heard(world)
    run = await world.start()
    world.pass_time(50)
    run.stopping()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW)


async def test_discords_own_heartbeat_record_is_read(world: World) -> None:
    ws = SimpleNamespace(_max_heartbeat_timeout=60.0, thread_id=0)
    keeper = discord.gateway.KeepAliveHandler(ws=ws, interval=1.0, shard_id=None)
    keeper.tick()
    world.bot.ws._keep_alive = keeper
    run = world.make(perf_counter=lambda: time.perf_counter() + 100)
    assert 100 <= run._silence() < 101


@pytest.mark.parametrize("wrong", ["behind", "ahead", "unreachable"])
async def test_nothing_is_delivered_until_the_clock_is_right(world: World, wrong: str) -> None:
    await restart(world)
    ticks = Ticks()
    if wrong == "unreachable":
        world.discord_down = True
    else:
        world.discord_ahead = 8 * 3600 if wrong == "behind" else -120
    run = await world.start(sleep=ticks)
    world.pass_time(30)
    await ticks.tick()
    assert world.gaps == [] and world.bot.posts == []
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW)
    assert not run.connected
    # The time sync lands.
    world.now += world.discord_ahead
    world.discord_ahead, world.discord_down = 0.0, False
    now = int(world.now)
    await ticks.tick()
    assert world.gaps == [Gap(NOW, now - 30, up.RESTART)]
    assert world.stored(up.LAST_ALIVE_KEY) == str(now)


async def test_a_clock_step_does_not_change_an_outages_length(world: World) -> None:
    run = await world.start()
    await run.on_disconnect()
    world.pass_time(70)
    world.now += 7200
    await run.on_resumed()
    await run.on_disconnect()
    world.pass_time(130)
    world.now -= 7200
    await run.on_connect()
    await run.on_ready()
    await settle()
    assert world.bot.posts == [
        "Panda was off for 1 minute (no connection to Discord).",
        "Panda was off for 2 minutes (no connection to Discord).",
    ]


async def test_cut_off_means_lost_after_having_been_reached(world: World) -> None:
    run = world.make()
    run.begin()
    await run.on_disconnect()
    assert not run.cut_off
    await run.on_ready()
    assert not run.cut_off
    await run.on_disconnect()
    assert run.cut_off
    await run.on_resumed()
    assert not run.cut_off
    await run.on_connect()
    assert run.cut_off


async def test_nothing_is_delivered_once_a_stop_has_begun(world: World) -> None:
    await restart(world)
    run = world.make()
    run.begin()
    await run.on_ready()
    run.stopping()
    run.server_prepared()
    await settle()
    assert world.gaps == [] and world.bot.posts == []
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW)


async def test_a_stop_cancels_running_listeners_and_keeps_the_heartbeat(
    world: World, notify: socket.socket
) -> None:
    await restart(world)
    ticks = Ticks()
    run = world.make(sleep=ticks)
    ended: list[bool] = []

    async def listener(gap: Gap) -> None:
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0)
            ended.append(True)

    run.subscribe(listener)
    run.begin()
    await run.on_ready()
    run.server_prepared()
    await settle()
    run.stopping()
    await run.stop_listeners()
    assert ended == [True]
    received(notify)
    await ticks.tick()
    assert received(notify) == [b"WATCHDOG=1"]


async def test_the_heartbeat_is_well_inside_systemds_limit() -> None:
    # WatchdogSec=120 in the unit, which is not in the repository.
    assert up.HEARTBEAT_EVERY_S * 4 <= 120


async def test_giving_up_is_remembered_for_the_hourly_limit(world: World) -> None:
    _, ticks = await watch(world)
    world.bot.ws.open = False
    await watch_for(world, ticks, up.GIVE_UP_AFTER_S + up.WATCH_EVERY_S)
    assert world.stored(up.GAVE_UP_AT_KEY) == str(int(world.now))


async def test_a_disconnect_counts_as_closed_even_with_the_socket_open(world: World) -> None:
    run, ticks = await watch(world)
    await run.on_disconnect()
    await watch_for(world, ticks, up.GIVE_UP_AFTER_S + up.WATCH_EVERY_S)
    assert world.left == 1


async def test_a_close_that_hangs_still_exits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def hang() -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(up, "CLOSE_TIMEOUT_S", 0.01)
    world.bot.close = hang  # type: ignore[method-assign]
    _, ticks = await watch(world)
    world.bot.ws.open = False
    await watch_for(world, ticks, up.GIVE_UP_AFTER_S + up.WATCH_EVERY_S)
    await asyncio.sleep(0.05)
    assert world.left == 1


async def test_without_begin_nothing_happens(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    run = world.make()
    await run.on_ready()
    await run.on_disconnect()
    await run.on_resumed()
    run.stopping()
    run.watch_gateway()
    assert not run._tasks and world.stored(up.CLEAN_KEY) is None
    assert caplog.records == []


async def test_a_second_ready_in_one_session_is_nothing(world: World) -> None:
    run = await world.start()
    world.pass_time(300)
    await run.on_ready()
    await settle()
    assert world.gaps == [] and world.bot.posts == []


async def test_a_resume_before_delivery_leaves_last_alive(world: World) -> None:
    await restart(world)
    run = world.make()
    run.begin()
    await run.on_ready()
    await run.on_disconnect()
    await run.on_resumed()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW)


async def test_a_crash_while_starting_is_not_remembered_as_clean(world: World) -> None:
    await restart(world)
    failed = world.make()
    failed.begin()
    try:
        raise ValueError("boom")
    except ValueError:
        failed.stopping()
    assert world.stored(up.CLEAN_KEY) == "0"


class Ticks:
    """A sleep that lets a loop through once per `tick`."""

    def __init__(self) -> None:
        self.waiting: list[asyncio.Future[None]] = []

    async def __call__(self, seconds: float) -> None:
        future = asyncio.get_running_loop().create_future()
        self.waiting.append(future)
        await future

    async def tick(self) -> None:
        await settle()
        waiting, self.waiting = self.waiting, []
        for future in waiting:
            if not future.done():
                future.set_result(None)
        await settle()


async def test_last_alive_moves_only_while_connected(world: World) -> None:
    ticks = Ticks()
    run = await world.start(sleep=ticks)
    world.pass_time(30)
    heard(world)
    await ticks.tick()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + 30)
    world.bot.ws.open = False
    world.pass_time(30)
    await ticks.tick()
    world.bot.ws.open = True
    await run.on_disconnect()
    await ticks.tick()
    await run.on_connect()
    await ticks.tick()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + 30)


async def test_a_lost_session_without_a_disconnect_still_freezes_last_alive(world: World) -> None:
    ticks = Ticks()
    run = await world.start(sleep=ticks)
    await run.on_connect()
    world.pass_time(30)
    await ticks.tick()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW)


async def test_a_clean_stop_stores_last_alive(world: World) -> None:
    run = await world.start()
    world.pass_time(12)
    run.stopping()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW + 12)


async def test_a_stop_while_cut_off_keeps_the_old_last_alive(world: World) -> None:
    run = await world.start()
    await run.on_disconnect()
    world.pass_time(120)
    run.stopping()
    assert world.stored(up.LAST_ALIVE_KEY) == str(NOW)


async def watch(world: World) -> tuple[Uptime, Ticks]:
    ticks = Ticks()
    run = await world.start(sleep=ticks)
    run.watch_gateway()
    await settle()
    return run, ticks


async def watch_for(world: World, ticks: Ticks, seconds: int) -> None:
    for _ in range(seconds // up.WATCH_EVERY_S):
        world.pass_time(up.WATCH_EVERY_S)
        await ticks.tick()


async def test_a_gateway_closed_for_ten_minutes_exits(world: World) -> None:
    run, ticks = await watch(world)
    world.bot.ws.open = False
    await watch_for(world, ticks, up.GIVE_UP_AFTER_S)
    assert world.left == 0
    await watch_for(world, ticks, up.WATCH_EVERY_S)
    assert (world.left, world.bot.closed, run.gave_up) == (1, 1, True)
    assert world.stored(up.GAVE_UP_KEY) == "1"
    run.stopping()
    assert world.stored(up.CLEAN_KEY) == "0"
    await run.close()
    world.gaps.clear()
    world.bot.ws.open = True
    await world.start()
    assert world.gaps[0].reason == up.NO_CONNECTION
    assert world.stored(up.GAVE_UP_KEY) is None


async def test_an_open_gateway_resets_the_ten_minutes(world: World) -> None:
    _, ticks = await watch(world)
    world.bot.ws.open = False
    await watch_for(world, ticks, 570)
    world.bot.ws.open = True
    await watch_for(world, ticks, 30)
    world.bot.ws.open = False
    await watch_for(world, ticks, 570)
    assert world.left == 0


async def test_no_exit_while_discord_does_not_answer(world: World) -> None:
    _, ticks = await watch(world)
    world.answers = False
    world.bot.ws.open = False
    await watch_for(world, ticks, 3600)
    assert world.left == 0


async def test_it_gives_up_at_most_once_an_hour(world: World) -> None:
    world.db.set_setting(up.GAVE_UP_AT_KEY, str(NOW))
    _, ticks = await watch(world)
    world.bot.ws.open = False
    await watch_for(world, ticks, up.GIVE_UP_EVERY_S - 30)
    assert world.left == 0
    await watch_for(world, ticks, 60)
    assert world.left == 1


async def test_no_gateway_watch_with_background_jobs_off(world: World) -> None:
    world.bot.config.background_jobs = False
    _, ticks = await watch(world)
    world.bot.ws.open = False
    await watch_for(world, ticks, 3600)
    assert world.left == 0


@pytest.fixture
def notify(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    # A short path: unix socket names are limited to about 100 bytes.
    path = f"\0panda-test-{tmp_path.name}-{time.monotonic_ns()}"
    sock.bind(path)
    sock.setblocking(False)
    monkeypatch.setenv("NOTIFY_SOCKET", "@" + path[1:])
    yield sock
    sock.close()


def received(sock: socket.socket) -> list[bytes]:
    found = []
    while True:
        try:
            found.append(sock.recv(100))
        except BlockingIOError:
            return found


async def test_the_heartbeat_reaches_systemd(world: World, notify: socket.socket) -> None:
    ticks = Ticks()
    run = world.make(sleep=ticks)
    run.begin()
    await settle()
    assert received(notify) == [b"WATCHDOG=1"]
    await ticks.tick()
    assert received(notify) == [b"WATCHDOG=1"]


async def test_the_heartbeat_to_a_socket_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
        sock.bind(str(tmp_path / "n"))
        sock.setblocking(False)
        up.notify_watchdog(str(tmp_path / "n"))
        assert received(sock) == [b"WATCHDOG=1"]


async def test_a_frozen_loop_sends_nothing(world: World, notify: socket.socket) -> None:
    async def quick(seconds: float) -> None:
        await asyncio.sleep(0.01)

    run = world.make(sleep=quick)
    run.begin()
    await asyncio.sleep(0.05)
    assert received(notify)
    time.sleep(0.1)
    assert received(notify) == []


async def test_without_a_socket_there_is_no_heartbeat(world: World) -> None:
    run = world.make()
    run.begin()
    assert all(t.get_name() != "uptime-watchdog" for t in run._tasks)


async def test_a_missing_socket_is_only_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    up.notify_watchdog("/nonexistent/socket")
    assert "watchdog" in caplog.text


async def test_supervise_restarts_a_loop_that_dies(caplog: pytest.LogCaptureFixture) -> None:
    ticks = Ticks()
    runs: list[int] = []

    async def loop() -> None:
        runs.append(1)
        if len(runs) == 1:
            raise ValueError("boom")
        if len(runs) == 3:
            await asyncio.Event().wait()

    task = supervise("thing", loop, sleep=ticks)
    await settle()
    assert len(runs) == 1
    assert "thing: the loop died" in caplog.text
    await ticks.tick()
    # A loop that simply returned is dead too.
    await ticks.tick()
    assert len(runs) == 3
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    assert task.cancelled()


async def test_supervise_restarts_a_loop_cancelled_from_inside() -> None:
    ticks = Ticks()
    runs: list[int] = []

    async def loop() -> None:
        runs.append(1)
        raise asyncio.CancelledError

    task = supervise("thing", loop, sleep=ticks)
    await ticks.tick()
    assert len(runs) == 2
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)


async def test_closing_stops_a_loop_that_swallows_cancellation() -> None:
    runs: list[int] = []

    async def stubborn() -> None:
        runs.append(1)
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            return

    task = supervise("thing", stubborn, sleep=Ticks())
    await settle()
    task.cancel()
    await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 1)
    assert task.cancelled() and runs == [1]


@pytest.mark.parametrize(
    "seconds, text",
    [
        (1, "1 second"),
        (59, "59 seconds"),
        (60, "1 minute"),
        (3599, "59 minutes"),
        (3600, "1 hour"),
        (7500, "2 hours 5 minutes"),
        (86400, "1 day"),
        (273600, "3 days 4 hours"),
    ],
)
def test_durations(seconds: int, text: str) -> None:
    assert up.duration_text(seconds) == text


async def test_a_stop_while_starting_does_not_hide_an_earlier_crash(world: World) -> None:
    await restart(world, clean=False)
    stopped = world.make()
    stopped.begin()
    stopped.stopping()
    await stopped.close()
    await world.start()
    assert world.gaps[0].reason == up.CRASH
