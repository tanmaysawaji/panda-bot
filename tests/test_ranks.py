"""Ranks once a day at 8pm, the commands that show the valuation, and the recap's traders."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from typing import Any

import pytest

from panda import db as db_module
from panda.bamboo import RANK_DAY_KEY, TIERS, BambooService, tier_down_text
from panda.db import MIGRATIONS, Database
from panda.recap import RecapService, build_recap
from tests.interaction_fakes import FakeInteraction, FakeUser
from tests.test_bamboo import (
    FakeClientBot,
    FakeGuild,
    FakeMember,
    give,
    grant_cog,
    message,
    pacific,
    reply,
    voice_room,
)
from tests.test_recap import SUNDAY, FakeChannel, fields, guild_of
from tests.valorant_fakes import Clock


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting("commands_channel_id", "700")
    yield database
    database.close()


@pytest.fixture
def guild() -> FakeGuild:
    return FakeGuild()


@pytest.fixture
def clock() -> Clock:
    return Clock(pacific(2026, 12, 24, 19, 59))


@pytest.fixture
def service(db: Database, guild: FakeGuild, clock: Clock) -> BambooService:
    bot = FakeClientBot(db, guild)
    return BambooService(bot, clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]


def role_names(member: FakeMember) -> list[str]:
    return [r.name for r in member.roles]


def hold(db: Database, user_id: int, price: float, shares: float, slot: int = 3) -> int:
    stock_id = db.add_stock(
        name=f"Stock {slot}", kind="tech", mystery=False, slot=slot, price=price,
        state="{}", listed_at=0, buyout_at=None,
    )
    db.set_stock_holding(user_id, stock_id, shares, 100)
    return stock_id


async def seeded(service: BambooService, guild: FakeGuild) -> None:
    """The first deploy, some afternoon before."""
    await service.reconcile(guild)  # type: ignore[arg-type]


async def test_the_first_run_stores_ranks_and_posts_nothing(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    await seeded(service, guild)
    db._conn.execute("DELETE FROM bamboo_ranks")
    db.delete_setting(RANK_DAY_KEY)
    ann = FakeMember(1, roles=[guild.role("Regular")])
    bob = FakeMember(2)
    guild.members += [ann, bob]
    give(db, 1, 12_000)
    give(db, 2, 70_000)
    clock.t = pacific(2026, 12, 24, 20, 1)
    await service.daily_ranks()
    assert guild.text.sent == [] and ann.calls == []
    assert db.bamboo_ranks() == {1: "Regular", 2: "Veteran"}
    await service.daily_ranks()
    assert guild.text.sent == []


async def test_the_first_startup_keeps_every_role_that_production_members_hold(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    await seeded(service, guild)
    db._conn.execute("DELETE FROM bamboo_ranks")
    db.delete_setting(RANK_DAY_KEY)
    ann = FakeMember(1, roles=[guild.role("Regular")])
    guild.members.append(ann)
    give(db, 1, 12_000)
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert role_names(ann) == ["Regular"] and ann.calls == []
    assert guild.text.sent == []


async def test_earning_and_spending_move_no_rank_before_8pm(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    await seeded(service, guild)
    ann, bob = FakeMember(1), FakeMember(2)
    voice_room(guild, 1, ann, bob)
    give(db, 1, 9_990)
    await service.add(1, 5_000, "grant")
    await service.spend(2, 1, "bet")
    await service.tick()
    await service.on_message(message(ann, guild))
    await service.daily_ranks()
    assert ann.calls == [] and bob.calls == [] and guild.text.sent == []
    assert db.bamboo_ranks() == {}


async def test_8pm_announces_every_promotion_and_demotion(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    ann, bob, cat, dan = (FakeMember(n) for n in (1, 2, 3, 4))
    guild.members += [ann, bob, cat, dan]
    give(db, 2, 70_000)
    give(db, 3, 2_000)
    give(db, 4, 2_000)
    await seeded(service, guild)
    give(db, 1, 145_000)
    await service.spend(2, 58_000, "bet")
    await service.spend(3, 1_000, "bet")
    clock.t = pacific(2026, 12, 24, 20, 0)
    await service.daily_ranks()
    assert guild.text.sent == [
        "<@1> is now an **Elite**.",
        "<@2> dropped to **Regular**.",
        "<@3> dropped out of the ranks.",
    ]
    assert [role_names(m) for m in (ann, bob, cat, dan)] == [
        ["Elite"], ["Regular"], [], ["Rookie"]
    ]
    # Once a day: nothing more tonight, however much changes.
    give(db, 4, 700_000)
    clock.t += 3600
    await service.daily_ranks()
    assert len(guild.text.sent) == 3
    clock.t = pacific(2026, 12, 25, 20, 0)
    await service.daily_ranks()
    assert guild.text.sent[3:] == ["<@4> is now an **Immortal**."]


async def test_the_rank_counts_stocks_at_that_hours_prices(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await seeded(service, guild)
    give(db, 1, 1_000)
    stock_id = hold(db, 1, price=10.0, shares=100)
    ticks: list[int] = []

    def tick() -> None:
        ticks.append(1)
        db.save_stock(stock_id, 90.0, "{}")

    service._bot.stocks.tick = tick  # type: ignore[method-assign]
    clock.t = pacific(2026, 12, 24, 20, 0)
    await service.daily_ranks()
    assert ticks == [1]
    assert db.bamboo_ranks() == {1: "Regular"}


@pytest.mark.parametrize(
    ("start", "posts"),
    [((2026, 12, 24, 23, 59), 1), ((2026, 12, 25, 0, 1), 0), ((2026, 12, 25, 19, 59), 0)],
)
async def test_a_missed_8pm_is_made_up_the_same_day_only(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock,
    start: tuple[int, ...], posts: int,
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await seeded(service, guild)
    give(db, 1, 2_000)
    clock.t = pacific(*start)  # type: ignore[arg-type]
    await service.daily_ranks()
    assert len(guild.text.sent) == posts


async def test_the_run_loop_makes_up_a_missed_8pm_at_start(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await seeded(service, guild)
    give(db, 1, 2_000)
    clock.t = pacific(2026, 12, 24, 21)
    await service.daily_ranks()
    assert guild.text.sent == ["<@1> is now a **Rookie**."]
    db.set_setting(RANK_DAY_KEY, "2026-12-23")
    give(db, 1, 20_000)

    async def stop(seconds: float) -> None:
        raise RuntimeError("enough")

    service._sleep = stop
    with pytest.raises(RuntimeError):
        await service._run()
    assert guild.text.sent[-1] == "<@1> is now a **Regular**."


async def test_a_clock_behind_the_last_run_does_nothing(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 2_000)
    db.set_setting(RANK_DAY_KEY, "2027-01-01")
    clock.t = pacific(2026, 12, 24, 20, 30)
    await service.daily_ranks()
    assert guild.text.sent == []


async def test_the_day_and_ranks_are_stored_before_anything_is_posted(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await seeded(service, guild)
    give(db, 1, 2_000)
    seen: list[Any] = []

    async def crash(content: str, **kwargs: Any) -> None:
        seen.append((db.get_setting(RANK_DAY_KEY), db.bamboo_ranks()))
        raise RuntimeError("gone")

    guild.text.send = crash  # type: ignore[method-assign]
    clock.t = pacific(2026, 12, 24, 20, 0)
    await service.daily_ranks()
    await service.daily_ranks()
    assert seen == [("2026-12-24", {1: "Rookie"})]


async def test_cut_off_from_discord_the_run_waits(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    await seeded(service, guild)
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 2_000)
    clock.t = pacific(2026, 12, 24, 20, 0)
    service._bot.ws.open = False
    await service.daily_ranks()
    assert guild.text.sent == [] and db.bamboo_ranks() == {}


async def test_the_startup_repair_follows_the_stored_rank_not_the_valuation(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 2_000)
    await seeded(service, guild)
    ann.roles = []
    give(db, 1, 100_000)
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert role_names(ann) == ["Rookie"]


async def test_a_refused_role_change_at_8pm_is_still_announced_and_retried(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await seeded(service, guild)
    give(db, 1, 2_000)
    service._block("test")
    clock.t = pacific(2026, 12, 24, 20, 0)
    with caplog.at_level(logging.ERROR):
        await service.daily_ranks()
    assert ann.roles == [] and guild.text.sent == ["<@1> is now a **Rookie**."]
    assert service._reconcile_pending


def test_the_demotion_wording() -> None:
    assert tier_down_text("<@1>", TIERS[1]) == "<@1> dropped to **Regular**."
    assert tier_down_text("<@1>", None) == "<@1> dropped out of the ranks."


def test_the_ranks_migration_on_an_existing_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "old.db"
    ranks = next(i for i, m in enumerate(MIGRATIONS) if "CREATE TABLE bamboo_ranks" in m)
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:ranks])
    old = Database(path)
    old.bamboo_add(1, 5, "test", 0)
    old.close()
    monkeypatch.undo()
    upgraded = Database(path)
    assert upgraded.bamboo_ranks() == {} and upgraded.bamboo_balance(1) == 5
    upgraded.close()


# What the commands show


async def test_balance_and_top_show_the_valuation_and_the_held_rank(
    service: BambooService, db: Database
) -> None:
    cog, bot = grant_cog(db, service, [])
    give(db, 1, 1_000)
    give(db, 2, 5_000)
    hold(db, 1, price=100.0, shares=110)
    db.set_bamboo_rank(2, "Rookie")
    guild = FakeGuild()
    guild.members += [FakeMember(1, "Ann"), FakeMember(2, "Bob")]
    interaction = FakeInteraction(bot, user=FakeUser(9))
    await cog.balance.callback(cog, interaction, FakeMember(1, "Ann"))  # type: ignore[arg-type]
    assert reply(interaction)[0] == (
        "**Ann**: 12,000 \U0001f38b \u00b7 no rank yet. Moves to **Regular** at 8pm."
        " Next: **Hustler** at 35,000 \U0001f38b."
    )
    interaction = FakeInteraction(bot)
    interaction.guild = guild  # type: ignore[attr-defined]
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction)[0] == (
        "**1.** Ann: 12,000 \U0001f38b (no rank yet)\n**2.** Bob: 5,000 \U0001f38b (Rookie)"
    )


async def test_balance_says_when_someone_will_drop_out(
    service: BambooService, db: Database
) -> None:
    cog, bot = grant_cog(db, service, [])
    db.set_bamboo_rank(1, "Rookie")
    interaction = FakeInteraction(bot)
    await cog.balance.callback(cog, interaction, FakeMember(1, "Ann"))  # type: ignore[arg-type]
    assert "Rookie. Drops out of the ranks at 8pm." in (reply(interaction)[0] or "")


async def test_a_grant_and_its_log_show_only_the_valuation(
    service: BambooService, db: Database
) -> None:
    logged: list[Any] = []
    cog, bot = grant_cog(db, service, logged)
    hold(db, 6, price=100.0, shares=50)
    give(db, 6, 100)
    texts = []
    for amount in (50, -20, -1_000):
        interaction = FakeInteraction(bot, user=FakeUser(9))
        await cog.grant.callback(cog, interaction, FakeMember(6, "Bob"), amount)  # type: ignore[arg-type]
        texts.append(reply(interaction)[0])
    assert texts == [
        "Gave Bob 50 \U0001f38b. They have 5,150 \U0001f38b now.",
        "Took 20 \U0001f38b from Bob. They have 5,130 \U0001f38b now.",
        "Bob doesn't have that much bamboo to take.",
    ]
    assert logged == [(50, 5_150), (-20, 5_130)]
    assert service.balance(6) == 130


# The recap


def test_the_recap_names_the_best_and_worst_trader(db: Database) -> None:
    guild = guild_of((1, "Ann"), (2, "Bo_b"), (3, "Cat"))
    profits = [(9, 99_000), (1, 18_400), (3, 5), (2, -9_200), (8, -50_000)]
    embed = build_recap(db, guild, SUNDAY, profits=profits)
    assert fields(embed)["Traders"] == (
        "Best trader: **Ann**, +18,400 \U0001f38b\nWorst trader: **Bo\\_b**, -9,200 \U0001f38b"
    )


@pytest.mark.parametrize(
    ("profits", "text"),
    [
        ([(1, 10), (2, 0)], "Best trader: **Ann**, +10 \U0001f38b"),
        ([(1, 0), (2, -10)], "Worst trader: **Bob**, -10 \U0001f38b"),
        ([(1, 0), (2, 0)], None),
        ([], None),
    ],
)
def test_best_needs_a_gain_and_worst_a_loss(
    db: Database, profits: list[tuple[int, int]], text: str | None
) -> None:
    embed = build_recap(db, guild_of((1, "Ann"), (2, "Bob")), SUNDAY, profits=profits)
    assert (fields(embed)["Traders"] if embed else None) == text


@pytest.mark.parametrize("broken", [False, True])
async def test_the_posted_recap_asks_the_market_for_that_week(
    db: Database, broken: bool
) -> None:
    db.set_setting("general_channel_id", "800")
    guild = guild_of((1, "Ann"))
    channel: FakeChannel = guild.channel
    channel.clock = Clock(pacific(2026, 12, 27, 20))
    asked: list[date] = []

    def week_profits(sunday: date) -> list[tuple[int, int]]:
        asked.append(sunday)
        if broken:
            raise RuntimeError("no market")
        return [(1, 5)]

    db.add_voice_seconds([1], "2026-12-21", 3600)
    bot = FakeClientBot(db, guild)  # type: ignore[arg-type]
    bot.stocks.week_profits = week_profits  # type: ignore[method-assign]
    await RecapService(bot, clock=channel.clock)._post(SUNDAY)
    assert asked == [SUNDAY]
    [embed] = channel.embeds
    assert ("Traders" in fields(embed)) is not broken


async def test_top_leaves_out_someone_whose_only_stock_is_worth_nothing(
    service: BambooService, db: Database
) -> None:
    cog, bot = grant_cog(db, service, [])
    hold(db, 1, price=0.001, shares=1)
    interaction = FakeInteraction(bot)
    guild = FakeGuild()
    guild.members.append(FakeMember(1, "Ann"))
    interaction.guild = guild  # type: ignore[attr-defined]
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction)[0] == "Nobody has any bamboo yet."
