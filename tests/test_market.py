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


def test_a_jump_wears_off_a_listed_stable_stock_but_not_a_mystery(still: None) -> None:
    stocks = one_of_each()
    market.advance_hour(stocks, Pending(1), 1, Rigged(0.1))
    listed, secret = stocks[0], stocks[3]
    assert listed.state["x"] == pytest.approx(math.log(1.01)) and listed.state["t"] == 0
    assert secret.state["t"] == pytest.approx(math.log(1.03)) and secret.state["x"] == 0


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


@pytest.mark.parametrize(("kind", "floor"), [(TECH, 5.0), (MEME, 0.5)])
def test_a_stock_dies_below_its_floor(still: None, kind: str, floor: float) -> None:
    above, below = stock(1, kind, price=floor * 1.01), stock(2, kind, price=floor * 0.99)
    events = market.advance_hour([above, below], Pending(NEVER), 1, random.Random(1))
    assert [(e.kind, e.stock_id) for e in events] == [("death", 2)]
    assert above.price > 0 and below.price == 0


def test_a_shock_can_kill(still: None) -> None:
    target = stock(1, TECH, price=5.1)
    events = market.advance_hour([target], Pending(1), 1, Rigged(0.9))
    assert [e.kind for e in events] == ["shock", "death"] and target.price == 0


@pytest.mark.parametrize(("mystery", "kinds"), [(False, ["crash"]), (True, [])])
def test_a_crash_is_only_reported_for_a_listed_stock(
    monkeypatch: pytest.MonkeyPatch, mystery: bool, kinds: list[str]
) -> None:
    monkeypatch.setattr(market, "RUMOR_CHANCE", 0.0)
    target = stock(1, MEME, mystery)
    target.state["pump"] = True
    # The pump ends and the stock survives it.
    events = market.advance_hour([target], Pending(NEVER), 1, Rigged(0.0, 0.99))
    assert [e.kind for e in events] == kinds
    assert 4 < target.price < 11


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


def _trade_daily(closes: list[list[tuple[int, float]]], follow: bool) -> float:
    """What 20,000 becomes. `follow`: buy what rose over 3% in a day, sell what fell over
    3%. Otherwise buy all nine and keep them. Every sale pays 1%."""
    cash, held = 20_000.0, {}
    before: dict[int, float] = {}
    for today in closes:
        prices = {i: p for i, p in today if p > 0}
        held = {i: n for i, n in held.items() if i in prices}
        wanted = []
        for i, price in prices.items():
            change = price / before[i] - 1 if i in before else 0.0
            if follow and i in held and change < -0.03:
                cash += held.pop(i) * price * 0.99
            elif i not in held and (change > 0.03 or not follow):
                wanted.append(i)
        for left, i in zip(range(len(wanted), 0, -1), wanted):
            spend = cash / left
            if spend >= 100:
                cash -= spend
                held[i] = spend / prices[i]
        before = prices
    return cash + sum(n * prices[i] * 0.99 for i, n in held.items())


def test_chasing_the_days_movers_does_clearly_worse_than_holding() -> None:
    # A year, 30 markets. With the tech spells of decision 65 the ratio was above 1.1.
    markets = [_nine_tech_closes(seed, 365) for seed in range(30)]
    ratios = [_trade_daily(m, True) / _trade_daily(m, False) for m in markets]
    assert st.median(ratios) < 0.8


# The agreed numbers (SPEC.md 34.1) through the whole engine. The bands are wide enough for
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


def test_90_days_of_the_market_stay_near_the_agreed_numbers() -> None:
    check = _engine_check()
    runs = [check.short_numbers((seed, True)) for seed in range(80)]
    rows = {kind: [r for run in runs for r in run[kind]] for kind in market.KINDS}

    def share(kind: str, key: str) -> float:
        return st.mean(bool(r[key]) for r in rows[kind])

    def months_lost(kind: str) -> float:
        return st.mean(g < 0 for r in rows[kind] for g in r["months"])

    assert months_lost("stable") < 0.05
    assert share("stable", "double") == 0 and share("stable", "dead90") == 0
    assert 0.35 < months_lost("tech") < 0.55
    assert 0.16 < share("tech", "double") < 0.30
    assert share("tech", "dead90") < 0.06
    assert months_lost("meme") > 0.95
    assert 0.15 < share("meme", "double") < 0.32
    assert 0.30 < share("meme", "dead7") < 0.50
    assert 0.44 < share("meme", "dead14") < 0.65
    assert share("meme", "dead90") > 0.97
    assert 0.3 < st.mean(r["sell2"] for r in rows["meme"]) < 0.7
    assert 6 < st.mean(run["meme_deaths"][0] for run in runs) / 3 < 9.5


@pytest.mark.parametrize(
    ("price", "text"),
    [(2.44, "2.4"), (0.04, "0.0"), (9.94, "9.9"), (9.96, "10"), (10.0, "10"), (1234.4, "1,234")],
)
def test_a_price_has_one_decimal_under_10_and_never_reads_10_point_0(
    price: float, text: str
) -> None:
    assert market.price_text(price) == text
