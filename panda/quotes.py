"""Quotes: text handling, the display format, and the monthly quote of the month.

A quote is shown as `"text" - Name, Year`. The name is plain text rather than a
mention, and both parts are escaped, so a quote can never ping or break
formatting. The monthly loop picks from every quote ever saved.
"""

from __future__ import annotations

import asyncio
import calendar
import logging
import re
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

import discord

from .catchup import surely_unsent
from .checks import commands_channel_id, stored_id
from .db import Database, Quote

log = logging.getLogger(__name__)

PACIFIC = ZoneInfo("America/Los_Angeles")
MAX_QUOTE_LENGTH = 500
SLOT_HOUR = 20
# The loop re-reads the clock at least this often, so a clock that jumps (a Pi
# syncing time after boot) can't leave it asleep past the slot.
MAX_SLEEP_S = 3600.0
RETRY_S = 300.0
# The first Pacific day this version ran: earlier months are never posted late.
SINCE_KEY = "quote_late_since"

_QUOTE_PAIRS = {'"': '"', "\u201c": "\u201d", "'": "'", "\u2018": "\u2019"}
_NEWLINES = re.compile(r"\s*[\r\n]+\s*")
# Quote marks of the same kind as the outer pair. An apostrophe between two
# letters ("don't") is not a quote mark, so it doesn't count.
_INNER_DOUBLE = re.compile("[\"\u201c\u201d]")
_INNER_SINGLE = re.compile(r"(?<!\w)['\u2018\u2019]|['\u2018\u2019](?!\w)")


def clean_quote_text(raw: str) -> str:
    """Newlines to spaces, trimmed, and surrounding quote marks removed.

    The marks come off only when one pair wraps the whole quote. If the text
    holds other quote marks of the same kind ('"nice" he said, "really nice"'),
    it is kept exactly as typed.
    """
    text = _NEWLINES.sub(" ", raw).strip()
    if len(text) >= 2 and _QUOTE_PAIRS.get(text[0]) == text[-1]:
        inner = text[1:-1]
        marks = _INNER_DOUBLE if text[0] in "\"\u201c" else _INNER_SINGLE
        if not marks.search(inner):
            text = inner.strip()
    return text


# Custom emoji are matched first so they survive intact; every other special
# character is escaped unconditionally, with no URL or masked-link exemptions.
_ESCAPE = re.compile(r"(<a?:\w+:\d+>)|([\\*_~|`\[\]()<>#:-])")


def escape_text(text: str) -> str:
    """Text made inert inside a message.

    Backslash-escapes every Markdown and Discord syntax character, keeps custom
    emoji (`<:name:id>`, `<a:name:id>`) so they render, and breaks `@everyone`
    and `@here` with a zero-width space.
    """
    escaped = _ESCAPE.sub(lambda m: m.group(1) or "\\" + m.group(2), text)
    return escaped.replace("@everyone", "@\u200beveryone").replace("@here", "@\u200bhere")


def format_quote(quote: Quote, name: str) -> str:
    """`"What a Save" - Donself, 2026`, with the year the quote was added (Pacific)."""
    year = datetime.fromtimestamp(quote.added_at, PACIFIC).year
    return f'"{escape_text(quote.text)}" - {escape_text(name)}, {year}'


def resolve_name(db: Database, quote: Quote, guild: discord.Guild | None) -> str:
    """The quoted member's current display name, refreshing the stored one.

    Someone who has left the server keeps their last known name.
    """
    member = guild.get_member(quote.quoted_id) if guild is not None else None
    if member is None:
        return quote.quoted_name
    if member.display_name != quote.quoted_name:
        db.update_quote_name(quote.id, member.display_name)
    return member.display_name


def pick_random_quote(
    db: Database, choose: Callable[[Sequence[int]], int] = secrets.choice
) -> Quote | None:
    """A uniformly random saved quote, or None if there are none."""
    ids = db.quote_ids()
    if not ids:
        return None
    return db.get_quote(choose(ids))


def month_slot(year: int, month: int) -> datetime:
    """20:00 Pacific on the last day of the month."""
    last_day = calendar.monthrange(year, month)[1]
    return datetime(year, month, last_day, SLOT_HOUR, tzinfo=PACIFIC)


class QuoteService:
    """Posts the quote of the month in #panda."""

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
        """Start the monthly loop. Call once at startup, after server setup."""
        self._task = asyncio.create_task(self._loop(), name="quotes-monthly")
        self._task.add_done_callback(self._on_loop_done)

    @staticmethod
    def _on_loop_done(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("quotes: the monthly loop died and will not post again", exc_info=exc)

    async def close(self) -> None:
        """Stop the monthly loop."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            now = self._clock()
            local = datetime.fromtimestamp(now, PACIFIC)
            since = self._db.get_setting(SINCE_KEY)
            if since is None:
                since = local.date().isoformat()
                self._db.set_setting(SINCE_KEY, since)
            slot = month_slot(local.year, local.month)
            # Absolute timestamps: subtracting aware datetimes in one zone would
            # ignore a DST change in between.
            if now < slot.timestamp():
                next_slot = slot
                before = local.replace(day=1) - timedelta(days=1)
                slot = month_slot(before.year, before.month)
            else:
                following = (slot + timedelta(days=1)).replace(day=1)
                next_slot = month_slot(following.year, following.month)
            owed = False
            # The newest slot that has passed is due until the next one.
            if slot.date().isoformat() >= since:
                owed = not await self._post_month(f"{slot.year:04d}-{slot.month:02d}")
            longest = RETRY_S if owed else MAX_SLEEP_S
            await self._sleep(min(next_slot.timestamp() - self._clock(), longest))

    @property
    def _db(self) -> Database:
        return self._bot.db

    async def _post_month(self, month: str) -> bool:
        """Post the quote of the month. False if it surely wasn't sent and should be
        tried again. Never raises."""
        try:
            return await self._post(month)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("quotes: the quote of the month for %s failed", month)
            # Nothing is known to be owed sooner than the next wake.
            return True

    async def _post(self, month: str) -> bool:
        db = self._db
        if db.has_quote_month(month):
            return True
        quote = pick_random_quote(db)
        if quote is None:
            # Recorded empty so a restart later doesn't post a quote added after the slot.
            db.claim_quote_month(month, None, int(self._clock()))
            log.info("quotes: no quotes saved, so nothing to post for %s", month)
            return True
        channel_id = commands_channel_id(db)
        channel = self._bot.get_channel(channel_id) if channel_id is not None else None
        if not isinstance(channel, discord.TextChannel):
            log.error("quotes: #panda is unknown, so the quote for %s can't be posted", month)
            return True
        guild = self._bot.get_guild(self._bot.config.guild_id)
        text = f"Quote of the month: {format_quote(quote, resolve_name(db, quote, guild))}"
        # Recorded before posting: a crash between the two loses a post, which
        # beats posting twice.
        if not db.claim_quote_month(month, quote.id, int(self._clock())):
            return True
        try:
            await channel.send(text)
        except Exception as exc:
            log.error("quotes: could not post the quote for %s: %s", month, exc)
            if surely_unsent(exc):
                db.unclaim_quote_month(month)
                return False
        return True
