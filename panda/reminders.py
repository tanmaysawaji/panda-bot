"""Reminders: reading a time the way people type it, and the scheduler that delivers them.

Every clock time and date is Pacific, daylight saving included. A reminder is
stored as a unix timestamp, so its due moment is fixed however the clocks change.
"""

from __future__ import annotations

import asyncio
import logging
import re
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any

import aiohttp
import discord

from .birthdays import PACIFIC, is_real_date
from .checks import commands_channel_id
from .db import Database, Reminder
from .modmail import DMS_CLOSED_CODE
from .quotes import escape_text

log = logging.getLogger(__name__)

MAX_PENDING = 25
MAX_TEXT = 500
MAX_WHEN = 100
# 366 days, so the next "feb 28" or "dec 31" never falls past it in a leap year.
MAX_AHEAD_S = 366 * 24 * 3600
DATE_ONLY_HOUR = 9
MAX_SLEEP_S = 60.0
# A reminder delivered this long after it was due waited for Panda to come back.
LATE_AFTER_S = 120

# A reminder still undeliverable this long after it was due is posted in #panda
# or given up on, instead of being retried again.
GIVE_UP_AFTER_S = 24 * 3600

LATE_NOTE = " (late: Panda was offline)"

_NEWLINES = re.compile(r"\s*[\r\n]+\s*")


class UnreadableTime(Exception):
    """The text isn't a time Panda knows."""


class OutOfRange(Exception):
    """A readable time that is in the past or more than a year away."""


_UNIT_SECONDS = {
    "m": 60,
    "min": 60,
    "mins": 60,
    "minute": 60,
    "minutes": 60,
    "h": 3600,
    "hr": 3600,
    "hrs": 3600,
    "hour": 3600,
    "hours": 3600,
    "d": 86400,
    "day": 86400,
    "days": 86400,
    "w": 604800,
    "week": 604800,
    "weeks": 604800,
}

_MONTHS = {
    name: number
    for number, names in enumerate(
        (
            ("jan", "january"),
            ("feb", "february"),
            ("mar", "march"),
            ("apr", "april"),
            ("may",),
            ("jun", "june"),
            ("jul", "july"),
            ("aug", "august"),
            ("sep", "sept", "september"),
            ("oct", "october"),
            ("nov", "november"),
            ("dec", "december"),
        ),
        start=1,
    )
    for name in names
}

_TIME = r"(?:at\s+)?([0-9]{1,2})(?::([0-9]{2}))?\s*(am|pm)?"
_RELATIVE = re.compile(r"in\s+([0-9]+)\s*(" + "|".join(_UNIT_SECONDS) + r")")
_CLOCK = re.compile(_TIME)
_TOMORROW = re.compile(r"tomorrow\s+" + _TIME)
_DATE = re.compile(r"([a-z]+)\.?\s+([0-9]{1,2})(?:\s+" + _TIME + r")?")


def clean_reminder_text(raw: str) -> str:
    """Newlines to spaces and trimmed. Quote marks are the person's own words and stay."""
    return _NEWLINES.sub(" ", raw).strip()


def _read_time(hour: str, minute: str | None, meridiem: str | None) -> tuple[int, int]:
    """(hour, minute) from the pieces of a typed time.

    "7pm" and "7:30pm" need the am or pm. Without one it must be a 24-hour
    "19:00", because a bare "7" could be either half of the day.
    """
    h = int(hour)
    m = int(minute) if minute is not None else 0
    if m > 59:
        raise UnreadableTime
    if meridiem is None:
        if minute is None or h > 23:
            raise UnreadableTime
        return h, m
    if not 1 <= h <= 12:
        raise UnreadableTime
    return h % 12 + (12 if meridiem == "pm" else 0), m


def _at(day: date, hour: int, minute: int, fold: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=PACIFIC, fold=fold)


def _instants(day: date, hour: int, minute: int) -> list[datetime]:
    """Each moment the wall clock reads `hour:minute` on `day`, earliest first.

    Two when the clocks go back over that time, one normally, and one (read with
    the old offset) when the clocks skip it.
    """
    found: list[datetime] = []
    for fold in (0, 1):
        candidate = _at(day, hour, minute, fold)
        back = datetime.fromtimestamp(candidate.timestamp(), PACIFIC)
        if (back.hour, back.minute, back.date()) == (hour, minute, day):
            if all(candidate.timestamp() != f.timestamp() for f in found):
                found.append(candidate)
    return sorted(found, key=datetime.timestamp) or [_at(day, hour, minute)]


