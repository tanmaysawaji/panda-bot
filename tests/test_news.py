"""news.py: choosing the market's posts, and sending each one once."""

from __future__ import annotations

import asyncio
import json
import random
import sqlite3
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import headlines, market, news
from panda.activity import PACIFIC
from panda.db import Database
from panda.news import NewsService
from panda.setup import NEWS_CHANNEL_KEY
from panda.stocks import StockService, Tick

CHANNEL = 55


def at(*args: int) -> int:
    return int(datetime(*args, tzinfo=PACIFIC).timestamp())


# A Monday noon.
NOON = at(2027, 1, 4, 12)


class Channel:
    def __init__(self) -> None:
        self.sent: list[discord.Embed] = []
        self.error: BaseException | None = None

    async def send(self, *, embed: discord.Embed) -> None:
        if self.error is not None:
            raise self.error
        self.sent.append(embed)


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
        )
        db.set_setting(NEWS_CHANNEL_KEY, str(CHANNEL))
        self.stocks = StockService(self.bot, clock=self.clock, rng=random.Random(4))
        self.bot.stocks = self.stocks
        self.stocks.seed()
        self.news = NewsService(self.bot, clock=self.clock, rng=random.Random(9))

    def clock(self) -> float:
        return self.now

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

    def rows(self) -> list[Any]:
        return self.db._conn.execute("SELECT * FROM stock_news ORDER BY id").fetchall()

    def posted(self, kind: str, when: int, stock_id: int | None = None) -> None:
        """An earlier post that has been sent."""
        self.db.add_stock_news(kind, stock_id, "{}", when)
        self.db._conn.execute("UPDATE stock_news SET posted_at = at")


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
    for stock in w.stocks.live_stocks():
        w.move(stock, 0.0)
    return w


def text(embed: discord.Embed) -> str:
    return json.dumps(embed.to_dict(), ensure_ascii=False)


# Scoring and company news


@pytest.mark.parametrize(
    ("value", "size"),
    [(1.5, "small"), (2.49, "small"), (2.5, "medium"), (3.99, "medium"), (4.0, "big")],
)
def test_size_edges(value: float, size: str) -> None:
    assert news.size_of(value) == size


@pytest.mark.parametrize(
    ("kind", "vol"), [("stable", 0.009), ("tech", 0.028), ("mystery", 0.028), ("meme", 0.10)]
)
def test_each_kind_is_scored_by_its_typical_day(kind: str, vol: float) -> None:
    assert news.score(-3 * vol, kind) == pytest.approx(3)


async def test_company_news_looks_like_the_prototype(world: World) -> None:
    stock = world.named("Teslaw")
    world.move(stock, -0.14, 66)
    [embed] = await world.run(NOON)
    assert embed.author.name == "Big dip"
    assert embed.colour.value == news.RED
    assert embed.title.startswith("Teslaw ")
    assert any(f"Teslaw {v} 14% " in embed.title for v in news.DOWN_VERBS["big"])
    assert embed.description == "77 \u2192 66 \U0001f38b"


@pytest.mark.parametrize(("change", "posts"), [(0.0181, 1), (0.0179, 0), (-0.0181, 1)])
async def test_company_news_needs_a_score(world: World, change: float, posts: int) -> None:
    world.move(world.of_kind("stable"), change)
    assert len(await world.run(NOON)) == posts


async def test_the_highest_score_wins_not_the_biggest_percentage(world: World) -> None:
    world.move(world.of_kind("meme"), 0.20)
    world.move(world.of_kind("stable"), 0.03)
    [embed] = await world.run(NOON)
    assert embed.title.startswith(world.of_kind("stable").name)


@pytest.mark.parametrize(("hour", "posts"), [(8, 0), (9, 1), (21, 1), (22, 0), (3, 0)])
async def test_company_news_keeps_quiet_hours(world: World, hour: int, posts: int) -> None:
    when = at(2027, 1, 4, hour)
    world.move(world.named("Teslaw"), 0.2)
    world.posted("rumor", at(2027, 1, 4, 0))
    world.posted("rumor", at(2027, 1, 4, 0))
    assert len(await world.run(when)) == posts


@pytest.mark.parametrize(("ago", "posts"), [(2, 0), (3, 1)])
async def test_company_posts_are_three_hours_apart(world: World, ago: int, posts: int) -> None:
    world.posted("company", NOON - ago * 3600, 999)
    world.move(world.named("Teslaw"), 0.2)
    assert len(await world.run(NOON)) == posts


