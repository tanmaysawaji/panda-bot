"""The stock market: hourly ticks, stocks coming and going, trading and valuation.

`StockService` (`bot.stocks`) keeps the market in the database and moves it with the
engine in `market.py`. Every read, tick and trade is synchronous, so a decision and its
writes happen with no await in between. The only thing asked of Discord is the time, before
a big step. A mystery stock's true kind never leaves this module: views and events carry no
trace of it.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import math
import random
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any

from . import market, stocknames
from .activity import PACIFIC
from .db import OWN_MARKET_HOUR_KEY, Database
from .discordtime import CHECK_TIMEOUT_S, discord_time, seconds_ahead
from .uptime import supervise

log = logging.getLogger(__name__)

MYSTERY = "mystery"
SLOTS = 20

MIN_BUY = 100
MAX_PUT_IN = 50_000
FEE_PERCENT = 1

MAX_CATCH_UP_H = 30 * 24
ARRIVAL_HOUR = 20
MYSTERY_BUYOUT_S = (30 * 86400, 90 * 86400)
MYSTERY_ODDS = (25, 45, 30)
"""Weights of a new mystery stock being stable, tech or meme."""
# Sleeps are cut here so a clock that jumps can't leave the market asleep past an hour.
MAX_SLEEP_S = 300.0

# A longer gap may be a clock that jumped, so Discord's clock has to agree before it is stepped.
MAX_UNCHECKED_H = 2
CLOCK_TOLERANCE_S = 3600
CLOCK_CHECK_TIMEOUT_S = CHECK_TIMEOUT_S
CLOCK_RETRY_S = 60.0

LAST_HOUR_KEY = "stock_last_hour"
WEEK_KEY = "stock_week"
OPENED_KEY = "stock_opened_at"
# The row that says a week's values were stored, even if nobody held anything.
WEEK_MARKER = 0

# `Trade.status`
OK = "ok"
DUPLICATE = "duplicate"
"""This nonce has traded already."""
GONE = "gone"
"""The stock has died or been bought."""
PRICE_CHANGED = "price_changed"
"""An hour has passed since the quote. Quote again."""
TOO_SMALL = "too_small"
NOT_ENOUGH = "not_enough"
"""Not enough bamboo to buy that much."""
OVER_LIMIT = "over_limit"
NOT_OWNED = "not_owned"
OVER_WORTH = "over_worth"
"""Selling more than the holding is worth."""
NOT_READY = "not_ready"
"""Prices are behind the clock. Try again shortly; don't show the stock's price."""


@dataclass(frozen=True)
class StockView:
    """A stock as anyone may see it."""

    id: int
    name: str
    kind: str
    """`stable`, `tech`, `meme` or `mystery`. A mystery says nothing more, ever."""
    slot: int
    price: float
    change_24h: float
    """As a fraction, over the last 24 hours or since listing."""
    listed_at: int
    ended: str | None = None
    """None while listed, else `died` (price 0) or `bought` (price is what was paid)."""


@dataclass(frozen=True)
class Holding:
    stock: StockView
    shares: float
    put_in: int
    worth: int


@dataclass(frozen=True)
class Trade:
    """A quoted, made or refused trade. `status` is `OK` or why nothing changed."""

    status: str
    tick: int
    """The hour of the prices used; pass it to `buy` or `sell` to confirm a quote."""
    stock: StockView | None = None
    amount: int = 0
    """Bamboo put in, or the worth being sold (before the fee)."""
    gain: int = 0
    """What a sale makes over what was put into the part sold; 0 at a loss."""
    fee: int = 0
    shares: float = 0.0
    cash: int = 0
    """The member's bamboo, not counting stocks: after an `OK` trade, else as it is."""
    put_in: int = 0
    """What they have put into this stock, likewise."""
    worth: int = 0
    """What their holding in it is worth, likewise."""

    @property
    def ok(self) -> bool:
        return self.status == OK

    @property
    def received(self) -> int:
        """What a sale pays out."""
        return self.amount - self.fee


