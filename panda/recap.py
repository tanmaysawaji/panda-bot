"""The weekly recap: one embed in #general on Sunday at 8pm Pacific.

It covers the seven Pacific days Monday to Sunday ending that evening. A section
with nothing in it is left out, and a week with nothing at all is not posted.
"""

from __future__ import annotations

import asyncio
import logging
import secrets
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import date, datetime, timedelta
from typing import Any

import discord

from .activity import PACIFIC
from .bamboo import format_bamboo
from .catchup import surely_unsent
from .checks import stored_id
from .commands.games import hours, shown
from .db import Database
from .quotes import escape_text, format_quote, resolve_name
from .setup import GENERAL_CHANNEL_KEY
from .uptime import supervise

log = logging.getLogger(__name__)

SLOT_HOUR = 20
SUNDAY = 6
# The loop re-reads the clock at least this often, so a clock that jumps (a Pi
# syncing time after boot) can't leave it asleep past the slot.
MARKET_WAITS = 10
MAX_SLEEP_S = 3600.0
RETRY_S = 300.0
# The first Pacific day this version ran: earlier weeks are never posted late.
SINCE_KEY = "recap_late_since"
CATCH_UP_WAITS = 15
FIELD_LIMIT = 1024
VOICE_TOP = 3
# Sound and game names are cut here so one long name can't fill its field.
NAME_CUT = 100


def slot_for(sunday: date) -> datetime:
    """20:00 Pacific on `sunday`."""
    return datetime(sunday.year, sunday.month, sunday.day, SLOT_HOUR, tzinfo=PACIFIC)


def next_sunday(today: date) -> date:
    """The first Sunday after `today`, so a Sunday itself gives the one a week on."""
    return today + timedelta(days=7 - (today.weekday() + 1) % 7)


def week_days(sunday: date) -> tuple[str, str]:
    """The first (Sunday) and last (Saturday) Pacific day of the week posted on `sunday`.

    The week ends the night before the post, so the hours after the 8pm post are
    counted in the next recap rather than in none.
    """
    return (sunday - timedelta(days=7)).isoformat(), (sunday - timedelta(days=1)).isoformat()


def week_bounds(sunday: date) -> tuple[int, int]:
    """Unix seconds of midnight Pacific opening the week's first Sunday and closing its Saturday.

    Built from wall-clock midnights so a daylight saving change inside the week
    makes the week 167 or 169 hours, not a day off.
    """
    first = sunday - timedelta(days=7)
    start = datetime(first.year, first.month, first.day, tzinfo=PACIFIC)
    end = datetime(sunday.year, sunday.month, sunday.day, tzinfo=PACIFIC)
    return int(start.timestamp()), int(end.timestamp())


def plural(n: int, one: str, many: str) -> str:
    return f"{n:,} {one if n == 1 else many}"


def fit(lines: Sequence[str]) -> str:
    """The lines that fit in an embed field, in order; the rest are dropped."""
    kept: list[str] = []
    size = 0
    for line in lines:
        size += len(line) + (1 if kept else 0)
        if size > FIELD_LIMIT:
            break
        kept.append(line)
    return "\n".join(kept)


def _members(guild: discord.Guild | Any, pairs: Sequence[tuple[int, int]]) -> list[tuple[str, int]]:
    """(display name, number) for the members still in the server. Panda keeps no
    display name for someone who has left, so they are skipped."""
    out: list[tuple[str, int]] = []
    for user_id, number in pairs:
        member = guild.get_member(user_id)
        if member is not None:
            out.append((escape_text(member.display_name), number))
    return out


def trader_lines(guild: Any, profits: Sequence[tuple[int, int]]) -> list[str]:
    """The best and worst trader among members still here, from `profits` best first.
    Best only if they gained, worst only if they lost."""
    people = _members(guild, profits)
    lines: list[str] = []
    if people and people[0][1] > 0:
        name, profit = people[0]
        lines.append(f"Best trader: **{name}**, +{format_bamboo(profit)}")
    if people and people[-1][1] < 0:
        name, profit = people[-1]
        lines.append(f"Worst trader: **{name}**, {format_bamboo(profit)}")
    return lines


def blackjack_lines(guild: Any, nets: Sequence[tuple[int, int]]) -> list[str]:
    """The biggest winner and loser among members still here, from `nets` best first.
    Winner only if they are up over the week, loser only if they are down."""
    people = _members(guild, nets)
    lines: list[str] = []
    if people and people[0][1] > 0:
        name, net = people[0]
        lines.append(f"Biggest winner: **{name}**, +{format_bamboo(net)}")
    if people and people[-1][1] < 0:
        name, net = people[-1]
        lines.append(f"Biggest loser: **{name}**, {format_bamboo(net)}")
    return lines


