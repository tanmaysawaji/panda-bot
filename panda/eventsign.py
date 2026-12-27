"""The event sign: a locked voice channel showing the closest upcoming Scheduled Event.

The text is a countdown, time first because Discord cuts long names. Discord
allows a channel to be renamed only twice per 10 minutes, so renames are spaced
like the member count's, and everything happens in one background task that
wakes when an event changes or when the text is next due to change.

The one thing that must not be late is dropping an event when it starts, so no
rename is spent in its last minutes (START_HOLD_S).
"""

from __future__ import annotations

import asyncio
import logging
import math
import time
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

import discord

from .checks import GAMER_ROLE_KEY, stored_id
from .db import Database
from .uptime import supervise

log = logging.getLogger(__name__)

EVENT_SIGN_CHANNEL_KEY = "event_sign_channel_id"
# The rest of the name changes, so the calendar is what setup can look for.
SIGN_PREFIX = "\U0001f4c5 "
NO_EVENTS_TEXT = f"{SIGN_PREFIX}No events"
NAME_LIMIT = 100

MIN_RENAME_GAP_S = 300.0
# This close to its start an event is never newly written to the sign: that rename
# would hold up the one that drops it. A little under the gap, so the "5 min"
# step, which lands just after T-300, still happens.
START_HOLD_S = MIN_RENAME_GAP_S - 15
# Sleeps are re-checked against the clock at least this often, so a clock that
# jumps (a Pi syncing time after boot) can't leave the sign asleep past a change.
MAX_SLEEP_S = 3600.0
# Woken just past a boundary, so rounding can't land on the old side of it.
PAST_BOUNDARY_S = 0.5
RENAME_REASON = "Panda event sign"

MINUTE_STEP_S = 300
HOUR_S = 3600
DAY_S = 86400
# Up to here the countdown is in minutes, and from here up in days.
MINUTES_UP_TO_S = 55 * 60
DAYS_FROM_S = 23 * HOUR_S + HOUR_S // 2


def public_events(guild: discord.Guild, db: Database) -> list[Any]:
    """The server's events, less those in a channel that not everyone can see.

    Everyone can read the sign, so it must not name those.
    """
    gamer_id = stored_id(db, GAMER_ROLE_KEY)
    # Every member has Gamer, and channels may be opened to it rather than to @everyone.
    everyone = (guild.get_role(gamer_id) if gamer_id is not None else None) or guild.default_role

    def public(event: Any) -> bool:
        if event.channel_id is None:
            return True  # Held somewhere outside Discord.
        channel = guild.get_channel(event.channel_id)
        # A channel Panda doesn't know can't be shown to be public.
        return channel is not None and channel.permissions_for(everyone).view_channel

    return [event for event in guild.scheduled_events if public(event)]


def _soonest(events: Iterable[Any], after: float) -> list[Any]:
    """Scheduled events starting after `after`, closest first."""
    # A start time that has passed counts as started, even if the host never pressed Start.
    upcoming = [
        e
        for e in events
        if e.status is discord.EventStatus.scheduled and e.start_time.timestamp() > after
    ]
    return sorted(upcoming, key=lambda e: (e.start_time, e.id))


def _closest(events: Iterable[Any], now: float) -> Any | None:
    # One in its last minutes is left out, as if it had started.
    return next(iter(_soonest(events, now + START_HOLD_S)), None)


def _nearest(remaining: float, unit: int) -> int:
    # Not round(): halves go up, where round() sends them to the even number.
    # Never 0: hours and days are only used well past half of one.
    return math.floor(remaining / unit + 0.5)


def _plural(count: int, word: str) -> str:
    return f"{count} {word}" if count == 1 else f"{count} {word}s"


def _countdown(remaining: float) -> str:
    if remaining <= MINUTES_UP_TO_S:
        return f"{math.ceil(remaining / MINUTE_STEP_S) * 5} min"
    if remaining < DAYS_FROM_S:
        return _plural(_nearest(remaining, HOUR_S), "hour")
    return _plural(_nearest(remaining, DAY_S), "day")


def _label(time_text: str, event: Any) -> str:
    name = " ".join(event.name.split())
    text = f"{SIGN_PREFIX}{time_text}: {name}"
    return text if len(text) <= NAME_LIMIT else text[: NAME_LIMIT - 1] + "\u2026"


def _held(events: Iterable[Any], now: float, shown: str) -> Any | None:
    """The event in its last minutes that a sign reading `shown` counts down to."""
    for event in _soonest(events, now):
        if event.start_time.timestamp() - now > START_HOLD_S:
            break
        # Only the last two steps: "2 days: Game" is not a new "Game" about to start.
        # Whole labels are compared, so names that are cut or contain ": " match.
        if shown in (_label("5 min", event), _label("10 min", event)):
            return event
    return None


def sign_text(events: Iterable[Any], now: float) -> str:
    """The channel name for `events` at wall time `now`, unless `_held` says to wait."""
    event = _closest(events, now)
    if event is None:
        return NO_EVENTS_TEXT
    return _label(_countdown(event.start_time.timestamp() - now), event)