@dataclass(frozen=True)
class Tick:
    """What one run of the clock did: one hour, or every hour missed while down."""

    hour: int
    """The newest hour stepped (unix seconds // 3600)."""
    hours: int
    events: tuple[market.Event, ...]

    def is_catch_up(self, event: market.Event) -> bool:
        """Whether `event` is from a missed hour rather than the current one."""
        return event.hour < self.hour


Listener = Callable[[Tick], Awaitable[None] | None]
Recorder = Callable[[Tick], None]


def worth_of(shares: float, price: float) -> int:
    return math.floor(shares * price + 1e-6)


def sell_fee(gain: int) -> int:
    """1% of what a sale gained, to the nearest bamboo and at least 1; 0 without a gain."""
    return max(1, (gain * FEE_PERCENT + 50) // 100) if gain > 0 else 0


def arrival_time(ended_at: int) -> int:
    """8pm Pacific on the day after `ended_at`: when its slot is filled."""
    day = datetime.fromtimestamp(ended_at, PACIFIC).date() + timedelta(days=1)
    return int(datetime(day.year, day.month, day.day, ARRIVAL_HOUR, tzinfo=PACIFIC).timestamp())


def week_of(at: int) -> date:
    """The Sunday whose 00:00 Pacific opened the week that `at` is in."""
    day = datetime.fromtimestamp(at, PACIFIC).date()
    return day - timedelta(days=(day.weekday() + 1) % 7)


def _midnight(day: date) -> int:
    return int(datetime(day.year, day.month, day.day, tzinfo=PACIFIC).timestamp())


class StockService:
    """Owned by the bot. Reads work whether or not the clock is running; trades need
    background jobs on and prices that are current."""

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        discord_time: Callable[[], Awaitable[float]] = discord_time,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._sleep = sleep
        self._rng = rng if rng is not None else random.Random()
        self._discord_time = discord_time
        self._recorders: list[Recorder] = []
        self._listeners: list[Listener] = []
        self._task: asyncio.Task[None] | None = None
        self._listening: set[asyncio.Task[None]] = set()
        self._ticking = False
        self._clock_behind = False

    @property
    def _db(self) -> Database:
        return self._bot.db  # type: ignore[no-any-return]

    # Lifecycle

    async def start(self) -> None:
        """Open the market if it never was, then, with background jobs on, run its clock."""
        self.seed()
        if not self._bot.config.background_jobs or self._task is not None:
            return
        self._ticking = True
        self._task = supervise("stocks", self._run)

    async def close(self) -> None:
        self._ticking = False
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None
        for task in list(self._listening):
            task.cancel()
        await asyncio.gather(*self._listening, return_exceptions=True)

    async def _run(self) -> None:
        while True:
            try:
                if self._hours_behind() > MAX_UNCHECKED_H and not await self._clock_confirmed():
                    await self._sleep(CLOCK_RETRY_S)
                    continue
                # No await since the check, so the clock that was checked is the one used.
                self.tick()
            except Exception:
                log.exception("stocks: a tick failed")
            now = self._clock()
            next_hour = (int(now) // 3600 + 1) * 3600
            await self._sleep(min(next_hour - now + 0.5, MAX_SLEEP_S))

    def _hours_behind(self) -> int:
        """Hours due and not stepped; 0 before the market opens or with the clock behind."""
        last = self.current_tick
        return max(0, int(self._clock()) // 3600 - last) if last else 0

    async def _clock_confirmed(self) -> bool:
        """Whether Discord's clock agrees with ours to within an hour."""
        try:
            ahead = await seconds_ahead(self._clock, self._discord_time, CLOCK_CHECK_TIMEOUT_S)
        except Exception as error:
            log.warning("stocks: can't check the time with Discord, not stepping: %r", error)
            return False
        if abs(ahead) > CLOCK_TOLERANCE_S:
            log.warning("stocks: the clock is %+.0f s from Discord's, not stepping", ahead)
            return False
        return True

    def add_recorder(self, recorder: Recorder) -> None:
        """Call `recorder(tick)` inside every tick's transaction, after all its writes.

        What it writes is committed with the tick. It must not be async or open its own
        transaction. If it raises, only its own writes are undone and the error is logged.
        """
        self._recorders.append(recorder)

    def _record(self, tick: Tick) -> None:
        for recorder in self._recorders:
            try:
                with self._db.savepoint():
                    recorder(tick)
            except Exception:
                log.exception("stocks: a tick recorder failed")

    def subscribe(self, listener: Listener) -> None:
        """Call `listener(tick)` after every finished tick, once it is committed.

        It is called at once, so it can record what it needs before anything else runs;
        if it returns an awaitable, that is run as a task. A failure is logged and
        affects nothing else.
        """
        self._listeners.append(listener)

    def _publish(self, tick: Tick) -> None:
        for listener in self._listeners:
            try:
                result = listener(tick)
                if inspect.isawaitable(result):
                    task = asyncio.ensure_future(result)
                    self._listening.add(task)
                    task.add_done_callback(self._listener_done)
            except Exception:
                log.exception("stocks: a tick listener failed")

    def _listener_done(self, task: asyncio.Task[None]) -> None:
        self._listening.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("stocks: a tick listener failed", exc_info=task.exception())

    # Seeding and ticks

    def seed(self) -> bool:
        """List the 20 opening stocks, once ever. False if the market is open already."""
        db = self._db
        if db.get_setting(LAST_HOUR_KEY) is not None:
            return False
        now = int(self._clock())
        hour = now // 3600
        with db.transaction():
            for slot, (listing, name) in enumerate(stocknames.OPENING):
                self._list_stock(slot, listing, name, hour, now)
            db.replace_stock_pending([("shock", None, None, market.next_shock(hour, self._rng))])
            db.set_setting(LAST_HOUR_KEY, str(hour))
            db.set_setting(OWN_MARKET_HOUR_KEY, str(hour))
            db.set_setting(OPENED_KEY, str(now))
            db.set_setting(WEEK_KEY, week_of(now).isoformat())
        log.info("stocks: the market is open with %d stocks", SLOTS)
        return True

    def _list_stock(self, slot: int, listing: str, name: str, hour: int, listed_at: int) -> int:
        """Store a new stock at the start price. `listing` is its kind, or `mystery`."""
        rng = self._rng
        mystery = listing == MYSTERY
        kind = rng.choices(market.KINDS, MYSTERY_ODDS)[0] if mystery else listing
        stock = market.new_stock(0, kind, mystery, rng)
        buyout_at = listed_at + rng.randint(*MYSTERY_BUYOUT_S) if mystery else None
        stock_id = self._db.add_stock(
            name=name,
            kind=kind,
            mystery=mystery,
            slot=slot,
            price=stock.price,
            state=json.dumps(stock.state),
            listed_at=listed_at,
            buyout_at=buyout_at,
        )
        self._db.add_stock_price(stock_id, hour, stock.price)
        return stock_id

    def _pick_name(self, listing: str, live: set[str]) -> str:
        """A name from the listing's list: at random among the least used, never a live one."""
        names = {
            "stable": stocknames.STABLE,
            "tech": stocknames.TECH,
            "meme": stocknames.MEME,
            MYSTERY: stocknames.MYSTERY,
        }[listing]
        uses = self._db.stock_name_uses()
        free = [n for n in names if n not in live]
        fewest = min(uses.get(n, 0) for n in free)
        return self._rng.choice([n for n in free if uses.get(n, 0) == fewest])

    @property
    def current_tick(self) -> int:
        """The hour of the current prices (unix seconds // 3600); 0 before the market opens."""
        return int(self._db.get_setting(LAST_HOUR_KEY) or 0)

    def tick(self) -> Tick | None:
        """Step every hour due since the last one, in order, and tell the listeners.

        None if nothing is due. At most the newest 30 days are stepped. A clock behind
        the last tick does nothing. This trusts the clock: the tick loop and the trades
        check how far it has moved before calling it.
        """
        last = self.current_tick
        current = int(self._clock()) // 3600
        if not last:
            return None
        if current < last:
            if not self._clock_behind:
                log.warning("stocks: the clock is %d hour(s) behind the last tick", last - current)
                self._clock_behind = True
            return None
        self._clock_behind = False
        if current == last:
            return None
        first = max(last + 1, current - MAX_CATCH_UP_H + 1)
        events: list[market.Event] = []
        db = self._db
        with db.transaction():
            live = {
                r["id"]: market.Live(
                    r["id"], r["kind"], bool(r["mystery"]), r["price"], json.loads(r["state"])
                )
                for r in db.live_stock_rows()
            }
            pending = self._load_pending()
            for hour in range(first, current + 1):
                events += self._step_hour(live, pending, hour)
            for stock in live.values():
                db.save_stock(stock.id, stock.price, json.dumps(stock.state))
            db.replace_stock_pending(
                [("shock", None, None, pending.next_shock)]
                + [("rumor", r.stock_id, r.good, r.due) for r in pending.rumors]
            )
            db.set_setting(LAST_HOUR_KEY, str(current))
            db.set_setting(OWN_MARKET_HOUR_KEY, str(current))
            tick = Tick(current, current - first + 1, tuple(events))
            self._record(tick)
        self._publish(tick)
        return tick

    def _load_pending(self) -> market.Pending:
        pending = market.Pending(0)
        for row in self._db.stock_pending():
            if row["kind"] == "shock":
                pending.next_shock = row["due_hour"]
            else:
                pending.rumors.append(
                    market.Rumor(row["stock_id"], bool(row["good"]), row["due_hour"])
                )
        return pending

    def _step_hour(
        self, live: dict[int, market.Live], pending: market.Pending, hour: int
    ) -> list[market.Event]:
        """One hour inside the tick's transaction: buyouts, prices, deaths, arrivals."""
        at = hour * 3600
        events = self._buy_out(live, hour)
        moved = market.advance_hour(list(live.values()), pending, hour, self._rng)
        events += moved
        for event in moved:
            if event.kind == "death":
                assert event.stock_id is not None
                self._wipe_out(event.stock_id, at)
                del live[event.stock_id]
        events += self._arrivals(live, hour)
        for stock in live.values():
            self._db.add_stock_price(stock.id, hour, stock.price)
        self._store_week(live, at)
        return events

    def _wipe_out(self, stock_id: int, at: int) -> None:
        db = self._db
        for user_id, shares in db.stock_holders(stock_id):
            # A second before the hour: a tick's trades belong to the time it covers,
            # which keeps them inside the week whose closing values no longer hold them.
            db.add_stock_trade(
                user_id=user_id, stock_id=stock_id, kind="wipeout",
                bamboo=0, shares=shares, price=0.0, at=at - 1,
            )
            db.delete_stock_holding(user_id, stock_id)
        db.end_stock(stock_id, 0.0, at, "died")

    def _buy_out(self, live: dict[int, market.Live], hour: int) -> list[market.Event]:
        """Pay out every mystery stock whose time has come, at the price last shown."""
        db = self._db
        at = hour * 3600
        events = []
        for stock_id, stock in list(live.items()):
            row = db.stock_row(stock_id)
            assert row is not None
            if row["buyout_at"] is None or row["buyout_at"] > at:
                continue
            for user_id, shares in db.stock_holders(stock_id):
                paid = worth_of(shares, stock.price)
                if paid:
                    db.bamboo_change(user_id, paid, "stock buyout", at)
                db.add_stock_trade(
                    user_id=user_id, stock_id=stock_id, kind="buyout",
                    bamboo=paid, shares=shares, price=stock.price, at=at - 1,
                )
                db.delete_stock_holding(user_id, stock_id)
            db.end_stock(stock_id, stock.price, at, "bought")
            del live[stock_id]
            events.append(market.Event("buyout", hour, stock_id))
        return events

    def _arrivals(self, live: dict[int, market.Live], hour: int) -> list[market.Event]:
        if len(live) == SLOTS:
            return []
        db = self._db
        at = hour * 3600
        events = []
        for row in db.last_stock_rows():
            if row["ended_at"] is None or at < arrival_time(row["ended_at"]):
                continue
            listing = MYSTERY if row["mystery"] else row["kind"]
            names = {r["name"] for r in db.live_stock_rows()}
            stock_id = self._list_stock(
                row["slot"], listing, self._pick_name(listing, names), hour, at
            )
            new = db.stock_row(stock_id)
            assert new is not None
            live[stock_id] = market.Live(
                stock_id, new["kind"], bool(new["mystery"]), new["price"], json.loads(new["state"])
            )
            events.append(market.Event("arrival", hour, stock_id))
        return events

    def _store_week(self, live: dict[int, market.Live], at: int) -> None:
        """At the first tick of a Pacific week, store what everyone's stocks are worth."""
        week = week_of(at).isoformat()
        db = self._db
        if week <= (db.get_setting(WEEK_KEY) or ""):
            return
        values: dict[int, int] = {}
        for row in db.stock_holdings():
            price = live[row["stock_id"]].price
            values[row["user_id"]] = values.get(row["user_id"], 0) + worth_of(row["shares"], price)
        for user_id, value in values.items():
            db.set_stock_week_value(week, user_id, value)
        db.set_stock_week_value(week, WEEK_MARKER, 0)
        db.set_setting(WEEK_KEY, week)

    # Reading

    def history(self, stock_id: int, hours: int | None = None) -> list[tuple[int, float]]:
        """(hour, price) of a stock, oldest first: the last `hours`, or since its listing."""
        since = 0 if hours is None else self.current_tick - hours
        return self._db.stock_prices(stock_id, since)

    def _view(self, row: Any) -> StockView:
        price = row["price"]
        change = 0.0
        if row["end_kind"] is None:
            then = self._db.stock_price_since(row["id"], self.current_tick - 24)
            if then:
                change = price / then - 1
        elif row["end_kind"] == "died":
            change = -1.0
        return StockView(
            id=row["id"],
            name=row["name"],
            kind=MYSTERY if row["mystery"] else row["kind"],
            slot=row["slot"],
            price=price,
            change_24h=change,
            listed_at=row["listed_at"],
            ended=row["end_kind"],
        )

    def live_stocks(self) -> list[StockView]:
        """The stocks on the market, in slot order: stable, tech, meme, mystery."""
        return [self._view(r) for r in self._db.live_stock_rows()]

    def stock(self, stock_id: int) -> StockView | None:
        """One stock, listed or gone."""
        row = self._db.stock_row(stock_id)
        return self._view(row) if row is not None else None

    def holdings(self, user_id: int) -> list[Holding]:
        """What a member owns, in slot order. Only ever to be shown to that member."""
        out = []
        for row in self._db.stock_holdings(user_id):
            stock = self.stock(row["stock_id"])
            assert stock is not None
            worth = worth_of(row["shares"], row["price"])
            out.append(Holding(stock, row["shares"], row["put_in"], worth))
        return out

    def holdings_value(self, user_id: int) -> int:
        return sum(worth_of(r["shares"], r["price"]) for r in self._db.stock_holdings(user_id))

    def valuation(self, user_id: int) -> int:
        """Bamboo, what is still on the blackjack table and what the member's stocks are
        worth now."""
        held = self._db.blackjack_stake(user_id)
        on_table = held[0] if held else 0
        return self._db.bamboo_balance(user_id) + on_table + self.holdings_value(user_id)

    def valuations(self) -> dict[int, int]:
        """Everyone's valuation, counting bamboo that is still on the blackjack table;
        members with neither bamboo nor stocks may be absent."""
        totals = dict(self._db.all_bamboo_balances())
        for user_id, stake in self._db.blackjack_stakes():
            totals[user_id] = totals.get(user_id, 0) + stake
        for row in self._db.stock_holdings():
            worth = worth_of(row["shares"], row["price"])
            totals[row["user_id"]] = totals.get(row["user_id"], 0) + worth
        return totals

    def week_profits(self, sunday: date) -> list[tuple[int, int]]:
        """(user_id, profit) through stocks for the week that ended at 00:00 Pacific on
        `sunday`, best first: value at the end - value at the start - bought + received.

        Empty if either end of the week was not recorded, for example before it is over.
        """
        start_day = sunday - timedelta(days=7)
        start, end = _midnight(start_day), _midnight(sunday)
        ends = self._db.stock_week_values(sunday.isoformat())
        if ends.pop(WEEK_MARKER, None) is None:
            return []
        starts = self._db.stock_week_values(start_day.isoformat())
        opened = int(self._db.get_setting(OPENED_KEY) or 0)
        # In the week the market opened, nobody held anything at its start.
        if starts.pop(WEEK_MARKER, None) is None and opened < start:
            return []
        flows = self._db.stock_cash_flows(start, end)
        profits = [
            (u, ends.get(u, 0) - starts.get(u, 0) + flows.get(u, 0))
            for u in ends.keys() | starts.keys() | flows.keys()
        ]
        return sorted(profits, key=lambda p: (-p[1], p[0]))

    # Trading

    def _catch_up(self) -> bool:
        """Step a short gap if the clock is running. False if prices are not current, or
        with background jobs off."""
        # A dev session on a copy of the database: its trades would vanish with the copy.
        if not self._bot.config.background_jobs:
            return False
        behind = self._hours_behind()
        if not behind:
            return True
        # A trade just after the hour must not use the old price, nor land in a week
        # whose opening values have not been stored yet. Before `start`, nothing is
        # stepped: recorders and listeners may not be registered.
        if not self._ticking or behind > MAX_UNCHECKED_H:
            return False
        self.tick()
        return True

    @staticmethod
    def _not_ready(trade: Trade) -> Trade:
        return replace(trade, status=NOT_READY, gain=0, fee=0, shares=0.0)

    def _trade_time(self) -> int:
        # With the clock behind, a trade must not land before the prices it used.
        return max(int(self._clock()), self.current_tick * 3600)

    def quote_buy(self, user_id: int, stock_id: int, amount: int) -> Trade:
        """What buying `amount` bamboo of a stock would do now. Changes nothing."""
        ready = self._catch_up()
        quote = self._evaluate_buy(user_id, stock_id, amount)
        return quote if ready else self._not_ready(quote)

    def quote_sell(self, user_id: int, stock_id: int, amount: int | None) -> Trade:
        """What selling `amount` bamboo's worth (None: all of it) would do now."""
        ready = self._catch_up()
        quote = self._evaluate_sell(user_id, stock_id, amount)
        return quote if ready else self._not_ready(quote)

    def _position(self, user_id: int, stock_id: int) -> tuple[Trade, float]:
        """A blank `OK` trade carrying the member's position, and the shares they hold."""
        row = self._db.stock_row(stock_id)
        cash = self._db.bamboo_balance(user_id)
        stock = self._view(row) if row is not None else None
        if stock is None or stock.ended is not None:
            return Trade(GONE, self.current_tick, stock, cash=cash), 0.0
        shares, put_in = self._db.stock_holding(user_id, stock_id) or (0.0, 0)
        worth = worth_of(shares, stock.price)
        return Trade(OK, self.current_tick, stock, cash=cash, put_in=put_in, worth=worth), shares

    def _evaluate_buy(self, user_id: int, stock_id: int, amount: int) -> Trade:
        if type(amount) is not int:
            raise TypeError("a bamboo amount must be an int")
        base, _ = self._position(user_id, stock_id)
        if not base.ok:
            return replace(base, amount=amount)
        status = OK
        if amount < MIN_BUY:
            status = TOO_SMALL
        elif amount > base.cash:
            status = NOT_ENOUGH
        elif base.put_in + amount > MAX_PUT_IN:
            status = OVER_LIMIT
        assert base.stock is not None
        shares = amount / base.stock.price if status == OK else 0.0
        return replace(base, status=status, amount=amount, shares=shares)

    def _evaluate_sell(self, user_id: int, stock_id: int, amount: int | None) -> Trade:
        if amount is not None and type(amount) is not int:
            raise TypeError("a bamboo amount must be an int")
        base, held = self._position(user_id, stock_id)
        if not base.ok:
            return replace(base, amount=amount or 0)
        if not held:
            return replace(base, status=NOT_OWNED, amount=amount or 0)
        if amount is not None and amount < 1:
            return replace(base, status=TOO_SMALL, amount=amount)
        if amount is not None and amount > base.worth:
            return replace(base, status=OVER_WORTH, amount=amount)
        assert base.stock is not None
        if amount is None or amount == base.worth:
            amount, shares = base.worth, held
        else:
            shares = min(held, amount / base.stock.price)
        # Rounded down, so a part sold at the price it was bought at never shows a gain.
        gain = max(0, math.floor(amount - base.put_in * shares / held + 1e-6))
        return replace(base, amount=amount, gain=gain, fee=sell_fee(gain), shares=shares)

    def _confirmable(self, quote: Trade, tick: int) -> Trade:
        if quote.status != GONE and tick != quote.tick:
            return replace(quote, status=PRICE_CHANGED)
        return quote

    def buy(self, user_id: int, stock_id: int, amount: int, *, tick: int, nonce: str) -> Trade:
        """Buy `amount` bamboo of a stock at the price quoted at `tick`.

        `nonce` names the click: one that has traded already changes nothing.
        """
        ready = self._catch_up()
        if self._db.has_stock_nonce(nonce):
            return replace(self._position(user_id, stock_id)[0], status=DUPLICATE)
        trade = self._confirmable(self._evaluate_buy(user_id, stock_id, amount), tick)
        if not ready:
            return self._not_ready(trade)
        if not trade.ok:
            return trade
        assert trade.stock is not None
        db = self._db
        now = self._trade_time()
        with db.transaction():
            cash = db.bamboo_change(user_id, -amount, "stock buy", now)
            assert cash is not None
            held = db.stock_holding(user_id, stock_id) or (0.0, 0)
            shares = held[0] + trade.shares
            db.set_stock_holding(user_id, stock_id, shares, held[1] + amount)
            db.add_stock_trade(
                user_id=user_id, stock_id=stock_id, kind="buy", bamboo=amount,
                shares=trade.shares, price=trade.stock.price, at=now, nonce=nonce,
            )
        return replace(
            trade, cash=cash, put_in=held[1] + amount,
            worth=worth_of(shares, trade.stock.price),
        )

    def sell(
        self, user_id: int, stock_id: int, amount: int | None, *, tick: int, nonce: str
    ) -> Trade:
        """Sell `amount` bamboo's worth of a stock (None: all of it) at the price quoted
        at `tick`, paying the fee on any gain out of it. `nonce` as for `buy`."""
        ready = self._catch_up()
        if self._db.has_stock_nonce(nonce):
            return replace(self._position(user_id, stock_id)[0], status=DUPLICATE)
        trade = self._confirmable(self._evaluate_sell(user_id, stock_id, amount), tick)
        if not ready:
            return self._not_ready(trade)
        if not trade.ok:
            return trade
        assert trade.stock is not None
        db = self._db
        now = self._trade_time()
        with db.transaction():
            held = db.stock_holding(user_id, stock_id)
            assert held is not None
            left = held[0] - trade.shares
            cash = db.bamboo_balance(user_id)
            if trade.received:
                new = db.bamboo_change(user_id, trade.received, "stock sell", now)
                assert new is not None
                cash = new
            if left > 0:
                # Rounded up, so partial sales can never free more room under the limit
                # than the part sold.
                put_in = math.ceil(held[1] * left / held[0] - 1e-6)
                db.set_stock_holding(user_id, stock_id, left, put_in)
            else:
                put_in = 0
                db.delete_stock_holding(user_id, stock_id)
            db.add_stock_trade(
                user_id=user_id, stock_id=stock_id, kind="sell", bamboo=trade.received,
                shares=trade.shares, price=trade.stock.price, at=now, nonce=nonce,
            )
        return replace(
            trade, cash=cash, put_in=put_in, worth=worth_of(max(left, 0), trade.stock.price)
        )
