"""The stock market's news: what gets posted in #panda-news, and posting it.

`NewsService` (`bot.news`) listens to the market's ticks. It chooses the posts and stores
them in `stock_news` before anything is awaited, then sends them, claiming each row first
so that nothing is sent twice. A mystery stock is only ever seen through `StockView`, and
nothing here treats it differently by what it really is.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from datetime import datetime, timedelta
from typing import Any

import discord

from . import headlines, market
from .activity import PACIFIC
from .checks import stored_id
from .db import Database
from .setup import NEWS_CHANNEL_KEY
from .stocks import MYSTERY, StockView, Tick

log = logging.getLogger(__name__)

DAILY_VOL = {"stable": 0.009, "tech": 0.028, MYSTERY: 0.028, "meme": 0.10}
SMALL, MEDIUM, BIG = "small", "medium", "big"
NEWS_SCORE = 2.0
MEDIUM_SCORE, BIG_SCORE = 2.5, 4.0

DAILY_LIMIT = 3
# A meme's crash gets one post more, so that rumors and small moves can't crowd it out.
CRASH_LIMIT = 4
DAILY_MINIMUM = 2
MINIMUM_HOUR = 18
OPEN_HOUR, CLOSE_HOUR = 9, 22
COMPANY_GAP_S = 3 * 3600
STOCK_GAP_S = 24 * 3600
MAX_AGE_H = 24

COMPANY_SHARE, THEME_SHARE = 0.40, 0.35

OPENED_NEWS_KEY = "stock_news_opened"

UP_VERBS = {
    SMALL: ("edges up", "ticks up", "inches up", "creeps up", "nudges up"),
    MEDIUM: ("climbs", "rises", "gains", "advances"),
    BIG: ("soars", "surges", "rockets", "skyrockets", "leaps"),
}
DOWN_VERBS = {
    SMALL: ("slips", "dips", "eases", "edges down", "softens"),
    MEDIUM: ("drops", "falls", "slides", "sinks", "retreats"),
    BIG: ("plunges", "plummets", "craters", "nosedives", "collapses"),
}

GREEN, RED, YELLOW, GREY = 0x5FD890, 0xFF9494, 0xF0C95C, 0xB5BAC1
KIND_NAMES = {"stable": "Stable", "tech": "Tech", "meme": "Meme \u26a0\ufe0f", MYSTERY: "Mystery"}


def score(change: float, kind: str) -> float:
    """How big a 24 hour move is for a stock of this shown kind, in typical days."""
    return abs(change) / DAILY_VOL[kind]


def size_of(value: float) -> str:
    """`small`, `medium` or `big`, from a score."""
    if value >= BIG_SCORE:
        return BIG
    return MEDIUM if value >= MEDIUM_SCORE else SMALL


def line_key(line: str) -> str:
    """What a line's use count is stored under: it follows the line around the file."""
    return hashlib.sha1(line.encode()).hexdigest()[:16]


def _money(price: float) -> str:
    # Whole bamboo would print a cheap stock's move as "6 to 6".
    if price < 10 and price != int(price):
        return f"{price:.1f}"
    return f"{math.floor(price + 0.5):,}"


def _day(at: int) -> str:
    day = datetime.fromtimestamp(at, PACIFIC)
    return f"{day:%B} {day.day}"


def _embed(label: str, title: str, description: str, colour: int) -> discord.Embed:
    embed = discord.Embed(title=title[:256], description=description[:4096], colour=colour)
    embed.set_author(name=label)
    return embed


