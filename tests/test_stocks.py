"""stocks.py: the market in the database, ticks, lifecycle, trading and valuation."""

from __future__ import annotations

import asyncio
import json
import random
import re
import sqlite3
from collections.abc import Iterator
from dataclasses import asdict
from datetime import date, datetime, timedelta
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from panda import db as db_module
from panda import market, stocknames, stocks
from panda.activity import PACIFIC
from panda.db import MIGRATIONS, Database
from panda.stocks import StockService

ANN, BOB = 1, 2
NONCE = count()


def at(*args: int) -> int:
    return int(datetime(*args, tzinfo=PACIFIC).timestamp())


# A Monday noon.
OPENING = at(2027, 1, 4, 12)


class Clock:
    def __init__(self, now: float = OPENING) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Market:
    """A service on a real database, with a clock the test moves."""

    def __init__(self, db: Database, now: int = OPENING, jobs: bool = True) -> None:
        self.db = db
        self.clock = Clock(now)
        self.bot = SimpleNamespace(db=db, config=SimpleNamespace(background_jobs=jobs))
        self.service = StockService(self.bot, clock=self.clock, rng=random.Random(4))
        self.service.seed()

    def stock(self, name: str) -> Any:
        return next(s for s in self.service.live_stocks() if s.name == name)

    def set(self, stock_id: int, **columns: Any) -> None:
        for column, value in columns.items():
            self.db._conn.execute(f"UPDATE stocks SET {column} = ? WHERE id = ?", (value, stock_id))

    def pay(self, user_id: int, amount: int) -> None:
        self.db.bamboo_add(user_id, amount, "test", int(self.clock.now))

    def buy(self, user_id: int, stock_id: int, amount: int, **kw: Any) -> stocks.Trade:
        kw.setdefault("tick", self.service.current_tick)
        kw.setdefault("nonce", str(next(NONCE)))
        return self.service.buy(user_id, stock_id, amount, **kw)

    def sell(self, user_id: int, stock_id: int, amount: int | None, **kw: Any) -> stocks.Trade:
        kw.setdefault("tick", self.service.current_tick)
        kw.setdefault("nonce", str(next(NONCE)))
        return self.service.sell(user_id, stock_id, amount, **kw)

    def run_to(self, when: int) -> stocks.Tick | None:
        self.clock.now = when
        return self.service.tick()

    def snapshot(self) -> list[Any]:
        """Everything a trade could change."""
        return [
            [tuple(r) for r in self.db._conn.execute(f"SELECT * FROM {table}")]
            for table in ("bamboo_balances", "bamboo_ledger", "stock_holdings", "stock_trades")
        ]


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


@pytest.fixture
def quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    """No price moves of its own, no rumors and no shocks."""
    monkeypatch.setattr(market, "_step", lambda stock, rng: None)
    monkeypatch.setattr(market, "RUMOR_CHANCE_PER_HOUR", 0.0)
    monkeypatch.setattr(market, "next_shock", lambda hour, rng: 10**9)


@pytest.fixture
def mk(db: Database, quiet: None) -> Market:
    return Market(db)


# Migration


def test_the_migration_leaves_bamboo_alone(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    index = next(i for i, m in enumerate(MIGRATIONS) if "CREATE TABLE stocks" in m)
    path = tmp_path / "panda.db"
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:index])
    old = Database(path)
    old.bamboo_add(ANN, 500, "voice", 1)
    before = [tuple(r) for r in old._conn.execute("SELECT * FROM bamboo_ledger")]
    old.close()
    monkeypatch.undo()

    upgraded = Database(path)
    assert upgraded.schema_version == len(MIGRATIONS) > index
    assert upgraded.all_bamboo_balances() == [(ANN, 500)]
    assert [tuple(r) for r in upgraded._conn.execute("SELECT * FROM bamboo_ledger")] == before
    assert upgraded.live_stock_rows() == []
    upgraded.close()


def test_a_slot_holds_one_live_stock(mk: Market) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        mk.db.add_stock(
            name="x", kind="tech", mystery=False, slot=0, price=1.0, state="{}",
            listed_at=0, buyout_at=None,
        )


def test_bamboo_can_only_change_inside_a_transaction(db: Database) -> None:
    with pytest.raises(RuntimeError):
        db.bamboo_change(ANN, 5, "x", 0)


# Names and opening


