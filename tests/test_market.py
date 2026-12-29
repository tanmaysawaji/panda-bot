"""market.py: the price engine, its shocks and rumors, and the agreed numbers."""

from __future__ import annotations

import importlib.util
import math
import random
import statistics as st
from datetime import datetime
from zoneinfo import ZoneInfo
from pathlib import Path

import pytest

from panda import market
from panda.market import MEME, STABLE, TECH, Live, Pending, Rumor

NEVER = 10**9


class Rigged(random.Random):
    """A generator whose `random()` gives the queued values first."""

    def __init__(self, *values: float) -> None:
        super().__init__(1)
        self.values = list(values)

    def random(self) -> float:
        return self.values.pop(0) if self.values else super().random()


def stock(stock_id: int, kind: str, mystery: bool = False, price: float = 100.0) -> Live:
    made = market.new_stock(stock_id, kind, mystery, random.Random(stock_id))
    made.price = price
    return made


def one_of_each() -> list[Live]:
    return [
        stock(1, STABLE), stock(2, TECH), stock(3, MEME),
        stock(4, STABLE, True), stock(5, TECH, True), stock(6, MEME, True),
    ]


class Calm(random.Random):
    """No noise: `gauss()` gives its mean plus `z` sigmas, and `random()` gives `draw`."""

    def __init__(self, draw: float = 0.999, z: float = 0.0) -> None:
        super().__init__(1)
        self.draw, self.z = draw, z
        self.sigmas: list[float] = []

    def gauss(self, mu: float = 0.0, sigma: float = 1.0) -> float:
        self.sigmas.append(sigma)
        return mu + self.z * sigma

    def random(self) -> float:
        return self.draw