class NewsService:
    """Chooses the market's news and posts it in #panda-news.

    Subscribes to `bot.stocks` when built. With background jobs off it does nothing.
    """

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        rng: random.Random | None = None,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._rng = rng if rng is not None else random.Random()
        self._sending = asyncio.Lock()
        bot.stocks.subscribe(self.on_tick)

    @property
    def _db(self) -> Database:
        return self._bot.db  # type: ignore[no-any-return]

    async def start(self) -> None:
        """Queue the opening message if it never was, and send whatever is waiting.

        Call after server setup and after the market has started.
        """
        if not self._bot.config.background_jobs:
            return
        self._queue_opening()
        await self.flush()

    def record(self, tick: Tick) -> None:
        """Choose the posts for `tick` and store them, sending nothing.

        Synchronous and opens no transaction, so it can run inside the tick's own.
        """
        if self._bot.config.background_jobs:
            self._choose(tick)

    def on_tick(self, tick: Tick) -> Awaitable[None] | None:
        """Record the posts for `tick` at once, and return the sending of them."""
        if not self._bot.config.background_jobs:
            return None
        with self._db.transaction():
            self.record(tick)
        return self.flush()

    def _queue_opening(self) -> None:
        db = self._db
        if db.get_setting(OPENED_NEWS_KEY) is not None or not self._bot.stocks.current_tick:
            return
        embed = _embed(
            "Market open",
            "The stock market is open",
            "20 stocks are trading. Buy and sell in #stock-market.",
            GREEN,
        )
        now = int(self._clock())
        with db.transaction():
            self._store("open", None, embed, now)
            db.set_setting(OPENED_NEWS_KEY, str(now))

    def _store(self, kind: str, stock_id: int | None, embed: discord.Embed, at: int) -> None:
        self._db.add_stock_news(kind, stock_id, json.dumps(embed.to_dict()), at)

    # Choosing

    def _choose(self, tick: Tick) -> None:
        now = tick.hour * 3600
        recent = [e for e in tick.events if tick.hour - e.hour <= MAX_AGE_H]
        arrivals: list[StockView] = []
        for event in recent:
            if event.kind == "shock":
                self._store("market", None, self._market_post(event), now)
                continue
            if event.kind not in ("death", "buyout", "arrival"):
                continue
            assert event.stock_id is not None
            stock = self._bot.stocks.stock(event.stock_id)
            if event.kind == "death":
                self._store("death", stock.id, self._obituary(stock, event.hour * 3600), now)
            elif event.kind == "buyout":
                self._store("buyout", stock.id, self._buyout(stock), now)
            else:
                arrivals.append(stock)
        if arrivals:
            stock_id = arrivals[0].id if len(arrivals) == 1 else None
            self._store("arrival", stock_id, self._arrivals(arrivals), now)
        self._choose_rumors(recent, now)
        self._choose_company(tick, now)

    def _posts_today(self, now: int) -> int:
        day = datetime.fromtimestamp(now, PACIFIC).date()
        start, end = (
            int(datetime(d.year, d.month, d.day, tzinfo=PACIFIC).timestamp())
            for d in (day, day + timedelta(days=1))
        )
        return self._db.stock_news_count(start, end)

    def _choose_rumors(self, events: Sequence[market.Event], now: int) -> None:
        for i, event in enumerate(events):
            if event.kind != "rumor":
                continue
            assert event.stock_id is not None
            stock = self._bot.stocks.stock(event.stock_id)
            # After downtime the price may have moved already: news never follows its rumor.
            settled = any(
                e.kind == "rumor_result" and e.stock_id == event.stock_id for e in events[i + 1 :]
            )
            if settled or stock.ended is not None or self._posts_today(now) >= DAILY_LIMIT:
                continue
            lines = headlines.RUMORS_GOOD if event.good else headlines.RUMORS_BAD
            embed = _embed(
                "Rumor \U0001f440",
                self._pick(lines).format(name=stock.name),
                "This may mean something. It may also mean nothing.",
                YELLOW,
            )
            self._store("rumor", stock.id, embed, now)

    def _choose_company(self, tick: Tick, now: int) -> None:
        hour = datetime.fromtimestamp(now, PACIFIC).hour
        stocks = {s.id: s for s in self._bot.stocks.live_stocks()}
        free = {
            i: s for i, s in stocks.items()
            if not self._db.has_stock_news_since("company", now - STOCK_GAP_S, i)
        }
        picked = False
        # A meme's crash is news at any hour, however recent the last company post.
        for event in tick.events:
            if event.kind != "crash" or tick.is_catch_up(event):
                continue
            stock = free.get(event.stock_id)  # type: ignore[arg-type]
            if stock is None or stock.kind != "meme" or self._posts_today(now) >= CRASH_LIMIT:
                continue
            assert event.change is not None
            # A pump can leave the day up even so; then the crash itself is the move.
            change = stock.change_24h if stock.change_24h < 0 else event.change
            self._post_company(stock, change, now)
            del free[stock.id]
            picked = True
        if picked:
            return

        moves = sorted(
            (s for s in free.values() if round(abs(s.change_24h) * 100) >= 1),
            key=lambda s: (-score(s.change_24h, s.kind), s.id),
        )
        if not moves:
            return
        best = moves[0]
        count = self._posts_today(now)
        due = (
            OPEN_HOUR <= hour < CLOSE_HOUR
            and count < DAILY_LIMIT
            and score(best.change_24h, best.kind) >= NEWS_SCORE
            and not self._db.has_stock_news_since("company", now - COMPANY_GAP_S)
        )
        if due or (hour == MINIMUM_HOUR and count < DAILY_MINIMUM):
            self._post_company(best, best.change_24h, now)

    # Writing

    def _pick(self, lines: Sequence[str]) -> str:
        """One of the least used lines, at random, counted as used."""
        uses = self._db.headline_uses()
        fewest = min(uses.get(line_key(line), 0) for line in lines)
        line = self._rng.choice([x for x in lines if uses.get(line_key(x), 0) == fewest])
        self._db.count_headline_use(line_key(line))
        return line

    def _reasons(self, stock: StockView, up: bool) -> Sequence[str]:
        side = 0 if up else 1
        if stock.kind != MYSTERY:
            draw = self._rng.random()
            theme = headlines.THEME_OF.get(stock.name)
            if draw < COMPANY_SHARE:
                if stock.name in headlines.COMPANY:
                    return headlines.COMPANY[stock.name][side]
            elif draw < COMPANY_SHARE + THEME_SHARE and theme is not None:
                return headlines.THEMES[theme][side]
        return headlines.GENERIC_GOOD if up else headlines.GENERIC_BAD

    def _post_company(self, stock: StockView, change: float, now: int) -> None:
        up = change > 0
        size = size_of(score(change, stock.kind))
        # A stock that is still listed never reads as down 100%.
        percent = round(abs(change) * 100)
        if not up:
            percent = min(percent, 99)
        verb = self._rng.choice((UP_VERBS if up else DOWN_VERBS)[size])
        reason = self._pick(self._reasons(stock, up))
        label = f"{size.capitalize()} {'jump' if up else 'dip'}"
        embed = _embed(
            label,
            f"{stock.name} {verb} {percent:,}% {reason}",
            f"{_money(stock.price / (1 + change))} \u2192 {_money(stock.price)} \U0001f38b",
            GREEN if up else RED,
        )
        self._store("company", stock.id, embed, now)

    def _obituary(self, stock: StockView, ended_at: int) -> discord.Embed:
        title = self._pick(headlines.OBITUARIES).format(
            name=stock.name, listed=_day(stock.listed_at), ended=_day(ended_at)
        )
        return _embed("Obituary", title, "Everyone holding it lost what they put in.", GREY)

    def _buyout(self, stock: StockView) -> discord.Embed:
        title = self._pick(headlines.BUYOUTS).format(name=stock.name)
        return _embed("Buyout", title, f"{_money(stock.price)} \U0001f38b a share.", YELLOW)

    def _arrivals(self, stocks: Sequence[StockView]) -> discord.Embed:
        posts = [
            (
                self._pick(headlines.ARRIVALS).format(name=s.name),
                f"{KIND_NAMES[s.kind]} \u00b7 starts at {_money(market.START_PRICE)} \U0001f38b",
            )
            for s in stocks
        ]
        if len(posts) == 1:
            return _embed("New arrival", posts[0][0], posts[0][1], GREEN)
        embed = discord.Embed(colour=GREEN)
        embed.set_author(name="New arrivals")
        for title, line in posts[:25]:
            embed.add_field(name=title[:256], value=line, inline=False)
        return embed

    def _market_post(self, event: market.Event) -> discord.Embed:
        live = self._bot.stocks.live_stocks()
        if event.good:
            lines = headlines.MARKET_UP
            moved = sum(s.change_24h > 0 for s in live)
            total, what = len(live), "stocks"
        else:
            lines = headlines.MARKET_DOWN_TECH
            tech = [s for s in live if s.kind == "tech"]
            moved = sum(s.change_24h < 0 for s in tech)
            total, what = len(tech), "tech stocks"
        way = "up" if event.good else "down"
        if moved == total:
            line = f"All {total} {what} are {way} today."
        else:
            line = f"{moved} of {total} {what} are {way} today."
        return _embed("Whole market", self._pick(lines), line, GREEN if event.good else RED)

    # Posting

    async def flush(self) -> None:
        """Send the stored posts that haven't been, oldest first. Never sends one twice."""
        async with self._sending:
            db = self._db
            rows = db.unsent_stock_news()
            if not rows:
                return
            guild = self._bot.get_guild(self._bot.config.guild_id)
            channel_id = stored_id(db, NEWS_CHANNEL_KEY)
            channel = guild.get_channel(channel_id) if guild and channel_id is not None else None
            if channel is None:
                log.warning("news: #panda-news is not known; %d post(s) are waiting", len(rows))
                return
            for row in rows:
                now = int(self._clock())
                # Claimed before sending: a crash between the two loses a post, which
                # beats posting twice.
                if not db.claim_stock_news(row["id"], now):
                    continue
                if now - row["at"] > MAX_AGE_H * 3600:
                    log.info("news: post %d is over a day old and is dropped", row["id"])
                    continue
                try:
                    await channel.send(embed=discord.Embed.from_dict(json.loads(row["text"])))
                except discord.HTTPException as exc:
                    log.error("news: could not post %d: %s", row["id"], exc)
