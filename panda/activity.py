"""What the activity features share: the Pacific day, the tick, and what counts as a message."""

from __future__ import annotations

from typing import Any
from zoneinfo import ZoneInfo

import discord

PACIFIC = ZoneInfo("America/Los_Angeles")
TICK_S = 60
# Only what a person typed: joins, pins and the like have a human author too.
COUNTED_TYPES = (discord.MessageType.default, discord.MessageType.reply)


def gateway_open(bot: Any) -> bool:
    """False while Panda is cut off from Discord.

    discord.py keeps the cached voice states and statuses through an outage, so a
    tick then would credit minutes nobody can be seen spending.
    """
    ws = getattr(bot, "ws", None)
    return ws is not None and bool(ws.open)
