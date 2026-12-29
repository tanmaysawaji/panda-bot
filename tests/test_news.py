"""news.py: the daily paper, and sending it once."""

from __future__ import annotations

import asyncio
import json
import random
import re
import sqlite3
from collections.abc import AsyncIterator, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import discord
import pytest

from panda import headlines, market, news
from panda.activity import PACIFIC
from panda.db import Database
from panda.news import NewsService
from panda.setup import NEWS_CHANNEL_KEY
from panda.stocks import StockService, Tick

CHANNEL = 55
PANDA = 1


def at(*args: int) -> int:
    return int(datetime(*args, tzinfo=PACIFIC).timestamp())


# A Monday noon, and that day's paper time.
NOON = at(2027, 1, 4, 12)
FOUR = at(2027, 1, 4, 16)
DAY = 86400


class Channel:
    def __init__(self) -> None:
        self.sent: list[discord.Embed] = []
        self.error: BaseException | None = None
        self.nonces: list[str] = []
        # Whether a send that raises has arrived all the same.
        self.arrives = False
        self.history_error: Exception | None = None
        self.others: list[Any] = []

    async def send(self, *, embed: discord.Embed, nonce: str) -> None:
        self.nonces.append(nonce)
        if self.error is not None:
            if self.arrives:
                self.sent.append(embed)
            raise self.error
        self.sent.append(embed)

    async def history(self, *, limit: int, after: datetime) -> AsyncIterator[Any]:
        if self.history_error is not None:
            raise self.history_error
        for message in self.others:
            yield message
        for embed in self.sent:
            yield SimpleNamespace(author=SimpleNamespace(id=PANDA), embeds=[embed])


