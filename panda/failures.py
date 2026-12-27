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
# Cut to this before cleaning: the patterns are slow enough on long text to stall the loop.
SCRUB_LIMIT = 1000

# Parts whose own name means nothing to a reader.
# Logger to the start of what it logs, as an error, each time it reconnects.
_RETRY_NOISE = {
    "discord.client": "Attempting",
    "discord.voice_state": "Disconnected from voice",
}
_NAMES = {
    "adminlog": "admin log",
    "aiohttp": "web requests",
    "asyncio": "background tasks",
    "catchup": "catch-up",
    "commandsync": "commands",
    "discord": "Discord library",
    "eventsign": "event sign",
    "gateway-watch": "connection watch",
    "last-alive": "uptime record",
    "stockboard": "stock board",
    "volume-backfill": "volume levelling",
}

# True inside the task that posts, and in whatever that task starts.
_posting: contextvars.ContextVar[bool] = contextvars.ContextVar("panda_posting", default=False)

_PREFIX = re.compile(r"^([a-z][a-z ]{0,20}): ")
_PLACEHOLDER = re.compile(r"%%|%[-#0 +]*\d*(?:\.\d+)?[sdrifxX]")
# A quoted value whose closing quote was cut off.
_OPEN_QUOTE = re.compile(r"""(?<![A-Za-z])['"][^'"]*$""")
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
    cut = len(text) > SCRUB_LIMIT
    words = text[:SCRUB_LIMIT].split()
    # A word cut in half may no longer look like what it was.
    if cut and words and not text[SCRUB_LIMIT].isspace():
        words.pop()
    line = " ".join(words)
    for pattern in _HIDDEN:
        line = pattern.sub("…", line)
    if cut:
        line = _OPEN_QUOTE.sub("…", line).removesuffix("…") + "…"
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


def _described(error: BaseException) -> str:
    """An exception's type and, where it is safe to show, the first line of its message."""
    error = getattr(error, "original", error)
    kind = type(error)
    # Panda's own errors and KeyError carry member input as their message.
    if kind.__module__.startswith("panda") or isinstance(error, KeyError):
        return kind.__name__
    lines = str(error).strip().splitlines()
    return f"{kind.__name__}: {lines[0]}" if lines else kind.__name__


def short_error(record: logging.LogRecord) -> str:
    """The message without its values, errors excepted, then the exception. No traceback."""
    args = iter(record.args if isinstance(record.args, tuple) else ())

    def fill(match: re.Match[str]) -> str:
        if match.group() == "%%":
            return "%"
        # Every other value is left out: that is where member names would be.
        value = next(args, None)
        return _described(value) if isinstance(value, BaseException) else "…"

    if isinstance(record.msg, BaseException):
        text = _described(record.msg)
    else:
        text = _PLACEHOLDER.sub(fill, _PREFIX.sub("", str(record.msg)[:SCRUB_LIMIT]))
    error = record.exc_info[1] if record.exc_info else None
    if error is not None:
        text += f": {_described(error)}"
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
        self._sending: set[str] = set()
        # When a part's line last failed to send.
        self._unsent: dict[str, float] = {}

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
            if str(record.msg).startswith(_RETRY_NOISE.get(record.name, "\0")):
                return
            loop.call_soon_threadsafe(
                self._count, part_of(record), self._clock(), short_error(record)
            )
        except Exception:
            pass

    def _count(self, part: str, now: float, error: str) -> None:
        try:
            # What fails only because Discord is out of reach isn't a failing part.
            if self._bot.uptime.cut_off:
                return
            streak = self._streaks.get(part)
            if streak is None or now - streak.last > QUIET_S:
                streak = self._streaks[part] = _Streak(now, now)
            streak.last = now
            streak.count += 1
            if streak.count < ERRORS_NEEDED or now - streak.first < SPREAD_S:
                return
            if not self._bot.config.background_jobs or not self._bot.uptime.connected:
                return
            unsent = self._unsent.get(part)
            if part in self._sending or (unsent is not None and abs(now - unsent) < SPREAD_S):
                return
            posted = self._bot.db.get_setting(POSTED_KEY + part)
            if posted and posted.isdigit() and abs(now - int(posted)) < POST_EVERY_S:
                return
            text = (
                f"⚠️ Panda's {_NAMES.get(part, part)} keeps failing: {streak.count} errors since "
                f"<t:{int(streak.first)}:f>. Latest error: {safe_text(error, ERROR_LIMIT * 2)}"
            )
            self._sending.add(part)
            task = asyncio.create_task(self._send(part, now, text), name="failure-post")
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        except Exception:
            log.warning("failures: could not count an error", exc_info=True)

    async def _send(self, part: str, now: float, text: str) -> None:
        _posting.set(True)
        try:
            # A stop or a lost connection may have come since the line was written.
            if not self._bot.uptime.connected:
                return
            # The day's post is used up only by a line that went out.
            if await self._bot.adminlog.try_note(text):
                self._bot.db.set_setting(POSTED_KEY + part, str(int(now)))
            else:
                self._unsent[part] = now
        except Exception:
            self._unsent[part] = now
            log.warning("failures: could not post in the admin log", exc_info=True)
        finally:
            self._sending.discard(part)