def test_the_names_are_the_approved_file() -> None:
    path = Path(__file__).resolve().parents[1] / "docs" / "stock-names.md"
    if not path.exists():
        pytest.skip("docs/ is not part of this checkout")
    found = re.findall(r"(?<=\| )(\d+)\. ([^|]+?) (?=\|)", path.read_text())
    names = {int(n): re.sub(r" \([^)]*\)$", "", v.strip()) for n, v in found}
    assert sorted(names) == list(range(1, 251))
    assert [names[i] for i in range(1, 251)] == [
        *stocknames.TECH, *stocknames.MEME, *stocknames.MYSTERY
    ]


def test_the_market_opens_with_the_agreed_20(mk: Market) -> None:
    listed = mk.service.live_stocks()
    assert [s.slot for s in listed] == list(range(20))
    kinds = ["stable"] * 3 + ["tech"] * 9 + ["meme"] * 5 + ["mystery"] * 3
    assert [s.kind for s in listed] == kinds
    assert [s.name for s in listed] == [
        "Cane-a-Cola", "McBamboo's", "Panda & Panda",
        "Bamazon", "NapFlix", "Ubear", "Bearbnb", "PawPal", "Teslaw", "PandaSoft", "Envydia",
        "MetaWorse",
        "GameStomp", "Bed Bath & Bamboo", "Bored Panda Yacht Club", "BlackBeary", "FTPaws",
        "Project Eggplant", "Unmarked Van LLC", "The Basement",
    ]
    assert all(s.price == 100 and s.change_24h == 0 and s.ended is None for s in listed)


def test_the_market_is_seeded_once(mk: Market) -> None:
    assert mk.service.seed() is False
    mk.run_to(OPENING + 3600)
    assert StockService(mk.bot, clock=mk.clock).seed() is False
    assert len(mk.db.live_stock_rows()) == 20


def test_only_mysteries_get_a_buyout_date_1_to_3_months_out(mk: Market) -> None:
    for row in mk.db.live_stock_rows():
        if not row["mystery"]:
            assert row["buyout_at"] is None
        else:
            assert 30 * 86400 <= row["buyout_at"] - OPENING <= 90 * 86400


# Ticks


def test_a_tick_runs_once_an_hour(mk: Market) -> None:
    opened = mk.service.current_tick
    assert mk.run_to(OPENING + 3599) is None
    tick = mk.run_to(OPENING + 3600)
    assert tick is not None and (tick.hour, tick.hours) == (opened + 1, 1)
    assert mk.service.tick() is None


def test_nothing_ticks_before_the_market_opens(db: Database) -> None:
    bot = SimpleNamespace(db=db, config=SimpleNamespace(background_jobs=True))
    assert StockService(bot, clock=Clock()).tick() is None
    assert db.live_stock_rows() == []