def _first_after(now: datetime, day: date, hour: int, minute: int) -> datetime | None:
    for candidate in _instants(day, hour, minute):
        if candidate.timestamp() > now.timestamp():
            return candidate
    return None


def _clock_candidate(now: datetime, hour: int, minute: int) -> datetime:
    """The next time the wall clock reads `hour:minute`, today or tomorrow."""
    found = _first_after(now, now.date(), hour, minute)
    if found is not None:
        return found
    return _instants(now.date() + timedelta(days=1), hour, minute)[0]


def _date_candidate(now: datetime, month: int, day: int, hour: int, minute: int) -> datetime:
    """The next occurrence of month/day at that time. This year's if it is still ahead."""
    if not is_real_date(month, day):
        raise UnreadableTime
    # Several years, because February 29 exists only in some.
    for year in range(now.year, now.year + 5):
        try:
            found = _first_after(now, date(year, month, day), hour, minute)
        except ValueError:
            continue
        if found is not None:
            return found
    raise OutOfRange


def parse_when(text: str, now: float) -> int:
    """The unix time a typed "when" means, reading from the unix time `now`.

    Raises `UnreadableTime` for text that isn't a time, and `OutOfRange` for a
    time that is already past or more than a year ahead.
    """
    cleaned = " ".join(text.lower().split())
    here = datetime.fromtimestamp(now, PACIFIC)
    due: datetime

    if match := _RELATIVE.fullmatch(cleaned):
        seconds = int(match.group(1)) * _UNIT_SECONDS[match.group(2)]
        if seconds > MAX_AHEAD_S:
            raise OutOfRange
        return _checked(int(now) + seconds, now)
    if match := _TOMORROW.fullmatch(cleaned):
        hour, minute = _read_time(*match.groups())
        due = _instants(here.date() + timedelta(days=1), hour, minute)[0]
    elif match := _CLOCK.fullmatch(cleaned):
        hour, minute = _read_time(*match.groups())
        due = _clock_candidate(here, hour, minute)
    elif match := _DATE.fullmatch(cleaned):
        month = _MONTHS.get(match.group(1))
        if month is None:
            raise UnreadableTime
        if match.group(3) is None:
            hour, minute = DATE_ONLY_HOUR, 0
        else:
            hour, minute = _read_time(*match.group(3, 4, 5))
        due = _date_candidate(here, month, int(match.group(2)), hour, minute)
    else:
        raise UnreadableTime
    return _checked(int(due.timestamp()), now)


def _checked(due: int, now: float) -> int:
    if due <= now or due - now > MAX_AHEAD_S:
        raise OutOfRange
    return due


def delay_until(due_at: float, now: float) -> float:
    """Seconds from `now` until `due_at`, never negative."""
    return max(0.0, due_at - now)


def discord_time(unix: int) -> str:
    """The full date and time, shown in each reader's own time zone."""
    return f"<t:{unix}:F>"


def discord_relative(unix: int) -> str:
    return f"<t:{unix}:R>"


def delivery_text(reminder: Reminder, late: bool) -> str:
    return f"\u23f0 Reminder: {escape_text(reminder.text)}" + (LATE_NOTE if late else "")


def fallback_text(reminder: Reminder, late: bool) -> str:
    return (
        f"\u23f0 <@{reminder.user_id}>, your reminder: {escape_text(reminder.text)}"
        + (LATE_NOTE if late else "")
    )


