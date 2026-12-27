"""games.py and /games: recording what members play, and the commands."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda.activity import PACIFIC
from panda.commands import games as games_cmd
from panda.commands.games import Games, member_text, top_text, window_start
from panda.db import Database
from panda.games import NAME_LIMIT, GameService, playing_names
from tests.interaction_fakes import FakeBot, FakeInteraction, FakeUser
from tests.valorant_fakes import Clock

GUILD_ID = 1
NOW = datetime(2026, 12, 24, 12, 0, tzinfo=PACIFIC).timestamp()


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


def member(user_id: int, *activities: Any, bot: bool = False, name: str = "Name") -> Any:
    return SimpleNamespace(
        id=user_id, bot=bot, activities=tuple(activities), display_name=name
    )


def make_service(db: Database, *members: Any, clock: Clock | None = None) -> GameService:
    guild = SimpleNamespace(id=GUILD_ID, unavailable=False, members=list(members))
    bot = SimpleNamespace(
        db=db,
        config=SimpleNamespace(guild_id=GUILD_ID),
        get_guild=lambda gid: guild if gid == GUILD_ID else None,
        ws=SimpleNamespace(open=True),
    )
    clock = clock or Clock(NOW)
    return GameService(bot, clock=clock, sleep=clock.sleep)


def seconds(db: Database, user_id: int) -> dict[str, int]:
    return {g: s for g, s in db.member_games(user_id, None, 100)}


# Recording


def test_only_playing_activities_count() -> None:
    spotify = SimpleNamespace(type=discord.ActivityType.listening, name="Spotify")
    found = playing_names(
        member(
            1,
            discord.Game("Valorant"),
            discord.Activity(type=discord.ActivityType.playing, name="Chess"),
            discord.Streaming(name="Streaming", url="https://twitch.tv/x"),
            discord.CustomActivity("hello"),
            discord.Activity(type=discord.ActivityType.watching, name="Movie"),
            discord.Activity(type=discord.ActivityType.competing, name="Arena"),
            spotify,
        )
    )
    assert found == {"Valorant", "Chess"}


def test_names_are_trimmed_and_empty_ones_dropped() -> None:
    long = "x" * 150
    found = playing_names(
        member(1, discord.Game("  Doom  "), discord.Game(long), discord.Game("   "))
    )
    assert found == {"Doom", "x" * NAME_LIMIT}


def test_the_same_name_twice_counts_once() -> None:
    found = playing_names(
        member(
            1,
            discord.Game("Doom"),
            discord.Activity(type=discord.ActivityType.playing, name="Doom"),
        )
    )
    assert found == {"Doom"}


async def test_a_tick_records_a_minute_per_game(db: Database) -> None:
    service = make_service(
        db,
        member(1, discord.Game("Doom"), discord.Game("Chess")),
        member(2, discord.Game("Doom")),
        member(3, discord.CustomActivity("hi")),
    )
    await service.tick()
    await service.tick()
    assert seconds(db, 1) == {"Doom": 120, "Chess": 120}
    assert seconds(db, 2) == {"Doom": 120}
    assert seconds(db, 3) == {}


async def test_the_day_is_the_pacific_day(db: Database) -> None:
    late = datetime(2026, 12, 24, 23, 59, tzinfo=PACIFIC).timestamp()
    service = make_service(db, member(1, discord.Game("Doom")), clock=Clock(late))
    await service.tick()
    assert db.member_games(1, "2026-12-24", 10) == [("Doom", 60)]
    assert db.member_games(1, "2026-12-25", 10) == []


async def test_bots_are_not_recorded(db: Database) -> None:
    service = make_service(db, member(1, discord.Game("Doom"), bot=True))
    await service.tick()
    assert db.top_games(None, 10) == []


async def test_opted_out_members_are_not_recorded_and_opting_in_resumes(db: Database) -> None:
    service = make_service(db, member(1, discord.Game("Doom")), member(2, discord.Game("Doom")))
    await service.tick()
    db.games_opt_out(1, 5)
    assert seconds(db, 1) == {}
    await service.tick()
    assert seconds(db, 1) == {}
    assert seconds(db, 2) == {"Doom": 120}
    db.games_opt_in(1)
    await service.tick()
    assert seconds(db, 1) == {"Doom": 60}


async def test_a_missing_or_unavailable_guild_records_nothing(db: Database) -> None:
    service = make_service(db, member(1, discord.Game("Doom")))
    service._bot.get_guild = lambda gid: None
    await service.tick()
    service._bot.get_guild = lambda gid: SimpleNamespace(unavailable=True, members=[member(1, discord.Game("Doom"))])
    await service.tick()
    assert db.top_games(None, 10) == []


async def test_the_loop_ticks_every_minute_and_survives_a_failure(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock(NOW)
    service = make_service(db, member(1, discord.Game("Doom")), clock=clock)
    calls = 0
    real = service.tick

    async def flaky() -> None:
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError("boom")
        await real()
        if calls == 3:
            raise asyncio.CancelledError

    service.tick = flaky  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR):
        with pytest.raises(asyncio.CancelledError):
            await service._run()
    assert clock.slept == [60, 60, 60]
    assert "games: a tick failed" in caplog.text
    assert seconds(db, 1) == {"Doom": 120}


async def test_start_and_close(db: Database) -> None:
    service = make_service(db)
    await service.start()
    assert service._task is not None
    await service.close()
    assert service._task is None


async def test_a_dead_loop_is_logged(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    service = make_service(db)

    async def dies() -> None:
        raise RuntimeError("dead")

    service._run = dies  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR):
        await service.start()
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    assert "games: the loop died" in caplog.text
    await service.close()


# Database


def test_opting_out_deletes_only_that_members_rows(db: Database) -> None:
    db.add_game_seconds([(1, "Doom"), (2, "Doom")], "2026-12-24", 60)
    db.games_opt_out(1, 5)
    db.games_opt_out(1, 6)
    assert db.top_games(None, 10) == [("Doom", 60, 1)]
    assert db.is_games_opted_out(1)
    assert db.games_opted_out() == {1}
    db.games_opt_in(1)
    assert not db.is_games_opted_out(1)


def test_top_games_orders_by_time_then_name_and_counts_players(db: Database) -> None:
    db.add_game_seconds([(1, "B"), (2, "B"), (1, "A"), (1, "C")], "2026-12-24", 60)
    db.add_game_seconds([(1, "B")], "2026-12-25", 60)
    assert db.top_games(None, 10) == [("B", 180, 2), ("A", 60, 1), ("C", 60, 1)]
    assert db.top_games(None, 2) == [("B", 180, 2), ("A", 60, 1)]
    assert db.top_games("2026-12-25", 10) == [("B", 60, 1)]


# Commands


@pytest.fixture
def cog(db: Database, monkeypatch: pytest.MonkeyPatch) -> Games:
    monkeypatch.setattr(games_cmd, "time", SimpleNamespace(time=lambda: NOW))
    return Games(FakeBot(db))  # type: ignore[arg-type]


def reply(interaction: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = interaction.response.sent
    return sent.content, sent.ephemeral


def test_the_window_is_today_and_the_six_days_before() -> None:
    assert window_start(NOW) == "2026-12-18"
    after_midnight_pacific = datetime(2026, 12, 25, 1, 0, tzinfo=PACIFIC).timestamp()
    assert window_start(after_midnight_pacific) == "2026-12-19"
    # 5pm Pacific on the 24th is already the 25th in UTC: the window is Pacific days.
    evening = datetime(2026, 12, 24, 17, 0, tzinfo=PACIFIC).timestamp()
    assert window_start(evening) == "2026-12-18"


async def test_top_has_two_sections_with_the_exact_lines(cog: Games, db: Database) -> None:
    db.add_game_seconds([(1, "Doom"), (2, "Doom"), (1, "Chess")], "2026-12-24", 5400)
    db.add_game_seconds([(1, "Old Game")], "2026-12-17", 3600)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction) == (
        "**Last 7 days**\n"
        "**1.** Doom: 3.0 h (2 players)\n"
        "**2.** Chess: 1.5 h (1 player)\n"
        "\n"
        "**All time**\n"
        "**1.** Doom: 3.0 h (2 players)\n"
        "**2.** Chess: 1.5 h (1 player)\n"
        "**3.** Old Game: 1.0 h (1 player)",
        False,
    )


async def test_the_window_edges_are_pacific_days(cog: Games, db: Database) -> None:
    db.add_game_seconds([(1, "Edge")], "2026-12-18", 3600)
    db.add_game_seconds([(1, "Out")], "2026-12-17", 7200)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    text = reply(interaction)[0]
    assert text is not None
    week = text.split("**All time**")[0]
    assert "Edge" in week and "Out" not in week


async def test_top_with_nothing_this_week_and_with_nothing_at_all(cog: Games, db: Database) -> None:
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction) == ("No games recorded yet.", False)
    db.add_game_seconds([(1, "Old")], "2026-11-01", 3600)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction) == (
        "**Last 7 days**\nNothing yet.\n\n**All time**\n**1.** Old: 1.0 h (1 player)",
        False,
    )


async def test_top_shows_only_ten(cog: Games, db: Database) -> None:
    db.add_game_seconds([(1, f"G{n:02}") for n in range(12)], "2026-12-24", 60)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    text = reply(interaction)[0]
    assert text is not None
    assert "**10.** G09" in text and "G10" not in text


async def test_member_for_a_member_and_for_the_caller(cog: Games, db: Database) -> None:
    db.add_game_seconds([(2, "Doom")], "2026-12-24", 5400)
    db.add_game_seconds([(2, "Chess")], "2026-12-01", 3600)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.member.callback(cog, interaction, member(2, name="Bob"))  # type: ignore[arg-type]
    assert reply(interaction) == (
        "**Bob**\n\n**Last 7 days**\n**1.** Doom: 1.5 h\n\n**All time**\n**1.** Doom: 1.5 h\n**2.** Chess: 1.0 h",
        False,
    )
    interaction = FakeInteraction(cog.bot, user=FakeUser(2))
    interaction.user.display_name = "Bob"  # type: ignore[attr-defined]
    await cog.member.callback(cog, interaction, None)  # type: ignore[arg-type]
    assert reply(interaction)[0] == (
        "**Bob**\n\n**Last 7 days**\n**1.** Doom: 1.5 h\n\n**All time**\n**1.** Doom: 1.5 h\n**2.** Chess: 1.0 h"
    )


async def test_member_empty_and_opted_out_escape_the_name(cog: Games, db: Database) -> None:
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.member.callback(cog, interaction, member(2, name="*Bob*"))  # type: ignore[arg-type]
    assert reply(interaction) == ("No games recorded for \\*Bob\\* yet.", False)
    db.games_opt_out(2, 1)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.member.callback(cog, interaction, member(2, name="*Bob*"))  # type: ignore[arg-type]
    assert reply(interaction) == ("\\*Bob\\* has opted out of game tracking.", False)


async def test_optout_and_optin_are_private_and_exact(cog: Games, db: Database) -> None:
    db.add_game_seconds([(1, "Doom")], "2026-12-24", 60)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.optout.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction) == ("You're opted out. Your game history is deleted.", True)
    assert db.top_games(None, 10) == [] and db.is_games_opted_out(1)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.optin.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction) == (
        "You're opted in. Panda will record what you play from now on.",
        True,
    )
    assert not db.is_games_opted_out(1)


def test_game_names_are_escaped() -> None:
    text = top_text([("*Doom*", 3600, 1)], [("*Doom*", 3600, 1)])
    assert "\\*Doom\\*" in text


def test_the_worst_case_fits_in_one_message() -> None:
    names = [(str(n) + "[" * 100)[:100] for n in range(10)]
    assert len(set(names)) == 10
    rows = [(n, 3600 * 1000, 50) for n in names]
    assert len(top_text(rows, rows)) <= 2000
    assert len(member_text("x", [(n, 3600) for n in names], [(n, 3600) for n in names])) <= 2000
    # Names that fit are never shortened, long ones included.
    long = "A Very Long Game Title That Is Still Perfectly Ordinary To Show In Full!"
    assert "\u2026" not in top_text([("Doom", 60, 1)], [("Doom", 60, 1)])
    assert long in top_text([(long, 60, 1)], [(long, 60, 1)])
    assert long in member_text("x", [(long, 60)], [(long, 60)])


def test_hours_have_thousands_separators_and_newlines_are_flattened() -> None:
    text = top_text([("Doom", 3600 * 1234 + 1800, 2)], [("Two\nLines", 3600, 1)])
    assert "Doom: 1,234.5 h (2 players)" in text
    assert "Two Lines: 1.0 h (1 player)" in text


async def test_nothing_is_recorded_while_cut_off_from_discord(db: Database) -> None:
    service = make_service(db, member(1, discord.Game("Doom")))
    service._bot.ws = SimpleNamespace(open=False)  # type: ignore[attr-defined]
    await service.tick()
    service._bot.ws = None  # type: ignore[attr-defined]
    await service.tick()
    assert seconds(db, 1) == {}
