"""Time per game, from the "Playing ..." status members show."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

import discord

from .activity import PACIFIC, TICK_S, gateway_open
from .db import Database

log = logging.getLogger(__name__)

NAME_LIMIT = 100


def playing_names(member: discord.Member) -> set[str]:
    """The distinct names of the games `member` is playing, trimmed and non-empty.

    `discord.Game` and `discord.Activity` can both be "playing"; Spotify, streaming
    and custom statuses are other types and don't count.
    """
    names: set[str] = set()
    for activity in member.activities:
        if activity.type is not discord.ActivityType.playing:
            continue
        name = (getattr(activity, "name", None) or "").strip()[:NAME_LIMIT]
        if name:
            names.add(name)
    return names


class GameService:
    """Owned by the bot. Adds a minute to every game a member is playing each tick."""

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

    async def start(self) -> None:
        """Start the tick loop. Call once at startup."""
        self._task = asyncio.create_task(self._run(), name="games")
        self._task.add_done_callback(self._on_loop_done)

    @staticmethod
    def _on_loop_done(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("games: the tick loop died and will not record games again", exc_info=exc)

    async def close(self) -> None:
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        while True:
            await self._sleep(TICK_S)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("games: a tick failed")

    async def tick(self) -> None:
        """Record a minute for every game every tracked member is playing now."""
        guild = self._bot.get_guild(self._bot.config.guild_id)
        if guild is None or guild.unavailable or not gateway_open(self._bot):
            return
        db: Database = self._bot.db
        opted_out = db.games_opted_out()
        entries = [
            (member.id, game)
            for member in guild.members
            if not member.bot and member.id not in opted_out
            for game in playing_names(member)
        ]
        if entries:
            today = datetime.fromtimestamp(self._clock(), PACIFIC).date().isoformat()
            db.add_game_seconds(entries, today, TICK_S)