class ReminderService:
    """Delivers each reminder at its due time, by DM, or in #panda if DMs are closed."""

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None
        self._wake_event = asyncio.Event()

    def wake(self) -> None:
        """Make the loop look at the database now, because a reminder was added or cancelled."""
        self._wake_event.set()

    async def start(self) -> None:
        """Start the loop. Call once at startup."""
        self._task = asyncio.create_task(self._loop(), name="reminders")
        self._task.add_done_callback(self._on_loop_done)

    @staticmethod
    def _on_loop_done(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("reminders: the loop died and will not deliver again", exc_info=exc)

    async def close(self) -> None:
        """Stop the loop."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            # Cleared before the database is read: a reminder added after the read
            # sets it again, so the wait below returns at once instead of missing it.
            self._wake_event.clear()
            delay = MAX_SLEEP_S
            try:
                delay = await self._run_due()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("reminders: a pass failed; trying again shortly")
            if delay > 0:
                await self._wait(min(delay, MAX_SLEEP_S))

    async def _run_due(self) -> float:
        """Deliver everything due. Returns the seconds until the next one is due."""
        db: Database = self._bot.db
        while True:
            now = self._clock()
            reminder = db.claim_due_reminder(int(now))
            if reminder is None:
                break
            overdue = now - reminder.due_at
            if not await self._deliver(reminder, late=overdue > LATE_AFTER_S, overdue=overdue):
                db.unmark_reminder(reminder.id)
                return MAX_SLEEP_S
        upcoming = db.next_reminder_due()
        if upcoming is None:
            return MAX_SLEEP_S
        return max(delay_until(upcoming, self._clock()), 0.001)

    async def _wait(self, seconds: float) -> None:
        """Sleep, but return early if `wake` is called."""
        sleeper = asyncio.ensure_future(self._sleep(seconds))
        waker = asyncio.ensure_future(self._wake_event.wait())
        try:
            await asyncio.wait({sleeper, waker}, return_when=asyncio.FIRST_COMPLETED)
            if sleeper.done() and not sleeper.cancelled() and sleeper.exception() is not None:
                raise sleeper.exception()  # type: ignore[misc]
        finally:
            for pending in (sleeper, waker):
                pending.cancel()
            await asyncio.gather(sleeper, waker, return_exceptions=True)

    async def _deliver(self, reminder: Reminder, *, late: bool, overdue: float) -> bool:
        """DM the reminder, or post it in #panda if that can't be done.

        False means a network or Discord-side failure that is worth trying again
        on the next pass; True means it was delivered, dropped or given up on.
        Never raises.
        """
        give_up = overdue > GIVE_UP_AFTER_S
        try:
            user = self._bot.get_user(reminder.user_id)
            if user is None:
                # Not cached, as with someone who hasn't spoken since a restart.
                user = await self._bot.fetch_user(reminder.user_id)
            await user.send(delivery_text(reminder, late))
            return True
        except asyncio.CancelledError:
            raise
        except discord.NotFound:
            log.info("reminders: %d no longer exists, dropping reminder %d", reminder.user_id, reminder.id)
            return True
        except Exception as exc:
            if _is_transient(exc):
                if not give_up:
                    log.warning("reminders: DM to %d failed (%s); will retry", reminder.user_id, exc)
                    return False
                log.warning("reminders: DM to %d still failing after a day (%s); posting in #panda", reminder.user_id, exc)
            elif isinstance(exc, discord.HTTPException) and exc.code == DMS_CLOSED_CODE:
                pass
            else:
                log.warning("reminders: DM to %d failed (%r); posting in #panda", reminder.user_id, exc)
        return await self._post_fallback(reminder, late, give_up=give_up)

    async def _post_fallback(self, reminder: Reminder, late: bool, *, give_up: bool) -> bool:
        """True when posted or given up on, False when it is worth trying again."""
        try:
            guild = self._bot.get_guild(self._bot.config.guild_id)
            channel_id = commands_channel_id(self._bot.db)
            channel = guild.get_channel(channel_id) if guild and channel_id is not None else None
            if channel is None:
                log.error("reminders: #panda is not known, so reminder %d is lost", reminder.id)
                return True
            await channel.send(fallback_text(reminder, late))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            if _is_transient(exc) and not give_up:
                log.warning("reminders: could not post reminder %d in #panda (%s); will retry", reminder.id, exc)
                return False
            log.exception("reminders: could not post reminder %d in #panda", reminder.id)
        return True


def _is_transient(exc: BaseException) -> bool:
    """A failure that says nothing about the person, so the reminder should wait and retry.

    Connection errors surface from discord.py's request loop as the raw `OSError` or
    aiohttp error; Discord's 5xx as `DiscordServerError`; a 429 that is a Cloudflare
    block as a plain `HTTPException`, or `RateLimited` when the wait is too long.
    """
    if isinstance(exc, (OSError, aiohttp.ClientError, asyncio.TimeoutError, discord.DiscordServerError, discord.RateLimited)):
        return True
    return isinstance(exc, discord.HTTPException) and (exc.status >= 500 or exc.status == 429)
