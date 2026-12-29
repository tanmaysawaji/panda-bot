"""The stock market's news: one paper a day in #panda-news.

`NewsService` (`bot.news`) listens to the market's ticks. It stores what happens in
`stock_events` as part of each tick, writes the day's paper from them at 4pm Pacific into
`stock_news`, then sends it. A send that may have failed is tried again, but only after
looking for the message in the channel, so nothing is sent twice. A mystery stock is only
ever seen through `StockView`, and nothing here treats it differently by what it really is.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import random
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

import discord

from . import headlines, market
from .activity import PACIFIC
from .checks import stored_id
from .db import Database
from .setup import NEWS_CHANNEL_KEY
from .stocks import MYSTERY, OPENED_KEY, StockView, Tick

log = logging.getLogger(__name__)

DAILY_VOL = {"stable": 0.021, "tech": 0.033, MYSTERY: 0.033, "meme": 0.058}
SMALL, MEDIUM, BIG = "small", "medium", "big"
MEDIUM_SCORE, BIG_SCORE = 2.5, 4.0
# A move this many percent is never worded smaller, however wild the stock usually is.
MEDIUM_PERCENT, BIG_PERCENT = 20, 40

PAPER_NAME = "The Daily Bamboo"
PAPER_HOUR = 16
# Company news tops the paper up to this many stories, and never gets fewer than the minimum.
STORIES, MIN_COMPANY = 4, 2
MAX_ARRIVAL_STORIES = 5
AWAY_AFTER_S = 24 * 3600
# A later paper would have old prices, and rumors that have settled; the next one takes over.
MAX_AGE_H = 6
FOUND_WITHIN = 100
RETRY_S = 180.0
MAX_FIELDS, MAX_NAME, MAX_VALUE, MAX_EMBED = 25, 256, 1024, 6000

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

GREEN, GREY = 0x5FD890, 0xB5BAC1
KIND_NAMES = {"stable": "Stable", "tech": "Tech", "meme": "Meme \u26a0\ufe0f", MYSTERY: "Mystery"}


def score(change: float, kind: str) -> float:
    """How big a 24 hour move is for a stock of this shown kind, in typical days."""
    return abs(change) / DAILY_VOL[kind]


def size_of(value: float, percent: int = 0) -> str:
    """`small`, `medium` or `big`, from a score and the percentage of the move."""
    if value >= BIG_SCORE or percent >= BIG_PERCENT:
        return BIG
    return MEDIUM if value >= MEDIUM_SCORE or percent >= MEDIUM_PERCENT else SMALL


def line_key(line: str) -> str:
    """What a line's use count is stored under: it follows the line around the file."""
    return hashlib.sha1(line.encode()).hexdigest()[:16]


def _move_text(old: float, new: float) -> str:
    before, after = market.price_text(old), market.price_text(new)
    # A small move of a dear stock would otherwise read "104 to 104".
    for decimals in range(1, 7):
        if before != after:
            break
        before, after = f"{old:,.{decimals}f}", f"{new:,.{decimals}f}"
    return f"{before} \u2192 {after} \U0001f38b"


def _day(at: int) -> str:
    day = datetime.fromtimestamp(at, PACIFIC)
    return f"{day:%B} {day.day}"


@dataclass(frozen=True)
class _Story:
    """One field of the paper, and the stock it is company news or a rumor about, if any."""

    name: str
    value: str
    company: int | None = None
    rumored: int | None = None


def _names(names: Sequence[str]) -> str:
    if len(names) == 1:
        return names[0]
    return f"{', '.join(names[:-1])} and {names[-1]}"


def _away_text(died: Sequence[str], bought: Sequence[tuple[str, str]]) -> str:
    """The "While Panda was away" list, shortened with "and N more" if it is too long."""
    keep_died, keep_bought = len(died), len(bought)
    while True:
        parts = []
        if died:
            more = len(died) - keep_died
            shown = list(died[:keep_died]) + ([f"{more} more"] if more else [])
            parts.append(f"{_names(shown)} died.")
        if bought:
            more = len(bought) - keep_bought
            shown = [f"{n} for {price} \U0001f38b a share" for n, price in bought[:keep_bought]]
            shown += [f"{more} more"] if more else []
            parts.append(f"Big Panda bought {_names(shown)}.")
        text = " ".join(parts)
        if len(text) <= MAX_VALUE or keep_died + keep_bought <= 2:
            return text[:MAX_VALUE]
        if keep_died >= keep_bought:
            keep_died -= 1
        else:
            keep_bought -= 1


