"""Keeps the "Members: N" voice channel's name in step with the number of people.

Discord allows a channel to be renamed only twice per 10 minutes, so renames are
spaced at least five minutes apart and a burst of joins makes one rename. The
work happens in a single background task, so a rename that has to wait out a
rate limit inside discord.py never holds up a listener or anything else.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import discord

from .checks import stored_id
from .setup import STATS_CHANNEL_KEY, human_count, stats_channel_name
from .uptime import supervise

log = logging.getLogger(__name__)

MIN_RENAME_GAP_S = 300.0
RENAME_REASON = "Panda member count"


class ServerStats:
    """Owned by the bot as `bot.stats`; its listeners are registered in `setup_hook`.

    `sleep` and `clock` exist so tests can drive the spacing with a fake clock.
    """

    def __init__(
        self,
        bot: Any,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._bot = bot
        self._sleep = sleep
        self._clock = clock
        self._dirty = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self._last_attempt: float | None = None

    def start(self) -> None:
        """Start the rename task (once) and check the name against the count now."""
        if self._task is None or self._task.done():
            self._task = supervise("stats", self._run)
        self._dirty.set()

    async def close(self) -> None:
        task, self._task = self._task, None
        if task is None:
            return
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot or member.guild.id != self._bot.config.guild_id:
            return
        self._dirty.set()

    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        if payload.guild_id != self._bot.config.guild_id or payload.user.bot:
            return
        self._dirty.set()

    async def _run(self) -> None:
        while True:
            await self._dirty.wait()
            # Changes that arrive while waiting out the gap are folded into the
            # one rename that follows, because the flag is cleared only after it.
            if self._last_attempt is not None:
                wait = self._last_attempt + MIN_RENAME_GAP_S - self._clock()
                if wait > 0:
                    await self._sleep(wait)
            self._dirty.clear()
            try:
                await self._rename_if_needed()
            except Exception:
                # Retried on the next join or leave, not in a loop: a persistent
                # failure such as a missing permission would otherwise spin.
                log.exception("stats: could not update the member count channel")

    async def _rename_if_needed(self) -> None:
        guild = self._bot.get_guild(self._bot.config.guild_id)
        channel_id = stored_id(self._bot.db, STATS_CHANNEL_KEY)
        channel = guild.get_channel(channel_id) if guild and channel_id is not None else None
        if not isinstance(channel, discord.VoiceChannel):
            log.error("stats: the member count channel is not known; not renaming")
            return
        name = stats_channel_name(human_count(guild))  # type: ignore[arg-type]
        if channel.name == name:
            return
        # Counted before the call: a failed attempt may still have used up one
        # of Discord's two renames per ten minutes.
        self._last_attempt = self._clock()
        await channel.edit(name=name, reason=RENAME_REASON)
        # And again after: discord.py may have waited out a rate limit inside
        # edit, so the spacing runs from when the rename actually landed.
        self._last_attempt = self._clock()
        log.info("stats: renamed the member count channel to %r", name)
