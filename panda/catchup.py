"""What catching up after downtime shares: which sends surely failed, the ranges still
to be covered, and a retry that runs until they are."""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Protocol

import aiohttp
import discord

from .db import OLDER_UNTIL_KEY, Database

log = logging.getLogger(__name__)

RETRY_S = 300.0
RETRY_TRIES = 12


class Gap(Protocol):
    """A stretch in which Panda missed events, in unix seconds, as `bot.uptime` reports it."""

    @property
    def start(self) -> int: ...

    @property
    def end(self) -> int: ...

    @property
    def reason(self) -> str: ...


def surely_unsent(exc: BaseException) -> bool:
    """Whether a send that raised `exc` certainly never arrived, so its claim can be
    given back. Anything unclear (a 500, a dropped connection) counts as maybe sent."""
    if isinstance(exc, discord.HTTPException):
        return exc.status in (403, 404, 429)
    return isinstance(exc, (aiohttp.ClientConnectorError, discord.RateLimited))


def older_version_until(db: Database) -> int:
    """The latest moment an older version is known to have run (unix seconds), or 0.
    Everything up to it was paid, counted and welcomed by that version."""
    return int(db.get_setting(OLDER_UNTIL_KEY) or 0)


def ran_until(db: Database, start: int, end: int) -> int:
    """Where the time Panda was really away begins within a gap from `start` to `end`:
    after a rollback the older version ran for part or all of it. `start` otherwise."""
    return max(start, min(older_version_until(db), end))


def ranges(db: Database, key: str) -> list[tuple[int, int]]:
    """The (start, end) ranges stored under `key`, oldest first."""
    try:
        return [(int(a), int(b)) for a, b in json.loads(db.get_setting(key) or "[]")]
    except (ValueError, TypeError):
        log.error("catch-up: setting %s is unreadable; dropping it", key)
        return []


def add_range(db: Database, key: str, start: int, end: int) -> None:
    """Remember a range still to be covered, so that a crash leaves it to run again."""
    stored = ranges(db, key)
    if (start, end) not in stored:
        db.set_setting(key, json.dumps([*stored, (start, end)]))


def drop_range(db: Database, key: str, start: int, end: int) -> None:
    """Forget a range that has been covered."""
    left = [r for r in ranges(db, key) if r != (start, end)]
    db.set_setting(key, json.dumps(left))


class Retry:
    """Runs `attempt` every `RETRY_S` until it returns True, or `RETRY_TRIES` times."""

    def __init__(
        self,
        name: str,
        attempt: Callable[[], Awaitable[bool]],
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._name = name
        self._attempt = attempt
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None

    def schedule(self) -> None:
        """Start retrying, unless that is already under way."""
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run(), name=f"retry-{self._name}")

    async def _run(self) -> None:
        for _ in range(RETRY_TRIES):
            await self._sleep(RETRY_S)
            try:
                if await self._attempt():
                    return
            except Exception:
                log.exception("catch-up: retrying %s failed", self._name)
        log.error("catch-up: giving up on %s until the next gap", self._name)

    async def close(self) -> None:
        """Stop retrying."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
