"""failures.py: when a failing part is reported, and what the line leaves out."""

from __future__ import annotations

import asyncio
import logging
import threading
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
        self.uptime = SimpleNamespace(connected=True)
        self.config = SimpleNamespace(background_jobs=True)
        self.adminlog = SimpleNamespace(note=self.note)
        self.monitor = FailureMonitor(self, clock=lambda: self.now)

    async def note(self, text: str) -> None:
        self.posts.append(text)
        if self.fail_post:
            logging.getLogger("panda.adminlog").error("adminlog: could not post")
            raise RuntimeError("no")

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
    logging.getLogger("discord.client").error("something else")
    await asyncio.sleep(0)
    assert world.monitor._streaks["discord"].count == 1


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
        "MTA2NzQ1Njc4OTAxMjM0NTY3OA.GabcDe.abcdefghijklmnopqrstuvwxyz012345",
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
