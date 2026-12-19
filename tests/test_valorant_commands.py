"""commands/valorant.py: /valorant link, unlink and stats, every reply and the inert mode."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import discord
import pytest

from panda.commands.valorant import (
    BAD_FORMAT,
    NOT_LINKED_SELF,
    NOT_SET_UP,
    UNAVAILABLE,
    UNLINK_NONE,
    Valorant,
    parse_riot_id,
)
from panda.db import Database
from panda.setup import VALORANT_CHANNEL_KEY
from panda.valorant.api import Account, Rank
from panda.valorant.service import ValorantService
from tests.interaction_fakes import FakeBot, FakeInteraction, FakeUser
from tests.valorant_fakes import (
    MAIN_PUUID,
    Clock,
    FakeClient,
    fixture_history,
    fixture_matches,
)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(VALORANT_CHANNEL_KEY, "700")
    yield database
    database.close()


@pytest.fixture
def client() -> FakeClient:
    fake = FakeClient()
    fake.accounts[("Panda Tester", "EUW")] = Account(MAIN_PUUID, "eu", "Panda Tester", "EUW", 1103)
    fake.ranks[MAIN_PUUID] = Rank(27, "Radiant", 1177, 3277, "Radiant")
    fake.histories[MAIN_PUUID] = fixture_history()
    fake.recent[MAIN_PUUID] = fixture_matches()
    fake.stored[MAIN_PUUID] = fixture_history()
    return fake


@pytest.fixture
def bot(db: Database, client: FakeClient) -> FakeBot:
    fake = FakeBot(db)
    clock = Clock(1_800_000_000)
    fake.valorant = ValorantService(fake, client, clock=clock, sleep=clock.sleep)  # type: ignore[attr-defined,arg-type]
    return fake


@pytest.fixture
def inert_bot(db: Database) -> FakeBot:
    fake = FakeBot(db)
    fake.valorant = None  # type: ignore[attr-defined]
    return fake


def cog_for(bot: FakeBot) -> Valorant:
    return Valorant(bot)  # type: ignore[arg-type]


async def run_link(bot: FakeBot, text: str, user_id: int = 7) -> FakeInteraction:
    interaction = FakeInteraction(bot, user=FakeUser(id=user_id))
    cog = cog_for(bot)
    await cog.link.callback(cog, interaction, text)  # type: ignore[arg-type]
    return interaction


async def run_stats(bot: FakeBot, member: FakeUser | None = None, user_id: int = 7) -> FakeInteraction:
    interaction = FakeInteraction(bot, user=FakeUser(id=user_id))
    cog = cog_for(bot)
    await cog.stats.callback(cog, interaction, member)  # type: ignore[arg-type]
    return interaction


def followup(interaction: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = interaction.followup.sent
    return sent.content, sent.ephemeral


def immediate(interaction: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = interaction.response.sent
    return sent.content, sent.ephemeral


def test_the_group_and_its_commands(bot: FakeBot) -> None:
    group = cog_for(bot).app_command
    assert group is not None and group.name == "valorant"
    assert sorted(c.name for c in group.commands) == ["link", "stats", "unlink"]
    by_name = {c.name: c for c in group.commands}
    assert [p.name for p in by_name["link"].parameters] == ["riot_id"]
    [member] = by_name["stats"].parameters
    assert member.name == "member" and not member.required


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Name#TAG", ("Name", "TAG")),
        ("  Name With Space#EUW  ", ("Name With Space", "EUW")),
        ("a#b#c", ("a#b", "c")),
        ("Name # TAG", ("Name", "TAG")),
        ("Игрок#аню", ("Игрок", "аню")),
    ],
)
def test_parse_riot_id_accepts(text: str, expected: tuple[str, str]) -> None:
    assert parse_riot_id(text) == expected


@pytest.mark.parametrize("text", ["", "Name", "Name#", "#TAG", "  #  ", "N#a b", "x" * 40 + "#TAG", "N#" + "T" * 20])
def test_parse_riot_id_rejects(text: str) -> None:
    assert parse_riot_id(text) is None


# link

async def test_link_success(bot: FakeBot, db: Database) -> None:
    interaction = await run_link(bot, "Panda Tester#EUW")
    assert followup(interaction) == (
        "Linked **Panda Tester#EUW**. You're on the leaderboard in <#700>, and your"
        " competitive games get recaps there.",
        True,
    )
    link = db.get_valorant_link(7)
    assert link is not None and link.puuid == MAIN_PUUID


async def test_link_defers_privately_before_calling_the_api(bot: FakeBot, client: FakeClient) -> None:
    interaction = FakeInteraction(bot, user=FakeUser(id=7))
    original = client.account

    async def account(*args: Any, **kwargs: Any) -> Any:
        assert interaction.response.deferred == {"ephemeral": True}
        return await original(*args, **kwargs)

    client.account = account  # type: ignore[method-assign]
    cog = cog_for(bot)
    await cog.link.callback(cog, interaction, "Panda Tester#EUW")  # type: ignore[arg-type]
    assert len(interaction.followup.sent) == 1


async def test_link_uses_the_apis_spelling_of_the_name(bot: FakeBot, client: FakeClient) -> None:
    client.accounts[("panda tester", "euw")] = client.accounts[("Panda Tester", "EUW")]
    interaction = await run_link(bot, "panda tester#euw")
    assert "Linked **Panda Tester#EUW**" in (followup(interaction)[0] or "")


async def test_link_bad_format_is_immediate_and_private(bot: FakeBot, client: FakeClient) -> None:
    interaction = await run_link(bot, "no tag here")
    assert immediate(interaction) == (BAD_FORMAT, True)
    assert BAD_FORMAT == "Use your full Riot ID, like `Name#TAG`."
    assert client.calls == []


async def test_link_not_found(bot: FakeBot) -> None:
    interaction = await run_link(bot, "Nobody#0000")
    assert followup(interaction) == ("I couldn't find the Riot ID **Nobody#0000**.", True)


async def test_link_names_are_escaped(bot: FakeBot) -> None:
    interaction = await run_link(bot, "**bold**<@1>#TAG")
    text = followup(interaction)[0] or ""
    assert "**\\*\\*bold\\*\\*\\<@1>#TAG**" in text


async def test_link_taken(bot: FakeBot, db: Database) -> None:
    await run_link(bot, "Panda Tester#EUW", user_id=7)
    interaction = await run_link(bot, "Panda Tester#EUW", user_id=8)
    assert followup(interaction) == ("**Panda Tester#EUW** is already linked to someone else.", True)
    assert db.get_valorant_link(8) is None


async def test_linking_again_replaces_your_link(bot: FakeBot, client: FakeClient, db: Database) -> None:
    await run_link(bot, "Panda Tester#EUW")
    client.accounts[("Other", "TAG")] = Account("other-puuid", "eu", "Other", "TAG", 5)
    await run_link(bot, "Other#TAG")
    assert db.get_valorant_link(7).puuid == "other-puuid"  # type: ignore[union-attr]


async def test_link_api_unavailable(bot: FakeBot, client: FakeClient) -> None:
    client.fail = {"account"}
    interaction = await run_link(bot, "Panda Tester#EUW")
    assert followup(interaction) == (UNAVAILABLE, True)
    assert UNAVAILABLE == "Valorant stats are unavailable right now. Try again in a bit."


# unlink

async def test_unlink_success_and_then_none(bot: FakeBot) -> None:
    await run_link(bot, "Panda Tester#EUW")
    cog = cog_for(bot)
    interaction = FakeInteraction(bot, user=FakeUser(id=7))
    await cog.unlink.callback(cog, interaction)  # type: ignore[arg-type]
    assert immediate(interaction) == (
        "Unlinked **Panda Tester#EUW**. You're off the leaderboard and out of future recaps.",
        True,
    )
    again = FakeInteraction(bot, user=FakeUser(id=7))
    await cog.unlink.callback(cog, again)  # type: ignore[arg-type]
    assert immediate(again) == (UNLINK_NONE, True)
    assert UNLINK_NONE == "You haven't linked a Riot ID."


# stats

async def test_stats_for_yourself_is_public_and_defers_first(bot: FakeBot, client: FakeClient) -> None:
    await run_link(bot, "Panda Tester#EUW")
    interaction = FakeInteraction(bot, user=FakeUser(id=7))
    original = client.competitive_matches

    async def matches(*args: Any, **kwargs: Any) -> Any:
        assert interaction.response.deferred == {}
        return await original(*args, **kwargs)

    client.competitive_matches = matches  # type: ignore[method-assign]
    cog = cog_for(bot)
    await cog.stats.callback(cog, interaction, None)  # type: ignore[arg-type]
    assert interaction.response.deferred == {}
    [sent] = interaction.followup.sent
    assert not sent.ephemeral
    embed: discord.Embed = sent.kwargs["embed"]
    assert embed.title == "Panda Tester#EUW"
    assert "**Radiant** · 1177 RR" in (embed.description or "") and "Peak: **Radiant**" in (embed.description or "")
    [field] = embed.fields
    assert field.name == "Last 2 competitive games"
    assert (field.value or "").splitlines()[0] == "Win 13-7 · Sunset · Chamber · 25/11/1 · +15 RR"


async def test_stats_for_another_linked_member(bot: FakeBot) -> None:
    await run_link(bot, "Panda Tester#EUW", user_id=8)
    interaction = await run_stats(bot, FakeUser(id=8), user_id=7)
    assert not interaction.followup.sent[0].ephemeral
    assert interaction.followup.sent[0].kwargs["embed"].title == "Panda Tester#EUW"


async def test_stats_not_linked_yourself(bot: FakeBot, client: FakeClient) -> None:
    interaction = await run_stats(bot)
    assert immediate(interaction) == (NOT_LINKED_SELF, True)
    assert NOT_LINKED_SELF == "You haven't linked a Riot ID. Use `/valorant link`."
    assert client.calls == []


async def test_stats_not_linked_other(bot: FakeBot) -> None:
    interaction = await run_stats(bot, FakeUser(id=8))
    assert immediate(interaction) == ("<@8> hasn't linked a Riot ID.", True)


async def test_stats_api_down_replaces_the_public_placeholder_with_a_private_error(
    bot: FakeBot, client: FakeClient
) -> None:
    await run_link(bot, "Panda Tester#EUW")
    client.fail = {"competitive_matches"}
    interaction = await run_stats(bot)
    assert interaction.calls == ["delete_original", "followup"]
    assert followup(interaction) == (UNAVAILABLE, True)


async def test_an_unexpected_error_after_the_defer_never_shows_publicly(
    bot: FakeBot, client: FakeClient, caplog: pytest.LogCaptureFixture
) -> None:
    await run_link(bot, "Panda Tester#EUW")

    async def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("boom")

    client.competitive_matches = boom  # type: ignore[method-assign]
    interaction = await run_stats(bot)
    assert interaction.calls == ["delete_original", "followup"]
    assert followup(interaction) == (UNAVAILABLE, True)
    assert any("boom" in (r.exc_text or "") for r in caplog.records)


async def test_stats_for_yourself_by_naming_yourself_uses_the_self_wording(bot: FakeBot) -> None:
    interaction = await run_stats(bot, FakeUser(id=7), user_id=7)
    assert immediate(interaction) == (NOT_LINKED_SELF, True)


# inert without a key

async def test_every_command_says_not_set_up_without_a_key(inert_bot: FakeBot) -> None:
    cog = cog_for(inert_bot)
    link = FakeInteraction(inert_bot, user=FakeUser(id=7))
    await cog.link.callback(cog, link, "Panda Tester#EUW")  # type: ignore[arg-type]
    unlink = FakeInteraction(inert_bot, user=FakeUser(id=7))
    await cog.unlink.callback(cog, unlink)  # type: ignore[arg-type]
    stats = await run_stats(inert_bot)
    for interaction in (link, unlink, stats):
        assert immediate(interaction) == (NOT_SET_UP, True)
        assert interaction.response.deferred is None
    assert NOT_SET_UP == "Valorant stats aren't set up yet."
    assert inert_bot.db.list_valorant_links() == []