@pytest.mark.parametrize(("ago", "posts"), [(23, 0), (24, 1)])
async def test_one_company_post_per_stock_a_day(world: World, ago: int, posts: int) -> None:
    stock = world.named("Teslaw")
    world.posted("company", NOON - ago * 3600, stock.id)
    world.move(stock, 0.2)
    assert len(await world.run(NOON)) == posts


@pytest.mark.parametrize(("earlier", "posts"), [(2, 1), (3, 0)])
async def test_company_news_stops_at_the_limit(world: World, earlier: int, posts: int) -> None:
    for _ in range(earlier):
        world.posted("death", at(2027, 1, 4, 1))
    world.move(world.named("Teslaw"), 0.2)
    assert len(await world.run(NOON)) == posts


async def test_the_day_is_the_pacific_day(world: World) -> None:
    for _ in range(4):
        world.posted("death", at(2027, 1, 3, 23))
    world.posted("open", at(2027, 1, 4, 1))
    for _ in range(2):
        world.posted("death", at(2027, 1, 4, 1))
    world.move(world.named("Teslaw"), 0.2)
    assert len(await world.run(at(2027, 1, 4, 9))) == 1


@pytest.mark.parametrize(
    ("hour", "earlier", "posts"),
    [(18, 0, 1), (18, 1, 1), (18, 2, 0), (17, 0, 0), (19, 0, 0)],
)
async def test_the_six_pm_minimum(world: World, hour: int, earlier: int, posts: int) -> None:
    for _ in range(earlier):
        world.posted("company", at(2027, 1, 4, 17), 999)
    # A score far below the threshold.
    world.move(world.named("Teslaw"), 0.012)
    sent = await world.run(at(2027, 1, 4, hour))
    assert len(sent) == posts
    if sent:
        assert sent[0].author.name == "Small jump"


async def test_a_move_that_rounds_to_nothing_is_never_posted(world: World) -> None:
    world.move(world.named("Teslaw"), 0.004)
    assert await world.run(at(2027, 1, 4, 18)) == []


@pytest.mark.parametrize(
    "day", [(2027, 3, 14), (2027, 11, 7)], ids=["spring forward", "fall back"]
)
async def test_hours_and_days_hold_on_dst_days(world: World, day: tuple[int, int, int]) -> None:
    stock = world.named("Teslaw")
    world.move(stock, 0.012)
    assert await world.run(at(*day, 17)) == []
    assert len(await world.run(at(*day, 18))) == 1
    other = world.named("NapFlix")
    world.move(other, 0.2)
    world.db._conn.execute("DELETE FROM stock_news")
    for _ in range(4):
        # 11pm the night before belongs to that day, even 23 or 25 hours long.
        world.posted("death", at(*day, 0) - 3600)
    assert await world.run(at(*day, 8)) == []
    assert len(await world.run(at(*day, 9))) == 1
    world.db._conn.execute("DELETE FROM stock_news")
    for _ in range(4):
        world.posted("death", at(*day, 23))
    assert await world.run(at(*day, 12)) == []


async def test_a_meme_crash_posts_at_any_hour(world: World) -> None:
    night = at(2027, 1, 4, 3)
    meme = world.of_kind("meme")
    world.move(meme, 0.5, 30)
    world.posted("company", night - 3600, 999)
    [embed] = await world.run(night, ev("crash", night, meme, change=-0.92))
    assert any(f"{meme.name} {v} 92% " in embed.title for v in news.DOWN_VERBS["big"])
    assert embed.description == "375 \u2192 30 \U0001f38b"


async def test_a_tech_crash_waits_for_the_morning(world: World) -> None:
    night = at(2027, 1, 4, 3)
    tech = world.of_kind("tech")
    world.move(tech, -0.5)
    assert await world.run(night, ev("crash", night, tech, change=-0.5)) == []


@pytest.mark.parametrize(("earlier", "posts"), [(3, 1), (4, 0)])
async def test_a_meme_crash_gets_one_post_past_the_limit(
    world: World, earlier: int, posts: int
) -> None:
    meme = world.of_kind("meme")
    for _ in range(earlier):
        world.posted("death", at(2027, 1, 4, 1))
    world.move(meme, -0.9)
    assert len(await world.run(NOON, ev("crash", NOON, meme, change=-0.9))) == posts