@pytest.fixture
def still(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prices move only through shocks and rumors."""
    monkeypatch.setattr(market, "_step", lambda stock, rng: None)
    monkeypatch.setattr(market, "RUMOR_CHANCE", 0.0)


def test_the_same_seed_gives_the_same_market() -> None:
    def run() -> list[float]:
        rng = random.Random(7)
        stocks = [market.new_stock(i, k, False, rng) for i, k in enumerate(market.KINDS)]
        pending = Pending(market.next_shock(0, rng))
        for hour in range(1, 500):
            market.advance_hour(stocks, pending, hour, rng)
        return [s.price for s in stocks]

    assert run() == run()


def test_an_unknown_kind_is_refused() -> None:
    with pytest.raises(ValueError):
        market.new_stock(1, "mystery", True, random.Random(1))


def test_shocks_are_never_within_10_days_and_30_apart_on_average() -> None:
    rng = random.Random(1)
    gaps = [market.next_shock(0, rng) / 24 for _ in range(20_000)]
    assert min(gaps) >= 10
    assert st.mean(gaps) == pytest.approx(30, abs=1)


def test_a_tech_shock_drops_listed_tech_only(still: None) -> None:
    stocks = one_of_each()
    events = market.advance_hour(stocks, Pending(1), 1, Rigged(0.9))
    (shock,) = events
    assert shock.kind == "shock" and shock.good is False and -0.15 <= shock.change <= -0.05
    assert stocks[1].price == pytest.approx(100 * (1 + shock.change))
    assert [s.price for i, s in enumerate(stocks) if i != 1] == [100.0] * 5


def test_an_up_shock_lifts_everything_and_every_mystery_alike(still: None) -> None:
    stocks = one_of_each()
    pending = Pending(1)
    (shock,) = market.advance_hour(stocks, pending, 1, Rigged(0.1))
    stable, tech, meme, *mysteries = (s.price / 100 - 1 for s in stocks)
    assert shock.good is True and shock.change == pytest.approx(tech)
    assert stable == pytest.approx(0.01)
    assert 0.05 <= tech <= 0.10 and 0.10 <= meme <= 0.20
    assert mysteries == pytest.approx([0.03] * 3)
    assert pending.next_shock >= 1 + 240


def test_a_jump_lasts_whatever_the_kind(still: None) -> None:
    stocks = one_of_each()
    states = [dict(s.state) for s in stocks]
    (shock,) = market.advance_hour(stocks, Pending(1), 1, Rigged(0.1))
    assert [s.state for s in stocks] == states
    assert stocks[0].price == pytest.approx(101) and stocks[3].price == pytest.approx(103)


@pytest.mark.parametrize(
    ("draw", "good", "outcome", "sign"),
    [
        (0.0, True, "true", 1), (0.0, False, "true", -1),
        (0.5, True, "nothing", 0), (0.9, True, "opposite", -1), (0.9, False, "opposite", 1),
        # The edges of 35% true, 30% nothing, 35% opposite.
        (0.349, True, "true", 1), (0.351, True, "nothing", 0),
        (0.649, True, "nothing", 0), (0.651, True, "opposite", -1),
    ],
)
@pytest.mark.parametrize(
    ("kind", "mystery", "low", "high"),
    [(TECH, False, 0.08, 0.2), (MEME, False, 0.2, 0.5), (MEME, True, 0.08, 0.2),
     (STABLE, True, 0.08, 0.2)],
)
def test_a_rumor_comes_due(
    still: None, draw: float, good: bool, outcome: str, sign: int,
    kind: str, mystery: bool, low: float, high: float,
) -> None:
    target = stock(1, kind, mystery)
    pending = Pending(NEVER, [Rumor(1, good, 5)])
    assert market.advance_hour([target], pending, 4, Rigged()) == []
    (event,) = market.advance_hour([target], pending, 5, Rigged(draw))
    assert (event.kind, event.good, event.outcome) == ("rumor_result", good, outcome)
    assert pending.rumors == []
    assert target.price == pytest.approx(100 * (1 + event.change))
    if sign:
        assert low <= event.change * sign <= high
    else:
        assert event.change == 0


def test_rumors_start_on_anything_but_a_listed_stable_one_stock_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(market, "_step", lambda stock, rng: None)
    monkeypatch.setattr(market, "RUMOR_CHANCE", 1.0)
    monkeypatch.setattr(market, "_is_rumor_hour", lambda hour: True)
    stocks = one_of_each()
    pending = Pending(NEVER)
    rng = random.Random(3)
    events = []
    for _ in range(8):
        events += market.advance_hour(stocks, pending, 1, rng)
    assert sorted(e.stock_id for e in events) == [2, 3, 4, 5, 6]
    assert all(6 <= r.due - 1 <= 24 for r in pending.rumors)


def test_rumors_claim_good_and_bad_news_alike(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(market, "_step", lambda stock, rng: None)
    monkeypatch.setattr(market, "RUMOR_CHANCE", 1.0)
    monkeypatch.setattr(market, "_is_rumor_hour", lambda hour: True)
    target, rng = stock(1, TECH), random.Random(5)
    claims = []
    for _ in range(2000):
        (event,) = market.advance_hour([target], Pending(NEVER), 1, rng)
        claims.append(event.good)
    assert 0.46 < st.mean(claims) < 0.54


@pytest.mark.parametrize(
    "day", [(2027, 1, 4), (2027, 3, 14), (2027, 7, 1), (2027, 11, 7)],
    ids=["winter", "spring forward", "summer", "fall back"],
)
def test_rumors_start_only_in_the_4pm_pacific_hour(
    monkeypatch: pytest.MonkeyPatch, day: tuple[int, int, int]
) -> None:
    monkeypatch.setattr(market, "_step", lambda stock, rng: None)
    monkeypatch.setattr(market, "RUMOR_CHANCE", 1.0)
    pacific = ZoneInfo("America/Los_Angeles")
    first = int(datetime(*day, tzinfo=pacific).timestamp()) // 3600
    started = [
        hour
        for hour in range(first, first + 23)
        if market.advance_hour([stock(1, TECH)], Pending(NEVER), hour, random.Random(1))
    ]
    assert started == [int(datetime(*day, 16, tzinfo=pacific).timestamp()) // 3600]


def test_a_rumor_starts_every_second_day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(market, "_step", lambda stock, rng: None)
    rng = random.Random(5)
    four_pm = int(datetime(2027, 1, 4, 16, tzinfo=ZoneInfo("America/Los_Angeles")).timestamp())
    started = [
        len(market.advance_hour([stock(1, TECH)], Pending(NEVER), four_pm // 3600, rng))
        for _ in range(2000)
    ]
    assert 0.46 < st.mean(started) < 0.54


def test_shocks_go_up_and_down_alike(still: None) -> None:
    rng = random.Random(5)
    ups = [market.advance_hour([], Pending(1), 1, rng)[0].good for _ in range(2000)]
    assert 0.46 < st.mean(ups) < 0.54


def test_a_dead_stock_drops_its_rumor(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(market, "RUMOR_CHANCE", 1.0)
    monkeypatch.setattr(market, "_is_rumor_hour", lambda hour: True)
    pending = Pending(NEVER, [Rumor(1, True, 50)])
    target = stock(1, TECH, price=1.0)
    events = market.advance_hour([target], pending, 1, random.Random(1))
    assert [e.kind for e in events] == ["death"]
    assert target.price == 0 and pending.rumors == []


def test_a_stock_killed_by_a_shock_drops_its_rumor(still: None) -> None:
    pending = Pending(1, [Rumor(1, True, 50)])
    market.advance_hour([stock(1, TECH, price=5.1)], pending, 1, Rigged(0.9))
    assert pending.rumors == []


@pytest.mark.parametrize(("kind", "floor"), [(TECH, 5.0), (MEME, 2.0)])
def test_a_stock_dies_below_its_floor(still: None, kind: str, floor: float) -> None:
    above, below = stock(1, kind, price=floor * 1.01), stock(2, kind, price=floor * 0.99)
    events = market.advance_hour([above, below], Pending(NEVER), 1, random.Random(1))
    assert [(e.kind, e.stock_id) for e in events] == [("death", 2)]
    assert above.price > 0 and below.price == 0


def test_a_stable_stock_never_dies(still: None) -> None:
    target = stock(1, STABLE, price=0.01)
    assert market.advance_hour([target], Pending(NEVER), 1, random.Random(1)) == []
    assert target.price == 0.01


def test_a_shock_can_kill(still: None) -> None:
    target = stock(1, TECH, price=5.1)
    events = market.advance_hour([target], Pending(1), 1, Rigged(0.9))
    assert [e.kind for e in events] == ["shock", "death"] and target.price == 0


def crashing(monkeypatch: pytest.MonkeyPatch, mystery: bool, price: float) -> Live:
    """A surging meme that crashes in its next hour."""
    monkeypatch.setattr(market, "RUMOR_CHANCE", 0.0)
    monkeypatch.setattr(market, "MEME_CRASH_CHANCE", 24.0)
    target = stock(1, MEME, mystery, price)
    target.state["phase"] = "surge"
    return target


@pytest.mark.parametrize(("mystery", "kinds"), [(False, ["crash"]), (True, [])])
def test_a_crash_is_only_reported_for_a_listed_stock(
    monkeypatch: pytest.MonkeyPatch, mystery: bool, kinds: list[str]
) -> None:
    target = crashing(monkeypatch, mystery, 100.0)
    events = market.advance_hour([target], Pending(NEVER), 1, random.Random(1))
    assert [e.kind for e in events] == kinds
    assert all(-0.75 <= e.change <= -0.45 for e in events)
    assert 15 < target.price < 75 and target.state["phase"] == "fade"


@pytest.mark.parametrize(("price", "kinds"), [(20.0, ["crash"]), (3.0, ["death"])])
def test_a_crash_only_kills_a_meme_it_lands_under_2(
    monkeypatch: pytest.MonkeyPatch, price: float, kinds: list[str]
) -> None:
    target = crashing(monkeypatch, False, price)
    events = market.advance_hour([target], Pending(NEVER), 1, random.Random(1))
    assert [e.kind for e in events] == kinds


def test_a_crash_keeps_a_quarter_to_a_bit_over_half(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(market, "MEME_CRASH_CHANCE", 24.0)
    rng = random.Random(1)
    changes = [market._turn_meme({"phase": "surge"}, rng) for _ in range(2000)]
    assert -0.75 <= min(changes) < -0.74 and -0.46 < max(changes) <= -0.45


# The chances are per day: (phase, chance, the phase it turns into).
@pytest.mark.parametrize(
    ("phase", "chance", "after"),
    [("quiet", 0.0125, "surge"), ("surge", 0.18, "fade"), ("fade", 0.15, "quiet")],
)
def test_a_meme_moves_on_through_its_phases(phase: str, chance: float, after: str) -> None:
    state = {"phase": phase}
    crash = market._turn_meme(state, Rigged(chance / 24 * 1.01))
    assert state["phase"] == phase and crash is None
    crash = market._turn_meme(state, Rigged(chance / 24 * 0.99))
    assert state["phase"] == after and (crash is not None) == (phase == "surge")


def hour_of(vol: float, drift: float, jumps: float, size: float) -> float:
    """The log move of a quiet hour: the drift, less what keeps it the average growth."""
    return (drift - vol**2 / 2 - jumps * (math.exp(size**2 / 2) - 1)) / 24


@pytest.mark.parametrize(
    ("kind", "phase", "vol", "drift", "jumps", "size"),
    [
        (STABLE, None, 0.02, 0.0006, 0.10, 0.02),
        (TECH, None, 0.05, 0.0017, 0.10, 0.084),
        (MEME, "quiet", 0.07, -0.008, 0.01, 0.30),
        (MEME, "surge", 0.14, -0.008 + 0.115, 0.01, 0.30),
        (MEME, "fade", 0.14, -0.008 - 0.03, 0.01, 0.30),
    ],
)
def test_an_hours_move(
    kind: str, phase: str | None, vol: float, drift: float, jumps: float, size: float
) -> None:
    target = stock(1, kind)
    target.state["vol"] = {STABLE: 0.02, TECH: 0.05, MEME: 0.07}[kind]
    if phase:
        target.state["phase"] = phase
    rng = Calm()
    assert market._step(target, rng) is None
    assert math.log(target.price / 100) == pytest.approx(hour_of(vol, drift, jumps, size))
    assert rng.sigmas == [pytest.approx(vol / 24**0.5)]


@pytest.mark.parametrize(
    ("kind", "jumps", "size"), [(STABLE, 0.10, 0.02), (TECH, 0.10, 0.084), (MEME, 0.01, 0.30)]
)
def test_a_news_jump_comes_as_often_and_as_big_as_set(
    kind: str, jumps: float, size: float
) -> None:
    def moved(draw: float) -> tuple[float, int]:
        target, rng = stock(1, kind), Calm(draw, z=1.0)
        market._step(target, rng)
        noise = hour_of(target.state["vol"], market.DRIFT[kind], jumps, size)
        return math.log(target.price / 100) - noise - rng.sigmas[0], len(rng.sigmas)

    assert moved(jumps / 24 * 0.99) == (pytest.approx(size), 2)
    assert moved(jumps / 24 * 1.01) == (pytest.approx(0), 1)


@pytest.mark.parametrize(
    ("kind", "mean", "spread"), [(STABLE, 0.0208, 0.34), (TECH, 0.046, 0.54), (MEME, 0.073, 0.21)]
)
def test_each_stock_draws_its_own_volatility(kind: str, mean: float, spread: float) -> None:
    rng = random.Random(1)
    vols = [market.new_stock(i, kind, False, rng).state["vol"] for i in range(20_000)]
    assert st.mean(vols) == pytest.approx(mean, rel=0.02)
    assert st.stdev(map(math.log, vols)) == pytest.approx(spread, rel=0.03)


# Stocks saved under the old price rules.


OLD_STATES = [
    (STABLE, False, {"t": 0.4, "x": -0.02}),
    (TECH, False, {"boom": True}),
    (MEME, False, {"pump": True, "wait": 30}),
    (STABLE, True, {"t": 0.1, "x": 0.0}),
    (TECH, True, {"boom": False}),
    (MEME, True, {"pump": False, "wait": 3}),
]


@pytest.mark.parametrize(("kind", "mystery", "old"), OLD_STATES)
def test_an_old_stock_goes_on_from_its_price(kind: str, mystery: bool, old: dict) -> None:
    target = Live(1, kind, mystery, 5.3, dict(old))
    assert market._step(target, Calm()) is None
    assert set(target.state) == ({"vol", "phase"} if kind == MEME else {"vol"})
    # With no noise the drawn volatility is its median.
    spread, mean = {STABLE: (0.34, 0.0208), TECH: (0.54, 0.046), MEME: (0.21, 0.073)}[kind]
    assert target.state["vol"] == pytest.approx(mean * math.exp(-(spread**2) / 2))
    assert target.price == pytest.approx(5.3, rel=0.002)
    assert target.state.get("phase", "quiet") == "quiet"
    drawn = target.state["vol"]
    market._step(target, random.Random(1))
    assert target.state["vol"] == drawn


def test_old_stocks_go_through_a_shock_and_a_rumor_in_their_first_hour() -> None:
    stocks = [Live(i, k, m, 40.0, dict(old)) for i, (k, m, old) in enumerate(OLD_STATES, 1)]
    pending = Pending(1, [Rumor(2, True, 1)])
    events = market.advance_hour(stocks, pending, 1, Rigged())
    assert {"shock", "rumor_result"} <= {e.kind for e in events}
    assert all("vol" in s.state and 10 < s.price < 90 for s in stocks)


# Following the 24h change must not be free money (decision 66).


def _nine_tech_closes(seed: int, days: int) -> list[list[tuple[int, float]]]:
    """(id, price) of nine tech stocks once a day; a dead one is replaced the next day."""
    rng = random.Random(seed)
    live = [market.new_stock(i, TECH, False, rng) for i in range(9)]
    pending = Pending(market.next_shock(0, rng))
    closes = [[(s.id, s.price) for s in live]]
    listed = 9
    for day in range(days):
        for hour in range(day * 24 + 1, day * 24 + 25):
            market.advance_hour([s for s in live if s.price > 0], pending, hour, rng)
        closes.append([(s.id, s.price) for s in live])
        for slot, one in enumerate(live):
            if one.price <= 0:
                live[slot] = market.new_stock(listed, TECH, False, rng)
                listed += 1
    return closes


def _sold(ratio: float) -> float:
    """What comes back of 1 put in, after the fee on the gain."""
    return ratio - 0.01 * max(0.0, ratio - 1)


def _trade_daily(closes: list[list[tuple[int, float]]], follow: bool) -> float:
    """What 20,000 becomes. `follow`: buy what rose over 3% in a day, sell what fell over
    3%. Otherwise buy all nine and keep them. Every sale pays 1% of its gain."""
    cash, held = 20_000.0, {}  # held: id -> (shares, bamboo put in)
    before: dict[int, float] = {}
    for today in closes:
        prices = {i: p for i, p in today if p > 0}
        held = {i: n for i, n in held.items() if i in prices}
        wanted = []
        for i, price in prices.items():
            change = price / before[i] - 1 if i in before else 0.0
            if follow and i in held and change < -0.03:
                shares, cost = held.pop(i)
                cash += cost * _sold(shares * price / cost)
            elif i not in held and (change > 0.03 or not follow):
                wanted.append(i)
        for left, i in zip(range(len(wanted), 0, -1), wanted):
            spend = cash / left
            if spend >= 100:
                cash -= spend
                held[i] = (spend / prices[i], spend)
        before = prices
    return cash + sum(cost * _sold(n * prices[i] / cost) for i, (n, cost) in held.items())


def test_chasing_the_days_movers_does_worse_than_holding() -> None:
    # A year, 30 markets. With the tech spells of decision 65 the ratio was above 1.1.
    markets = [_nine_tech_closes(seed, 365) for seed in range(30)]
    ratios = [_trade_daily(m, True) / _trade_daily(m, False) for m in markets]
    assert st.median(ratios) < 0.9


# No free money in meme and stable stocks either, with the whole engine running.


def _hourly_paths(kind: str, seed: int, count: int, days: int) -> list[list[float]]:
    """Hourly prices of every stock in a market of `count` of one kind, from its listing
    on. A dead one is replaced at once and ends at 0."""
    rng = random.Random(seed)
    live = [market.new_stock(i, kind, False, rng) for i in range(count)]
    paths = {s.id: [s.price] for s in live}
    pending = Pending(market.next_shock(0, rng))
    for hour in range(1, days * 24 + 1):
        market.advance_hour(live, pending, hour, rng)
        for slot, one in enumerate(live):
            paths[one.id].append(one.price)
            if one.price <= 0:
                live[slot] = market.new_stock(len(paths), kind, False, rng)
                paths[live[slot].id] = [live[slot].price]
    return list(paths.values())


@pytest.fixture(scope="module")
def meme_paths() -> list[list[float]]:
    return [p for seed in range(30) for p in _hourly_paths(MEME, seed, 5, 120)]


def test_buying_a_meme_that_jumped_loses(meme_paths: list[list[float]]) -> None:
    # Buy after +20% in 24 hours, sell 24 hours later.
    trades = []
    for path in meme_paths:
        hour = 24
        while hour + 24 < len(path):
            if path[hour] > 0 and path[hour] >= 1.2 * path[hour - 24]:
                trades.append(_sold(path[hour + 24] / path[hour]))
                hour += 24
            else:
                hour += 1
    assert len(trades) > 1000
    assert st.mean(trades) < 1.0


def test_buying_a_new_meme_and_selling_at_double_loses(meme_paths: list[list[float]]) -> None:
    sales = [_sold(next((p for p in path if p >= 200), path[-1]) / 100) for path in meme_paths]
    assert st.mean(sales) < 0.95


def test_buying_a_stable_stock_after_a_dip_does_no_better_than_holding() -> None:
    every, dipped = [], []
    for seed in range(30):
        for path in _hourly_paths(STABLE, seed, 3, 180):
            days = path[::24]
            for before, today, after in zip(days, days[1:], days[2:]):
                every.append(after / today - 1)
                if today < 0.99 * before:
                    dipped.append(after / today - 1)
    assert len(dipped) > 3000
    # A line the price is pulled back to would pay well over this a day.
    assert st.mean(dipped) - st.mean(every) < 0.0015


# The measured numbers (SPEC.md 37.3) through the whole engine. The bands are wide enough for
# a sample this small; docs/stock-sim/engine_check.py measures them properly.


def _engine_check():
    path = Path(__file__).resolve().parents[1] / "docs" / "stock-sim" / "engine_check.py"
    if not path.exists():
        pytest.skip("docs/ is not part of this checkout")
    spec = importlib.util.spec_from_file_location("engine_check", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BANDS = {
    STABLE: {
        "day": (1.25, 1.45), "month_loses": (37, 51), "typical": (1.0, 1.09),
        "bad": (0.63, 0.79), "good": (1.36, 1.60), "double": (0, 3), "dead": (0, 0),
    },
    TECH: {
        "day": (2.7, 3.1), "month_loses": (45, 56), "typical": (0.92, 1.07),
        "bad": (0.26, 0.42), "good": (2.05, 2.75), "double": (13, 22), "dead": (0, 2),
    },
    MEME: {
        "day": (5.1, 5.9), "month_loses": (70, 80), "typical": (0.17, 0.33),
        "good": (1.2, 2.5), "double": (16, 29), "dead": (2.5, 10),
    },
}


def test_90_days_of_the_market_stay_near_the_measured_numbers() -> None:
    check = _engine_check()
    markets = [check.run_market(seed, 90) for seed in range(100)]
    off = []
    for kind, bands in BANDS.items():
        got = check.short_numbers(markets, kind)
        off += [
            f"{kind} {name} {got[name]:.2f} not in {low}..{high}"
            for name, (low, high) in bands.items()
            if not low <= got[name] <= high
        ]
    assert not off


@pytest.mark.parametrize(
    ("price", "text"),
    [(2.44, "2.4"), (0.04, "0.0"), (9.94, "9.9"), (9.96, "10"), (10.0, "10"), (1234.4, "1,234")],
)
def test_a_price_has_one_decimal_under_10_and_never_reads_10_point_0(
    price: float, text: str
) -> None:
    assert market.price_text(price) == text
