"""The stock market's price engine: pure functions over in-memory stocks.

Time moves in whole hours. `advance_hour` steps every stock, resolves rumors and
whole-market shocks that are due, settles deaths and starts new rumors, and returns what
happened as `Event`s. It touches no database and no clock, and draws every number from the
`random.Random` it is given. The price settings were fitted to real stocks; `docs/stock-sim/`
measures them.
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

# Price settings, per day and stepped hourly (SPEC.md 37.2). A real month is a server week.
VOL = {STABLE: 0.0208, TECH: 0.046, MEME: 0.073}
"""Mean daily volatility over the stocks of a kind."""
VOL_SPREAD = {STABLE: 0.34, TECH: 0.54, MEME: 0.21}
"""Sigma of log volatility between stocks of a kind."""
# Fitted with shocks and rumors on, which add growth of their own.
DRIFT = {STABLE: 0.0006, TECH: 0.0017, MEME: -0.008}
JUMPS_PER_DAY = {STABLE: 0.10, TECH: 0.10, MEME: 0.01}
JUMP_SIZE = {STABLE: 0.02, TECH: 0.084, MEME: 0.30}
"""Sigma of a news jump's log move."""
DEAD_BELOW = {TECH: 5.0, MEME: 2.0}

# A meme's phases: quiet, then now and then a surge, a crash and a fade.
QUIET, SURGE, FADE = "quiet", "surge", "fade"
MEME_SURGE_CHANCE = 0.0125
# No bigger than the crash risk pays for, or chasing a surge would be free money.
MEME_SURGE_DRIFT = 0.115
MEME_CRASH_CHANCE = 0.18
MEME_CRASH_KEEPS = (0.25, 0.55)
MEME_FADE_DRIFT = -0.03
MEME_FADE_ENDS = 0.15
MEME_HOT_VOL = 2.0
"""How many times as wild a meme is while surging or fading."""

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


def _new_state(kind: str, rng: random.Random) -> dict[str, Any]:
    spread = VOL_SPREAD[kind]
    state: dict[str, Any] = {"vol": VOL[kind] * math.exp(rng.gauss(0, spread) - spread**2 / 2)}
    if kind == MEME:
        state["phase"] = QUIET
    return state


def new_stock(stock_id: int, kind: str, mystery: bool, rng: random.Random) -> Live:
    """A stock as it is listed, at `START_PRICE`."""
    if kind not in KINDS:
        raise ValueError(f"unknown stock kind {kind!r}")
    return Live(stock_id, kind, mystery, START_PRICE, _new_state(kind, rng))


def next_shock(hour: int, rng: random.Random) -> int:
    """The hour of the next shock after one at `hour`: never within 10 days, 30 on average."""
    return hour + SHOCK_MIN_GAP_H + int(rng.expovariate(1 / SHOCK_EXTRA_MEAN_H))


def _turn_meme(state: dict[str, Any], rng: random.Random) -> float | None:
    """Maybe move a meme on to its next phase. Returns the signed fraction of a crash."""
    phase, draw = state["phase"], rng.random()
    if phase == QUIET and draw < MEME_SURGE_CHANCE / H:
        state["phase"] = SURGE
    elif phase == SURGE and draw < MEME_CRASH_CHANCE / H:
        state["phase"] = FADE
        return rng.uniform(*MEME_CRASH_KEEPS) - 1
    elif phase == FADE and draw < MEME_FADE_ENDS / H:
        state["phase"] = QUIET
    return None


def _step(stock: Live, rng: random.Random) -> float | None:
    """Move one stock on by an hour. Returns the signed fraction of a crash, if one hit."""
    state, kind = stock.state, stock.kind
    if "vol" not in state:
        # Saved under the old price rules: the price stays, only the movement is new.
        state.clear()
        state.update(_new_state(kind, rng))
    vol, drift = state["vol"], DRIFT[kind]
    phase = state.get("phase", QUIET)
    if phase != QUIET:
        vol *= MEME_HOT_VOL
        drift += MEME_SURGE_DRIFT if phase == SURGE else MEME_FADE_DRIFT
    jumps, size = JUMPS_PER_DAY[kind], JUMP_SIZE[kind]
    # Taken off so that `drift` stays the average growth, however wild the stock.
    drift -= vol**2 / 2 + jumps * math.expm1(size**2 / 2)
    move = rng.gauss(drift / H, vol / H**0.5)
    if rng.random() < jumps / H:
        move += rng.gauss(0, size)
    crash = _turn_meme(state, rng) if kind == MEME else None
    if crash is not None:
        move += math.log1p(crash)
    stock.price *= math.exp(move)
    return crash


def _is_dead(stock: Live) -> bool:
    return stock.price < DEAD_BELOW.get(stock.kind, 0.0)


def _move(stock: Live, change: float) -> None:
    """Move a price by the signed fraction `change`, outside the hourly step."""
    stock.price *= 1 + change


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
