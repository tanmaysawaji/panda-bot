"""Discord's clock, to tell whether this machine's is right.

The Pi has no battery clock, so just after a boot its time can be well out.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from email.utils import parsedate_to_datetime

import aiohttp

CHECK_TIMEOUT_S = 10.0
TIME_URL = "https://discord.com/api/v10/gateway"


async def discord_time() -> float:
    """The time by Discord's clock (unix seconds), from the `Date` header of a response."""
    timeout = aiohttp.ClientTimeout(total=CHECK_TIMEOUT_S)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.get(TIME_URL) as response:
            return parsedate_to_datetime(response.headers["Date"]).timestamp()


async def seconds_ahead(
    clock: Callable[[], float], ask: Callable[[], Awaitable[float]], timeout: float
) -> float:
    """How far `clock` is ahead of the time `ask` returns. Raises if it can't be asked."""
    theirs = await asyncio.wait_for(ask(), timeout)
    return clock() - theirs
