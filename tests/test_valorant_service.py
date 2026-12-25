"""valorant/service.py: link and stats flows, polling, recaps, the leaderboard and channel hygiene."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda.db import Database, RiotIdTaken
from panda.valorant.api import (
    Account,
    HistoryEntry,
    MmrHistory,
    Priority,
    Rank,
    RateLimiter,
    RESERVE_UNITS,
    RiotIdNotFound,
    ValorantClient,
    ValorantUnavailable,
)
from panda.valorant.service import (
    CHANNEL_RETRY_S,
    FAILURE_PAUSE_S,
    LEADERBOARD_EDIT_INTERVAL_S,
    LEADERBOARD_MESSAGE_KEY,
    MAX_RECAP_AGE_S,
    ValorantService,
)
from panda.setup import VALORANT_CHANNEL_KEY
from tests.interaction_fakes import forbidden, not_found
from tests.valorant_fakes import (
    MAIN_PUUID,
    MATCH_ID,
    OLDER_MATCH_ID,
    Clock,
    FakeChannel,
    FakeClient,
    FakeQuota,
    FakeSession,
    StrayMessage,
    load,
    fixture_history,
    fixture_match,
    fixture_matches,
    puuid_of,
)

MATCH = fixture_match()
MAIN, MATE, FOE = MAIN_PUUID, puuid_of("Fake Player 3"), puuid_of("Fake Player 1")
# Panda Tester and Fake Player 3 were both on Red; Fake Player 1 was on Blue.
OLDER_IDS = [e.match_id for e in fixture_history().entries if e.match_id != MATCH_ID]


class Env:
    def __init__(self, tmp_path: Path) -> None:
        self.db = Database(tmp_path / "panda.db")
        # Half an hour after the fixture match started.
        self.clock = Clock(MATCH.started_at + 1800)
        self.client = FakeClient()
        self.channel = FakeChannel(700)
        self.db.set_setting(VALORANT_CHANNEL_KEY, "700")
        self.db.set_setting("commands_channel_id", "500")
        self.bot = SimpleNamespace(
            db=self.db,
            user=SimpleNamespace(id=1),
            get_channel=lambda cid: self.channel if cid == 700 else None,
        )
        self.service = ValorantService(
            self.bot, self.client, clock=self.clock, sleep=self.clock.sleep  # type: ignore[arg-type]
        )

    def link(
        self, user_id: int, puuid: str, name: str, *, linked_at: int | None = None, seen: bool = True
    ) -> None:
        self.db.link_valorant(
            user_id,
            puuid=puuid,
            name=name,
            tag="TAG",
            region="eu",
            linked_at=linked_at if linked_at is not None else MATCH.started_at - 3600,
            match_ids=OLDER_IDS if seen else (),
        )

    def history(self, puuid: str, change: int | None = 17, name: str = "Name") -> None:
        entries = ()
        if change is not None:
            entries = (
                HistoryEntry(MATCH_ID, "Sunset", MATCH.started_at, change, 27, "Radiant", 1100, 3200),
            )
        self.client.histories[puuid] = MmrHistory(name, "TAG", entries)

    @property
    def posted(self) -> list[Any]:
        """Every recap message ever sent, leaderboards excluded."""
        return [m for m in self.channel.sent if m.kwargs["embed"].title != "Valorant leaderboard"]

    @property
    def boards(self) -> list[Any]:
        """Every leaderboard message ever sent."""
        return [m for m in self.channel.sent if m.kwargs["embed"].title == "Valorant leaderboard"]

    @property
    def live(self) -> list[int]:
        """Ids of the messages still in the channel, oldest first."""
        return [m.id for m in self.channel.sent if m.id not in self.channel.gone]

    @property
    def sent_embeds(self) -> list[discord.Embed]:
        return [m.kwargs["embed"] for m in self.channel.sent]

    @property
    def recaps(self) -> list[discord.Embed]:
        """The embeds of every recap sent (some may since have been deleted)."""
        return [m.kwargs["embed"] for m in self.posted]


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    e = Env(tmp_path)
    e.client.matches[MATCH_ID] = MATCH
    yield e
    e.db.close()


async def poll_all(env: Env) -> None:
    for link in env.db.list_valorant_links():
        await env.service.poll_player(link)


# Recaps

async def test_a_new_competitive_match_posts_one_recap_and_records_it(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN, 21)
    await poll_all(env)
    [embed] = env.recaps
    assert embed.title == "Victory 13-7 on Sunset"
    assert "<@10> · Chamber · 25/11/1 · +21 RR" in (embed.description or "")
    assert env.db.has_valorant_match(MATCH_ID)
    assert env.db.get_valorant_match_message(MATCH_ID) == env.posted[0].id


async def test_friends_in_the_same_match_share_one_recap(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.link(11, MATE, "Fake Player 3")
    env.history(MAIN, 21)
    env.history(MATE, 17)
    await poll_all(env)
    assert len(env.recaps) == 1
    text = env.recaps[0].description or ""
    assert "<@10>" in text and "<@11>" in text
    assert "+21 RR" in text and "+17 RR" in text
    # One match fetch, however many friends played it.
    assert env.client.called("match") == [MATCH_ID]
    # Polling again never posts it again.
    await poll_all(env)
    assert len(env.recaps) == 1


async def test_a_recap_already_recorded_is_not_posted_again(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    env.db.record_valorant_match(MATCH_ID, 1)
    await poll_all(env)
    assert env.recaps == []
    assert env.client.called("match") == []


async def test_a_match_taken_while_fetching_is_not_posted_twice(env: Env) -> None:
    # Another path records the match between the fetch and the post.
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    original = env.client.match

    async def match_then_taken(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        env.db.record_valorant_match(MATCH_ID, 1)
        return result

    env.client.match = match_then_taken  # type: ignore[method-assign]
    await poll_all(env)
    assert env.recaps == []


async def test_the_top_performer_gets_the_star_when_two_linked_players_played(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.link(11, MATE, "Fake Player 3")
    env.history(MAIN)
    env.history(MATE)
    await poll_all(env)
    lines = (env.recaps[0].description or "").splitlines()
    # Panda Tester scored 6297 against Fake Player 3's 6091.
    starred = [line for line in lines if line.startswith("⭐")]
    assert len(starred) == 1 and starred[0].startswith("⭐ <@10> · Chamber")


async def test_a_lone_linked_player_gets_no_star(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await poll_all(env)
    assert "⭐" not in (env.recaps[0].description or "")


async def test_the_star_goes_to_the_best_linked_player_not_the_best_overall(env: Env) -> None:
    # Fake Player 3 had a higher score than the linked Fake Player 1, and neither is the match's best.
    env.link(11, MATE, "Fake Player 3")
    env.link(12, FOE, "Fake Player 1")
    env.history(MATE)
    env.history(FOE)
    await poll_all(env)
    lines = (env.recaps[0].description or "").splitlines()
    starred = [line for line in lines if "⭐" in line]
    assert len(starred) == 1 and starred[0].startswith("⭐ <@11>")


async def test_friends_on_both_teams_get_a_neutral_recap(env: Env) -> None:
    env.link(11, MATE, "Fake Player 3")
    env.link(12, FOE, "Fake Player 1")
    env.history(MATE)
    env.history(FOE)
    await poll_all(env)
    [embed] = env.recaps
    assert embed.title == "13-7 on Sunset"
    assert embed.colour == discord.Colour.light_grey()
    text = embed.description or ""
    assert "<@11> · Win" in text and "<@12> · Loss" in text
    [field] = embed.fields
    # Every unlinked player is listed, with their side.
    assert len([l for l in (field.value or "").splitlines() if " · Red · " in l or " · Blue · " in l]) == 8
    assert "Red" in (field.value or "") and "Blue" in (field.value or "")


async def test_a_friends_rr_change_that_has_not_arrived_is_unknown(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.link(11, MATE, "Fake Player 3")
    env.history(MAIN, 21)
    env.history(MATE, None)
    await poll_all(env)
    text = env.recaps[0].description or ""
    assert "+21 RR" in text and "<@11> · Omen · 22/12/10 · RR ?" in text


async def test_an_rr_history_failure_for_a_friend_shows_unknown_and_still_posts(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.link(11, MATE, "Fake Player 3")
    env.history(MAIN, 21)
    link_main = env.db.get_valorant_link(10)
    assert link_main is not None
    env.client.histories[MATE] = MmrHistory(None, None, ())
    env.client.fail = set()
    original = env.client.history

    async def flaky(region: str, puuid: str, priority: Priority = Priority.BACKGROUND) -> Any:
        if puuid == MATE:
            raise ValorantUnavailable("down")
        return await original(region, puuid, priority)

    env.client.history = flaky  # type: ignore[method-assign]
    await env.service.poll_player(link_main)
    assert "<@11> · Omen · 22/12/10 · RR ?" in (env.recaps[0].description or "")


async def test_old_matches_are_recorded_without_a_recap(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    env.clock.t = MATCH.started_at + MAX_RECAP_AGE_S + 1
    await poll_all(env)
    assert env.recaps == []
    assert env.db.has_valorant_match(MATCH_ID)
    assert env.client.called("match") == []


async def test_a_match_just_inside_the_age_limit_still_gets_a_recap(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    env.clock.t = MATCH.started_at + MAX_RECAP_AGE_S
    await poll_all(env)
    assert len(env.recaps) == 1


async def test_matches_from_before_linking_get_no_recap(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester", linked_at=MATCH.started_at + 60)
    env.history(MAIN)
    await poll_all(env)
    assert env.recaps == []
    assert env.db.has_valorant_match(MATCH_ID)


async def test_linking_records_current_games_so_nothing_old_is_recapped(env: Env) -> None:
    env.client.accounts[("Panda Tester", "EUW")] = Account(MAIN, "eu", "Panda Tester", "EUW", 1103)
    env.client.histories[MAIN] = fixture_history()
    env.client.ranks[MAIN] = Rank(27, "Radiant", 1177, 3277, "Radiant")
    # Linking happens half an hour after the game, which is within the age limit.
    await env.service.link(10, "Panda Tester", "EUW")
    await poll_all(env)
    assert env.recaps == []
    assert all(env.db.has_valorant_match(e.match_id) for e in fixture_history().entries)


async def test_unlinking_and_relinking_does_not_resurface_games(env: Env) -> None:
    env.client.accounts[("Panda Tester", "EUW")] = Account(MAIN, "eu", "Panda Tester", "EUW", 1)
    env.client.histories[MAIN] = fixture_history()
    await env.service.link(10, "Panda Tester", "EUW")
    env.service.unlink(10)
    await env.service.link(10, "Panda Tester", "EUW")
    await poll_all(env)
    assert env.recaps == []


async def test_the_match_is_recorded_before_the_post_is_attempted(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await env.service.publish_leaderboard(force=True)
    seen_at_send: list[bool] = []
    original = env.channel.send

    async def send(*args: Any, **kwargs: Any) -> Any:
        seen_at_send.append(env.db.has_valorant_match(MATCH_ID))
        return await original(*args, **kwargs)

    env.channel.send = send  # type: ignore[method-assign]
    await poll_all(env)
    # The recap, then the repost of the leaderboard.
    assert seen_at_send == [True, True]


async def test_a_refused_post_is_retried_at_the_next_poll_and_posted_once(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await env.service.publish_leaderboard(force=True)
    env.channel.send_error = forbidden()
    await poll_all(env)
    assert not env.db.has_valorant_match(MATCH_ID)
    env.channel.send_error = None
    await poll_all(env)
    assert len(env.recaps) == 1
    assert env.db.get_valorant_match_message(MATCH_ID) is not None
    await poll_all(env)
    assert len(env.recaps) == 1


async def test_a_match_that_is_not_competitive_is_recorded_without_a_recap(env: Env) -> None:
    env.client.matches[MATCH_ID] = replace(MATCH, queue="unrated")
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await poll_all(env)
    assert env.recaps == []
    assert env.db.has_valorant_match(MATCH_ID)


async def test_a_match_fetch_failure_is_retried_next_time(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    env.client.fail = {"match"}
    with pytest.raises(ValorantUnavailable):
        await poll_all(env)
    assert not env.db.has_valorant_match(MATCH_ID)
    env.client.fail = set()
    await poll_all(env)
    assert len(env.recaps) == 1


async def test_recaps_come_oldest_first(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester", seen=False)
    older = replace(MATCH, match_id=OLDER_MATCH_ID, started_at=MATCH.started_at - 1200, map_name="Abyss")
    env.client.matches[OLDER_MATCH_ID] = older
    env.client.histories[MAIN] = MmrHistory(
        "Name",
        "TAG",
        (
            HistoryEntry(MATCH_ID, "Sunset", MATCH.started_at, 15, 27, "Radiant", 1177, 3277),
            HistoryEntry(OLDER_MATCH_ID, "Abyss", older.started_at, 15, 27, "Radiant", 1162, 3262),
        ),
    )
    await poll_all(env)
    assert [e.title.split(" on ")[1] for e in env.recaps] == ["Abyss", "Sunset"]  # type: ignore[union-attr]


async def test_polling_updates_rank_snapshots_and_name(env: Env) -> None:
    env.link(10, MAIN, "Old Name")
    env.client.histories[MAIN] = MmrHistory(
        "New Name", "NEW", (HistoryEntry(OLDER_MATCH_ID, "Abyss", 1, 5, 25, "Immortal 2", 40, 2540),)
    )
    await poll_all(env)
    stored = env.db.get_valorant_link(10)
    assert stored is not None
    assert (stored.riot_id, stored.tier_name, stored.rr, stored.elo) == (
        "New Name#NEW", "Immortal 2", 40, 2540,
    )


async def test_polling_a_member_unlinked_meanwhile_does_nothing(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    link = env.db.get_valorant_link(10)
    assert link is not None
    env.db.unlink_valorant(10)
    await env.service.poll_player(link)
    assert env.recaps == []


# The loop

async def test_the_cycle_survives_api_errors_and_unexpected_ones(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.link(11, MATE, "Fake Player 3")
    env.link(12, FOE, "Fake Player 1")
    env.history(FOE)
    original = env.client.history
    polled: set[str] = set()

    async def broken(region: str, puuid: str, priority: Priority = Priority.BACKGROUND) -> Any:
        # Only each member's own poll fails; later lookups for their RR change work.
        first = puuid not in polled
        polled.add(puuid)
        if first and puuid == MAIN:
            raise ValorantUnavailable("down")
        if first and puuid == MATE:
            raise RuntimeError("boom")
        return await original(region, puuid, priority)

    env.client.history = broken  # type: ignore[method-assign]
    await env.service.run_cycle()
    # The third member was still polled and recapped.
    assert len(env.recaps) == 1
    assert FAILURE_PAUSE_S in env.clock.slept
    assert any("boom" in (r.exc_text or "") for r in caplog.records)


async def test_the_poll_loop_keeps_going_cycle_after_cycle(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.client.fail = {"history"}

    class Stop(BaseException):
        pass

    async def sleep(seconds: float) -> None:
        env.clock.t += seconds
        if len(env.client.called("history")) == 3:
            raise Stop

    env.service._sleep = sleep  # type: ignore[assignment]
    with pytest.raises(Stop):
        await env.service._poll_loop()
    assert env.client.called("history") == [MAIN] * 3


async def test_start_publishes_cleans_strays_and_starts_the_loops(env: Env) -> None:
    env.channel.stray = [StrayMessage(1, author_id=99), StrayMessage(2, author_id=1)]
    await env.service.start()
    try:
        assert len(env.channel.sent) == 1
        assert [s.deleted for s in env.channel.stray] == [True, False]
        assert len(env.service._tasks) == 2
    finally:
        await env.service.close()
    assert env.client.closed
    assert all(t.done() for t in env.service._tasks) or env.service._tasks == []


# Link and stats flows

async def test_link_stores_the_account_and_rank(env: Env) -> None:
    env.client.accounts[("Panda Tester", "EUW")] = Account(MAIN, "eu", "Panda Tester", "EUW", 1103)
    env.client.ranks[MAIN] = Rank(27, "Radiant", 1177, 3277, "Radiant")
    env.client.histories[MAIN] = fixture_history()
    link = await env.service.link(10, "Panda Tester", "EUW")
    assert (link.puuid, link.region, link.linked_at) == (MAIN, "eu", int(env.clock()))
    assert (link.tier_name, link.rr, link.peak_tier_name) == ("Radiant", 1177, "Radiant")
    assert all(priority is Priority.COMMAND for _, _, priority in env.client.calls)


async def test_link_errors_propagate_and_store_nothing(env: Env) -> None:
    with pytest.raises(RiotIdNotFound):
        await env.service.link(10, "Nobody", "0000")
    env.client.accounts[("A", "B")] = Account(MAIN, "eu", "A", "B", 1)
    env.client.fail = {"rank"}
    with pytest.raises(ValorantUnavailable):
        await env.service.link(10, "A", "B")
    assert env.db.get_valorant_link(10) is None
    env.client.fail = set()
    env.link(11, MAIN, "Someone")
    with pytest.raises(RiotIdTaken):
        await env.service.link(10, "A", "B")


async def test_an_unranked_player_is_stored_without_a_rank(env: Env) -> None:
    env.client.accounts[("A", "B")] = Account(MAIN, "eu", "A", "B", 1)
    env.client.ranks[MAIN] = Rank(0, "Unrated", 0, 0)
    link = await env.service.link(10, "A", "B")
    assert link.tier is None and link.elo is None


async def test_stats_joins_matches_with_stored_rr_changes_and_the_stored_rank(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.db.update_valorant_rank(
        10, tier=27, tier_name="Radiant", rr=1177, elo=3277, now=1, peak_tier_name="Radiant"
    )
    env.client.stored[MAIN] = fixture_history()
    env.client.recent[MAIN] = fixture_matches()
    link = env.db.get_valorant_link(10)
    assert link is not None
    stats = await env.service.stats(link)
    assert (stats.rank.tier_name, stats.rank.rr, stats.rank.peak_tier_name) == ("Radiant", 1177, "Radiant")
    first, second = stats.games[:2]
    assert (first.map_name, first.outcome, first.score, first.agent, first.kda, first.rr_change) == (
        "Sunset", "Win", "13-7", "Chamber", "25/11/1", 15,
    )
    assert second.map_name == "Abyss" and second.rr_change == 15
    assert all(priority is Priority.COMMAND for _, _, priority in env.client.calls)
    # The rank has one source, the poller; stats asks for neither rank nor live history.
    assert env.client.called("rank") == [] and env.client.called("history") == []


async def test_stats_never_writes_the_rank(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.client.ranks[MAIN] = Rank(27, "Radiant", 1177, 3277, "Radiant")
    env.client.recent[MAIN] = fixture_matches()
    link = env.db.get_valorant_link(10)
    assert link is not None
    await env.service.stats(link)
    after = env.db.get_valorant_link(10)
    assert after is not None and after.tier is None and after.peak_tier_name is None


async def test_stats_still_shows_games_when_the_stored_history_fails(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.client.recent[MAIN] = fixture_matches()
    env.client.fail = {"stored_history"}
    link = env.db.get_valorant_link(10)
    assert link is not None
    stats = await env.service.stats(link)
    assert stats.games and all(g.rr_change is None for g in stats.games)


async def test_stats_api_failure_propagates(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.client.fail = {"competitive_matches"}
    link = env.db.get_valorant_link(10)
    assert link is not None
    with pytest.raises(ValorantUnavailable):
        await env.service.stats(link)


# Leaderboard

def _line_ids(embed: discord.Embed) -> list[str]:
    return [line.split("<@")[1].split(">")[0] for line in (embed.description or "").splitlines() if "<@" in line]


def _rank(env: Env, uid: int, tier: int | None, rr: int | None, elo: int | None) -> None:
    env.db.update_valorant_rank(
        uid, tier=tier, tier_name=f"Tier{tier}" if tier else None, rr=rr, elo=elo, now=int(env.clock())
    )


async def test_leaderboard_orders_by_rank_then_rr_with_unranked_last(env: Env) -> None:
    for uid, puuid in ((1, "a"), (2, "b"), (3, "c"), (4, "d")):
        env.link(uid, puuid, f"P{uid}")
    _rank(env, 1, None, None, None)
    _rank(env, 2, 20, 30, 2030)
    _rank(env, 3, 21, 5, 2105)
    _rank(env, 4, 20, 80, 2080)
    await env.service.publish_leaderboard(force=True)
    embed = env.sent_embeds[0]
    assert _line_ids(embed) == ["3", "4", "2", "1"]
    lines = (embed.description or "").splitlines()
    assert any(line.startswith("1. Tier21 · 5 RR") for line in lines)
    assert any(line.startswith("4. Unranked") and "P1#TAG" in line for line in lines)
    assert "Updated <t:" in (embed.description or "")


async def test_leaderboard_shows_the_seven_day_change(env: Env) -> None:
    env.link(1, "a", "P1", linked_at=int(env.clock()) - 30 * 86400)
    db = env.db
    now = int(env.clock())
    db.update_valorant_rank(1, tier=20, tier_name="T", rr=1, elo=2000, now=now - 8 * 86400)
    db.update_valorant_rank(1, tier=20, tier_name="T", rr=50, elo=2049, now=now)
    await env.service.publish_leaderboard(force=True)
    assert "T · 50 RR · +49 · <@1>" in (env.sent_embeds[0].description or "")


async def test_an_empty_leaderboard_points_at_the_link_command(env: Env) -> None:
    await env.service.publish_leaderboard(force=True)
    assert "`/valorant link` in <#500>" in (env.sent_embeds[0].description or "")


async def test_the_leaderboard_is_edited_in_place_and_its_id_stored(env: Env) -> None:
    env.link(1, "a", "P1")
    await env.service.publish_leaderboard()
    message_id = env.channel.sent[0].id
    assert env.db.get_setting(LEADERBOARD_MESSAGE_KEY) == str(message_id)
    env.link(2, "b", "P2")
    env.service.mark_dirty()
    env.clock.t += LEADERBOARD_EDIT_INTERVAL_S
    await env.service.publish_leaderboard()
    assert len(env.channel.sent) == 1
    assert [i for i, _ in env.channel.edits] == [message_id]


async def test_edits_are_at_most_once_a_minute(env: Env) -> None:
    env.link(1, "a", "P1")
    await env.service.publish_leaderboard()
    env.link(2, "b", "P2")
    env.service.mark_dirty()
    env.clock.t += LEADERBOARD_EDIT_INTERVAL_S - 1
    await env.service.publish_leaderboard()
    assert env.channel.edits == []
    env.clock.t += 1
    await env.service.publish_leaderboard()
    assert len(env.channel.edits) == 1


async def test_an_unchanged_leaderboard_is_not_edited(env: Env) -> None:
    env.link(1, "a", "P1")
    await env.service.publish_leaderboard()
    env.clock.t += 10 * LEADERBOARD_EDIT_INTERVAL_S
    env.service.mark_dirty()
    await env.service.publish_leaderboard()
    assert env.channel.edits == [] and len(env.channel.sent) == 1


async def test_a_clean_leaderboard_does_nothing(env: Env) -> None:
    await env.service.publish_leaderboard()
    env.channel.sent.clear()
    env.clock.t += 1000
    await env.service.publish_leaderboard()
    assert env.channel.sent == [] and env.channel.edits == []


async def test_a_deleted_leaderboard_is_reposted(env: Env) -> None:
    await env.service.publish_leaderboard()
    old_id = env.channel.sent[0].id
    env.channel.gone.add(old_id)
    # Straight away, ignoring the one-minute wait.
    await env.service.on_raw_message_delete(SimpleNamespace(message_id=old_id))  # type: ignore[arg-type]
    assert len(env.channel.sent) == 2
    assert env.db.get_setting(LEADERBOARD_MESSAGE_KEY) == str(env.channel.sent[1].id)


async def test_bulk_deleting_the_leaderboard_reposts_it(env: Env) -> None:
    await env.service.publish_leaderboard()
    old_id = env.channel.sent[0].id
    env.channel.gone.add(old_id)
    await env.service.on_raw_bulk_message_delete(SimpleNamespace(message_ids={old_id}))  # type: ignore[arg-type]
    assert len(env.channel.sent) == 2


async def test_other_deletions_are_ignored(env: Env) -> None:
    await env.service.publish_leaderboard()
    await env.service.on_raw_message_delete(SimpleNamespace(message_id=123))  # type: ignore[arg-type]
    await env.service.on_raw_bulk_message_delete(SimpleNamespace(message_ids={123}))  # type: ignore[arg-type]
    assert len(env.channel.sent) == 1


async def test_a_missing_leaderboard_message_gets_posted_on_edit_failure(env: Env) -> None:
    await env.service.publish_leaderboard()
    env.channel.gone.add(env.channel.sent[0].id)
    env.link(1, "a", "P1")
    env.service.mark_dirty()
    env.clock.t += LEADERBOARD_EDIT_INTERVAL_S
    await env.service.publish_leaderboard()
    assert len(env.channel.sent) == 2


async def test_an_unknown_channel_is_logged_not_raised(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    env.db.set_setting(VALORANT_CHANNEL_KEY, "999")
    await env.service.publish_leaderboard(force=True)
    assert any("can't be posted" in r.getMessage() for r in caplog.records)


async def test_fifty_members_fit_in_one_embed_and_overflow_is_trimmed(env: Env) -> None:
    for uid in range(1, 51):
        env.link(uid, f"p{uid}", "A" * 16)
        _rank(env, uid, 27, 1000 + uid, 3000 + uid)
    await env.service.publish_leaderboard(force=True)
    description = env.sent_embeds[0].description or ""
    assert len(description) <= 4096
    assert "more" not in description
    # Same, with names so long they cannot all fit.
    for uid in range(1, 51):
        env.db.update_valorant_identity(uid, "N" * 40, "T" * 16)
    env.service.mark_dirty()
    await env.service.publish_leaderboard(force=True)
    trimmed = env.channel.edits[-1][1]["embed"].description
    assert len(trimmed) <= 4096 and "...and " in trimmed


# Channel hygiene

async def test_strays_in_the_channel_are_deleted_but_pandas_own_are_not(env: Env) -> None:
    stray = StrayMessage(5, author_id=99)
    own = StrayMessage(6, author_id=1)
    other_channel = StrayMessage(7, author_id=99, channel_id=800)
    for message in (stray, own, other_channel):
        await env.service.on_message(message)  # type: ignore[arg-type]
    assert (stray.deleted, own.deleted, other_channel.deleted) == (True, False, False)


async def test_a_failed_stray_delete_is_logged_not_raised(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    stray = StrayMessage(5, author_id=99)
    stray.delete_error = forbidden()
    await env.service.on_message(stray)  # type: ignore[arg-type]
    assert any("could not delete" in r.getMessage() for r in caplog.records)


async def test_startup_cleanup_deletes_only_other_peoples_messages(env: Env) -> None:
    strays = [StrayMessage(1, 99), StrayMessage(2, 1), StrayMessage(3, 98)]
    env.channel.stray = strays
    strays[0].delete_error = not_found()
    await env.service._delete_strays(env.channel)
    assert [s.deleted for s in strays] == [False, False, True]


# Recap log, leaderboard last

def two_matches(env: Env) -> Any:
    older = replace(MATCH, match_id=OLDER_MATCH_ID, started_at=MATCH.started_at - 1200, map_name="Abyss")
    env.client.matches[OLDER_MATCH_ID] = older
    env.client.histories[MAIN] = MmrHistory(
        "Name",
        "TAG",
        (
            HistoryEntry(MATCH_ID, "Sunset", MATCH.started_at, 15, 27, "Radiant", 1177, 3277),
            HistoryEntry(OLDER_MATCH_ID, "Abyss", older.started_at, 15, 27, "Radiant", 1162, 3262),
        ),
    )
    return older


async def test_earlier_recaps_survive_and_the_leaderboard_ends_up_last(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester", seen=False)
    older = two_matches(env)
    both = env.client.histories[MAIN]
    env.client.histories[MAIN] = MmrHistory("Name", "TAG", both.entries[1:])
    await poll_all(env)
    env.client.histories[MAIN] = both
    await poll_all(env)
    first_recap, second_recap = env.posted
    assert first_recap.kwargs["embed"].title.endswith(older.map_name)
    assert first_recap.id not in env.channel.deleted and second_recap.id not in env.channel.deleted
    # Only the leaderboards were deleted, never a recap.
    assert set(env.channel.deleted) == {b.id for b in env.boards[:-1]}
    assert env.live == [first_recap.id, second_recap.id, env.boards[-1].id]
    assert env.db.get_setting(LEADERBOARD_MESSAGE_KEY) == str(env.boards[-1].id)


async def test_the_leaderboard_is_deleted_and_reposted_after_a_recap(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await env.service.publish_leaderboard(force=True)
    old_board = env.channel.sent[0].id
    await poll_all(env)
    [recap] = env.posted
    assert env.channel.deleted == [old_board]
    assert len(env.boards) == 2 and env.boards[1].id > recap.id
    assert env.live == [recap.id, env.boards[1].id]
    assert env.db.get_setting(LEADERBOARD_MESSAGE_KEY) == str(env.boards[1].id)
    # The recap id is no longer stored.
    assert env.db.get_setting("valorant_recap_message_id") is None


async def test_several_recaps_in_one_cycle_repost_the_leaderboard_once(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester", seen=False)
    two_matches(env)
    await poll_all(env)
    assert len(env.posted) == 2
    assert len(env.boards) == 2
    assert env.live == [env.posted[0].id, env.posted[1].id, env.boards[-1].id]


async def test_the_leaderboard_is_still_edited_in_place_between_recaps(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await poll_all(env)
    board = env.boards[-1].id
    env.link(11, "zzz", "Another")
    env.service.mark_dirty()
    env.clock.t += LEADERBOARD_EDIT_INTERVAL_S
    await env.service.publish_leaderboard()
    assert [i for i, _ in env.channel.edits] == [board]
    assert len(env.boards) == 2


async def test_a_failed_repost_is_retried_on_the_next_tick(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN, name="Panda Tester")
    # The rank polling will find, so the leaderboard's content doesn't change later.
    env.service._store_rank(10, env.client.histories[MAIN].rank)  # type: ignore[arg-type]
    await env.service.publish_leaderboard(force=True)
    old_board = env.channel.sent[0].id
    original = env.channel.send
    sends = 0

    async def send(*args: Any, **kwargs: Any) -> Any:
        nonlocal sends
        sends += 1
        if sends == 2:  # the repost, after the recap itself
            raise forbidden()
        return await original(*args, **kwargs)

    env.channel.send = send  # type: ignore[method-assign]
    await poll_all(env)
    [recap] = env.posted
    assert "could not post the leaderboard" in caplog.text
    # The old leaderboard is still the stored one and still there.
    assert env.live == [old_board, recap.id]
    assert env.db.get_setting(LEADERBOARD_MESSAGE_KEY) == str(old_board)

    # Nothing about the content changed, so only the pending repost can trigger it.
    env.service._dirty = False
    env.clock.t += LEADERBOARD_EDIT_INTERVAL_S
    await env.service.publish_leaderboard()
    assert env.live == [recap.id, env.channel.sent[-1].id]
    assert env.db.get_setting(LEADERBOARD_MESSAGE_KEY) == str(env.channel.sent[-1].id)
    assert env.channel.deleted == [old_board]
    # Done: the next tick leaves it alone.
    count = len(env.channel.sent)
    env.clock.t += 1000
    await env.service.publish_leaderboard()
    assert len(env.channel.sent) == count


async def test_a_leaderboard_that_is_already_gone_does_not_break_the_repost(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await env.service.publish_leaderboard(force=True)
    env.channel.gone.add(env.channel.sent[0].id)
    await poll_all(env)
    assert env.live == [env.posted[0].id, env.boards[-1].id]


async def test_the_leaderboard_is_posted_before_the_first_recap(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await poll_all(env)
    first_board, recap, last_board = env.channel.sent
    assert first_board.id < recap.id < last_board.id
    assert str(last_board.id) == env.db.get_setting(LEADERBOARD_MESSAGE_KEY)


async def test_a_recap_waits_for_a_leaderboard_that_cannot_be_posted(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    env.channel.send_error = forbidden()
    await poll_all(env)
    # Not recorded, so it is retried once the channel works again.
    assert not env.db.has_valorant_match(MATCH_ID)
    env.channel.send_error = None
    await poll_all(env)
    assert len(env.recaps) == 1 and env.db.has_valorant_match(MATCH_ID)


async def test_startup_keeps_every_recap_and_the_leaderboard(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester", seen=False)
    two_matches(env)
    await poll_all(env)
    first, second = env.posted
    board = env.boards[-1]
    env.channel.deleted.clear()
    env.channel.stray = [StrayMessage(first.id, 1), StrayMessage(second.id, 1), StrayMessage(board.id, 1), StrayMessage(9, 99)]
    await env.service.start()
    try:
        assert [s.deleted for s in env.channel.stray] == [False, False, False, True]
        assert env.channel.deleted == []
    finally:
        await env.service.close()


# A match that keeps failing

async def test_a_failing_match_does_not_block_later_ones(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester", seen=False)
    two_matches(env)
    del env.client.matches[OLDER_MATCH_ID]
    [link] = env.db.list_valorant_links()
    with pytest.raises(ValorantUnavailable):
        await env.service.poll_player(link)
    assert len(env.recaps) == 1 and env.db.has_valorant_match(MATCH_ID)
    assert not env.db.has_valorant_match(OLDER_MATCH_ID)


async def test_a_failing_match_is_given_up_on_after_six_hours(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester", seen=False)
    two_matches(env)
    del env.client.matches[OLDER_MATCH_ID]
    [link] = env.db.list_valorant_links()
    with pytest.raises(ValorantUnavailable):
        await env.service.poll_player(link)
    env.clock.t += MAX_RECAP_AGE_S
    await env.service.poll_player(link)
    assert env.db.has_valorant_match(OLDER_MATCH_ID) and len(env.recaps) == 1


async def test_an_unexpected_error_in_one_match_does_not_stop_the_next(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester", seen=False)
    two_matches(env)
    env.client.matches[OLDER_MATCH_ID] = None  # type: ignore[assignment]
    [link] = env.db.list_valorant_links()
    await env.service.poll_player(link)
    assert len(env.recaps) == 1 and env.db.has_valorant_match(MATCH_ID)


# The channel being unknown

async def test_an_unknown_channel_is_logged_once_and_the_loop_backs_off(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.db.set_setting(VALORANT_CHANNEL_KEY, "999")

    class Stop(BaseException):
        pass

    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        if len(sleeps) == 4:
            raise Stop

    env.service._sleep = sleep  # type: ignore[assignment]
    env.service.mark_dirty()
    with pytest.raises(Stop):
        await env.service._leaderboard_loop()
    errors = [r for r in caplog.records if "unknown" in r.getMessage()]
    assert len(errors) == 1
    assert sleeps == [CHANNEL_RETRY_S] * 4


async def test_the_channel_being_found_again_resumes_the_loop_and_logging(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    env.db.set_setting(VALORANT_CHANNEL_KEY, "999")
    await env.service.publish_leaderboard(force=True)
    env.db.set_setting(VALORANT_CHANNEL_KEY, "700")
    await env.service.publish_leaderboard(force=True)
    assert len(env.channel.sent) == 1
    env.db.set_setting(VALORANT_CHANNEL_KEY, "999")
    await env.service.publish_leaderboard(force=True)
    assert len([r for r in caplog.records if "unknown" in r.getMessage()]) == 2


# The poller with the real client and limiter

def _real_service(env: Env, quota: FakeQuota, cost: int) -> ValorantService:
    session = FakeSession(
        {"/mmr-history/": lambda text: quota.respond(text, load("mmr_history"), cost=cost)}
    )
    limiter = RateLimiter(clock=env.clock, sleep=env.clock.sleep)
    client = ValorantClient("k", limiter=limiter, session=session)  # type: ignore[arg-type]
    return ValorantService(env.bot, client, clock=env.clock, sleep=env.clock.sleep)  # type: ignore[arg-type]


async def test_multi_unit_polling_stretches_the_cycle_and_never_overspends(env: Env) -> None:
    for uid in range(1, 13):
        env.link(uid, f"p{uid}", f"P{uid}")
    quota = FakeQuota(env.clock, limit=30, window=60)
    service = _real_service(env, quota, cost=3)
    start = env.clock.t
    await service.run_cycle()
    assert len(quota.seen) == 12
    # No 429s, and every background request began above the reserve.
    assert quota.used <= quota.limit
    assert all(remaining > RESERVE_UNITS for _, remaining in quota.seen)
    # 30 units at 3 each cannot fit 12 players above the reserve in one window.
    assert env.clock.t - start >= 60


async def test_a_command_still_gets_the_reserve_while_polling_waits(env: Env) -> None:
    for uid in range(1, 13):
        env.link(uid, f"p{uid}", f"P{uid}")
    quota = FakeQuota(env.clock, limit=30, window=60)
    service = _real_service(env, quota, cost=3)
    for link in env.db.list_valorant_links()[:7]:
        await service.poll_player(link)
    assert quota.limit - quota.used <= RESERVE_UNITS
    waited = len(env.clock.slept)
    quota.seen.clear()
    session = service.client._session  # type: ignore[attr-defined]
    session.routes["/stored-mmr-history/"] = lambda text: quota.respond(text, load("mmr_history"))
    await service.client.stored_history("eu", "p1", 5)
    assert len(env.clock.slept) == waited


async def test_cheap_polling_uses_one_unit_per_player_and_does_not_wait(env: Env) -> None:
    for uid in range(1, 11):
        env.link(uid, f"p{uid}", f"P{uid}")
    quota = FakeQuota(env.clock, limit=30, window=60)
    service = _real_service(env, quota, cost=1)
    start = env.clock.t
    await service.run_cycle()
    assert env.clock.t == start and quota.used == 10


# Results for the weekly recap


def results(env: Env) -> list[tuple[str, int, int, int]]:
    rows = env.db._conn.execute(
        "SELECT match_id, user_id, won, at FROM valorant_results ORDER BY user_id"
    ).fetchall()
    return [tuple(r) for r in rows]  # type: ignore[misc]


async def test_a_recap_stores_a_result_for_each_linked_member(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.link(11, MATE, "Fake Player 3")
    env.link(12, FOE, "Fake Player 1")
    for puuid in (MAIN, MATE, FOE):
        env.history(puuid)
    await poll_all(env)
    # The two on Red won 13-7; the one on Blue lost.
    assert results(env) == [
        (MATCH_ID, 10, 1, MATCH.started_at),
        (MATCH_ID, 11, 1, MATCH.started_at),
        (MATCH_ID, 12, 0, MATCH.started_at),
    ]


async def test_results_are_stored_once_per_match_and_member(env: Env) -> None:
    env.link(10, MAIN, "Panda Tester")
    env.link(11, MATE, "Fake Player 3")
    env.history(MAIN)
    env.history(MATE)
    await poll_all(env)
    await poll_all(env)
    assert len(results(env)) == 2
    assert env.db.add_valorant_result(MATCH_ID, 10, False, 0) is False
    assert len(results(env)) == 2


async def test_no_results_for_matches_that_get_no_recap(env: Env) -> None:
    env.client.matches[MATCH_ID] = replace(MATCH, queue="unrated")
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await poll_all(env)
    assert results(env) == []


async def test_a_result_storage_failure_does_not_stop_the_recap(env: Env) -> None:
    def boom(*_: Any) -> bool:
        raise RuntimeError("db is locked")

    env.db.add_valorant_result = boom  # type: ignore[method-assign]
    env.link(10, MAIN, "Panda Tester")
    env.history(MAIN)
    await poll_all(env)
    assert len(env.recaps) == 1


async def test_a_team_missing_from_the_match_stores_no_result_for_that_member_only(env: Env) -> None:
    red = next(t for t in MATCH.teams if t.won)
    env.client.matches[MATCH_ID] = replace(MATCH, teams=(red,))
    env.link(10, MAIN, "Panda Tester")
    env.link(12, FOE, "Fake Player 1")
    env.history(MAIN)
    env.history(FOE)
    await poll_all(env)
    assert len(env.recaps) == 1
    assert results(env) == [(MATCH_ID, 10, 1, MATCH.started_at)]