class NewsService:
    """Writes the market's daily paper and posts it in #panda-news.

    Hooks into `bot.stocks` when built. With background jobs off it does nothing.
    """

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._sleep = sleep
        self._retry: asyncio.Task[None] | None = None
        self._closed = False
        self._rng = rng if rng is not None else random.Random()
        self._sending = asyncio.Lock()
        bot.stocks.add_recorder(self.record)
        bot.stocks.subscribe(self.on_tick)

    @property
    def _db(self) -> Database:
        return self._bot.db  # type: ignore[no-any-return]

    async def start(self) -> None:
        """Queue the opening message, write today's paper if it is owed, and send.

        Call after server setup and after the market has started.
        """
        if not self._bot.config.background_jobs:
            return
        self._queue_opening()
        hour = self._bot.stocks.current_tick
        # With hours still to step, the first tick writes the paper from current prices.
        if hour == int(self._clock()) // 3600:
            with self._db.transaction():
                self._apart("the paper", partial(self._write_paper, hour * 3600))
        await self.flush()

    async def close(self) -> None:
        """Drop the pending retry, if any. What it would have sent stays stored."""
        self._closed = True
        if self._retry is not None:
            self._retry.cancel()
            await asyncio.gather(self._retry, return_exceptions=True)
            self._retry = None

    def record(self, tick: Tick) -> None:
        """Store what happened in `tick`, and the paper if it is due, sending nothing.

        Runs inside the tick's own transaction, so a crash can't lose a death or a buyout.
        """
        if not self._bot.config.background_jobs:
            return
        for event in tick.events:
            if event.kind in ("death", "buyout", "arrival", "shock", "rumor"):
                self._apart(f"a {event.kind}", partial(self._store_event, event))
        self._apart("the paper", partial(self._write_paper, tick.hour * 3600))

    def on_tick(self, tick: Tick) -> Awaitable[None] | None:
        """Send what `record` stored for `tick`."""
        return self.flush() if self._bot.config.background_jobs else None

    def _store_event(self, event: market.Event) -> None:
        self._db.add_stock_event(event.kind, event.stock_id, event.good, event.hour)

    def _apart(self, what: str, work: Callable[[], None]) -> None:
        """Run `work`, so that its failing undoes and loses nothing else."""
        try:
            with self._db.savepoint():
                work()
        except Exception:
            log.exception("news: could not record %s", what)

    def _queue_opening(self) -> None:
        db = self._db
        if db.get_setting(OPENED_NEWS_KEY) is not None or not self._bot.stocks.current_tick:
            return
        embed = discord.Embed(
            title="The stock market is open",
            description="20 stocks are trading. Buy and sell in #stock-market.",
            colour=GREEN,
        )
        embed.set_author(name="Market open")
        now = int(self._clock())
        with db.transaction():
            db.add_stock_news(None, json.dumps(embed.to_dict()), now)
            db.set_setting(OPENED_NEWS_KEY, str(now))

    # The paper

    def _write_paper(self, now: int) -> None:
        """Store today's paper, if it is 4pm or later and there is none yet."""
        db = self._db
        local = datetime.fromtimestamp(now, PACIFIC)
        day = local.date().isoformat()
        if local.hour < PAPER_HOUR or db.has_stock_paper(day):
            return
        opened = db.get_setting(OPENED_KEY)
        # A market that opened after 4pm has no day to report yet.
        if opened is None or int(opened) >= int(local.replace(hour=PAPER_HOUR).timestamp()):
            return
        self._drop_stale_papers(now)
        events = db.uncovered_stock_events()
        stories, failed = self._stories(events, now)
        if not stories:
            return
        embed = discord.Embed(
            title=PAPER_NAME, description=f"{local:%A}, {_day(now)}", colour=GREY
        )
        for story in stories:
            embed.add_field(name=story.name[:MAX_NAME], value=story.value[:MAX_VALUE], inline=False)
        while len(embed.fields) > MAX_FIELDS or len(embed) > MAX_EMBED:
            embed.remove_field(len(embed.fields) - 1)
        paper = db.add_stock_news(day, json.dumps(embed.to_dict()), now)
        # A story that failed stays for the next paper.
        db.cover_stock_events([e["id"] for e in events if e["id"] not in failed], paper)
        for story in stories:
            if story.company is not None:
                db.add_stock_event("company", story.company, None, now // 3600, paper)

    def _drop_stale_papers(self, now: int) -> None:
        """Give up on papers unsent for hours; the next one tells what they would have."""
        for row in self._db.unsent_stock_news():
            if self._stale(row, now):
                self._drop(row, now)

    @staticmethod
    def _stale(row: Any, now: int) -> bool:
        return row["day"] is not None and now - row["at"] >= MAX_AGE_H * 3600

    def _drop(self, row: Any, now: int) -> None:
        log.warning("news: the paper of %s never went out and is dropped", row["day"])
        self._db.finish_stock_news(row["id"], now)
        self._db.uncover_stock_events(row["id"])

    def _tell(
        self, failed: set[int], events: tuple[int, ...], write: Callable[[], _Story | None]
    ) -> list[_Story]:
        """The story from `write`, or none if there is nothing to say or it fails."""
        try:
            with self._db.savepoint():
                story = write()
        except Exception:
            log.exception("news: could not write a story")
            failed.update(events)
            return []
        return [] if story is None else [story]

    def _stories(self, events: Sequence[Any], now: int) -> tuple[list[_Story], set[int]]:
        """The paper's stories in order, and the events whose story could not be written."""
        failed: set[int] = set()
        market_news: list[_Story] = []
        deaths: list[_Story] = []
        buyouts: list[_Story] = []
        arrivals: list[_Story] = []
        rumor: list[_Story] = []

        def fresh(event: Any) -> bool:
            return now - event["hour"] * 3600 <= AWAY_AFTER_S

        def of(kind: str) -> list[Any]:
            return [e for e in events if e["kind"] == kind]

        # The line says "today", so an older shock is left out. They are days apart.
        for event in (e for e in of("shock") if fresh(e)):
            market_news += self._tell(failed, (event["id"],), partial(self._market_story, event))

        old = [e for e in events if e["kind"] in ("death", "buyout") and not fresh(e)]
        away = self._tell(failed, tuple(e["id"] for e in old), partial(self._away_story, old))
        for event in (e for e in of("death") if fresh(e)):
            deaths += self._tell(failed, (event["id"],), partial(self._death_story, event))
        for event in (e for e in of("buyout") if fresh(e)):
            buyouts += self._tell(failed, (event["id"],), partial(self._buyout_story, event))

        listed = []
        for event in of("arrival"):
            try:
                # After downtime a stock can have arrived and gone again.
                if self._bot.stocks.stock(event["stock_id"]).ended is None:
                    listed.append(event)
            except Exception:
                log.exception("news: could not look up an arrival")
                failed.add(event["id"])
        if len(listed) > MAX_ARRIVAL_STORIES:
            ids = tuple(e["id"] for e in listed)
            arrivals = self._tell(failed, ids, partial(self._arrivals_story, listed))
        else:
            for event in listed:
                arrivals += self._tell(
                    failed, (event["id"],), partial(self._arrival_story, event)
                )

        # Only one that is still waiting for its result, newest first.
        waiting = {
            (r["stock_id"], bool(r["good"]))
            for r in self._db.stock_pending()
            if r["kind"] == "rumor"
        }
        for event in reversed(of("rumor")):
            if not rumor and (event["stock_id"], bool(event["good"])) in waiting:
                rumor = self._tell(failed, (event["id"],), partial(self._rumor_story, event))

        others = market_news + away + deaths + buyouts + arrivals
        wanted = max(MIN_COMPANY, STORIES - len(others) - len(rumor))
        company: list[_Story] = []
        try:
            moves = self._movers()
        except Exception:
            log.exception("news: could not choose the company news")
            moves = []
        told = {e["stock_id"] for e in listed} | {s.rumored for s in rumor}
        for stock in moves:
            if len(company) == wanted:
                break
            if stock.id in told:
                continue
            company += self._tell(failed, (), partial(self._company_story, stock))
        return others + company + rumor, failed

    def _movers(self) -> list[StockView]:
        """Live stocks in the order company news takes them: the biggest move for its kind."""
        moves = sorted(
            (s for s in self._bot.stocks.live_stocks() if round(abs(s.change_24h) * 100) >= 1),
            key=lambda s: (-score(s.change_24h, s.kind), s.id),
        )
        last = self._db.last_paper_companies()

        def passed_over(stock: StockView) -> bool:
            percent = round(abs(stock.change_24h) * 100)
            return stock.id in last and size_of(score(stock.change_24h, stock.kind), percent) != BIG

        # Stable sort: yesterday's quiet ones go last and are only used if nothing else is left.
        return sorted(moves, key=passed_over)

    def _pick(self, lines: Sequence[str]) -> str:
        """One of the least used lines, at random, counted as used."""
        uses = self._db.headline_uses()
        fewest = min(uses.get(line_key(line), 0) for line in lines)
        line = self._rng.choice([x for x in lines if uses.get(line_key(x), 0) == fewest])
        self._db.count_headline_use(line_key(line))
        return line

    def _reasons(self, stock: StockView, up: bool) -> Sequence[str]:
        side = 0 if up else 1
        general = headlines.GENERIC_GOOD if up else headlines.GENERIC_BAD
        if stock.kind == MYSTERY:
            return general
        draw = self._rng.random()
        levels: list[Sequence[str]] = []
        if draw < COMPANY_SHARE and stock.name in headlines.COMPANY:
            levels.append(headlines.COMPANY[stock.name][side])
        theme = headlines.THEME_OF.get(stock.name)
        if draw < COMPANY_SHARE + THEME_SHARE and theme is not None:
            levels.append(headlines.THEMES[theme][side])
        uses = self._db.headline_uses()
        fewest = min(uses.get(line_key(x), 0) for x in general)
        # The narrow lists are short: a line used more often than a general one would be
        # back within days.
        for lines in levels:
            fresh = [x for x in lines if uses.get(line_key(x), 0) <= fewest]
            if fresh:
                return fresh
        return general

    def _company_story(self, stock: StockView) -> _Story:
        change = stock.change_24h
        up = change > 0
        # A stock that is still listed never reads as down 100%.
        percent = round(abs(change) * 100)
        if not up:
            percent = min(percent, 99)
        size = size_of(score(change, stock.kind), percent)
        verb = self._rng.choice((UP_VERBS if up else DOWN_VERBS)[size])
        reason = self._pick(self._reasons(stock, up))
        return _Story(
            f"{stock.name} {verb} {percent:,}% {reason}",
            _move_text(stock.price / (1 + change), stock.price),
            company=stock.id,
        )

    def _death_story(self, event: Any) -> _Story:
        stock = self._bot.stocks.stock(event["stock_id"])
        title = self._pick(headlines.OBITUARIES).format(
            name=stock.name, listed=_day(stock.listed_at), ended=_day(event["hour"] * 3600)
        )
        return _Story(title, "Obituary \u00b7 Everyone holding it lost what they put in.")

    def _buyout_story(self, event: Any) -> _Story:
        stock = self._bot.stocks.stock(event["stock_id"])
        title = self._pick(headlines.BUYOUTS).format(name=stock.name)
        price = market.price_text(stock.price)
        return _Story(title, f"Buyout \u00b7 {price} \U0001f38b a share.")

    def _away_story(self, events: Sequence[Any]) -> _Story | None:
        if not events:
            return None
        died: list[str] = []
        bought: list[tuple[str, str]] = []
        for event in events:
            stock = self._bot.stocks.stock(event["stock_id"])
            if event["kind"] == "death":
                died.append(stock.name)
            else:
                bought.append((stock.name, market.price_text(stock.price)))
        return _Story("While Panda was away", _away_text(died, bought))

    def _arrival_value(self, what: str) -> str:
        price = market.price_text(market.START_PRICE)
        return f"New arrival \u00b7 {what} \u00b7 started at {price} \U0001f38b"

    def _arrival_story(self, event: Any) -> _Story:
        stock = self._bot.stocks.stock(event["stock_id"])
        title = self._pick(headlines.ARRIVALS).format(name=stock.name)
        return _Story(title, self._arrival_value(KIND_NAMES[stock.kind]))

    def _arrivals_story(self, events: Sequence[Any]) -> _Story:
        names = [self._bot.stocks.stock(e["stock_id"]).name for e in events]
        price = market.price_text(market.START_PRICE)
        return _Story("New arrivals", f"{_names(names)} \u00b7 each started at {price} \U0001f38b")

    def _rumor_story(self, event: Any) -> _Story:
        stock = self._bot.stocks.stock(event["stock_id"])
        lines = headlines.RUMORS_GOOD if event["good"] else headlines.RUMORS_BAD
        return _Story(
            self._pick(lines).format(name=stock.name),
            "Rumor \U0001f440 \u00b7 This may mean something. It may also mean nothing.",
            rumored=stock.id,
        )

    def _market_story(self, event: Any) -> _Story | None:
        live = self._bot.stocks.live_stocks()
        if event["good"]:
            lines, claiming = headlines.MARKET_UP, headlines.MARKET_UP_ALL
            moved = sum(s.change_24h > 0 for s in live)
            total, what = len(live), "stocks"
        else:
            lines, claiming = headlines.MARKET_DOWN_TECH, headlines.MARKET_DOWN_TECH_ALL
            tech = [s for s in live if s.kind == "tech"]
            moved = sum(s.change_24h < 0 for s in tech)
            total, what = len(tech), "tech stocks"
        # The market has since turned: the headline would say the opposite of the price list.
        if moved * 2 <= total:
            return None
        way = "up" if event["good"] else "down"
        if moved == total:
            lines += claiming
            line = f"All {total} {what} are {way} today."
        else:
            line = f"{moved} of {total} {what} are {way} today."
        return _Story(self._pick(lines), f"Whole market \u00b7 {line}")

    # Posting

    async def flush(self) -> None:
        """Send the stored posts that haven't been, oldest first. Never sends one twice.

        One that failed, or may have, is tried again a few minutes later.
        """
        if await self._send_waiting() and not self._closed:
            if self._retry is None or self._retry.done():
                self._retry = asyncio.create_task(self._retry_until_sent(), name="news-retry")
                self._retry.add_done_callback(self._on_retry_done)

    async def _retry_until_sent(self) -> None:
        while True:
            await self._sleep(RETRY_S)
            if not await self._send_waiting():
                return

    @staticmethod
    def _on_retry_done(task: asyncio.Task[None]) -> None:
        if not task.cancelled() and task.exception() is not None:
            log.error("news: the retry failed", exc_info=task.exception())

    async def _send_waiting(self) -> bool:
        """Send what is waiting. True if it stopped at a post that should be retried."""
        async with self._sending:
            db = self._db
            rows = db.unsent_stock_news()
            if not rows:
                return False
            guild = self._bot.get_guild(self._bot.config.guild_id)
            channel_id = stored_id(db, NEWS_CHANNEL_KEY)
            channel = guild.get_channel(channel_id) if guild and channel_id is not None else None
            if channel is None:
                log.warning("news: #panda-news is not known; %d post(s) are waiting", len(rows))
                return False
            for row in rows:
                now = int(self._clock())
                try:
                    if row["tried_at"] is None or not await self._arrived(channel, row):
                        if self._stale(row, now):
                            with db.transaction():
                                self._drop(row, now)
                            continue
                        db.try_stock_news(row["id"], now)
                        await channel.send(
                            embed=discord.Embed.from_dict(json.loads(row["text"])),
                            # The same on every try, so Discord can refuse a repeat.
                            nonce=f"{row['at']}-{row['id']}",
                        )
                except Exception as exc:
                    log.error("news: could not post %d: %r", row["id"], exc)
                    if self._stale(row, now):
                        with db.transaction():
                            self._drop(row, now)
                        continue
                    if not isinstance(exc, discord.HTTPException) or exc.status != 400:
                        return True
                    # Discord will never accept this one, and it must not hold up the rest.
                db.finish_stock_news(row["id"], now)
            return False

    async def _arrived(self, channel: Any, row: Any) -> bool:
        """Whether an earlier try did post this message, whatever it looked like here."""
        wanted = json.loads(row["text"])
        since = datetime.fromtimestamp(row["tried_at"] - 60, PACIFIC)
        async for message in channel.history(limit=FOUND_WITHIN, after=since):
            if message.author.id == self._bot.user.id and any(
                (e.title, e.description) == (wanted.get("title"), wanted.get("description"))
                for e in message.embeds
            ):
                return True
        return False