def next_change(events: Iterable[Any], now: float) -> float | None:
    """The wall time at which `sign_text` next changes by time alone, or None."""
    event = _closest(events, now)
    if event is None:
        return None
    remaining = event.start_time.timestamp() - now
    if remaining <= MINUTES_UP_TO_S:
        boundary: float = (math.ceil(remaining / MINUTE_STEP_S) - 1) * MINUTE_STEP_S
    elif remaining < DAYS_FROM_S:
        boundary = max(MINUTES_UP_TO_S, (_nearest(remaining, HOUR_S) - 0.5) * HOUR_S)
    else:
        boundary = max(DAYS_FROM_S, (_nearest(remaining, DAY_S) - 0.5) * DAY_S)
    # Entering its last minutes changes the text too: the event is then left out.
    boundary = max(boundary, START_HOLD_S)
    return now + (remaining - boundary) + PAST_BOUNDARY_S


class EventSign:
    """Owned by the bot as `bot.event_sign`; its listeners are registered in `setup_hook`.

    `clock` is wall time, for the countdown; `monotonic` spaces the renames.
    Both and `sleep` exist so tests can drive the task with a fake clock.
    """

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._dirty = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._last_attempt: float | None = None
        # The name last sent, and what Discord said it stored for it.
        self._last_set: tuple[str, str] | None = None
        self._next_at: float | None = None

    def start(self) -> None:
        """Start the task (once) and check the sign now."""
        if self._task is None or self._task.done():
            self._task = supervise("event sign", self._run)
        self._dirty.set()

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def on_scheduled_event_create(self, event: Any) -> None:
        self._changed(event)

    async def on_scheduled_event_update(self, before: Any, after: Any) -> None:
        self._changed(after)

    async def on_scheduled_event_delete(self, event: Any) -> None:
        self._changed(event)

    async def on_guild_channel_update(self, before: Any, after: Any) -> None:
        # An event's channel may have just been hidden or opened up.
        if after.guild.id == self._bot.config.guild_id and before.overwrites != after.overwrites:
            self._dirty.set()

    def _changed(self, event: Any) -> None:
        if event.guild_id == self._bot.config.guild_id:
            self._dirty.set()

    async def _run(self) -> None:
        while True:
            await self._wait()
            # Changes that arrive while waiting out the gap are folded into the
            # one rename that follows, whose text is worked out after it.
            if self._last_attempt is not None:
                wait = self._last_attempt + MIN_RENAME_GAP_S - self._monotonic()
                if wait > 0:
                    await self._sleep(wait)
            self._dirty.clear()
            try:
                await self._rename_if_needed()
            except Exception:
                # Retried at the next wake-up, not in a loop: a persistent
                # failure such as a missing permission would otherwise spin.
                log.exception("event sign: could not update the channel")

    async def _wait(self) -> None:
        """Until something changed, or until the text is due to change."""
        delay = MAX_SLEEP_S
        if self._next_at is not None:
            delay = min(max(self._next_at - self._clock(), 0.0), MAX_SLEEP_S)
        waiters = [
            asyncio.ensure_future(self._dirty.wait()),
            asyncio.ensure_future(self._sleep(delay)),
        ]
        try:
            await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
        finally:
            for waiter in waiters:
                waiter.cancel()
            await asyncio.gather(*waiters, return_exceptions=True)

    async def _rename_if_needed(self) -> None:
        self._next_at = None
        guild = self._bot.get_guild(self._bot.config.guild_id)
        channel_id = stored_id(self._bot.db, EVENT_SIGN_CHANNEL_KEY)
        channel = guild.get_channel(channel_id) if guild and channel_id is not None else None
        if not isinstance(channel, discord.VoiceChannel):
            log.error("event sign: the channel is not known; not renaming")
            return
        events = public_events(guild, self._bot.db)  # type: ignore[arg-type]
        now = self._clock()
        # What the sign says in our words: Discord may have stored them differently.
        shown = channel.name
        if self._last_set is not None and self._last_set[1] == shown:
            shown = self._last_set[0]
        held = _held(events, now, shown)
        if held is not None:
            # Not renamed until it starts, so the slot is free to drop it then.
            self._next_at = held.start_time.timestamp() + PAST_BOUNDARY_S
            return
        text = sign_text(events, now)
        # Set before the rename, so a failed one is still retried at the next change.
        self._next_at = next_change(events, now)
        # `shown` rather than the channel's name, so a normalised one isn't renamed
        # for ever, while one renamed by hand is put back.
        if shown == text:
            return
        # Counted before the call: a failed attempt may still have used up one
        # of Discord's two renames per ten minutes.
        self._last_attempt = self._monotonic()
        updated = await channel.edit(name=text, reason=RENAME_REASON)
        # And again after: discord.py may have waited out a rate limit inside edit.
        self._last_attempt = self._monotonic()
        self._last_set = (text, updated.name if updated is not None else text)
        log.info("event sign: renamed the channel to %r", text)