def build_recap(
    db: Database,
    guild: Any,
    sunday: date,
    choose: Callable[[Sequence[int]], int] = secrets.choice,
    profits: Sequence[tuple[int, int]] = (),
) -> discord.Embed | None:
    """The recap for the week ending on `sunday`, or None if there is nothing to say.

    `profits` is (user_id, bamboo made through stocks) for that week, best first.
    """
    first_day, last_day = week_days(sunday)
    start, end = week_bounds(sunday)
    embed = discord.Embed(title=f"\U0001f4c5 This week in {guild.name}")

    voice = db.voice_between(first_day, last_day)
    if voice:
        total = sum(seconds for _, seconds in voice)
        lines = [f"**{hours(total)}** in voice"]
        top = _members(guild, voice)[:VOICE_TOP]
        lines += [
            f"**{n}.** {name}: {hours(seconds)}" for n, (name, seconds) in enumerate(top, start=1)
        ]
        embed.add_field(name="Voice", value=fit(lines), inline=False)

    clicked = db.top_sound_between(first_day, last_day)
    if clicked is not None:
        sound, clicks = clicked
        name = shown(sound.name, NAME_CUT)
        embed.add_field(
            name="Top sound",
            value=fit([f"{sound.emoji} {name}: {plural(clicks, 'click', 'clicks')}"]),
            inline=False,
        )

    quote_ids = db.quote_ids_between(start, end)
    quote = db.get_quote(choose(quote_ids)) if quote_ids else None
    if quote is not None:
        text = format_quote(quote, resolve_name(db, quote, guild))
        if len(text) > FIELD_LIMIT:
            text = text[: FIELD_LIMIT - 1] + "\u2026"
        embed.add_field(name="Quote of the week", value=text, inline=False)

    wins = _members(guild, db.valorant_wins_between(start, end))
    if wins:
        lines = [f"{name}: {plural(n, 'win', 'wins')}" for name, n in wins]
        embed.add_field(name="Valorant", value=fit(lines), inline=False)

    played = db.top_game_between(first_day, last_day)
    if played is not None:
        game, seconds = played
        embed.add_field(
            name="Most played",
            value=fit([f"{shown(game, NAME_CUT)}: {hours(seconds)}"]),
            inline=False,
        )

    traders = trader_lines(guild, profits)
    if traders:
        embed.add_field(name="Traders", value=fit(traders), inline=False)

    blackjack = blackjack_lines(guild, db.blackjack_net(start, end))
    if blackjack:
        embed.add_field(name="Blackjack", value=fit(blackjack), inline=False)

    return embed if embed.fields else None


class RecapService:
    """Posts the weekly recap in #general."""

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        choose: Callable[[Sequence[int]], int] = secrets.choice,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._sleep = sleep
        self._choose = choose
        self._task: asyncio.Task[None] | None = None

    async def start(self) -> None:
        """Start the weekly loop. Call once at startup, after server setup."""
        self._task = supervise("recap", self._loop)

    async def close(self) -> None:
        """Stop the weekly loop."""
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _loop(self) -> None:
        while True:
            now = self._clock()
            today = datetime.fromtimestamp(now, PACIFIC).date()
            since = self._bot.db.get_setting(SINCE_KEY)
            if since is None:
                since = today.isoformat()
                self._bot.db.set_setting(SINCE_KEY, since)
            # The newest slot that has passed is due until the next one.
            sunday = today - timedelta(days=(today.weekday() + 1) % 7)
            if now < slot_for(sunday).timestamp():
                sunday -= timedelta(days=7)
            owed = False
            if sunday.isoformat() >= since:
                owed = not await self._post_week(sunday)
            upcoming = slot_for(next_sunday(sunday))
            longest = RETRY_S if owed else MAX_SLEEP_S
            # Absolute timestamps: subtracting aware datetimes in one zone would
            # ignore a DST change in between.
            await self._sleep(min(upcoming.timestamp() - self._clock(), longest))

    async def _post_week(self, sunday: date) -> bool:
        """Post the recap for the week ending `sunday`. False if it surely wasn't sent
        and should be tried again. Never raises."""
        try:
            return await self._post(sunday)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("recap: the recap for the week ending %s failed", sunday)
            # Nothing is known to be owed sooner than the next wake.
            return True

    async def _wait_for_missed_games(self) -> None:
        """After a start, give the Valorant wins missed while off a chance to be recorded."""
        valorant = getattr(self._bot, "valorant", None)
        for _ in range(CATCH_UP_WAITS):
            if valorant is None or valorant.caught_up:
                return
            await self._sleep(60)

    async def _post(self, sunday: date) -> bool:
        db: Database = self._bot.db
        week = sunday.isoformat()
        if db.has_recap_week(week):
            return True
        guild = self._bot.get_guild(self._bot.config.guild_id)
        if guild is None:
            log.error("recap: the server is not known, so the recap for %s can't be posted", week)
            return True
        await self._wait_for_missed_games()
        # After an outage the market needs a moment to catch up before the week can be judged.
        for _ in range(MARKET_WAITS):
            if self._bot.stocks.current_tick * 3600 >= week_bounds(sunday)[1]:
                break
            await self._sleep(60)
        try:
            profits = self._bot.stocks.week_profits(sunday)
        except Exception:
            log.exception("recap: the traders for %s are left out", week)
            profits = []
        embed = build_recap(db, guild, sunday, self._choose, profits)
        if embed is None:
            # Recorded empty so a restart later that evening doesn't post what
            # happened after the slot.
            db.claim_recap_week(week, int(self._clock()))
            log.info("recap: nothing to say for the week ending %s", week)
            return True
        channel_id = stored_id(db, GENERAL_CHANNEL_KEY)
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        if channel is None:
            log.error("recap: #general is not known, so the recap for %s can't be posted", week)
            return True
        # Recorded before posting: a crash between the two loses a post, which
        # beats posting twice.
        if not db.claim_recap_week(week, int(self._clock())):
            return True
        try:
            await channel.send(embed=embed)
        except Exception as exc:
            log.error("recap: could not post the recap for %s: %s", week, exc)
            if surely_unsent(exc):
                db.unclaim_recap_week(week)
                return False
        return True