async def test_after_downtime_company_news_is_only_for_the_final_hour(world: World) -> None:
    night = at(2027, 1, 4, 3)
    meme = world.of_kind("meme")
    world.move(meme, 0.0)
    missed = ev("crash", night - 3600, meme, change=-0.9)
    assert await world.run(night, missed, hours=5) == []


# The other kinds


def end(world: World, stock: Any, kind: str, price: float, when: int) -> None:
    world.db.end_stock(stock.id, price, when, kind)


async def test_a_death_post(world: World) -> None:
    stock = world.named("Teslaw")
    end(world, stock, "died", 0.0, NOON)
    [embed] = await world.run(NOON, ev("death", NOON, stock))
    assert embed.author.name == "Obituary"
    assert embed.title.startswith("Teslaw, January 4 to January 4. ")
    assert embed.description == "Everyone holding it lost what they put in."


async def test_a_buyout_says_the_price_paid(world: World) -> None:
    stock = world.of_kind("mystery")
    end(world, stock, "bought", 143.4, NOON)
    [embed] = await world.run(NOON, ev("buyout", NOON, stock))
    assert embed.author.name == "Buyout"
    assert stock.name in embed.title
    assert embed.description == "143 \U0001f38b a share."


async def test_one_arrival_and_several(world: World) -> None:
    meme, mystery = world.of_kind("meme"), world.of_kind("mystery")
    [one] = await world.run(NOON, ev("arrival", NOON, meme))
    assert one.author.name == "New arrival"
    assert meme.name in one.title
    assert one.description == "Meme \u26a0\ufe0f \u00b7 starts at 100 \U0001f38b"
    [both] = await world.run(
        NOON + 3600, ev("arrival", NOON + 3600, meme), ev("arrival", NOON + 3600, mystery)
    )
    assert both.author.name == "New arrivals"
    assert [meme.name in both.fields[0].name, mystery.name in both.fields[1].name] == [True, True]
    assert both.fields[1].value == "Mystery \u00b7 starts at 100 \U0001f38b"


@pytest.mark.parametrize("good", [True, False])
async def test_a_market_post(world: World, good: bool) -> None:
    for stock in world.stocks.live_stocks():
        if good or stock.kind == "tech":
            world.move(stock, 0.01 if good else -0.01)
    sent = await world.run(at(2027, 1, 4, 3), ev("shock", at(2027, 1, 4, 3), good=good))
    [embed] = sent
    assert embed.author.name == "Whole market"
    lines = headlines.MARKET_UP if good else headlines.MARKET_DOWN_TECH
    assert embed.title in lines
    expected = "All 20 stocks are up today." if good else "All 9 tech stocks are down today."
    assert embed.description == expected


async def test_a_market_post_counts_only_what_moved(world: World) -> None:
    world.move(world.of_kind("tech"), -0.1)
    [embed, *_] = await world.run(at(2027, 1, 4, 3), ev("shock", at(2027, 1, 4, 3), good=False))
    assert embed.description == "1 of 9 tech stocks are down today."


async def test_always_posts_ignore_the_limit_and_the_hours(world: World) -> None:
    night = at(2027, 1, 4, 3)
    for _ in range(4):
        world.posted("death", at(2027, 1, 4, 1))
    stock = world.named("Teslaw")
    end(world, stock, "died", 0.0, night)
    sent = await world.run(night, ev("death", night, stock), ev("shock", night, good=True))
    assert len(sent) == 2


@pytest.mark.parametrize(("earlier", "posts"), [(2, 1), (3, 0)])
async def test_rumors_fill_up_to_the_limit(world: World, earlier: int, posts: int) -> None:
    for _ in range(earlier):
        world.posted("death", at(2027, 1, 4, 1))
    stock = world.of_kind("tech")
    sent = await world.run(NOON, ev("rumor", NOON, stock, good=True))
    assert len(sent) == posts
    if sent:
        assert sent[0].author.name == "Rumor \U0001f440"
        assert sent[0].title in [x.format(name=stock.name) for x in headlines.RUMORS_GOOD]
        assert sent[0].description == "This may mean something. It may also mean nothing."


async def test_a_bad_rumor_uses_the_bad_lines(world: World) -> None:
    stock = world.of_kind("meme")
    [embed] = await world.run(NOON, ev("rumor", NOON, stock, good=False))
    assert embed.title in [x.format(name=stock.name) for x in headlines.RUMORS_BAD]