class World:
    """A real market and news service on a real database, with a clock the test moves."""

    def __init__(self, db: Database, now: int = NOON, jobs: bool = True) -> None:
        self.db = db
        self.now = now
        self.channel = Channel()
        self.guild = SimpleNamespace(get_channel=lambda i: self.channel if i == CHANNEL else None)
        self.bot = SimpleNamespace(
            db=db,
            config=SimpleNamespace(background_jobs=jobs, guild_id=1),
            get_guild=lambda _: self.guild,
            user=SimpleNamespace(id=PANDA),
        )
        db.set_setting(NEWS_CHANNEL_KEY, str(CHANNEL))
        self.stocks = StockService(self.bot, clock=self.clock, rng=random.Random(4))
        self.bot.stocks = self.stocks
        self.stocks.seed()
        self.news = NewsService(self.bot, clock=self.clock, rng=random.Random(9))

    def clock(self) -> float:
        return self.now

    def restart(self) -> None:
        """New services on the same database, as after a restart."""
        self.stocks = StockService(self.bot, clock=self.clock, rng=random.Random(5))
        self.bot.stocks = self.stocks
        self.news = NewsService(self.bot, clock=self.clock, rng=random.Random(6))

    def named(self, name: str) -> Any:
        return next(s for s in self.stocks.live_stocks() if s.name == name)

    def of_kind(self, kind: str, n: int = 0) -> Any:
        return [s for s in self.stocks.live_stocks() if s.kind == kind][n]

    def move(self, stock: Any, change: float, price: float = 100.0) -> None:
        """Give a stock a price and a 24 hour change."""
        self.db._conn.execute("UPDATE stocks SET price = ? WHERE id = ?", (price, stock.id))
        self.db._conn.execute("DELETE FROM stock_prices WHERE stock_id = ?", (stock.id,))
        # Far ahead, so that it stays "the oldest kept price" however far a test ticks.
        self.db.add_stock_price(stock.id, NOON // 3600 + 10_000, price / (1 + change))

    def move_all(self, *changes: float) -> list[Any]:
        """Give the first stocks these changes, the rest none. Returns the moved ones."""
        live = self.stocks.live_stocks()
        for i, stock in enumerate(live):
            self.move(stock, changes[i] if i < len(changes) else 0.0)
        return live[: len(changes)]

    def waiting(self, *rumors: tuple[Any, bool]) -> None:
        """The rumors the market still has open."""
        self.db.replace_stock_pending([("rumor", s.id, good, 10**9) for s, good in rumors])

    def tick(self, when: int, *events: market.Event, hours: int = 1) -> Any:
        """Publish a tick at `when` without stepping the engine, and send what it queued."""
        self.now = when
        self.db.set_setting("stock_last_hour", str(when // 3600))
        tick = Tick(when // 3600, hours, events)
        with self.db.transaction():
            self.stocks._record(tick)
        return self.news.on_tick(tick)

    async def run(self, when: int, *events: market.Event, **kw: Any) -> list[discord.Embed]:
        before = len(self.channel.sent)
        await self.tick(when, *events, **kw)
        return self.channel.sent[before:]

    async def paper(self, when: int, *events: market.Event, **kw: Any) -> list[tuple[str, str]]:
        """The (headline, small line) stories of the one paper this tick sends."""
        [embed] = await self.run(when, *events, **kw)
        return stories(embed)

    async def hours(self, until: int) -> None:
        """Run the real market up to `until`, an hour at a time."""
        while self.now + 3600 <= until:
            self.now += 3600
            self.stocks.tick()
            await self.news.flush()

    def rows(self) -> list[Any]:
        return self.db._conn.execute("SELECT * FROM stock_news ORDER BY id").fetchall()

    def papers(self) -> list[tuple[str, int, discord.Embed]]:
        return [
            (r["day"], r["at"], discord.Embed.from_dict(json.loads(r["text"])))
            for r in self.rows()
            if r["day"] is not None
        ]

    def events(self) -> list[Any]:
        return self.db._conn.execute("SELECT * FROM stock_events ORDER BY id").fetchall()

    def queue(self, *days: str | None) -> None:
        """Store messages to send, each titled by its day."""
        for day in days:
            embed = discord.Embed(title=str(day))
            self.db.add_stock_news(day, json.dumps(embed.to_dict()), self.now)


def ev(kind: str, when: int, stock: Any = None, **kw: Any) -> market.Event:
    return market.Event(kind, when // 3600, None if stock is None else stock.id, **kw)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


@pytest.fixture
def world(db: Database) -> World:
    w = World(db)
    w.move_all()
    return w


def text(embed: discord.Embed) -> str:
    return json.dumps(embed.to_dict(), ensure_ascii=False)


def stories(embed: discord.Embed) -> list[tuple[str, str]]:
    return [(f.name or "", f.value or "") for f in embed.fields]


def label(value: str) -> str:
    """What kind of story a small line belongs to."""
    head = value.split(" \u00b7 ")[0]
    return "company" if "\u2192" in value else head


def is_company(headline: str, name: str) -> bool:
    verbs = [v for d in (news.UP_VERBS, news.DOWN_VERBS) for group in d.values() for v in group]
    return any(headline.startswith(f"{name} {v} ") for v in verbs)


def end(world: World, stock: Any, kind: str, price: float, when: int) -> None:
    world.db.end_stock(stock.id, price, when, kind)


# The paper


async def test_the_paper_is_one_embed(world: World) -> None:
    stock = world.named("Teslaw")
    world.move(stock, -0.14, 66)
    [embed] = await world.run(FOUR)
    assert embed.title == news.PAPER_NAME == "The Daily Bamboo"
    assert embed.description == "Monday, January 4"
    [(headline, value)] = stories(embed)
    assert any(headline.startswith(f"Teslaw {v} 14% ") for v in news.DOWN_VERBS["big"])
    assert value == "77 \u2192 66 \U0001f38b"
    assert not embed.fields[0].inline


async def test_there_is_no_paper_before_4pm_and_never_two(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    world.move_all(0.2, 0.2)
    assert await world.run(FOUR - 3600) == []
    assert len(await world.run(FOUR)) == 1
    assert await world.run(FOUR + 3600) == []
    assert await world.run(at(2027, 1, 4, 23)) == []
    assert await world.run(at(2027, 1, 5, 15)) == []
    assert len(await world.run(at(2027, 1, 5, 16))) == 1
    assert [day for day, _, _ in world.papers()] == ["2027-01-04", "2027-01-05"]
    assert "could not record" not in caplog.text


async def test_nothing_to_say_means_no_paper(world: World) -> None:
    assert await world.run(FOUR) == []
    world.move_all(0.1)
    assert len(await world.run(FOUR + 3600)) == 1


async def test_a_market_opened_after_4pm_waits_for_tomorrow(db: Database) -> None:
    world = World(db, now=FOUR + 3600)
    world.move_all(0.2)
    assert await world.run(FOUR + 2 * 3600) == []
    assert len(await world.run(at(2027, 1, 5, 16))) == 1


async def test_the_order_of_the_stories(world: World) -> None:
    # Everything is up, most of it by too little to be company news.
    moved = world.move_all(*[0.2] * 3, *[0.004] * 17)[:3]
    dead, bought = world.of_kind("meme"), world.of_kind("mystery")
    old = world.of_kind("meme", 1)
    end(world, dead, "died", 0.0, FOUR)
    end(world, old, "died", 0.0, FOUR)
    end(world, bought, "bought", 88.2, FOUR)
    new, rumored = world.of_kind("tech", 4), world.of_kind("tech", 5)
    world.waiting((rumored, True))
    got = await world.paper(
        FOUR,
        ev("rumor", FOUR, rumored, good=True),
        ev("arrival", FOUR, new),
        ev("buyout", FOUR, bought),
        ev("death", FOUR, dead),
        ev("death", FOUR - 30 * 3600, old),
        ev("shock", FOUR, good=True),
    )
    assert [label(v) for _, v in got] == [
        "Whole market",
        f"{old.name} died.",
        "Obituary",
        "Buyout",
        "New arrival",
        "company",
        "company",
        "Rumor \U0001f440",
    ]
    assert got[1] == ("While Panda was away", f"{old.name} died.")
    assert got[2][1] == "Obituary \u00b7 Everyone holding it lost what they put in."
    assert got[2][0].startswith(f"{dead.name}, January 4 to January 4. ")
    assert got[3][1] == "Buyout \u00b7 88 \U0001f38b a share."
    assert bought.name in got[3][0]
    assert got[4][1] == "New arrival \u00b7 Tech \u00b7 started at 100 \U0001f38b"
    assert new.name in got[4][0]
    assert got[-1][0] in [x.format(name=rumored.name) for x in headlines.RUMORS_GOOD]
    assert got[-1][1].endswith("This may mean something. It may also mean nothing.")
    assert [is_company(got[i][0], moved[i - 5].name) for i in (5, 6)] == [True, True]


async def test_company_news_fills_up_to_four_stories(world: World) -> None:
    world.move_all(*[0.05] * 8)
    assert len(await world.paper(FOUR)) == 4
    rumored = world.of_kind("tech", 5)
    world.waiting((rumored, False))
    tomorrow = await world.paper(FOUR + DAY, ev("rumor", FOUR + DAY, rumored, good=False))
    assert [label(v) for _, v in tomorrow] == ["company"] * 3 + ["Rumor \U0001f440"]


async def test_there_are_always_two_company_stories(world: World) -> None:
    world.move_all(*[0.05] * 8)
    dead = [world.of_kind("meme", n) for n in range(4)]
    for stock in dead:
        end(world, stock, "died", 0.0, FOUR)
    got = await world.paper(FOUR, *(ev("death", FOUR, s) for s in dead))
    assert [label(v) for _, v in got] == ["Obituary"] * 4 + ["company"] * 2


async def test_company_news_takes_the_biggest_move_for_its_kind(world: World) -> None:
    meme, stable = world.of_kind("meme"), world.of_kind("stable")
    others = [world.of_kind("tech", n) for n in range(3)]
    world.move(meme, 0.10)
    world.move(stable, 0.06)
    for i, stock in enumerate(others):
        world.move(stock, -0.06 - i / 100)
    got = await world.paper(FOUR)
    for headline, stock in zip((h for h, _ in got), [stable, *reversed(others)], strict=True):
        assert is_company(headline, stock.name)


async def test_a_move_that_rounds_to_nothing_is_never_a_story(world: World) -> None:
    world.move_all(0.004, -0.004)
    assert await world.run(FOUR) == []


async def test_a_listed_stock_never_reads_as_down_100(world: World) -> None:
    world.move(world.of_kind("meme"), -0.999, 1)
    [(headline, _)] = await world.paper(FOUR)
    assert " 99% " in headline


@pytest.mark.parametrize(
    ("change", "verbs"),
    [(-0.20, news.DOWN_VERBS["medium"]), (0.40, news.UP_VERBS["big"])],
)
async def test_the_verb_follows_the_percentage(
    world: World, change: float, verbs: tuple[str, ...]
) -> None:
    meme = world.of_kind("meme")
    world.move(meme, change)
    [(headline, _)] = await world.paper(FOUR)
    assert any(headline.startswith(f"{meme.name} {v} ") for v in verbs)


# Each move is a different size in a typical day of its kind than under the old price rules.
@pytest.mark.parametrize(
    ("kind", "change", "size"),
    [("stable", 0.06, "medium"), ("tech", 0.075, "small"), ("meme", 0.15, "medium")],
)
async def test_the_verb_follows_the_kinds_typical_day(
    world: World, kind: str, change: float, size: str
) -> None:
    stock = world.of_kind(kind)
    world.move(stock, change)
    [(headline, _)] = await world.paper(FOUR)
    assert any(headline.startswith(f"{stock.name} {v} ") for v in news.UP_VERBS[size])


async def test_yesterdays_company_stock_is_passed_over(world: World) -> None:
    first = [world.of_kind("tech", n) for n in range(4)]
    for stock in first:
        world.move(stock, 0.05)
    await world.paper(FOUR)
    for stock in [world.of_kind("tech", n) for n in range(4, 8)]:
        world.move(stock, 0.02)
    got = await world.paper(FOUR + DAY)
    assert not any(is_company(h, s.name) for h, _ in got for s in first)
    assert len(got) == 4
    # The day after, the first four may be news again.
    again = await world.paper(FOUR + 2 * DAY)
    assert all(is_company(h, s.name) for (h, _), s in zip(again, first, strict=True))


async def test_yesterdays_stock_is_news_again_if_the_move_is_big(world: World) -> None:
    big = world.of_kind("tech")
    world.move(big, 0.45)
    await world.paper(FOUR)
    for n in range(1, 6):
        world.move(world.of_kind("tech", n), 0.05)
    (headline, _), *_ = await world.paper(FOUR + DAY)
    assert is_company(headline, big.name)


async def test_yesterdays_stock_is_used_when_there_is_nothing_else(world: World) -> None:
    only, other = world.of_kind("tech"), world.of_kind("tech", 1)
    world.move(only, 0.05)
    world.move(other, 0.02)
    await world.paper(FOUR)
    got = await world.paper(FOUR + DAY)
    assert [is_company(h, s.name) for (h, _), s in zip(got, (only, other), strict=True)] == [
        True,
        True,
    ]


# Events


async def test_every_event_is_stored_and_covered_once(world: World) -> None:
    world.move_all(0.1)
    meme = world.of_kind("meme")
    world.tick(
        NOON,
        ev("shock", NOON, good=True),
        ev("crash", NOON, meme, change=-0.9),
        ev("arrival", NOON, meme),
    ).close()
    assert [(e["kind"], e["paper_id"]) for e in world.events()] == [
        ("shock", None),
        ("arrival", None),
    ]
    assert len(await world.run(FOUR)) == 1
    assert {e["paper_id"] for e in world.events()} == {world.rows()[0]["id"]}
    assert len(await world.paper(FOUR + DAY)) == 1


async def test_a_death_yesterday_after_the_paper_is_in_the_next(world: World) -> None:
    stock = world.named("Teslaw")
    world.db._conn.execute("UPDATE stocks SET listed_at = ?", (at(2027, 1, 1, 12),))
    died = at(2027, 1, 4, 17)
    world.move_all(0.1)
    await world.paper(FOUR)
    end(world, stock, "died", 0.0, died)
    assert await world.run(died, ev("death", died, stock)) == []
    (headline, value), *_ = await world.paper(at(2027, 1, 5, 16))
    assert headline.startswith("Teslaw, January 1 to January 4. ")
    assert label(value) == "Obituary"


@pytest.mark.parametrize(("hours_old", "where"), [(24, "Obituary"), (25, "away")])
async def test_a_death_over_a_day_old_goes_in_the_away_list(
    world: World, hours_old: int, where: str
) -> None:
    stock = world.named("Teslaw")
    end(world, stock, "died", 0.0, FOUR)
    [(headline, value)] = await world.paper(FOUR, ev("death", FOUR - hours_old * 3600, stock))
    if where == "away":
        assert (headline, value) == ("While Panda was away", "Teslaw died.")
    else:
        assert label(value) == "Obituary"


async def test_the_away_list_names_deaths_and_buyouts(world: World) -> None:
    one, two, sold = world.named("Teslaw"), world.named("NapFlix"), world.of_kind("mystery")
    end(world, sold, "bought", 88.0, NOON)
    old = FOUR - 40 * 3600
    got = await world.paper(
        FOUR, ev("death", old, one), ev("death", old, two), ev("buyout", old, sold)
    )
    assert got == [
        (
            "While Panda was away",
            f"Teslaw and NapFlix died. Big Panda bought {sold.name} for 88 \U0001f38b a share.",
        )
    ]


def test_a_long_away_list_is_shortened() -> None:
    died = [f"Stock Number {i:03}" for i in range(100)]
    bought = [(f"Bought {i:03}", "88") for i in range(40)]
    shown = news._away_text(died, bought)
    assert len(shown) <= 1024
    assert re.search(r"Stock Number 000, .* and \d+ more died\.", shown)
    assert re.search(r"Big Panda bought Bought 000 .* and \d+ more\.$", shown)
    kept = shown.count("Stock Number")
    assert f"and {100 - kept} more died." in shown
    assert news._away_text(died[:2], []) == "Stock Number 000 and Stock Number 001 died."


async def test_the_paper_stays_inside_discords_limits(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(headlines, "OBITUARIES", ("{name} " + "x" * 300,))
    dead = world.stocks.live_stocks()
    for stock in dead:
        end(world, stock, "died", 0.0, FOUR)
    [embed] = await world.run(FOUR, *(ev("death", FOUR, s) for s in dead))
    assert 0 < len(embed.fields) <= 25
    assert len(embed) <= 6000
    assert all(len(f.name or "") <= 256 for f in embed.fields)


async def test_many_arrivals_share_one_story(world: World) -> None:
    new = [world.of_kind("tech", n) for n in range(6)]
    [(headline, value)] = await world.paper(FOUR, *(ev("arrival", FOUR, s) for s in new))
    assert headline == "New arrivals"
    assert all(s.name in value for s in new)
    assert value.endswith("each started at 100 \U0001f38b")


async def test_an_arrival_already_gone_is_not_in_the_paper(world: World) -> None:
    meme, tech = world.of_kind("meme"), world.of_kind("tech")
    end(world, meme, "died", 0.0, NOON)
    [(headline, _)] = await world.paper(
        FOUR, ev("arrival", FOUR, meme), ev("arrival", FOUR, tech)
    )
    assert tech.name in headline


@pytest.mark.parametrize("good", [True, False])
async def test_a_printed_rumor_is_still_open(world: World, good: bool) -> None:
    stock = world.of_kind("tech")
    rumor = ev("rumor", FOUR, stock, good=good)
    # Nothing waiting for it, or only the opposite claim: it has been settled.
    assert await world.run(FOUR, rumor) == []
    world.waiting((stock, not good))
    assert await world.run(FOUR + 3600) == []
    world.waiting((stock, good))
    [(headline, _)] = await world.paper(FOUR + 2 * 3600)
    lines = headlines.RUMORS_GOOD if good else headlines.RUMORS_BAD
    assert headline in [x.format(name=stock.name) for x in lines]


async def test_only_the_newest_open_rumor_is_printed(world: World) -> None:
    first, second = world.of_kind("tech"), world.of_kind("tech", 1)
    world.waiting((first, True), (second, True))
    [(headline, _)] = await world.paper(
        FOUR, ev("rumor", FOUR - DAY, first, good=True), ev("rumor", FOUR, second, good=True)
    )
    assert second.name in headline


# The whole market


def _shocked(world: World, good: bool, moved: int) -> None:
    live = [s for s in world.stocks.live_stocks() if good or s.kind == "tech"]
    for i, stock in enumerate(live):
        world.move(stock, (0.01 if good else -0.01) * (1 if i < moved else -1))


@pytest.mark.parametrize(
    ("good", "moved", "line"),
    [
        (True, 20, "All 20 stocks are up today."),
        (True, 11, "11 of 20 stocks are up today."),
        (True, 10, None),
        (False, 9, "All 9 tech stocks are down today."),
        (False, 5, "5 of 9 tech stocks are down today."),
        (False, 4, None),
    ],
)
async def test_the_whole_market_story(
    world: World, good: bool, moved: int, line: str | None
) -> None:
    _shocked(world, good, moved)
    got = await world.paper(FOUR, ev("shock", FOUR, good=good))
    found = [(h, v) for h, v in got if label(v) == "Whole market"]
    if line is None:
        assert found == []
        return
    [(headline, value)] = found
    assert value == f"Whole market \u00b7 {line}"
    claiming = headlines.MARKET_UP_ALL if good else headlines.MARKET_DOWN_TECH_ALL
    other = headlines.MARKET_UP if good else headlines.MARKET_DOWN_TECH
    assert headline in (claiming + other if line.startswith("All") else other)


@pytest.mark.parametrize("good", [True, False])
async def test_a_line_claiming_every_stock_needs_every_stock(world: World, good: bool) -> None:
    claiming = headlines.MARKET_UP_ALL if good else headlines.MARKET_DOWN_TECH_ALL
    other = headlines.MARKET_UP if good else headlines.MARKET_DOWN_TECH
    total = 20 if good else 9

    async def titles(first_day: int) -> set[str]:
        found = set()
        for i in range(first_day, first_day + len(claiming) + len(other)):
            when = at(2027, 1, 4, 16) + i * DAY
            got = await world.paper(when, ev("shock", when, good=good))
            found.add(got[0][0])
        return found

    _shocked(world, good, total)
    assert await titles(0) == set(claiming) | set(other)
    world.db._conn.execute("DELETE FROM headline_uses")
    _shocked(world, good, total - 1)
    assert await titles(30) == set(other)


async def test_an_old_shock_is_not_todays_news(world: World) -> None:
    _shocked(world, True, 20)
    got = await world.paper(FOUR, ev("shock", FOUR - 25 * 3600, good=True))
    assert not any(label(v) == "Whole market" for _, v in got)


# One failure must not lose the rest


async def test_one_broken_story_does_not_stop_the_paper(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    world.move_all(0.1, 0.1)
    broken, other = world.of_kind("meme"), world.of_kind("meme", 1)
    end(world, broken, "died", 0.0, FOUR)
    end(world, other, "died", 0.0, FOUR)
    real = NewsService._death_story

    def death(self: NewsService, event: Any) -> Any:
        story = real(self, event)
        if event["stock_id"] == broken.id:
            raise ZeroDivisionError
        return story

    def boom(*_: Any) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr(NewsService, "_death_story", death)
    monkeypatch.setattr(NewsService, "_market_story", boom)
    got = await world.paper(
        FOUR, ev("shock", FOUR, good=True), ev("death", FOUR, broken), ev("death", FOUR, other)
    )
    assert [label(v) for _, v in got] == ["Obituary", "company", "company"]
    assert "could not write a story" in caplog.text
    # The failed obituary's line is not counted as used.
    assert sum(world.db.headline_uses().values()) == 3
    assert {e["stock_id"] for e in world.events() if e["paper_id"] is None} == {None, broken.id}
    monkeypatch.undo()
    tomorrow = await world.paper(FOUR + 2 * DAY)
    assert tomorrow[0] == ("While Panda was away", f"{broken.name} died.")


async def test_an_arrival_that_cannot_be_read_does_not_stop_the_paper(world: World) -> None:
    tech = world.of_kind("tech")
    lost = market.Event("arrival", FOUR // 3600, 9999)
    [(headline, _)] = await world.paper(FOUR, lost, ev("arrival", FOUR, tech))
    assert tech.name in headline
    assert [e["stock_id"] for e in world.events() if e["paper_id"] is None] == [9999]


async def test_a_bug_in_company_news_keeps_the_obituary(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    stock = world.named("Teslaw")
    end(world, stock, "died", 0.0, FOUR)

    def boom(*_: Any) -> None:
        raise ZeroDivisionError

    monkeypatch.setattr(NewsService, "_movers", boom)
    [(_, value)] = await world.paper(FOUR, ev("death", FOUR, stock))
    assert label(value) == "Obituary"


async def test_an_event_that_cannot_be_stored_loses_no_other(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Database.add_stock_event

    def add(self: Database, kind: str, *args: Any) -> None:
        real(self, kind, *args)
        if kind == "shock":
            raise sqlite3.OperationalError("no")

    monkeypatch.setattr(Database, "add_stock_event", add)
    meme = world.of_kind("meme")
    world.tick(NOON, ev("shock", NOON, good=True), ev("arrival", NOON, meme)).close()
    assert [e["kind"] for e in world.events()] == ["arrival"]


def _die(world: World) -> Any:
    """Make a real tick kill one stock."""
    stock = world.of_kind("tech")
    world.db._conn.execute("UPDATE stocks SET price = 0.01 WHERE id = ?", (stock.id,))
    world.now += 3600
    return stock


async def test_a_real_tick_stores_its_news_before_it_commits(
    world: World, tmp_path: Path
) -> None:
    stock = _die(world)
    seen: list[int] = []
    other = sqlite3.connect(tmp_path / "panda.db")
    world.stocks.subscribe(
        lambda _: seen.append(
            other.execute("SELECT COUNT(*) FROM stock_events WHERE kind = 'death'").fetchone()[0]
        )
    )
    # The services subscribe first, so drop the news' own listener: nothing it does counts.
    world.stocks._listeners = world.stocks._listeners[1:]
    world.stocks.tick()
    other.close()
    assert seen == [1]
    assert world.stocks.stock(stock.id).ended == "died"


async def test_a_bug_in_the_paper_keeps_the_events_and_the_market(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    stock = _die(world)
    monkeypatch.setattr(news.NewsService, "_write_paper", lambda *_: 1 / 0)
    world.stocks.tick()
    assert world.stocks.stock(stock.id).ended == "died"
    assert "death" in [e["kind"] for e in world.events()]


# The real market


async def test_exactly_one_paper_a_day(db: Database) -> None:
    world = World(db)
    await world.hours(at(2027, 3, 5, 12))
    papers = world.papers()
    days = [day for day, _, _ in papers]
    first = datetime(2027, 1, 4).date()
    assert days == [str(first + timedelta(days=i)) for i in range(60)]
    assert all(datetime.fromtimestamp(t, PACIFIC).hour == 16 for _, t, _ in papers)
    assert len(world.channel.sent) == 60
    for _, _, embed in papers:
        company = [h for h, v in stories(embed) if label(v) == "company"]
        assert len(company) >= 2
        assert len(embed) <= 6000 and len(embed.fields) <= 25


@pytest.mark.parametrize("minute", [-30, 0, 30], ids=["before", "as it is written", "after"])
async def test_a_restart_around_4pm(db: Database, minute: int) -> None:
    world = World(db)
    await world.hours(FOUR - 3600)
    if minute >= 0:
        world.now = FOUR
        world.stocks.tick()
        if minute:
            await world.news.flush()
    world.now = FOUR + minute * 60
    world.restart()
    await world.news.start()
    world.stocks.tick()
    await world.news.flush()
    await world.hours(FOUR + 5 * 3600)
    assert len(world.papers()) == 1
    assert [e.title for e in world.channel.sent if e.title == news.PAPER_NAME] == [news.PAPER_NAME]


async def test_start_writes_a_paper_that_is_owed(world: World) -> None:
    world.move_all(0.1)
    world.now = FOUR + 60
    world.db.set_setting("stock_last_hour", str(FOUR // 3600))
    await world.news.start()
    assert len(world.papers()) == 1


async def test_start_does_not_write_from_stale_prices(world: World) -> None:
    world.move_all(0.1)
    world.db.set_setting("stock_last_hour", str(FOUR // 3600))
    world.now = FOUR + 2 * 3600
    await world.news.start()
    assert world.papers() == []


async def test_off_at_4pm_and_back_at_6pm(db: Database) -> None:
    world = World(db)
    await world.hours(at(2027, 1, 4, 14))
    world.now = at(2027, 1, 4, 18)
    world.restart()
    await world.news.start()
    assert world.papers() == []
    world.stocks.tick()
    await world.news.flush()
    [(day, when, _)] = world.papers()
    assert (day, when) == ("2027-01-04", at(2027, 1, 4, 18))


@pytest.mark.parametrize("days", [1, 3, 30])
async def test_off_for_days(db: Database, days: int) -> None:
    world = World(db)
    await world.hours(at(2027, 1, 6, 12))
    before = len(world.papers())
    # Sure to end while Panda is off: left to chance, few stocks die in 30 days.
    world.db._conn.execute(
        "UPDATE stocks SET buyout_at = ? WHERE id = ?",
        (at(2027, 1, 6, 13), world.of_kind("mystery").id),
    )
    back = at(2027, 1, 6, 10) + days * DAY
    world.now = back
    world.restart()
    await world.news.start()
    world.stocks.tick()
    # The missed days get no paper of their own, and today's is not due until 4pm.
    assert len(world.papers()) == before
    await world.hours(back + 6 * 3600)
    assert len(world.papers()) == before + 1
    _, _, embed = world.papers()[-1]
    assert len(embed) <= 6000 and len(embed.fields) <= 25
    assert all(len(f.value or "") <= 1024 for f in embed.fields)
    died = [e for e in world.events() if e["kind"] in ("death", "buyout")]
    assert all(e["paper_id"] is not None for e in died)
    old = [e for e in died if at(2027, 1, 6, 16) + days * DAY - e["hour"] * 3600 > DAY]
    old = [e for e in old if e["paper_id"] == world.rows()[-1]["id"]]
    away = [v for h, v in stories(embed) if h == "While Panda was away"]
    assert len(away) == bool(old)
    if days == 30:
        assert old
    for event in old:
        assert world.stocks.stock(event["stock_id"]).name in away[0]


@pytest.mark.parametrize("day", [(2027, 3, 14), (2027, 11, 7)], ids=["spring", "fall"])
async def test_the_paper_holds_on_dst_days(db: Database, day: tuple[int, int, int]) -> None:
    start = at(*day, 12) - 2 * DAY
    world = World(db, now=start)
    await world.hours(at(*day, 12) + 2 * DAY)
    papers = world.papers()
    assert [d for d, _, _ in papers] == [
        str(datetime(*day).date() + timedelta(days=i)) for i in (-2, -1, 0, 1)
    ]
    assert [datetime.fromtimestamp(t, PACIFIC).hour for _, t, _ in papers] == [16] * 4


# Lines


@pytest.mark.parametrize(
    ("draw", "name", "level"),
    [
        (0.39, "Teslaw", "company"),
        (0.40, "Teslaw", "theme"),
        (0.74, "Teslaw", "theme"),
        (0.75, "Teslaw", "general"),
    ],
)
async def test_the_level_of_a_reason(world: World, draw: float, name: str, level: str) -> None:
    world.news._rng = SimpleNamespace(random=lambda: draw)  # type: ignore[assignment]
    expected = {
        "company": headlines.COMPANY[name][1],
        "theme": headlines.THEMES[headlines.THEME_OF[name]][1],
        "general": headlines.GENERIC_BAD,
    }[level]
    assert tuple(world.news._reasons(world.named(name), up=False)) == expected


async def test_a_missing_level_falls_to_general(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(headlines, "COMPANY", {})
    world.news._rng = SimpleNamespace(random=lambda: 0.1)  # type: ignore[assignment]
    stock = world.named("Teslaw")
    theme = headlines.THEMES[headlines.THEME_OF["Teslaw"]][0]
    assert tuple(world.news._reasons(stock, up=True)) == theme
    monkeypatch.setattr(headlines, "THEME_OF", {})
    assert world.news._reasons(stock, up=True) is headlines.GENERIC_GOOD


@pytest.mark.parametrize("draw", [0.1, 0.5])
async def test_a_narrow_line_waits_for_the_general_ones(
    world: World, monkeypatch: pytest.MonkeyPatch, draw: float
) -> None:
    monkeypatch.setattr(headlines, "GENERIC_BAD", ("g1", "g2"))
    monkeypatch.setattr(headlines, "COMPANY", {"Teslaw": ((), ("c1", "c2"))})
    monkeypatch.setattr(headlines, "THEMES", {"t": ((), ("t1",))})
    monkeypatch.setattr(headlines, "THEME_OF", {"Teslaw": "t"})
    world.news._rng = SimpleNamespace(random=lambda: draw)  # type: ignore[assignment]
    stock = world.named("Teslaw")

    def use(line: str) -> None:
        world.db.count_headline_use(news.line_key(line))

    def allowed() -> list[str]:
        return list(world.news._reasons(stock, up=False))

    company = draw < 0.4
    use("c1")
    assert allowed() == (["c2"] if company else ["t1"])
    use("c2")
    assert allowed() == ["t1"]
    use("t1")
    assert allowed() == ["g1", "g2"]
    use("g1")
    assert allowed() == ["g1", "g2"]
    # Every general line has now been used once, so one use is no longer too many.
    use("g2")
    assert allowed() == (["c1", "c2"] if company else ["t1"])


async def test_no_line_repeats_until_all_have_been_used(db: Database) -> None:
    world = World(db)
    lines = ("a", "b", "c")
    first = [world.news._pick(lines) for _ in range(3)]
    second = [world.news._pick(lines) for _ in range(3)]
    assert sorted(first) == sorted(second) == ["a", "b", "c"]
    assert set(db.headline_uses().values()) == {2}


@pytest.mark.parametrize(
    ("value", "size"),
    [(1.5, "small"), (2.49, "small"), (2.5, "medium"), (3.99, "medium"), (4.0, "big")],
)
def test_size_edges(value: float, size: str) -> None:
    assert news.size_of(value) == size


@pytest.mark.parametrize(
    ("value", "percent", "size"),
    [
        (0.5, 19, "small"),
        (0.5, 20, "medium"),
        (0.5, 39, "medium"),
        (0.5, 40, "big"),
        (4.0, 5, "big"),
        (3.0, 25, "medium"),
    ],
)
def test_a_large_percentage_is_never_worded_small(value: float, percent: int, size: str) -> None:
    assert news.size_of(value, percent) == size


@pytest.mark.parametrize(
    ("price", "shown"),
    [
        (0.5, "0.5"),
        (6, "6.0"),
        (9.94, "9.9"),
        (9.96, "10"),
        (10, "10"),
        (143.4, "143"),
        (1234.5, "1,235"),
    ],
)
def test_one_price_formatter(price: float, shown: str) -> None:
    assert market.price_text(price) == shown


@pytest.mark.parametrize(
    ("old", "new", "shown"),
    [
        (104.3, 103.9, "104.3 \u2192 103.9"),
        (10.02, 9.96, "10.02 \u2192 9.96"),
        (5.04, 4.96, "5.04 \u2192 4.96"),
        (77, 66, "77 \u2192 66"),
    ],
)
def test_two_prices_never_read_the_same(old: float, new: float, shown: str) -> None:
    assert news._move_text(old, new) == f"{shown} \U0001f38b"


def test_the_market_lines_are_marked() -> None:
    claim = re.compile(r"^(Every|All|Everything)\b|\b(whole|entire)\b|\btogether\b|^All ")
    for lines in (headlines.MARKET_UP, headlines.MARKET_DOWN_TECH):
        assert len(lines) >= 5
        for line in lines:
            assert not claim.search(line)
            assert len(line) <= 110 and line.isascii()
            assert not set(line) & set("@*_~`|>#")
    assert all(claim.search(x) for x in headlines.MARKET_UP_ALL + headlines.MARKET_DOWN_TECH_ALL)


# Mystery stocks


async def test_nothing_about_a_mystery_hints_at_its_kind(
    world: World, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    stock = world.of_kind("mystery")
    monkeypatch.setitem(headlines.THEME_OF, stock.name, "food")
    monkeypatch.setitem(headlines.COMPANY, stock.name, (("x",), ("y",)))
    seen = []
    with caplog.at_level("DEBUG"):
        for kind in market.KINDS:
            for table in ("stock_news", "stock_events", "headline_uses"):
                world.db._conn.execute(f"DELETE FROM {table}")
            world.db._conn.execute("UPDATE stocks SET kind = ? WHERE id = ?", (kind, stock.id))
            world.news._rng = random.Random(1)
            world.move(stock, -0.2)
            world.waiting((stock, True))
            sent = await world.run(
                FOUR, ev("arrival", FOUR, stock), ev("rumor", FOUR, stock, good=True)
            )
            # The next day's paper has its price story: today's told it as an arrival.
            world.waiting()
            sent += await world.run(FOUR + 24 * 3600)
            seen.append([text(e) for e in sent])
    assert seen[0] == seen[1] == seen[2]
    today, tomorrow = (stories(discord.Embed.from_dict(json.loads(x))) for x in seen[0])
    [arrival, rumor], [company] = today, tomorrow
    assert "Mystery" in arrival[1]
    # Scored and worded on the tech scale, whatever it really is.
    assert any(company[0].startswith(f"{stock.name} {v} 20% ") for v in news.DOWN_VERBS["big"])
    assert any(company[0].endswith(line) for line in headlines.GENERIC_BAD)
    assert rumor[1].startswith("Rumor")
    assert not any(kind in caplog.text for kind in market.KINDS)


# Posting


async def test_the_opening_is_posted_once_ever(world: World) -> None:
    await world.news.start()
    await NewsService(world.bot, clock=world.clock).start()
    [embed] = world.channel.sent
    assert embed.title == "The stock market is open"


async def test_with_background_jobs_off_nothing_is_stored_or_posted(db: Database) -> None:
    world = World(db, now=FOUR - 3600, jobs=False)
    world.move_all(0.2)
    await world.news.start()
    assert world.tick(FOUR, ev("shock", FOUR, good=True)) is None
    assert world.rows() == [] and world.events() == [] and world.channel.sent == []


async def test_the_paper_is_stored_before_anything_is_awaited(world: World) -> None:
    world.move_all(0.1)
    sending = world.tick(FOUR)
    assert [r["day"] for r in world.rows()] == ["2027-01-04"]
    assert world.channel.sent == []
    sending.close()


async def test_recording_stores_without_sending_and_joins_a_transaction(world: World) -> None:
    world.move_all(0.1)
    with world.db.transaction():
        world.news.record(Tick(FOUR // 3600, 1, ()))
    assert len(world.papers()) == 1
    assert world.channel.sent == []


async def test_a_restart_sends_what_was_queued_once(world: World) -> None:
    world.queue("2027-01-03")
    await NewsService(world.bot, clock=world.clock).start()
    await NewsService(world.bot, clock=world.clock).start()
    assert [e.title for e in world.channel.sent] == ["2027-01-03", "The stock market is open"]


@pytest.mark.parametrize("arrives", [True, False])
async def test_a_process_death_mid_send_neither_loses_nor_doubles_the_paper(
    world: World, arrives: bool
) -> None:
    world.queue("a")
    world.channel.error, world.channel.arrives = asyncio.CancelledError(), arrives
    with pytest.raises(asyncio.CancelledError):
        await world.news.flush()
    world.channel.error = None
    world.restart()
    await world.news.flush()
    assert [e.title for e in world.channel.sent] == ["a"]
    assert world.db.unsent_stock_news() == []


async def test_two_flushes_at_once_send_each_message_once(world: World) -> None:
    world.queue("a")
    await asyncio.gather(world.news.flush(), world.news.flush())
    assert len(world.channel.sent) == 1


class SlowChannel(Channel):
    """The first send takes longer than the ones after it."""

    calls = 0

    async def send(self, *, embed: discord.Embed, nonce: str) -> None:
        self.calls += 1
        for _ in range(20 if self.calls == 1 else 1):
            await asyncio.sleep(0)
        self.sent.append(embed)


async def test_messages_go_out_in_order(world: World) -> None:
    world.channel = SlowChannel()
    world.queue("a", "b")
    await asyncio.gather(world.news.flush(), world.news.flush())
    assert [e.title for e in world.channel.sent] == ["a", "b"]


async def test_messages_wait_for_the_channel(world: World) -> None:
    world.db.set_setting(NEWS_CHANNEL_KEY, "1")
    world.queue("a")
    await world.news.flush()
    assert world.db.unsent_stock_news()
    world.db.set_setting(NEWS_CHANNEL_KEY, str(CHANNEL))
    await world.news.flush()
    assert len(world.channel.sent) == 1


@pytest.mark.parametrize(("hours_late", "posts"), [(5, 1), (6, 0)])
async def test_a_paper_hours_late_is_dropped(
    world: World, hours_late: int, posts: int
) -> None:
    world.queue("a")
    world.now += hours_late * 3600
    await world.news.flush()
    assert len(world.channel.sent) == posts
    assert world.db.unsent_stock_news() == []


def http_error(cls: type[discord.HTTPException], status: int) -> discord.HTTPException:
    return cls(SimpleNamespace(status=status, reason="no"), "no")


UNREACHABLE = aiohttp.ClientConnectorError(
    SimpleNamespace(host="discord.com", port=443, ssl=True),  # type: ignore[arg-type]
    OSError(101, "unreachable"),
)


class Sleeps:
    """A sleep that lasts until the test wakes it."""

    def __init__(self) -> None:
        self.waits: list[float] = []
        self._wake = asyncio.Event()

    async def __call__(self, seconds: float) -> None:
        self.waits.append(seconds)
        await self._wake.wait()
        self._wake.clear()

    async def wake(self) -> None:
        self._wake.set()
        for _ in range(10):
            await asyncio.sleep(0)


@pytest.fixture
async def sleeps(world: World) -> AsyncIterator[Sleeps]:
    sleeps = Sleeps()
    world.news = NewsService(world.bot, clock=world.clock, sleep=sleeps, rng=random.Random(9))
    yield sleeps
    await world.news.close()


@pytest.mark.parametrize(
    "error",
    [
        UNREACHABLE,
        http_error(discord.Forbidden, 403),
        http_error(discord.NotFound, 404),
        http_error(discord.HTTPException, 429),
        discord.RateLimited(5),
    ],
    ids=["no connection", "403", "404", "429", "rate limited"],
)
async def test_a_post_that_never_arrived_is_retried_in_order(
    world: World, sleeps: Sleeps, error: Exception
) -> None:
    world.channel.error = error
    world.queue("a", "b")
    await world.news.flush()
    # Stopped at the first, so that the second can't overtake it.
    assert len(world.channel.nonces) == 1
    assert len(world.db.unsent_stock_news()) == 2
    await world.news.flush()
    await sleeps.wake()
    # Still failing: the same single retry waits again.
    assert sleeps.waits == [news.RETRY_S, news.RETRY_S]
    world.channel.error = None
    await sleeps.wake()
    assert [e.title for e in world.channel.sent] == ["a", "b"]
    assert len(set(world.channel.nonces[:-1])) == 1
    assert world.channel.nonces[-1] != world.channel.nonces[0]
    assert len(sleeps.waits) == 2


async def test_a_later_failure_gets_a_new_retry(world: World, sleeps: Sleeps) -> None:
    for day in ("a", "b"):
        world.channel.error = UNREACHABLE
        world.queue(day)
        await world.news.flush()
        await asyncio.sleep(0)
        world.channel.error = None
        await sleeps.wake()
    assert len(world.channel.sent) == 2


async def test_close_cancels_the_retry_and_allows_no_other(world: World, sleeps: Sleeps) -> None:
    world.channel.error = UNREACHABLE
    world.queue("a")
    await world.news.flush()
    retry = world.news._retry
    assert retry is not None and not retry.done()
    await world.news.close()
    assert retry.cancelled()
    await world.news.flush()
    assert world.news._retry is None


@pytest.mark.parametrize("arrives", [True, False])
@pytest.mark.parametrize(
    "error",
    [
        TimeoutError(),
        aiohttp.ServerDisconnectedError(),
        ConnectionResetError(104, "reset"),
        http_error(discord.DiscordServerError, 503),
    ],
    ids=["timeout", "dropped", "reset", "503"],
)
async def test_an_unclear_failure_is_looked_up_before_trying_again(
    world: World, sleeps: Sleeps, error: Exception, arrives: bool
) -> None:
    world.channel.error, world.channel.arrives = error, arrives
    world.queue("a", "b")
    await world.news.flush()
    world.channel.error = None
    await sleeps.wake()
    assert [e.title for e in world.channel.sent] == ["a", "b"]
    assert world.db.unsent_stock_news() == []


async def test_nothing_is_sent_again_while_the_channel_cannot_be_read(
    world: World, sleeps: Sleeps
) -> None:
    world.channel.error, world.channel.arrives = TimeoutError(), True
    world.queue("a")
    await world.news.flush()
    world.channel.error, world.channel.history_error = None, UNREACHABLE
    await sleeps.wake()
    world.channel.history_error = None
    await sleeps.wake()
    assert len(world.channel.sent) == 1 and world.db.unsent_stock_news() == []


async def test_only_pandas_own_message_counts_as_the_paper(world: World, sleeps: Sleeps) -> None:
    world.channel.error = TimeoutError()
    world.queue("a")
    await world.news.flush()
    copy = discord.Embed.from_dict(json.loads(world.rows()[0]["text"]))
    world.channel.others = [
        SimpleNamespace(author=SimpleNamespace(id=99), embeds=[copy]),
        SimpleNamespace(author=SimpleNamespace(id=PANDA), embeds=[discord.Embed(title="z")]),
    ]
    world.channel.error = None
    await sleeps.wake()
    assert len(world.channel.sent) == 1


async def test_a_message_discord_rejects_does_not_hold_up_the_rest(world: World) -> None:
    world.channel.error = http_error(discord.HTTPException, 400)
    world.queue("a", "b")
    await world.news.flush()
    assert len(world.channel.nonces) == 2 and world.db.unsent_stock_news() == []


async def test_a_late_paper_that_did_arrive_keeps_its_deaths(world: World) -> None:
    stock = world.named("Teslaw")
    end(world, stock, "died", 0.0, FOUR)
    world.channel.error, world.channel.arrives = TimeoutError(), True
    await world.tick(FOUR, ev("death", FOUR, stock))
    await world.news.close()
    world.channel.error = None
    world.now = FOUR + 7 * 3600
    await world.news.flush()
    assert len(world.channel.sent) == 1
    assert [e["paper_id"] is None for e in world.events() if e["kind"] == "death"] == [False]


async def test_the_opening_is_never_too_old(world: World) -> None:
    world.channel.error = UNREACHABLE
    await world.news.start()
    await world.news.close()
    world.channel.error = None
    world.now += 3 * 86400
    await NewsService(world.bot, clock=world.clock).start()
    assert [e.title for e in world.channel.sent] == ["The stock market is open"]


async def test_a_paper_that_never_went_out_leaves_its_deaths_to_the_next(world: World) -> None:
    stock = world.named("Teslaw")
    end(world, stock, "died", 0.0, FOUR)
    channel, world.channel = world.channel, None
    await world.tick(FOUR, ev("death", FOUR, stock))
    world.channel = channel
    world.move_all(0.05, 0.05)
    [paper] = await world.run(FOUR + 24 * 3600)
    assert "Teslaw" in text(paper)
    assert [e["paper_id"] is None for e in world.events() if e["kind"] == "death"] == [False]


async def test_a_paper_dropped_by_the_sender_frees_its_deaths(world: World) -> None:
    stock = world.named("Teslaw")
    end(world, stock, "died", 0.0, FOUR)
    channel, world.channel = world.channel, None
    await world.tick(FOUR, ev("death", FOUR, stock))
    world.channel = channel
    world.now = FOUR + 25 * 3600
    await world.news.flush()
    assert world.channel.sent == []
    assert [e["paper_id"] for e in world.events() if e["kind"] == "death"] == [None]


async def test_an_arrival_or_a_rumored_stock_gets_no_company_story_too(world: World) -> None:
    new, rumored, third, fourth = world.move_all(0.9, 0.8, 0.05, 0.05)
    world.waiting((rumored, True))
    told = await world.paper(
        FOUR, ev("arrival", FOUR - 3600, new), ev("rumor", FOUR, rumored, good=True)
    )
    company = [name for name, value in told if "\u2192" in value]
    assert len(company) == 2
    assert not any(name.startswith((new.name, rumored.name)) for name in company)
