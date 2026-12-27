"""The stock market's price engine: pure functions over in-memory stocks.

Time moves in whole hours. `advance_hour` steps every stock, resolves rumors and
whole-market shocks that are due, settles deaths and starts new rumors, and returns what
happened as `Event`s. It touches no database and no clock, and draws every number from the
`random.Random` it is given. The settings come from the simulations in `docs/stock-sim/`.
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

STABLE, TECH, MEME = "stable", "tech", "meme"
KINDS = (STABLE, TECH, MEME)
START_PRICE = 100.0
H = 24

# Stable: a slowly climbing line, with noise that is pulled back to it.
STABLE_CLIMB = 0.0010
STABLE_VOL = 0.009
STABLE_PULL = 0.30

# Tech: good and bad spells, and a rare crash. The spells are deliberately close together:
# further apart, buying what rose and selling what fell beats the fee (free money).
TECH_UP = 0.0062
TECH_DOWN = -0.0013
TECH_VOL = 0.034
TECH_CRASHES_PER_DAY = 1 / 330
TECH_CRASH_KILLS = 0.10
TECH_CRASH_KEEPS = (0.3, 0.6)
TECH_BOOM_DAYS, TECH_BUST_DAYS = 30, 14
TECH_DEAD_BELOW = 5.0

# Meme: drifts down, pumps now and then, and every pump ends in a crash.
MEME_PUMP_CLIMB = 0.020
MEME_PUMP_VOL = 0.03
MEME_PUMP_ENDS = 0.034
MEME_CRASH_KILLS = 0.45
MEME_CRASH_KEEPS = (0.05, 0.10)
MEME_FIRST_WAIT_DAYS, MEME_WAIT_DAYS = 3, 30
MEME_VOL = 0.10
MEME_DRIFT = -0.05
MEME_DEAD_BELOW = 0.5

SHOCK_MIN_GAP_H = 10 * H
SHOCK_EXTRA_MEAN_H = 20 * H
SHOCK_TECH_DOWN = (0.05, 0.15)
SHOCK_TECH_UP = (0.05, 0.10)
SHOCK_MEME_UP = (0.10, 0.20)
SHOCK_STABLE_UP = 0.01
SHOCK_MYSTERY_UP = 0.03

# Rumors start as the daily paper is written, so a printed one is always still open.
RUMOR_HOUR = 16
RUMOR_TIMEZONE = ZoneInfo("America/Los_Angeles")
RUMOR_CHANCE = 1 / 2
RUMOR_DELAY_H = (6, 24)
RUMOR_TRUE, RUMOR_NOTHING = 0.35, 0.30
RUMOR_SIZE = (0.08, 0.20)
RUMOR_MEME_SIZE = (0.20, 0.50)


@dataclass
class Live:
    """A live stock as the engine sees it. `kind` is the true kind, also for a mystery."""

    id: int
    kind: str
    mystery: bool
    price: float
    state: dict[str, Any]


@dataclass(frozen=True)
class Rumor:
    """A rumor waiting to be resolved. `good` is what it claims, not what will happen."""

    stock_id: int
    good: bool
    due: int


@dataclass
class Pending:
    """What is waiting to happen: the hour of the next shock and the open rumors."""

    next_shock: int
    rumors: list[Rumor] = field(default_factory=list)


@dataclass(frozen=True)
class Event:
    """Something that happened in one hour.

    `kind` is one of `crash`, `death`, `buyout`, `arrival`, `rumor`, `rumor_result` and
    `shock`. `good` is the claim of a `rumor` or `rumor_result`, or whether a `shock` went
    up. `outcome` is `true`, `nothing` or `opposite` on a `rumor_result`. `change` is the
    signed fraction the event moved the price by (for a `shock`, the tech move).
    """

    kind: str
    hour: int
    stock_id: int | None = None
    good: bool | None = None
    outcome: str | None = None
    change: float | None = None


def _is_rumor_hour(hour: int) -> bool:
    return datetime.fromtimestamp(hour * 3600, RUMOR_TIMEZONE).hour == RUMOR_HOUR


def price_text(price: float) -> str:
    """A price as people read it: one decimal under 10, whole bamboo from there."""
    if price < 10:
        text = f"{price:.1f}"
        return "10" if text == "10.0" else text
    return f"{math.floor(price + 0.5):,}"


def new_stock(stock_id: int, kind: str, mystery: bool, rng: random.Random) -> Live:
    """A stock as it is listed, at `START_PRICE`."""
    if kind == STABLE:
        state: dict[str, Any] = {"t": 0.0, "x": 0.0}
    elif kind == TECH:
        state = {"boom": rng.random() < 0.65}
    elif kind == MEME:
        state = {"pump": False, "wait": MEME_FIRST_WAIT_DAYS}
    else:
        raise ValueError(f"unknown stock kind {kind!r}")
    return Live(stock_id, kind, mystery, START_PRICE, state)


def next_shock(hour: int, rng: random.Random) -> int:
    """The hour of the next shock after one at `hour`: never within 10 days, 30 on average."""
    return hour + SHOCK_MIN_GAP_H + int(rng.expovariate(1 / SHOCK_EXTRA_MEAN_H))


def _step(stock: Live, rng: random.Random) -> float | None:
    """Move one stock on by an hour. Returns the signed fraction of a crash, if one hit."""
    state = stock.state
    if stock.kind == STABLE:
        state["t"] += STABLE_CLIMB / H
        state["x"] += -STABLE_PULL / H * state["x"] + rng.gauss(0, STABLE_VOL / H**0.5)
        stock.price = START_PRICE * math.exp(state["t"] + state["x"])
        return None
    crash = None
    price = stock.price
    if stock.kind == TECH:
        spell = TECH_BOOM_DAYS if state["boom"] else TECH_BUST_DAYS
        if rng.random() < 1 / (spell * H):
            state["boom"] = not state["boom"]
        drift = TECH_UP if state["boom"] else TECH_DOWN
        price *= math.exp(rng.gauss((drift - TECH_VOL**2 / 2) / H, TECH_VOL / H**0.5))
        if rng.random() < TECH_CRASHES_PER_DAY / H:
            keeps = 0.0 if rng.random() < TECH_CRASH_KILLS else rng.uniform(*TECH_CRASH_KEEPS)
            price *= keeps
            crash = keeps - 1
    elif state["pump"]:
        if rng.random() < MEME_PUMP_ENDS:
            state["pump"] = False
            state["wait"] = MEME_WAIT_DAYS
            keeps = 0.0 if rng.random() < MEME_CRASH_KILLS else rng.uniform(*MEME_CRASH_KEEPS)
            price *= keeps
            crash = keeps - 1
        else:
            price *= math.exp(rng.gauss(MEME_PUMP_CLIMB - MEME_PUMP_VOL**2 / 2, MEME_PUMP_VOL))
    else:
        price *= math.exp(rng.gauss((MEME_DRIFT - MEME_VOL**2 / 2) / H, MEME_VOL / H**0.5))
        if rng.random() < 1 / (state["wait"] * H):
            state["pump"] = True
    stock.price = price
    return crash


def _is_dead(stock: Live) -> bool:
    if stock.kind == TECH:
        return stock.price < TECH_DEAD_BELOW
    if stock.kind == MEME:
        return stock.price < MEME_DEAD_BELOW
    return False


def _move(stock: Live, change: float) -> None:
    """Move a price by the signed fraction `change`, outside the hourly step."""
    stock.price *= 1 + change
    if stock.kind == STABLE:
        # A listed stable stock's jump wears off like any other noise. A mystery's must
        # last, or watching it wear off would give the kind away.
        stock.state["t" if stock.mystery else "x"] += math.log1p(change)


def _shock(stocks: list[Live], hour: int, rng: random.Random) -> Event:
    good = rng.random() < 0.5
    if not good:
        tech = -rng.uniform(*SHOCK_TECH_DOWN)
        for stock in stocks:
            if stock.kind == TECH and not stock.mystery:
                _move(stock, tech)
        return Event("shock", hour, good=False, change=tech)
    moves = {
        STABLE: SHOCK_STABLE_UP,
        TECH: rng.uniform(*SHOCK_TECH_UP),
        MEME: rng.uniform(*SHOCK_MEME_UP),
    }
    for stock in stocks:
        _move(stock, SHOCK_MYSTERY_UP if stock.mystery else moves[stock.kind])
    return Event("shock", hour, good=True, change=moves[TECH])


def _resolve(stock: Live, rumor: Rumor, hour: int, rng: random.Random) -> Event:
    size = RUMOR_MEME_SIZE if stock.kind == MEME and not stock.mystery else RUMOR_SIZE
    draw = rng.random()
    change = 0.0
    if draw < RUMOR_TRUE:
        outcome = "true"
    elif draw < RUMOR_TRUE + RUMOR_NOTHING:
        outcome = "nothing"
    else:
        outcome = "opposite"
    if outcome != "nothing":
        up = rumor.good if outcome == "true" else not rumor.good
        # The same size both ways, so following or fading a rumor averages nothing.
        change = rng.uniform(*size) * (1 if up else -1)
        _move(stock, change)
    return Event(
        "rumor_result", hour, stock.id, good=rumor.good, outcome=outcome, change=change
    )


def advance_hour(
    stocks: list[Live], pending: Pending, hour: int, rng: random.Random
) -> list[Event]:
    """Take the market through `hour`, changing `stocks` and `pending` in place.

    `stocks` are the live ones. One that dies is left in the list with a price of 0 and
    gets a `death` event. A `crash` event is only given for a stock that survived it and
    is not a mystery, so that it can't give a kind away.
    """
    events: list[Event] = []
    crashes: dict[int, float] = {}
    for stock in stocks:
        crash = _step(stock, rng)
        if _is_dead(stock):
            stock.price = 0.0
        elif crash is not None and not stock.mystery:
            crashes[stock.id] = crash
    alive = {s.id: s for s in stocks if s.price > 0}
    events += [Event("crash", hour, i, change=c) for i, c in crashes.items() if i in alive]

    waiting: list[Rumor] = []
    for rumor in pending.rumors:
        if rumor.stock_id not in alive:
            continue
        if rumor.due > hour:
            waiting.append(rumor)
        else:
            events.append(_resolve(alive[rumor.stock_id], rumor, hour, rng))
    pending.rumors = waiting

    if pending.next_shock <= hour:
        events.append(_shock(stocks, hour, rng))
        pending.next_shock = next_shock(hour, rng)

    for stock in stocks:
        if stock.id in alive and _is_dead(stock):
            stock.price = 0.0
    events += [Event("death", hour, s.id) for s in stocks if s.price <= 0]
    living = {s.id for s in stocks if s.price > 0}
    pending.rumors = [r for r in pending.rumors if r.stock_id in living]

    if _is_rumor_hour(hour) and rng.random() < RUMOR_CHANCE:
        taken = {r.stock_id for r in pending.rumors}
        targets = [
            s for s in stocks
            if s.price > 0 and s.id not in taken and (s.mystery or s.kind != STABLE)
        ]
        if targets:
            stock = rng.choice(targets)
            rumor = Rumor(stock.id, rng.random() < 0.5, hour + rng.randint(*RUMOR_DELAY_H))
            pending.rumors.append(rumor)
            events.append(Event("rumor", hour, stock.id, good=rumor.good))
    return events