async def test_a_rumor_already_settled_is_not_posted(world: World) -> None:
    stock = world.of_kind("tech")
    later = NOON + 8 * 3600
    result = ev("rumor_result", later, stock, good=True, outcome="true", change=0.1)
    assert await world.run(later, ev("rumor", NOON, stock, good=True), result, hours=9) == []


async def test_a_rumor_about_a_stock_that_has_gone_is_not_posted(world: World) -> None:
    stock = world.of_kind("tech")
    end(world, stock, "died", 0.0, NOON)
    assert await world.run(NOON, ev("rumor", NOON, stock, good=True)) == []


@pytest.mark.parametrize(("hours_old", "posts"), [(24, 1), (25, 0)])
async def test_old_events_are_dropped(world: World, hours_old: int, posts: int) -> None:
    stock = world.named("Teslaw")
    end(world, stock, "died", 0.0, NOON)
    death = ev("death", NOON - hours_old * 3600, stock)
    assert len(await world.run(NOON, death, hours=30)) == posts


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
    assert world.news._reasons(world.named(name), up=False) is expected


async def test_a_missing_level_falls_to_general(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(headlines, "COMPANY", {})
    world.news._rng = SimpleNamespace(random=lambda: 0.1)  # type: ignore[assignment]
    assert world.news._reasons(world.named("Teslaw"), up=True) is headlines.GENERIC_GOOD


async def test_no_line_repeats_until_all_have_been_used(db: Database) -> None:
    world = World(db)
    lines = ("a", "b", "c")
    first = [world.news._pick(lines) for _ in range(3)]
    second = [world.news._pick(lines) for _ in range(3)]
    assert sorted(first) == sorted(second) == ["a", "b", "c"]
    assert set(db.headline_uses().values()) == {2}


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
            world.db._conn.execute("DELETE FROM stock_news")
            world.db._conn.execute("DELETE FROM headline_uses")
            world.db._conn.execute("UPDATE stocks SET kind = ? WHERE id = ?", (kind, stock.id))
            world.news._rng = random.Random(1)
            world.move(stock, -0.2)
            crash = ev("crash", NOON, stock, change=-0.9)
            rumor = ev("rumor", NOON, stock, good=True)
            arrival = ev("arrival", NOON, stock)
            seen.append([text(e) for e in await world.run(NOON, arrival, rumor, crash)])
    assert seen[0] == seen[1] == seen[2]
    company = json.loads(seen[0][-1])
    # Scored on the tech scale: 20% is over 4 typical days, whatever it really is.
    assert company["author"]["name"] == "Big dip"
    assert any(company["title"].endswith(line) for line in headlines.GENERIC_BAD)
    assert not any(kind in caplog.text for kind in market.KINDS)


# Posting


async def test_the_opening_is_posted_once_ever(world: World) -> None:
    await world.news.start()
    await NewsService(world.bot, clock=world.clock).start()
    [embed] = world.channel.sent
    assert embed.title == "The stock market is open"


async def test_with_background_jobs_off_nothing_is_stored_or_posted(db: Database) -> None:
    world = World(db, jobs=False)
    await world.news.start()
    assert world.tick(NOON, ev("shock", NOON, good=True)) is None
    assert world.rows() == [] and world.channel.sent == []


async def test_posts_are_stored_before_anything_is_awaited(world: World) -> None:
    sending = world.tick(NOON, ev("shock", NOON, good=True))
    assert [r["kind"] for r in world.rows()] == ["market"]
    assert world.channel.sent == []
    sending.close()


async def test_a_real_tick_reaches_the_channel(db: Database) -> None:
    world = World(db)
    for _ in range(72):
        world.now += 3600
        world.stocks.tick()
        await world.news.flush()
    await world.stocks.close()
    assert world.channel.sent
    assert len(world.channel.sent) == len(world.rows())


async def test_a_restart_sends_what_was_queued_once(world: World) -> None:
    world.tick(NOON, ev("shock", NOON, good=True)).close()
    await NewsService(world.bot, clock=world.clock).start()
    await NewsService(world.bot, clock=world.clock).start()
    assert [e.author.name for e in world.channel.sent] == ["Market open", "Whole market"][::-1]


async def test_a_crash_between_claim_and_send_does_not_post_twice(world: World) -> None:
    world.channel.error = RuntimeError("power cut")
    with pytest.raises(RuntimeError):
        await world.run(NOON, ev("shock", NOON, good=True))
    world.channel.error = None
    await world.news.flush()
    assert world.channel.sent == []


async def test_two_flushes_at_once_send_each_post_once(world: World) -> None:
    sending = world.tick(NOON, ev("shock", NOON, good=True))
    await asyncio.gather(sending, world.news.flush())
    assert len(world.channel.sent) == 1


class SlowChannel(Channel):
    """The first send takes longer than the ones after it."""

    calls = 0

    async def send(self, *, embed: discord.Embed) -> None:
        self.calls += 1
        for _ in range(20 if self.calls == 1 else 1):
            await asyncio.sleep(0)
        self.sent.append(embed)


async def test_another_sender_cannot_send_a_claimed_post(world: World) -> None:
    world.channel = SlowChannel()
    sending = world.tick(NOON, ev("shock", NOON, good=True), ev("shock", NOON, good=False))
    other = NewsService(world.bot, clock=world.clock)
    await asyncio.gather(sending, other.flush())
    assert len(world.channel.sent) == 2


async def test_posts_go_out_in_order(world: World) -> None:
    world.channel = SlowChannel()
    sending = world.tick(NOON, ev("shock", NOON, good=True), ev("shock", NOON, good=False))
    await asyncio.gather(sending, world.news.flush())
    assert [e.colour.value for e in world.channel.sent] == [news.GREEN, news.RED]


async def test_a_listed_stock_never_reads_as_down_100(world: World) -> None:
    world.move(world.of_kind("meme"), -0.999, 1)
    [embed] = await world.run(NOON)
    assert " 99% " in embed.title


async def test_recording_stores_without_sending_and_joins_a_transaction(world: World) -> None:
    with world.db.transaction():
        world.news.record(Tick(NOON // 3600, 1, (ev("shock", NOON, good=True),)))
    assert [r["kind"] for r in world.rows()] == ["market"]
    assert world.channel.sent == []


async def test_a_cheap_stock_shows_a_decimal(world: World) -> None:
    world.move(world.of_kind("meme"), -0.5, 3.2)
    [embed] = await world.run(NOON)
    assert embed.description == "6.4 \u2192 3.2 \U0001f38b"


async def test_a_claimed_post_is_not_sent(world: World) -> None:
    sending = world.tick(NOON, ev("shock", NOON, good=True))
    rows = world.db.unsent_stock_news()
    assert world.db.claim_stock_news(rows[0]["id"], NOON)
    assert not world.db.claim_stock_news(rows[0]["id"], NOON)
    sending.close()


async def test_a_refused_send_is_logged_and_the_rest_still_go(
    world: World, caplog: pytest.LogCaptureFixture
) -> None:
    calls = []

    async def send(*, embed: discord.Embed) -> None:
        calls.append(embed)
        if len(calls) == 1:
            raise discord.HTTPException(SimpleNamespace(status=500, reason="no"), "no")

    world.channel.send = send  # type: ignore[method-assign]
    await world.run(NOON, ev("shock", NOON, good=True), ev("shock", NOON, good=True))
    assert len(calls) == 2
    assert "could not post" in caplog.text


async def test_posts_wait_for_the_channel(world: World) -> None:
    world.db.set_setting(NEWS_CHANNEL_KEY, "1")
    await world.run(NOON, ev("shock", NOON, good=True))
    assert world.db.unsent_stock_news()
    world.db.set_setting(NEWS_CHANNEL_KEY, str(CHANNEL))
    await world.news.flush()
    assert len(world.channel.sent) == 1


@pytest.mark.parametrize(("hours_late", "posts"), [(24, 1), (25, 0)])
async def test_a_queued_post_over_a_day_old_is_dropped(
    world: World, hours_late: int, posts: int
) -> None:
    world.tick(NOON, ev("shock", NOON, good=True)).close()
    world.now = NOON + hours_late * 3600
    await world.news.flush()
    assert len(world.channel.sent) == posts
    assert world.db.unsent_stock_news() == []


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
            other.execute("SELECT COUNT(*) FROM stock_news WHERE kind = 'death'").fetchone()[0]
        )
    )
    # The services subscribe first, so drop the news' own listener: nothing it does counts.
    world.stocks._listeners = world.stocks._listeners[1:]
    world.stocks.tick()
    other.close()
    assert seen == [1]
    assert world.stocks.stock(stock.id).ended == "died"


async def test_a_news_bug_does_not_stop_the_market(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    stock = _die(world)
    monkeypatch.setattr(news.NewsService, "_choose_company", lambda *_: 1 / 0)
    world.stocks.tick()
    assert world.stocks.stock(stock.id).ended == "died"
    assert world.rows() == []
