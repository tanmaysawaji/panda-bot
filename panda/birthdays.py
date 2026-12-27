"""Birthdays: date rules, and the daily post in #general at 9am Pacific.

A birthday is a month and a day with no year. February 29 counts as February 28
in years that have no 29th, both for the post and for ordering `upcoming`.
"""

from __future__ import annotations

import asyncio
import calendar
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import discord

from .catchup import surely_unsent
from .checks import stored_id
from .db import Database
from .setup import GENERAL_CHANNEL_KEY

log = logging.getLogger(__name__)

PACIFIC = ZoneInfo("America/Los_Angeles")
SLOT_HOUR = 9
# The loop re-reads the clock at least this often, so a clock that jumps (a Pi
# syncing time after boot) can't leave it asleep past the slot.
MAX_SLEEP_S = 3600.0
UPCOMING_LIMIT = 5
LATE_DAYS = 7
# The first Pacific day this version ran: earlier days are never posted late.
SINCE_KEY = "birthday_late_since"
RETRY_S = 300.0


def is_real_date(month: int, day: int) -> bool:
    """Whether the date exists in some year. February 29 does."""
    if not 1 <= month <= 12 or day < 1:
        return False
    # 2024 is a leap year, so it has every date that ever exists.
    return day <= calendar.monthrange(2024, month)[1]


def month_name(month: int) -> str:
    return calendar.month_name[month]


def date_text(month: int, day: int) -> str:
    return f"{month_name(month)} {day}"


def celebrated_on(month: int, day: int, year: int) -> date:
    """The date in `year` on which this birthday is celebrated."""
    if (month, day) == (2, 29) and not calendar.isleap(year):
        return date(year, 2, 28)
    return date(year, month, day)


def next_celebration(month: int, day: int, today: date) -> date:
    """The first celebration on or after `today`."""
    this_year = celebrated_on(month, day, today.year)
    if this_year >= today:
        return this_year
    return celebrated_on(month, day, today.year + 1)


def slot_for(day: date) -> datetime:
    """09:00 Pacific on `day`."""
    return datetime(day.year, day.month, day.day, SLOT_HOUR, tzinfo=PACIFIC)


def delay_until(target: datetime, now: float) -> float:
    """Real seconds from the unix time `now` until `target`, across any DST change."""
    return target.timestamp() - now


class BirthdayService:
    """Posts "Happy birthday" in #general on the day."""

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
        self._skipped: set[tuple[date, int]] = set()

    async def start(self) -> None:
        """Start the daily loop. Call once at startup, after server setup."""
        self._task = asyncio.create_task(self._loop(), name="birthdays-daily")
        self._task.add_done_callback(self._on_loop_done)

    @staticmethod
    def _on_loop_done(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("birthdays: the daily loop died and will not post again", exc_info=exc)

    async def close(self) -> None:
        """Stop the daily loop."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            now = self._clock()
            today = datetime.fromtimestamp(now, PACIFIC).date()
            owed = not await self._post_due(today)
            slot = slot_for(today)
            if now >= slot.timestamp():
                slot = slot_for(today + timedelta(days=1))
            longest = RETRY_S if owed else MAX_SLEEP_S
            await self._sleep(min(delay_until(slot, self._clock()), longest))

    async def _post_due(self, today: date) -> bool:
        """Post every birthday due: today's from 9am, and up to a week of missed ones.
        False if one surely wasn't sent and should be tried again. Never raises."""
        db: Database = self._bot.db
        since_text = db.get_setting(SINCE_KEY)
        if since_text is None:
            since_text = today.isoformat()
            db.set_setting(SINCE_KEY, since_text)
        since = date.fromisoformat(since_text)
        sent = True
        for back in range(LATE_DAYS, -1, -1):
            day = today - timedelta(days=back)
            if day < since or self._clock() < slot_for(day).timestamp():
                continue
            try:
                sent = await self._post(day, today) and sent
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("birthdays: the posts for %s failed", day)
        return sent

    async def _post(self, day: date, today: date) -> bool:
        db: Database = self._bot.db
        slot = slot_for(day).timestamp()
        due = [
            user_id
            for user_id, month, dom in db.list_birthdays()
            if celebrated_on(month, dom, day.year) == day
            # Set after that day's post time: it was never due.
            and (db.birthday_set_at(user_id) or 0) < slot
        ]
        if not due:
            return True
        guild = self._bot.get_guild(self._bot.config.guild_id)
        channel_id = stored_id(db, GENERAL_CHANNEL_KEY)
        channel = guild.get_channel(channel_id) if guild and channel_id is not None else None
        if channel is None:
            log.error("birthdays: #general is not known, so birthdays for %s can't be posted", day)
            return True
        belated = "belated " if day < today else ""
        sent = True
        for user_id in due:
            member = guild.get_member(user_id)
            if member is None:
                if (day, user_id) not in self._skipped:
                    self._skipped.add((day, user_id))
                    log.info("birthdays: %d is not in the server, so no post", user_id)
                continue
            # Recorded before posting: a crash between the two loses a post, which
            # beats posting twice.
            if not db.claim_birthday_post(day.isoformat(), user_id, int(self._clock())):
                continue
            try:
                await channel.send(f"\U0001f382 Happy {belated}birthday {member.mention}!")
            except Exception as exc:
                log.error("birthdays: could not post for %d: %s", user_id, exc)
                if surely_unsent(exc):
                    db.unclaim_birthday_post(day.isoformat(), user_id)
                    sent = False
        return sent
