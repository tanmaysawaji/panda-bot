"""failures.py: when a failing part is reported, and what the line leaves out."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import AsyncIterator
from types import SimpleNamespace
from typing import Any

import pytest

from panda import failures
from panda.db import Database
from panda.failures import FailureMonitor, scrub, short_error

NOW = 1_800_000_000


class World:
    def __init__(self) -> None:
        self.db = Database(":memory:")
        self.posts: list[str] = []
        self.now = float(NOW)
        self.fail_post = False
        self.sends = True
        self.uptime = SimpleNamespace(connected=True, cut_off=False)
        self.config = SimpleNamespace(background_jobs=True)
        self.adminlog = SimpleNamespace(try_note=self.try_note)
        self.monitor = FailureMonitor(self, clock=lambda: self.now)

    async def try_note(self, text: str) -> bool:
        self.posts.append(text)
        if self.fail_post:
            logging.getLogger("panda.adminlog").error("adminlog: could not post")
            raise RuntimeError("no")
        return self.sends

    async def error(self, at: float, message: str = "stocks: a tick failed", *args: Any) -> None:
        self.now = NOW + at
        logging.getLogger("panda.main").error(message, *args)
        for _ in range(5):
            await asyncio.sleep(0)


@pytest.fixture
async def world() -> AsyncIterator[World]:
    w = World()
    w.monitor.install()
    yield w
    w.monitor.close()
    w.db.close()


async def test_three_errors_over_ten_minutes(world: World) -> None:
    await world.error(0)
    await world.error(300)
    assert world.posts == []
    await world.error(600)
    assert world.posts == [
        f"⚠️ Panda's stocks keeps failing: 3 errors since <t:{NOW}:f>. "
        "Latest error: a tick failed"
    ]


async def test_three_quick_errors_are_not_enough(world: World) -> None:
    for at in (0, 1, 599):
        await world.error(at)
    assert world.posts == []


async def test_two_errors_are_not_enough(world: World) -> None:
    await world.error(0)
    await world.error(3600)
    assert world.posts == []


async def test_a_quiet_part_starts_over(world: World) -> None:
    await world.error(0)
    await world.error(1)
    await world.error(failures.QUIET_S + 2)
    assert world.posts == []


async def test_parts_are_counted_apart(world: World) -> None:
    await world.error(0)
    await world.error(300, "news: a pass failed")
    await world.error(600, "games: a tick failed")
    assert world.posts == []


async def test_once_a_day_per_part(world: World) -> None:
    for at in (0, 300, 600, 900, 1200):
        await world.error(at)
    assert len(world.posts) == 1
    # Another part still gets its own line.
    for at in (1200, 1500, 1800):
        await world.error(at, "news: a pass failed")
    assert len(world.posts) == 2
    for at in range(3600, 600 + failures.POST_EVERY_S, 3600):
        await world.error(at)
    assert len(world.posts) == 2
    await world.error(600 + failures.POST_EVERY_S)
    assert len(world.posts) == 3


async def test_warnings_do_not_count(world: World) -> None:
    for at in (0, 300, 600):
        world.now = NOW + at
        logging.getLogger("panda.main").warning("stocks: slow")
        await asyncio.sleep(0)
    assert world.posts == []


@pytest.mark.parametrize("off", ["connected", "background_jobs"])
async def test_no_post_while_cut_off_or_in_dev(world: World, off: str) -> None:
    holder = world.uptime if off == "connected" else world.config
    setattr(holder, off, False)
    for at in (0, 300, 600):
        await world.error(at)
    assert world.posts == []
    setattr(holder, off, True)
    await world.error(700)
    assert len(world.posts) == 1


async def test_its_own_posting_is_ignored(world: World) -> None:
    world.fail_post = True
    for at in (0, 300, 600):
        await world.error(at)
    assert len(world.posts) == 1
    assert "adminlog" not in world.monitor._streaks


async def test_discords_reconnect_retries_do_not_count(world: World) -> None:
    logging.getLogger("discord.client").error("Attempting a reconnect in %.2fs", 1.0)
    logging.getLogger("discord.voice_state").error(
        "Disconnected from voice... Reconnecting in %.2fs.", 1.0
    )
    logging.getLogger("discord.client").error("something else")
    logging.getLogger("discord.voice_state").error("something else")
    await asyncio.sleep(0)
    assert world.monitor._streaks["discord"].count == 2


async def test_errors_from_another_thread_count(world: World) -> None:
    thread = threading.Thread(target=lambda: logging.getLogger("panda.voice").error("oh"))
    thread.start()
    thread.join()
    await asyncio.sleep(0)
    assert world.monitor._streaks["voice"].count == 1


async def test_a_broken_record_never_raises(world: World) -> None:
    class Bad:
        def __str__(self) -> str:
            raise RuntimeError

    world.monitor.emit(
        logging.LogRecord("panda.x", logging.ERROR, "", 0, Bad(), (), None)
    )


async def test_errors_while_cut_off_do_not_count(world: World) -> None:
    world.uptime.cut_off = True
    for at in (0, 300, 600):
        await world.error(at)
    world.uptime.cut_off = False
    await world.error(700)
    assert world.posts == []
    assert world.monitor._streaks["stocks"].count == 1


async def test_a_line_that_was_not_sent_is_tried_again(world: World) -> None:
    world.sends = False
    for at in (0, 300, 600):
        await world.error(at)
    assert len(world.posts) == 1
    assert world.db.get_setting(failures.POSTED_KEY + "stocks") is None
    world.sends = True
    # Not at once: a channel that refuses would be asked at every error.
    await world.error(601)
    assert len(world.posts) == 1
    await world.error(600 + failures.SPREAD_S)
    assert len(world.posts) == 2
    assert world.db.get_setting(failures.POSTED_KEY + "stocks")


async def test_a_post_that_raised_is_not_retried_at_once(world: World) -> None:
    world.fail_post = True
    for at in (0, 300, 600, 601):
        await world.error(at)
    assert len(world.posts) == 1
    assert world.db.get_setting(failures.POSTED_KEY + "stocks") is None


async def test_one_line_at_a_time_while_it_is_being_sent(world: World) -> None:
    sent = asyncio.Event()

    async def slow(text: str) -> bool:
        world.posts.append(text)
        await sent.wait()
        return True

    world.adminlog.try_note = slow
    for at in (0, 300, 600, 601):
        await world.error(at)
    assert len(world.posts) == 1
    sent.set()


async def test_a_stop_before_the_line_is_sent_drops_it(world: World) -> None:
    for at in (0, 300):
        await world.error(at)
    world.now = NOW + 600
    logging.getLogger("panda.main").error("stocks: a tick failed")
    # Lets the error be counted, but not the post it starts run.
    await asyncio.sleep(0)
    world.uptime.connected = False
    for _ in range(5):
        await asyncio.sleep(0)
    assert world.posts == []
    assert world.db.get_setting(failures.POSTED_KEY + "stocks") is None


@pytest.mark.parametrize(
    "logger, message, name",
    [
        ("panda.audio", "volume-backfill: stopped", "volume-backfill"),
        ("asyncio", "Task exception was never retrieved", "background tasks"),
        ("discord.ui.view", "Ignoring exception", "Discord library"),
        ("panda.eventsign", "oh", "event sign"),
    ],
)
async def test_parts_have_readable_names(
    world: World, logger: str, message: str, name: str
) -> None:
    # A hyphenated prefix is not read as a part, so `supervise` passes it along.
    extra = None
    if name == "volume-backfill":
        extra, name = {"panda_part": name}, "volume levelling"
    for at in (0, 300, 600):
        world.now = NOW + at
        logging.getLogger(logger).error(message, extra=extra)
        for _ in range(5):
            await asyncio.sleep(0)
    assert world.posts[0].startswith(f"⚠️ Panda's {name} keeps failing: ")


async def test_errors_from_another_thread_are_handed_over_safely(world: World) -> None:
    loop = asyncio.get_running_loop()
    # In debug mode asyncio refuses the thread-unsafe call_soon.
    loop.set_debug(True)
    thread = threading.Thread(target=lambda: logging.getLogger("panda.voice").error("oh"))
    thread.start()
    thread.join()
    await asyncio.sleep(0)
    assert world.monitor._streaks["voice"].count == 1


async def test_closing_removes_the_handler(world: World) -> None:
    world.monitor.close()
    assert world.monitor not in logging.getLogger().handlers


def record(message: str, *args: Any, error: BaseException | None = None) -> logging.LogRecord:
    exc_info = (type(error), error, error.__traceback__) if error else None
    return logging.LogRecord("panda.valorant.service", logging.ERROR, "", 0, message, args, exc_info)


def test_the_values_and_traceback_are_left_out() -> None:
    try:
        raise OSError("disk full")
    except OSError as exc:
        text = short_error(record("valorant: polling %s crashed", "Alice#NA1", error=exc))
    assert text == "polling … crashed: OSError: disk full"


def test_an_error_passed_as_a_value_is_shown_and_cleaned() -> None:
    error = OSError("can't open /home/someone/panda.db")
    text = short_error(record("x: %s failed 100%% of %d: %r", "Alice#NA1", 3, error))
    assert text == "… failed 100% of …: OSError: can't open …"
    assert short_error(record("x: failed: %s", KeyError("alice"))) == "failed: KeyError"
    assert short_error(record(OSError("disk full"))) == "OSError: disk full"  # type: ignore[arg-type]


def test_only_the_first_line_of_an_error_is_shown() -> None:
    error = ValueError("bad request\nIn content: hello from alice")
    assert short_error(record("x: failed", error=error)) == "failed: ValueError: bad request"


@pytest.mark.parametrize("unit", ["a", "/a", "1.", "a@"])
def test_long_text_is_cut_before_it_is_cleaned(unit: str) -> None:
    started = time.perf_counter()
    assert len(scrub(unit * 100_000 + " end")) <= failures.ERROR_LIMIT
    assert time.perf_counter() - started < 0.5


def test_what_the_cut_breaks_stays_hidden() -> None:
    assert scrub("failed for 'alice " + "and bob " * 300) == "failed for …"
    # The cut lands inside a token, leaving too little of it to be recognised.
    token = "abc123" * 10
    padding = "/x" * ((failures.SCRUB_LIMIT - 10) // 2)
    assert "abc123" not in scrub(f"{padding} {token}")


def test_member_input_in_errors_is_left_out() -> None:
    class Mine(LookupError):
        pass

    Mine.__module__ = "panda.db"
    assert short_error(record("x: failed", error=Mine("alice's horn"))) == "failed: Mine"
    assert short_error(record("x: failed", error=KeyError("alice"))) == "failed: KeyError"
    wrapped = RuntimeError("Command 'play' raised")
    wrapped.original = ValueError("bad")  # type: ignore[attr-defined]
    assert short_error(record("failed", error=wrapped)) == "failed: ValueError: bad"


@pytest.mark.parametrize(
    "secret",
    [
        "MTA2NzQ1Njc4OTAxMjM0NTY3OA" ".GabcDe.abcdefghijklmnopqrstuvwxyz012345",  # split, or GitHub takes it for a real token
        "HDEV-1234abcd-12ab-34cd-56ef-1234567890ab",
        "https://discord.com/api/webhooks/1/abc",
        "123456789012345678",
        "<@123456789012345678>",
        "'alice'",
        '"bob the builder"',
        "/home/someone/panda/data/prod/panda.db",
        "Alice#NA1",
        "a@example.com",
    ],
)
def test_scrub_hides(secret: str) -> None:
    cleaned = scrub(f"can't send {secret} now")
    assert secret not in cleaned
    assert cleaned.startswith("can't send ") and cleaned.endswith(" now")


def test_scrub_keeps_an_ordinary_error_and_cuts_a_long_one() -> None:
    text = "403 Forbidden (error code: 50013): Missing Permissions"
    assert scrub(text) == text
    assert scrub("a\nb") == "a b"
    assert len(scrub("word " * 100)) == failures.ERROR_LIMIT
