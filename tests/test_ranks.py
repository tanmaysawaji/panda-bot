"""Ranks once a day at 8pm, the commands that show the valuation, and the recap's traders."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from datetime import date
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from panda import db as db_module
from panda.bamboo import RANK_DAY_KEY, TIERS, BambooService, tier_down_text
from panda.db import MIGRATIONS, Database
from panda.recap import RecapService, build_recap
from panda.stocks import StockService
from tests.interaction_fakes import FakeInteraction, FakeUser, forbidden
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
    bot.follow(clock)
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
    await service.on_message(message(ann, guild, at=clock.t))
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


async def test_the_rank_waits_for_that_hours_prices_and_never_steps_the_market(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await seeded(service, guild)
    service._bot.stocks = StockService(service._bot, clock=clock)
    give(db, 1, 1_000)
    stock_id = hold(db, 1, price=10.0, shares=100)
    stepped: list[int] = []
    service._bot.stocks.tick = lambda: stepped.append(1)  # type: ignore[method-assign]
    clock.t = pacific(2026, 12, 24, 20, 0)
    # The market not open yet, an hour behind, or ahead of a clock that fell back.
    for hours in (None, -1, 1):
        if hours is not None:
            db.set_setting("stock_last_hour", str(int(clock.t) // 3600 + hours))
        await service.daily_ranks()
        assert guild.text.sent == [] and db.bamboo_ranks() == {}
        assert db.get_setting(RANK_DAY_KEY) == "2026-12-23"
    db.save_stock(stock_id, 90.0, "{}")
    db.set_setting("stock_last_hour", str(int(clock.t) // 3600))
    await service.daily_ranks()
    assert db.bamboo_ranks() == {1: "Regular"} and stepped == []
    assert db.get_setting(RANK_DAY_KEY) == "2026-12-24"


async def test_ranks_wait_for_the_whole_member_list(
    service: BambooService,
    guild: FakeGuild,
    db: Database,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    ann = FakeMember(1)
    await seeded(service, guild)
    give(db, 1, 2_000)
    guild.chunked = False
    clock.t = pacific(2026, 12, 24, 20, 0)
    with caplog.at_level("WARNING"):
        await service.daily_ranks()
        await service.daily_ranks()
    assert caplog.text.count("wait for the full member list") == 1
    assert db.get_setting(RANK_DAY_KEY) == "2026-12-23"
    guild.members.append(ann)
    guild.chunked = True
    await service.daily_ranks()
    assert guild.text.sent == ["<@1> is now a **Rookie**."]


async def test_bots_get_no_rank(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    robot = FakeMember(5, bot=True)
    guild.members.append(robot)
    await seeded(service, guild)
    give(db, 5, 20_000)
    clock.t = pacific(2026, 12, 24, 20, 0)
    await service.daily_ranks()
    assert db.bamboo_ranks() == {5: None} and guild.text.sent == [] and robot.calls == []


@pytest.mark.parametrize("error", [OSError("no route"), TimeoutError(), forbidden()])
async def test_a_role_change_that_fails_at_8pm_is_repaired(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock, error: Exception
) -> None:
    ann, bob = FakeMember(1), FakeMember(2)
    guild.members += [ann, bob]
    await seeded(service, guild)
    give(db, 1, 2_000)
    give(db, 2, 2_000)
    ann.error = error
    clock.t = pacific(2026, 12, 24, 20, 0)
    await service.daily_ranks()
    assert ann.roles == [] and service._reconcile_pending
    # The repair fails too: still pending. Then it works.
    clock.t += 3600
    await service._reconcile_logged()
    assert service._reconcile_pending
    ann.error = None
    clock.t += 3600
    await service._reconcile_logged()
    assert role_names(ann) == ["Rookie"] and role_names(bob) == ["Rookie"]
    assert not service._reconcile_pending
    assert len(guild.text.sent) == 2


async def test_a_repair_that_cannot_make_the_roles_is_tried_again(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.create_error = OSError("no route")
    await service._reconcile_logged()
    assert service._reconcile_pending


def rejoiner(guild: FakeGuild, user_id: int = 1, *, pending: bool = False) -> FakeMember:
    member = FakeMember(user_id)
    member.guild, member.pending = guild, pending
    guild.members.append(member)
    return member


async def test_a_rejoin_gets_the_stored_rank_back_without_a_post(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    await seeded(service, guild)
    db.set_bamboo_rank(1, "Regular")
    # The stored rank, not what the bamboo is worth now.
    give(db, 1, 100_000)
    ann = rejoiner(guild)
    await service.on_member_join(ann)  # type: ignore[arg-type]
    assert role_names(ann) == ["Regular"] and guild.text.sent == []
    bob = rejoiner(guild, 2)
    await service.on_member_join(bob)  # type: ignore[arg-type]
    assert bob.calls == []


async def test_a_rejoin_still_in_screening_gets_the_role_once_through(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    await seeded(service, guild)
    db.set_bamboo_rank(1, "Regular")
    ann = rejoiner(guild, pending=True)
    await service.on_member_join(ann)  # type: ignore[arg-type]
    await service.on_member_update(ann, ann)  # type: ignore[arg-type]
    assert ann.calls == []
    passed = rejoiner(guild)
    await service.on_member_update(ann, passed)  # type: ignore[arg-type]
    assert role_names(passed) == ["Regular"]


@pytest.mark.parametrize("why", ["jobs off", "a bot", "another server"])
async def test_joins_that_get_no_rank_role(
    service: BambooService, guild: FakeGuild, db: Database, why: str
) -> None:
    await seeded(service, guild)
    db.set_bamboo_rank(1, "Regular")
    ann = rejoiner(guild)
    if why == "jobs off":
        service._bot.config.background_jobs = False
    elif why == "a bot":
        ann.bot = True
    else:
        ann.guild = SimpleNamespace(id=999)  # type: ignore[assignment]
    await service.on_member_join(ann)  # type: ignore[arg-type]
    assert ann.calls == []


@pytest.mark.parametrize("paused", [False, True])
async def test_a_rejoin_role_that_fails_is_repaired_later(
    service: BambooService, guild: FakeGuild, db: Database, paused: bool
) -> None:
    await seeded(service, guild)
    db.set_bamboo_rank(1, "Regular")
    ann = rejoiner(guild)
    if paused:
        service._block("test")
    else:
        ann.error = OSError("no route")
    await service.on_member_join(ann)  # type: ignore[arg-type]
    assert ann.roles == [] and service._reconcile_pending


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


def guild_with(*members: tuple[int, str]) -> FakeGuild:
    guild = FakeGuild()
    guild.members += [FakeMember(user_id, name) for user_id, name in members]
    return guild


async def own_balance(service: BambooService, db: Database, named: bool = False) -> str:
    """What member 1 is told about themselves, having checked that only they see it."""
    cog, bot = grant_cog(db, service, [])
    bot.bamboo = service
    interaction = FakeInteraction(bot, user=FakeUser(1))
    interaction.user.display_name = "Ann"  # type: ignore[attr-defined]
    await cog.balance.callback(cog, interaction, FakeMember(1, "Ann") if named else None)  # type: ignore[arg-type]
    text, ephemeral = reply(interaction)
    assert ephemeral
    return text or ""


async def seen_by_others(service: BambooService, db: Database) -> tuple[str, str]:
    """`/bamboo balance @Ann` and `/bamboo top`, as someone else runs them."""
    cog, bot = grant_cog(db, service, [])
    interaction = FakeInteraction(bot, user=FakeUser(9))
    await cog.balance.callback(cog, interaction, FakeMember(1, "Ann"))  # type: ignore[arg-type]
    balance, ephemeral = reply(interaction)
    assert not ephemeral
    interaction = FakeInteraction(bot, user=FakeUser(9))
    interaction.guild = guild_with((1, "Ann"), (2, "Bob"))  # type: ignore[attr-defined]
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    top, ephemeral = reply(interaction)
    assert not ephemeral
    return balance or "", top or ""


@pytest.mark.parametrize("named", [False, True])
async def test_your_own_balance_is_live_and_split(
    service: BambooService, db: Database, named: bool
) -> None:
    give(db, 1, 1_000)
    hold(db, 1, price=100.0, shares=110)
    db.set_bamboo_rank(1, None, 5)
    assert await own_balance(service, db, named) == (
        "**Ann**\nBamboo: 1,000 \U0001f38b\nStocks: 11,000 \U0001f38b\n"
        "Together: 12,000 \U0001f38b\nRank: no rank yet. Moves to **Regular** at 8pm."
        " Next: **Hustler** at 35,000 \U0001f38b."
    )


async def test_others_see_only_what_8pm_stored(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    guild.members += [FakeMember(1, "Ann"), FakeMember(2, "Bob")]
    await seeded(service, guild)
    give(db, 1, 1_000)
    give(db, 2, 5_000)
    stock_id = hold(db, 1, price=100.0, shares=110)
    clock.t = pacific(2026, 12, 24, 20, 0)
    await service.daily_ranks()
    shown = (
        "**Ann**: 12,000 \U0001f38b \u00b7 Regular, as of 8pm.",
        "**1.** Ann: 12,000 \U0001f38b (Regular)\n**2.** Bob: 5,000 \U0001f38b (Rookie)\n"
        "-# As of 8pm.",
    )
    assert await seen_by_others(service, db) == shown
    # Ann trades, earns and the price moves: nothing others see changes.
    db.set_stock_holding(1, stock_id, 400, 100)
    give(db, 1, 90_000)
    db.save_stock(stock_id, 250.0, "{}")
    assert await seen_by_others(service, db) == shown
    assert "Together: 191,000 \U0001f38b" in await own_balance(service, db)
    clock.t = pacific(2026, 12, 25, 20, 0)
    await service.daily_ranks()
    assert (await seen_by_others(service, db))[0] == (
        "**Ann**: 191,000 \U0001f38b \u00b7 Elite, as of 8pm."
    )


async def test_someone_who_joins_after_8pm_reads_as_nothing_until_the_next(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    await seeded(service, guild)
    clock.t = pacific(2026, 12, 24, 20, 0)
    await service.daily_ranks()
    give(db, 1, 2_000)
    assert await seen_by_others(service, db) == (
        "**Ann**: 0 \U0001f38b \u00b7 no rank yet, as of 8pm.",
        "Nobody has any bamboo yet.",
    )


async def test_the_first_start_stores_totals_so_the_list_is_not_empty(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    give(db, 1, 500)
    give(db, 2, 1_000)
    hold(db, 2, price=100.0, shares=10)
    await seeded(service, guild)
    assert db.bamboo_totals() == {1: 500, 2: 2_000}
    assert (await seen_by_others(service, db))[1] == (
        "**1.** Bob: 2,000 \U0001f38b (Rookie)\n**2.** Ann: 500 \U0001f38b (no rank yet)\n"
        "-# As of 8pm."
    )


async def test_totals_move_on_for_members_who_are_away_and_for_those_with_no_rank(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    guild.members.append(FakeMember(2))
    await seeded(service, guild)
    db.set_bamboo_rank(1, "Regular", 12_000)
    give(db, 1, 300)
    give(db, 3, 40)
    clock.t = pacific(2026, 12, 24, 20, 0)
    await service.daily_ranks()
    assert db.bamboo_totals() == {1: 300, 2: 0, 3: 40}
    # The rank is kept for when they come back.
    assert db.bamboo_ranks()[1] == "Regular"


async def test_totals_and_ranks_are_stored_together(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    guild.members.append(FakeMember(1))
    await seeded(service, guild)
    give(db, 1, 2_000)
    clock.t = pacific(2026, 12, 24, 20, 0)

    def fail(key: str, value: str) -> None:
        raise RuntimeError("disk")

    monkeypatch.setattr(db, "set_setting", fail)
    with pytest.raises(RuntimeError):
        await service.daily_ranks()
    assert db.bamboo_ranks() == {} and db.bamboo_totals() == {}


@pytest.mark.parametrize(
    ("value", "held", "rest"),
    [
        (0, "Rookie", "Rookie. Drops out of the ranks at 8pm."),
        (2_000, "Hustler", "Hustler. Moves to **Rookie** at 8pm."),
        (12_000, "Rookie", "Rookie. Moves to **Regular** at 8pm. Next: **Hustler** at 35,000 \U0001f38b."),
        (0, None, "no rank yet. Next: **Rookie** at 1,500 \U0001f38b."),
    ],
)
async def test_next_is_left_out_when_a_fall_is_coming(
    service: BambooService, db: Database, value: int, held: str | None, rest: str
) -> None:
    if value:
        give(db, 1, value)
    db.set_bamboo_rank(1, held)
    assert (await own_balance(service, db)).split("\nRank: ")[1] == rest


@pytest.mark.parametrize(
    ("hour", "minute", "when"),
    [(19, 59, "at 8pm."), (20, 0, "at 8pm tomorrow."), (23, 59, "at 8pm tomorrow."), (0, 0, "at 8pm.")],
)
async def test_after_8pm_the_next_change_is_tomorrows(
    service: BambooService, db: Database, clock: Clock, hour: int, minute: int, when: str
) -> None:
    clock.t = pacific(2026, 12, 24, hour, minute)
    give(db, 1, 2_000)
    assert f"Moves to **Rookie** {when}" in await own_balance(service, db)
    give(db, 1, -2_000)
    db.set_bamboo_rank(1, "Rookie")
    assert f"Drops out of the ranks {when}" in await own_balance(service, db)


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
    db.set_setting("stock_last_hour", str(int(pacific(2026, 12, 27, 20)) // 3600))
    await RecapService(bot, clock=channel.clock)._post(SUNDAY)
    assert asked == [SUNDAY]
    [embed] = channel.embeds
    assert ("Traders" in fields(embed)) is not broken


async def test_top_leaves_out_someone_whose_only_stock_is_worth_nothing(
    service: BambooService, db: Database
) -> None:
    cog, bot = grant_cog(db, service, [])
    hold(db, 1, price=0.001, shares=1)
    db.set_bamboo_rank(1, None, 0)
    interaction = FakeInteraction(bot)
    guild = FakeGuild()
    guild.members.append(FakeMember(1, "Ann"))
    interaction.guild = guild  # type: ignore[attr-defined]
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction)[0] == "Nobody has any bamboo yet."