def test_downtime_is_stepped_hour_by_hour(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    mk = Market(db)
    seen: list[int] = []
    real = market.advance_hour

    def spy(live: Any, pending: Any, hour: int, rng: Any) -> Any:
        seen.append(hour)
        return real(live, pending, hour, rng)

    monkeypatch.setattr(market, "advance_hour", spy)
    opened = mk.service.current_tick
    tick = mk.run_to(OPENING + 50 * 3600)
    assert seen == list(range(opened + 1, opened + 51))
    assert tick is not None and tick.hours == 50
    hours = [
        r[0] for r in db._conn.execute("SELECT hour FROM stock_prices WHERE stock_id = 1")
    ]
    assert hours == list(range(opened, opened + 51))


def test_catch_up_stops_at_30_days(mk: Market) -> None:
    tick = mk.run_to(OPENING + 100 * 86400)
    assert tick is not None and tick.hours == 720
    assert tick.hour == (OPENING + 100 * 86400) // 3600
    # Only what the last 24 hours and a little more need is kept.
    oldest = mk.db._conn.execute("SELECT MIN(hour) FROM stock_prices").fetchone()[0]
    assert oldest == tick.hour - 192


def test_a_clock_behind_the_last_tick_only_logs(
    mk: Market, caplog: pytest.LogCaptureFixture
) -> None:
    mk.run_to(OPENING + 7200)
    hour = mk.service.current_tick
    assert mk.run_to(OPENING) is None
    assert mk.run_to(OPENING + 60) is None
    assert mk.service.current_tick == hour
    assert caplog.text.count("behind the last tick") == 1


def test_a_restart_keeps_what_was_waiting(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(market, "RUMOR_CHANCE_PER_HOUR", 1.0)
    mk = Market(db)
    mk.run_to(OPENING + 3 * 3600)
    waiting = [tuple(r)[1:] for r in db.stock_pending()]
    assert len(waiting) == 4 and waiting[0][0] == "shock"

    monkeypatch.setattr(market, "RUMOR_CHANCE_PER_HOUR", 0.0)
    again = StockService(mk.bot, clock=mk.clock, rng=random.Random(9))
    mk.clock.now = OPENING + 28 * 3600
    tick = again.tick()
    assert tick is not None
    results = {(e.stock_id, e.good) for e in tick.events if e.kind == "rumor_result"}
    assert results == {(w[1], bool(w[2])) for w in waiting[1:]}
    assert [tuple(r)[1:] for r in db.stock_pending()] == waiting[:1]


def test_a_failed_tick_leaves_no_trace(mk: Market, monkeypatch: pytest.MonkeyPatch) -> None:
    hour = mk.service.current_tick
    prices = mk.db._conn.execute("SELECT COUNT(*) FROM stock_prices").fetchone()[0]

    def fail(*args: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(mk.service, "_store_week", fail)
    with pytest.raises(RuntimeError):
        mk.run_to(OPENING + 3600)
    assert mk.service.current_tick == hour
    assert mk.db._conn.execute("SELECT COUNT(*) FROM stock_prices").fetchone()[0] == prices


def test_change_is_over_24_hours_or_since_listing(mk: Market) -> None:
    target = mk.stock("Bamazon")
    mk.set(target.id, price=110.0)
    mk.run_to(OPENING + 3600)
    assert mk.stock("Bamazon").change_24h == pytest.approx(0.10)
    mk.set(target.id, price=121.0)
    # The 110 of the first hour is now exactly 24 hours old.
    mk.run_to(OPENING + 25 * 3600)
    assert mk.stock("Bamazon").change_24h == pytest.approx(0.10)


# Death, buyout and arrival


def test_a_death_wipes_out_its_holders(mk: Market) -> None:
    target = mk.stock("GameStomp")
    mk.pay(ANN, 1000)
    assert mk.buy(ANN, target.id, 400).ok
    mk.set(target.id, price=0.1)
    tick = mk.run_to(OPENING + 3600)
    assert tick is not None
    assert [(e.kind, e.stock_id) for e in tick.events] == [("death", target.id)]
    gone = mk.service.stock(target.id)
    assert gone is not None and (gone.ended, gone.price, gone.change_24h) == ("died", 0, -1.0)
    assert mk.service.holdings(ANN) == [] and mk.service.valuation(ANN) == 600
    trade = mk.db._conn.execute("SELECT * FROM stock_trades WHERE kind = 'wipeout'").fetchone()
    assert (trade["user_id"], trade["bamboo"], trade["shares"], trade["nonce"]) == (ANN, 0, 4, None)
    assert len(mk.service.live_stocks()) == 19


def test_a_buyout_pays_holders_the_price_without_a_fee(mk: Market) -> None:
    target = mk.stock("The Basement")
    mk.pay(ANN, 1000)
    mk.pay(BOB, 1000)
    mk.buy(ANN, target.id, 400)
    mk.buy(BOB, target.id, 100)
    mk.set(target.id, price=150.0, buyout_at=OPENING + 3600)
    assert mk.run_to(OPENING + 3599) is None
    tick = mk.run_to(OPENING + 3600)
    assert tick is not None
    assert [(e.kind, e.stock_id) for e in tick.events] == [("buyout", target.id)]
    assert (mk.db.bamboo_balance(ANN), mk.db.bamboo_balance(BOB)) == (1200, 1050)
    gone = mk.service.stock(target.id)
    assert gone is not None and (gone.ended, gone.price) == ("bought", 150)
    assert mk.service.holdings(ANN) == []
    rows = mk.db._conn.execute("SELECT delta FROM bamboo_ledger WHERE reason = 'stock buyout'")
    assert sorted(r[0] for r in rows) == [150, 600]


def test_a_buyout_of_a_holding_worth_nothing_writes_no_bamboo(mk: Market) -> None:
    target = mk.stock("The Basement")
    mk.pay(ANN, 100)
    mk.buy(ANN, target.id, 100)
    mk.set(target.id, price=0.001, buyout_at=OPENING + 3600)
    mk.run_to(OPENING + 3600)
    assert mk.service.holdings(ANN) == []
    count = mk.db._conn.execute("SELECT COUNT(*) FROM bamboo_ledger WHERE reason = 'stock buyout'")
    assert count.fetchone()[0] == 0


@pytest.mark.parametrize(
    ("ended", "arrives"),
    [
        (at(2027, 1, 4, 13), at(2027, 1, 5, 20)),
        (at(2027, 1, 4, 23), at(2027, 1, 5, 20)),
        (at(2027, 1, 5, 0), at(2027, 1, 6, 20)),
        # Daylight saving starts on 14 March and ends on 7 November 2027.
        (at(2027, 3, 13, 12), at(2027, 3, 14, 20)),
        (at(2027, 11, 6, 23), at(2027, 11, 7, 20)),
    ],
)
def test_a_free_slot_fills_at_8pm_the_next_day(ended: int, arrives: int) -> None:
    assert stocks.arrival_time(ended) == arrives
    assert datetime.fromtimestamp(arrives, PACIFIC).hour == 20


@pytest.mark.parametrize("day", [date(2027, 3, 13), date(2027, 11, 6), date(2027, 1, 4)])
def test_the_replacement_arrives_at_8pm_and_not_before(
    db: Database, quiet: None, day: date
) -> None:
    noon = at(day.year, day.month, day.day, 12)
    mk = Market(db, noon)
    target = mk.stock("GameStomp")
    mk.set(target.id, price=0.1)
    mk.run_to(noon + 3600)
    due = at(day.year, day.month, (day + timedelta(1)).day, 20)
    mk.run_to(due - 3600)
    assert len(mk.service.live_stocks()) == 19
    tick = mk.run_to(due)
    assert tick is not None
    (arrival,) = [e for e in tick.events if e.kind == "arrival"]
    new = mk.service.stock(arrival.stock_id)
    assert new is not None
    assert (new.kind, new.slot, new.price, new.listed_at) == ("meme", target.slot, 100, due)
    assert new.name in stocknames.MEME and new.name not in {
        s.name for s in mk.service.live_stocks() if s.id != new.id
    }


def test_a_mystery_is_replaced_by_a_mystery_of_a_new_secret_kind(mk: Market) -> None:
    kinds = set()
    now = OPENING
    for _ in range(12):
        target = next(s for s in mk.service.live_stocks() if s.slot == 17)
        now += 3600
        mk.set(target.id, buyout_at=now)
        mk.run_to(now)
        now = stocks.arrival_time(now)
        mk.run_to(now)
        row = mk.db.last_stock_rows()[17]
        assert row["mystery"] == 1 and row["name"] in stocknames.MYSTERY
        assert row["buyout_at"] - row["listed_at"] >= 30 * 86400
        kinds.add(row["kind"])
    assert kinds == {"stable", "tech", "meme"}


def test_names_are_the_least_used_and_never_a_live_one(
    mk: Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stocknames, "MEME", stocknames.MEME[:7])
    seen: list[str] = []
    now = OPENING
    for _ in range(8):
        target = next(s for s in mk.service.live_stocks() if s.slot == 12)
        now += 3600
        mk.set(target.id, price=0.1)
        mk.run_to(now)
        uses = mk.db.stock_name_uses()
        free = set(stocknames.MEME) - {s.name for s in mk.service.live_stocks()}
        now = stocks.arrival_time(now)
        mk.run_to(now)
        new = mk.db.last_stock_rows()[12]["name"]
        assert new in free
        assert uses.get(new, 0) == min(uses.get(n, 0) for n in free)
        seen.append(new)
    # The two never used come first; after that the list starts again.
    assert set(seen[:2]) == set(stocknames.MEME[5:7])


# Trading


def test_buying_takes_bamboo_and_gives_shares(mk: Market) -> None:
    target = mk.stock("Bamazon")
    mk.set(target.id, price=80.0)
    mk.pay(ANN, 1000)
    quote = mk.service.quote_buy(ANN, target.id, 200)
    assert quote.ok and quote.shares == 2.5 and quote.cash == 1000
    done = mk.buy(ANN, target.id, 200, tick=quote.tick)
    assert (done.ok, done.cash, done.put_in, done.worth, done.shares) == (True, 800, 200, 200, 2.5)
    (held,) = mk.service.holdings(ANN)
    assert (held.stock.id, held.shares, held.put_in, held.worth) == (target.id, 2.5, 200, 200)
    assert mk.service.valuation(ANN) == 1000
    row = mk.db._conn.execute("SELECT * FROM bamboo_ledger ORDER BY id DESC").fetchone()
    assert (row["delta"], row["reason"]) == (-200, "stock buy")
    assert mk.service.holdings(BOB) == []


@pytest.mark.parametrize(
    ("cash", "first", "amount", "status"),
    [
        (1000, 0, 99, stocks.TOO_SMALL),
        (1000, 0, 100, stocks.OK),
        (1000, 0, -500, stocks.TOO_SMALL),
        (500, 0, 501, stocks.NOT_ENOUGH),
        (500, 0, 500, stocks.OK),
        (90_000, 0, 50_000, stocks.OK),
        (90_000, 0, 50_001, stocks.OVER_LIMIT),
        (90_000, 40_000, 10_000, stocks.OK),
        (90_000, 40_000, 10_001, stocks.OVER_LIMIT),
    ],
)
def test_the_limits_of_a_purchase(
    mk: Market, cash: int, first: int, amount: int, status: str
) -> None:
    target = mk.stock("Bamazon")
    mk.pay(ANN, cash + first)
    if first:
        assert mk.buy(ANN, target.id, first).ok
    assert mk.service.quote_buy(ANN, target.id, amount).status == status
    before = mk.snapshot()
    assert mk.buy(ANN, target.id, amount).status == status
    assert (mk.snapshot() == before) is (status != stocks.OK)


def test_the_limit_is_on_what_was_put_in_and_is_per_stock(mk: Market) -> None:
    one, two = mk.stock("Bamazon"), mk.stock("NapFlix")
    mk.pay(ANN, 200_000)
    assert mk.buy(ANN, one.id, 50_000).ok
    mk.set(one.id, price=10.0)
    assert mk.buy(ANN, one.id, 100).status == stocks.OVER_LIMIT
    assert mk.buy(ANN, two.id, 50_000).ok


@pytest.mark.parametrize("amount", [100.0, True, "100"])
def test_only_whole_bamboo_trades(mk: Market, amount: Any) -> None:
    target = mk.stock("Bamazon")
    with pytest.raises(TypeError):
        mk.service.quote_buy(ANN, target.id, amount)
    with pytest.raises(TypeError):
        mk.service.quote_sell(ANN, target.id, amount)


@pytest.mark.parametrize(
    ("amount", "fee"), [(1, 1), (100, 1), (149, 1), (150, 2), (1000, 10), (0, 0)]
)
def test_the_fee(amount: int, fee: int) -> None:
    assert stocks.sell_fee(amount) == fee


def test_a_partial_sale_reduces_what_was_put_in_in_proportion(mk: Market) -> None:
    target = mk.stock("Bamazon")
    mk.pay(ANN, 1000)
    mk.buy(ANN, target.id, 1000)
    mk.set(target.id, price=200.0)
    done = mk.sell(ANN, target.id, 500)
    assert (done.ok, done.fee, done.received, done.cash) == (True, 5, 495, 495)
    assert (done.put_in, done.worth, done.shares) == (750, 1500, 2.5)
    (held,) = mk.service.holdings(ANN)
    assert (held.shares, held.put_in, held.worth) == (7.5, 750, 1500)
    row = mk.db._conn.execute("SELECT * FROM stock_trades WHERE kind = 'sell'").fetchone()
    assert (row["bamboo"], row["shares"], row["price"]) == (495, 2.5, 200)


def test_small_sales_never_free_more_of_the_limit_than_was_sold(mk: Market) -> None:
    target = mk.stock("Bamazon")
    mk.pay(ANN, 1000)
    mk.buy(ANN, target.id, 100)
    mk.set(target.id, price=1000.0)
    for _ in range(3):
        assert mk.sell(ANN, target.id, 6).ok
    # 18 of 1000 sold is 1.8% of the 100 put in.
    assert mk.service.holdings(ANN)[0].put_in >= 98


@pytest.mark.parametrize("amount", [None, 333])
def test_selling_everything_clears_the_holding(mk: Market, amount: int | None) -> None:
    target = mk.stock("Bamazon")
    mk.set(target.id, price=3.0)
    mk.pay(ANN, 1000)
    mk.buy(ANN, target.id, 100)
    mk.set(target.id, price=10.0)
    done = mk.sell(ANN, target.id, amount)
    assert (done.amount, done.fee, done.received, done.put_in, done.worth) == (333, 3, 330, 0, 0)
    assert mk.service.holdings(ANN) == []
    assert mk.service.valuation(ANN) == 1230


def test_a_holding_worth_nothing_can_be_cleared(mk: Market) -> None:
    target = mk.stock("Bamazon")
    mk.pay(ANN, 100)
    mk.buy(ANN, target.id, 100)
    mk.set(target.id, price=0.001)
    done = mk.sell(ANN, target.id, None)
    assert (done.ok, done.amount, done.fee, done.cash) == (True, 0, 0, 0)
    assert mk.service.holdings(ANN) == []


@pytest.mark.parametrize(
    ("amount", "status"),
    [(0, stocks.TOO_SMALL), (-1, stocks.TOO_SMALL), (1, stocks.OK), (401, stocks.OVER_WORTH)],
)
def test_the_limits_of_a_sale(mk: Market, amount: int, status: str) -> None:
    target = mk.stock("Bamazon")
    mk.pay(ANN, 400)
    mk.buy(ANN, target.id, 400)
    before = mk.snapshot()
    assert mk.sell(ANN, target.id, amount).status == status
    assert (mk.snapshot() == before) is (status != stocks.OK)


def test_selling_what_you_dont_have(mk: Market) -> None:
    target = mk.stock("Bamazon")
    mk.pay(BOB, 400)
    mk.buy(BOB, target.id, 400)
    before = mk.snapshot()
    assert mk.sell(ANN, target.id, None).status == stocks.NOT_OWNED
    assert mk.sell(ANN, target.id, 100).status == stocks.NOT_OWNED
    assert mk.snapshot() == before


def test_a_confirm_after_a_new_hour_is_asked_again(mk: Market) -> None:
    target = mk.stock("Bamazon")
    mk.pay(ANN, 1000)
    mk.buy(ANN, target.id, 300)
    quoted = mk.service.current_tick
    mk.set(target.id, price=120.0)
    mk.run_to(OPENING + 3600)
    before = mk.snapshot()
    for again in (
        mk.buy(ANN, target.id, 100, tick=quoted),
        mk.sell(ANN, target.id, None, tick=quoted),
    ):
        assert again.status == stocks.PRICE_CHANGED
        assert again.tick == quoted + 1 and again.stock is not None and again.stock.price == 120
    assert mk.snapshot() == before
    assert mk.buy(ANN, target.id, 100, tick=quoted + 1).ok


def test_a_trade_just_after_the_hour_runs_the_tick_first(db: Database, quiet: None) -> None:
    mk = Market(db)
    mk.service._ticking = True
    target = mk.stock("Bamazon")
    mk.pay(ANN, 1000)
    quoted = mk.service.current_tick
    mk.clock.now = OPENING + 3601
    assert mk.buy(ANN, target.id, 100, tick=quoted).status == stocks.PRICE_CHANGED
    assert mk.service.current_tick == quoted + 1


@pytest.mark.parametrize("side", ["buy", "sell"])
def test_a_double_click_trades_once(mk: Market, side: str) -> None:
    target = mk.stock("Bamazon")
    mk.pay(ANN, 1000)
    mk.buy(ANN, target.id, 500)
    trade = mk.buy if side == "buy" else mk.sell
    tick = mk.service.current_tick
    assert trade(ANN, target.id, 200, nonce="same", tick=tick).ok
    before = mk.snapshot()
    assert trade(ANN, target.id, 200, nonce="same", tick=tick).status == stocks.DUPLICATE
    mk.run_to(OPENING + 3600)
    assert trade(ANN, target.id, 200, nonce="same", tick=tick).status == stocks.DUPLICATE
    assert mk.snapshot() == before


def test_a_refused_trade_does_not_use_up_its_nonce(mk: Market) -> None:
    target = mk.stock("Bamazon")
    assert mk.buy(ANN, target.id, 200, nonce="n").status == stocks.NOT_ENOUGH
    mk.pay(ANN, 200)
    assert mk.buy(ANN, target.id, 200, nonce="n").ok


def test_a_stock_that_is_gone_cannot_be_traded(mk: Market) -> None:
    target = mk.stock("GameStomp")
    mk.pay(ANN, 1000)
    quoted = mk.service.current_tick
    mk.set(target.id, price=0.1)
    mk.run_to(OPENING + 3600)
    before = mk.snapshot()
    assert mk.buy(ANN, target.id, 100, tick=quoted).status == stocks.GONE
    assert mk.sell(ANN, target.id, None).status == stocks.GONE
    assert mk.buy(ANN, 9999, 100).status == stocks.GONE
    assert mk.snapshot() == before


def test_a_trade_that_fails_halfway_changes_nothing(
    mk: Market, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = mk.stock("Bamazon")
    mk.pay(ANN, 1000)

    def fail(**kw: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(mk.db, "add_stock_trade", fail)
    before = mk.snapshot()
    with pytest.raises(RuntimeError):
        mk.buy(ANN, target.id, 100)
    assert mk.snapshot() == before


def test_valuations_are_bamboo_plus_stocks(mk: Market) -> None:
    target = mk.stock("Bamazon")
    mk.pay(ANN, 1000)
    mk.pay(BOB, 500)
    mk.buy(ANN, target.id, 1000)
    mk.set(target.id, price=150.0)
    assert mk.service.valuations() == {ANN: 1500, BOB: 500}
    assert mk.service.valuation(ANN) == 1500 and mk.service.holdings_value(ANN) == 1500
    assert mk.service.valuation(3) == 0


# Weeks


@pytest.mark.parametrize(
    "sunday", [date(2027, 1, 10), date(2027, 3, 14), date(2027, 3, 21), date(2027, 11, 14)]
)
def test_the_week_turns_at_sunday_midnight_pacific(sunday: date) -> None:
    midnight = at(sunday.year, sunday.month, sunday.day)
    assert stocks.week_of(midnight) == sunday
    assert stocks.week_of(midnight - 1) == sunday - timedelta(days=7)


@pytest.mark.parametrize("sunday", [date(2027, 1, 10), date(2027, 3, 14), date(2027, 11, 7)])
def test_a_weeks_profit(db: Database, quiet: None, sunday: date) -> None:
    """Across both kinds of daylight saving week (the 14 March one and the one after)."""
    start = at(sunday.year, sunday.month, sunday.day)
    following = sunday + timedelta(days=7)
    end = at(following.year, following.month, following.day)
    mk = Market(db, start - 7200)
    one, two = mk.stock("Bamazon"), mk.stock("NapFlix")
    mk.pay(ANN, 5000)
    mk.pay(BOB, 5000)
    mk.buy(ANN, one.id, 1000)
    mk.run_to(start)
    assert db.stock_week_values(sunday.isoformat()) == {0: 0, ANN: 1000}

    mk.set(one.id, price=150.0)
    mk.sell(ANN, one.id, 600)  # receives 594
    mk.buy(BOB, two.id, 2000)
    mk.set(two.id, price=50.0)
    mk.run_to(end - 1)
    assert mk.service.week_profits(following) == []
    mk.run_to(end)
    # Ann: 900 - 1000 + 594. Bob: 1000 - 0 - 2000.
    assert mk.service.week_profits(following) == [(ANN, 494), (BOB, -1000)]


def test_the_first_week_starts_from_nothing_and_a_missing_week_is_not_guessed(
    db: Database, quiet: None
) -> None:
    mk = Market(db)
    target = mk.stock("Bamazon")
    mk.pay(ANN, 1000)
    mk.buy(ANN, target.id, 1000)
    mk.set(target.id, price=110.0)
    mk.run_to(at(2027, 1, 10))
    assert mk.service.week_profits(date(2027, 1, 10)) == [(ANN, 100)]
    mk.run_to(at(2027, 1, 17))
    db._conn.execute("DELETE FROM stock_week_values WHERE week = '2027-01-10'")
    assert mk.service.week_profits(date(2027, 1, 17)) == []


@pytest.mark.parametrize("how", ["buyout", "death"])
def test_a_stock_ending_on_the_turn_of_the_week_counts_in_that_week(
    db: Database, quiet: None, how: str
) -> None:
    mk = Market(db)
    target = mk.stock("The Basement" if how == "buyout" else "GameStomp")
    mk.pay(ANN, 1000)
    mk.buy(ANN, target.id, 1000)
    sunday = at(2027, 1, 10)
    if how == "buyout":
        mk.set(target.id, price=130.0, buyout_at=sunday)
    mk.run_to(sunday - 3600)
    if how == "death":
        mk.set(target.id, price=0.1)
    mk.run_to(sunday)
    expected = 300 if how == "buyout" else -1000
    assert mk.service.week_profits(date(2027, 1, 10)) == [(ANN, expected)]
    mk.run_to(at(2027, 1, 17))
    assert mk.service.week_profits(date(2027, 1, 17)) == []


# What nobody may learn


def test_nothing_shows_what_a_mystery_is(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    mk = Market(db)
    seen: list[stocks.Tick] = []
    mk.service.subscribe(seen.append)
    for day in range(1, 200, 20):
        mk.run_to(OPENING + day * 86400)
    mystery_ids = {r[0] for r in db._conn.execute("SELECT id FROM stocks WHERE mystery = 1")}
    events = [e for tick in seen for e in tick.events]
    assert len(mystery_ids) > 3 and any(e.stock_id in mystery_ids for e in events)
    assert not [e for e in events if e.kind == "crash" and e.stock_id in mystery_ids]
    for stock_id in mystery_ids:
        view = mk.service.stock(stock_id)
        assert view is not None and view.kind == "mystery"
        assert not {"stable", "tech", "meme"} & {str(v) for v in asdict(view).values()}
    assert not re.search(r"\b(stable|tech|meme)\b", caplog.text)
    assert not re.search(r"stable|tech|meme", json.dumps([asdict(e) for e in events]))


# Listeners and the clock


def test_listeners_hear_each_tick_and_which_events_were_missed(mk: Market) -> None:
    heard: list[stocks.Tick] = []

    def broken(tick: stocks.Tick) -> None:
        raise RuntimeError("boom")

    mk.service.subscribe(broken)
    mk.service.subscribe(heard.append)
    mk.set(mk.stock("GameStomp").id, price=0.1)
    tick = mk.run_to(OPENING + 5 * 3600)
    assert heard == [tick]
    (death,) = tick.events
    assert death.hour == tick.hour - 4 and tick.is_catch_up(death)
    assert not tick.is_catch_up(market.Event("death", tick.hour))


async def test_an_async_listener_runs_after_the_tick(mk: Market) -> None:
    heard: list[int] = []

    async def listener(tick: stocks.Tick) -> None:
        heard.append(tick.hour)

    mk.service.subscribe(listener)
    mk.run_to(OPENING + 3600)
    await asyncio.sleep(0)
    assert heard == [mk.service.current_tick]
    await mk.service.close()


async def test_the_loop_ticks_on_the_hour(db: Database, quiet: None) -> None:
    clock = Clock(OPENING + 3595)
    bot = SimpleNamespace(db=db, config=SimpleNamespace(background_jobs=True))
    waits: list[float] = []

    async def sleep(seconds: float) -> None:
        waits.append(seconds)
        if len(waits) == 3:
            await asyncio.Event().wait()
        clock.now += seconds

    service = StockService(bot, clock=clock, sleep=sleep)
    clock.now = OPENING - 5
    await service.start()
    opened = service.current_tick
    for _ in range(10):
        await asyncio.sleep(0)
    assert waits[0] == pytest.approx(5.5)
    assert waits[1] == stocks.MAX_SLEEP_S
    assert service.current_tick == opened + 1
    await service.close()


async def test_with_background_jobs_off_the_market_opens_but_never_ticks(
    db: Database, quiet: None
) -> None:
    mk = Market(db, jobs=False)
    service = StockService(mk.bot, clock=mk.clock)
    await service.start()
    assert service._task is None
    mk.clock.now = OPENING + 7200
    mk.pay(ANN, 100)
    target = service.live_stocks()[0]
    assert service.buy(ANN, target.id, 100, tick=service.current_tick, nonce="off").ok
    assert service.current_tick == OPENING // 3600
    await service.close()


async def test_starting_opens_an_unopened_market(db: Database) -> None:
    bot = SimpleNamespace(db=db, config=SimpleNamespace(background_jobs=False))
    await StockService(bot, clock=Clock()).start()
    assert len(db.live_stock_rows()) == 20
