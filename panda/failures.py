"""One line in #panda-admin-log when a part of Panda keeps failing.

`FailureMonitor` is a logging handler counting ERROR records. A part is the
"name:" prefix every Panda log message starts with, or else the logger.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from .adminlog import safe_text

log = logging.getLogger(__name__)

POSTED_KEY = "failure_posted:"
ERRORS_NEEDED = 3
SPREAD_S = 600
# A part quiet for this long has stopped failing; long enough to catch an hourly job.
QUIET_S = 2 * 3600
POST_EVERY_S = 24 * 3600
ERROR_LIMIT = 200

# True inside the task that posts, and in whatever that task starts.
_posting: contextvars.ContextVar[bool] = contextvars.ContextVar("panda_posting", default=False)

_PREFIX = re.compile(r"^([a-z][a-z ]{0,20}): ")
_PLACEHOLDER = re.compile(r"%[-#0 +]*\d*(?:\.\d+)?[sdrifxX]")
# Anything that could be a secret or name a person. Order matters: links before paths.
_HIDDEN = tuple(
    re.compile(pattern)
    for pattern in (
        r"\b[a-z][a-z0-9+.-]*://\S+",
        r"\S+@\S+\.\w+",
        r"<[@#:&!a]\S*>",
        r"""(?<![A-Za-z])'[^']*'(?![A-Za-z])|"[^"]*\"""",
        r"(?<![\w.])(?:/[\w.+-]+){2,}/?",
        r"[^\s:]+#\w{2,5}\b",
        r"[\w.-]{30,}|(?=[\w.-]*\d)(?=[\w.-]*[A-Za-z])[\w.-]{20,}",
        r"\d{6,}",
    )
)


def scrub(text: str) -> str:
    """`text` on one line with tokens, links, paths, ids and quoted values left out."""
    line = " ".join(text.split())
    for pattern in _HIDDEN:
        line = pattern.sub("…", line)
    return line if len(line) <= ERROR_LIMIT else line[: ERROR_LIMIT - 1] + "…"


def part_of(record: logging.LogRecord) -> str:
    """Which part of Panda a record is about."""
    part = getattr(record, "panda_part", None)
    if part:
        return str(part)
    match = _PREFIX.match(str(record.msg))
    if match:
        return match.group(1)
    names = record.name.split(".")
    return names[1] if names[0] == "panda" and len(names) > 1 else names[0]


def short_error(record: logging.LogRecord) -> str:
    """The message without its values, then the exception. Never a traceback."""
    # The values filled into a message are where member names would be.
    text = _PLACEHOLDER.sub("…", _PREFIX.sub("", str(record.msg)))
    error = record.exc_info[1] if record.exc_info else None
    if error is not None:
        error = getattr(error, "original", error)
        kind = type(error)
        text += f": {kind.__name__}"
        # Panda's own errors and KeyError carry member input as their message.
        if not kind.__module__.startswith("panda") and not isinstance(error, KeyError):
            lines = str(error).strip().splitlines()
            if lines:
                text += f": {lines[0]}"
    return scrub(text)


@dataclass
class _Streak:
    first: float
    last: float
    count: int = 0


class FailureMonitor(logging.Handler):
    """Owned by the bot. `install` it on a running loop; `close` removes it."""

    def __init__(self, bot: Any, *, clock: Callable[[], float] = time.time) -> None:
        super().__init__(level=logging.ERROR)
        self._bot = bot
        self._clock = clock
        self._loop: asyncio.AbstractEventLoop | None = None
        self._streaks: dict[str, _Streak] = {}
        self._tasks: set[asyncio.Task[None]] = set()

    def install(self) -> None:
        """Start counting errors from every logger."""
        self._loop = asyncio.get_running_loop()
        logging.getLogger().addHandler(self)

    def close(self) -> None:
        """Stop counting and drop any post still on its way."""
        logging.getLogger().removeHandler(self)
        self._loop = None
        for task in self._tasks:
            task.cancel()
        super().close()

    def emit(self, record: logging.LogRecord) -> None:
        """Hand the error to the event loop. Safe from any thread; never raises."""
        try:
            loop = self._loop
            if loop is None or _posting.get() or record.name == __name__:
                return
            # discord.py logs each retry of an outage as an error; the back-online line covers it.
            if record.name == "discord.client" and str(record.msg).startswith("Attempting"):
                return
            loop.call_soon_threadsafe(
                self._count, part_of(record), self._clock(), short_error(record)
            )
        except Exception:
            pass

    def _count(self, part: str, now: float, error: str) -> None:
        try:
            streak = self._streaks.get(part)
            if streak is None or now - streak.last > QUIET_S:
                streak = self._streaks[part] = _Streak(now, now)
            streak.last = now
            streak.count += 1
            if streak.count < ERRORS_NEEDED or now - streak.first < SPREAD_S:
                return
            if not self._bot.config.background_jobs or not self._bot.uptime.connected:
                return
            db = self._bot.db
            posted = db.get_setting(POSTED_KEY + part)
            if posted and posted.isdigit() and abs(now - int(posted)) < POST_EVERY_S:
                return
            db.set_setting(POSTED_KEY + part, str(int(now)))
            text = (
                f"⚠️ Panda's {part} keeps failing: {streak.count} errors since "
                f"<t:{int(streak.first)}:f>. Latest error: {safe_text(error, ERROR_LIMIT * 2)}"
            )
            task = asyncio.create_task(self._send(text), name="failure-post")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        except Exception:
            log.warning("failures: could not count an error", exc_info=True)

    async def _send(self, text: str) -> None:
        _posting.set(True)
        try:
            await self._bot.adminlog.note(text)
        except Exception:
            log.warning("failures: could not post in the admin log", exc_info=True)
