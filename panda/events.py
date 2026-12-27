"""Event reminders: a DM to everyone interested in a Scheduled Event, 10 minutes before.

Panda only reminds. People create and run events with Discord's own tools.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord.utils import snowflake_time

from .catchup import surely_unsent
from .db import Database
from .quotes import escape_text

log = logging.getLogger(__name__)

REMIND_BEFORE_S = 600
# A reminder that surely reached nobody is tried again this often until the start.
RETRY_S = 60.0
# Sleeps are re-checked against the clock at least this often, so a clock that
# jumps (a Pi syncing time after boot) can't leave a task asleep past its time.
MAX_SLEEP_S = 3600.0
# Passed to event.users() explicitly: with no limit discord.py stops at the cached
# user_count, which can be stale.
USERS_LIMIT = 1000


def reminder_text(event: Any, minutes: int = REMIND_BEFORE_S // 60) -> str:
    """The DM for `event`, which starts in `minutes`: one line with where it is, then the
    event link."""
    name = escape_text(event.name)
    where = ""
    if event.entity_type is discord.EntityType.voice and event.channel is not None:
        where = f" in \U0001f50a {escape_text(event.channel.name)}"
    elif event.entity_type is discord.EntityType.stage_instance and event.channel is not None:
        where = f" in \U0001f399\ufe0f {escape_text(event.channel.name)}"
    elif event.entity_type is discord.EntityType.external and event.location:
        where = f" at {escape_text(event.location)}"
    unit = "minute" if minutes == 1 else "minutes"
    return f"\u23f0 {name} starts in {minutes} {unit}{where}.\n{event.url}"


def _start_at(event: Any) -> int:
    return int(event.start_time.timestamp())


class EventReminders:
    """Schedules one reminder task per upcoming event in the server."""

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
        self._tasks: dict[int, asyncio.Task[None]] = {}
        self._starts: dict[int, int] = {}
        # Tasks that are mid-send. They leave _tasks when their event is moved or
        # deleted, but close() must still stop them.
        self._sending: set[asyncio.Task[None]] = set()
        self._started = False

    async def start(self) -> None:
        """Schedule every cached upcoming event. Call once at startup, after server setup."""
        self._started = True
        guild = self._bot.get_guild(self._bot.config.guild_id)
        if guild is None:
            log.error("events: the server is not cached, so no reminders were scheduled")
            return
        for event in list(guild.scheduled_events):
            self._schedule(event, restart=True)

    def resync(self) -> None:
        """Schedule what the cache holds that has no matching task. Call after a fresh cache.

        A reconnect that can't resume rebuilds the cache without create or update events.
        """
        if not self._started:
            return
        guild = self._bot.get_guild(self._bot.config.guild_id)
        if guild is None or getattr(guild, "unavailable", False):
            return
        upcoming = {e.id: e for e in guild.scheduled_events if e.status is discord.EventStatus.scheduled}
        for event_id in [i for i in self._tasks if i not in upcoming]:
            self._cancel(event_id)
        for event in upcoming.values():
            if self._tasks.get(event.id) is None or self._starts.get(event.id) != _start_at(event):
                self._schedule(event, restart=True)

    async def close(self) -> None:
        """Cancel every pending reminder, including sends in progress."""
        self._started = False
        tasks = list(self._tasks.values()) + list(self._sending)
        self._tasks.clear()
        self._starts.clear()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    async def on_scheduled_event_create(self, event: Any) -> None:
        """Schedule a new event's reminder."""
        if self._ours(event):
            self._schedule(event, restart=False, moved=True)

    async def on_scheduled_event_update(self, before: Any, after: Any) -> None:
        """Reschedule after a time or status change; cancel if it is no longer upcoming."""
        if not self._ours(after):
            return
        if self._tasks.get(after.id) is not None and (
            before.start_time == after.start_time and before.status == after.status
        ):
            return
        self._schedule(after, restart=False, moved=before.start_time != after.start_time)

    async def on_scheduled_event_delete(self, event: Any) -> None:
        """Cancel a deleted event's reminder."""
        if self._ours(event):
            self._cancel(event.id)

    def _ours(self, event: Any) -> bool:
        return self._started and event.guild_id == self._bot.config.guild_id

    def _cancel(self, event_id: int) -> None:
        self._starts.pop(event_id, None)
        task = self._tasks.pop(event_id, None)
        # A send in progress finishes: cancelling halfway would drop the rest of the DMs.
        if task is not None and task not in self._sending:
            task.cancel()

    def _schedule(self, event: Any, *, restart: bool, moved: bool = False) -> None:
        self._cancel(event.id)
        if event.status is not discord.EventStatus.scheduled:
            return
        start_at = _start_at(event)
        remind_at = start_at - REMIND_BEFORE_S
        now = self._clock()
        if now >= start_at:
            return
        lateness = now - remind_at
        # Only a restart catches up: an event created or moved to start in under
        # 10 minutes gets no reminder, and that is recorded so no restart sends one.
        if lateness > 0 and not restart:
            if moved:
                self._bot.db.claim_event_reminder(event.id, start_at, int(now))
            return
        if lateness > 0 and start_at - snowflake_time(event.id).timestamp() < REMIND_BEFORE_S:
            return
        if self._bot.db.has_event_reminder(event.id, start_at):
            return
        task = asyncio.create_task(
            self._wait_and_send(event.id, start_at, remind_at), name=f"event-reminder-{event.id}"
        )
        task.add_done_callback(lambda t, eid=event.id: self._on_done(eid, t))
        self._tasks[event.id] = task
        self._starts[event.id] = start_at

    def _on_done(self, event_id: int, task: asyncio.Task[None]) -> None:
        if self._tasks.get(event_id) is task:
            del self._tasks[event_id]
            self._starts.pop(event_id, None)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("events: a reminder for event %d failed", event_id, exc_info=exc)

    async def _wait_and_send(self, event_id: int, start_at: int, remind_at: float) -> None:
        while (now := self._clock()) < remind_at:
            await self._sleep(min(remind_at - now, MAX_SLEEP_S))
        task = asyncio.current_task()
        assert task is not None
        while self._clock() < start_at:
            self._sending.add(task)
            try:
                if await self._send(event_id, start_at):
                    return
            finally:
                self._sending.discard(task)
            await self._sleep(RETRY_S)
        log.info("events: the reminder for event %d is too late to send", event_id)

    async def _send(self, event_id: int, start_at: int) -> bool:
        """DM everyone interested. False if it surely reached nobody and should be
        tried again."""
        guild = self._bot.get_guild(self._bot.config.guild_id)
        event = guild.get_scheduled_event(event_id) if guild is not None else None
        if (
            event is None
            or event.status is not discord.EventStatus.scheduled
            or _start_at(event) != start_at
        ):
            return True
        db: Database = self._bot.db
        try:
            users = list(
                {u.id: u async for u in event.users(limit=USERS_LIMIT) if not u.bot}.values()
            )
        except Exception as exc:
            log.error("events: could not list who is interested in event %d: %s", event_id, exc)
            return False
        # Recorded before sending: a crash between the two loses a reminder, which
        # beats sending it twice.
        if not db.claim_event_reminder(event_id, start_at, int(self._clock())):
            return True
        maybe_sent = retryable = False
        for user in users:
            # The time really left: a late reminder says so, and a long list takes a while.
            minutes = max(round((start_at - self._clock()) / 60), 1)
            try:
                await user.send(reminder_text(event, minutes))
                maybe_sent = True
            except Exception as exc:
                if not surely_unsent(exc):
                    maybe_sent = True
                # Closed DMs stay closed; only a connection or rate limit is worth it.
                elif not isinstance(exc, (discord.Forbidden, discord.NotFound)):
                    retryable = True
                if isinstance(exc, discord.HTTPException):
                    log.info("events: could not DM %d about event %d: %s", user.id, event_id, exc)
                else:
                    log.exception("events: DM to %d about event %d failed", user.id, event_id)
        if retryable and not maybe_sent:
            db.unclaim_event_reminder(event_id, start_at)
            return False
        return True
