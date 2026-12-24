"""valorant/render.py: recap, leaderboard and stats embeds."""

from __future__ import annotations

from dataclasses import replace

import discord

from panda.db import ValorantLink
from panda.valorant.render import (
    GREEN,
    GREY,
    RED,
    RecapPlayer,
    StatsGame,
    leaderboard_embed,
    leaderboard_lines,
    recap_embed,
    rr_change_text,
    stats_embed,
    top_performer,
)
from panda.valorant.api import Match, Rank
from tests.valorant_fakes import MAIN_PUUID, fixture_match, puuid_of

MATCH = fixture_match()


def link(user_id: int, puuid: str, name: str = "N", tier: int | None = None, rr: int | None = None) -> ValorantLink:
    return ValorantLink(user_id, puuid, name, "TAG", "eu", 0, tier, f"T{tier}" if tier else None, rr, None, None, None)


def recap_player(user_id: int, puuid: str, change: int | None = 10) -> RecapPlayer:
    player = next(p for p in MATCH.players if p.puuid == puuid)
    return RecapPlayer(link(user_id, puuid), player, change)


def test_rr_change_wording() -> None:
    assert [rr_change_text(x) for x in (21, -14, 0, None)] == ["+21 RR", "-14 RR", "0 RR", "RR ?"]


def test_recap_for_a_win_lists_opponents_with_their_match_stats() -> None:
    embed = recap_embed(MATCH, [recap_player(10, MAIN_PUUID, 21)])
    assert embed.title == "Victory 13-7 on Sunset"
    assert embed.colour == GREEN
    [field] = embed.fields
    assert field.name == "Opponents"
    # Players 2 and 5 queued together; the rest were solo. Fake Player 1: 9/16 and
    # 10 of 30 shots on the head. The linked player's own team is never listed.
    assert (field.value or "").splitlines() == [
        "👥 Party of 2",
        "Fake Player 2#1002 (Fade) · Radiant · K/D 1.27 · HS 47% · Lvl 558",
        "Fake Player 5#1005 (Chamber) · Immortal 3 · K/D 1.07 · HS 39% · Lvl 738",
        "Solo",
        "Fake Player 1#1001 (Omen) · Immortal 3 · K/D 0.56 · HS 33% · Lvl 792",
        "Fake Player 6#1006 (Reyna) · Immortal 3 · K/D 0.42 · HS 26% · Lvl 167",
        "Fake Player 7#1007 (Hush) · Immortal 3 · K/D 0.53 · HS 31% · Lvl 384",
    ]
    assert "Started <t:" in (embed.description or "")


def test_unlinked_teammates_follow_the_linked_players_grouped_by_party() -> None:
    embed = recap_embed(MATCH, [recap_player(10, MAIN_PUUID, 21)])
    # Fake Player 3 queued with the linked player, so among the unlinked it is solo.
    assert (embed.description or "").splitlines()[:-1] == [
        "<@10> · Chamber · 25/11/1 · +21 RR",
        "👥 Party of 2",
        "Fake Player 4#1004 (Jett) · Immortal 3 · K/D 0.77 · HS 38% · Lvl 1405",
        "Fake Player 9#1009 (Raze) · Immortal 3 · K/D 0.85 · HS 55% · Lvl 173",
        "Solo",
        "Fake Player 3#1003 (Omen) · Radiant · K/D 1.83 · HS 52% · Lvl 932",
        "Fake Player 8#1008 (Reyna) · Immortal 3 · K/D 1.25 · HS 36% · Lvl 107",
    ]
    assert (embed.description or "").splitlines()[-1].startswith("Started <t:")


def test_a_linked_teammate_is_not_listed_again_as_a_random() -> None:
    embed = recap_embed(MATCH, [recap_player(10, MAIN_PUUID), recap_player(11, puuid_of("Fake Player 3"))])
    description = embed.description or ""
    assert "Fake Player 3#" not in description and "Panda Tester#" not in description
    assert "Fake Player 8#1008" in description


def test_friends_on_both_sides_list_no_teammates_in_the_description() -> None:
    embed = recap_embed(MATCH, [recap_player(10, MAIN_PUUID), recap_player(11, puuid_of("Fake Player 1"))])
    assert "#" not in (embed.description or "")


def test_recap_for_a_loss_is_red_and_lists_the_winners() -> None:
    embed = recap_embed(MATCH, [recap_player(10, puuid_of("Fake Player 1"))])
    assert embed.title == "Defeat 7-13 on Sunset"
    assert embed.colour == RED
    names = [line.split("#")[0] for line in (embed.fields[0].value or "").splitlines()]
    assert "Panda Tester" in names and "Fake Player 3" in names
    # Panda Tester and Fake Player 3 were a party; 4 and 9 were another.
    assert names[0] == "👥 Party of 2" and "Solo" in names


def test_a_draw_is_grey() -> None:
    teams = tuple(replace(t, rounds_won=12, rounds_lost=12, won=False) for t in MATCH.teams)
    embed = recap_embed(replace(MATCH, teams=teams), [recap_player(10, MAIN_PUUID)])
    assert embed.title == "Draw 12-12 on Sunset"
    assert embed.colour == GREY


def _with_parties(parties: dict[str, str | None]) -> Match:
    """The fixture match with party ids set by player name; others are solo."""
    players = tuple(replace(p, party_id=parties.get(p.name, p.puuid)) for p in MATCH.players)
    return replace(MATCH, players=players)


def _opponents(match: Match) -> list[str]:
    embed = recap_embed(match, [recap_player(10, MAIN_PUUID)])
    return [l.split(" (")[0] if " (" in l else l for l in (embed.fields[0].value or "").splitlines()]


def test_parties_of_three_and_two_come_largest_first_then_solos() -> None:
    match = _with_parties(
        {"Fake Player 1": "a", "Fake Player 2": "b", "Fake Player 5": "b", "Fake Player 6": "b", "Fake Player 7": "a"}
    )
    assert _opponents(match) == [
        "👥 Party of 3",
        "Fake Player 2#1002",
        "Fake Player 5#1005",
        "Fake Player 6#1006",
        "👥 Party of 2",
        "Fake Player 1#1001",
        "Fake Player 7#1007",
    ]


def test_one_party_of_two_then_solos() -> None:
    match = _with_parties({"Fake Player 6": "x", "Fake Player 7": "x"})
    assert _opponents(match) == [
        "👥 Party of 2",
        "Fake Player 6#1006",
        "Fake Player 7#1007",
        "Solo",
        "Fake Player 1#1001",
        "Fake Player 2#1002",
        "Fake Player 5#1005",
    ]


def test_all_solos_render_the_plain_list() -> None:
    embed = recap_embed(_with_parties({}), [recap_player(10, MAIN_PUUID)])
    assert (embed.fields[0].value or "").splitlines() == [
        "Fake Player 1#1001 (Omen) · Immortal 3 · K/D 0.56 · HS 33% · Lvl 792",
        "Fake Player 2#1002 (Fade) · Radiant · K/D 1.27 · HS 47% · Lvl 558",
        "Fake Player 5#1005 (Chamber) · Immortal 3 · K/D 1.07 · HS 39% · Lvl 738",
        "Fake Player 6#1006 (Reyna) · Immortal 3 · K/D 0.42 · HS 26% · Lvl 167",
        "Fake Player 7#1007 (Hush) · Immortal 3 · K/D 0.53 · HS 31% · Lvl 384",
    ]


def test_a_missing_party_id_counts_as_solo() -> None:
    # Two players without one are not a party, even though both are "empty".
    players = tuple(replace(p, party_id="") for p in MATCH.players)
    embed = recap_embed(replace(MATCH, players=players), [recap_player(10, MAIN_PUUID)])
    lines = (embed.fields[0].value or "").splitlines()
    assert len(lines) == 5 and not any(l in ("Solo",) or l.startswith("👥") for l in lines)


def test_parties_are_grouped_in_the_mixed_teams_case_too() -> None:
    foe = recap_player(11, puuid_of("Fake Player 1"))
    embed = recap_embed(MATCH, [recap_player(10, MAIN_PUUID), foe])
    assert (embed.fields[0].value or "").splitlines() == [
        "👥 Party of 2",
        "Fake Player 2#1002 (Fade) · Blue · Radiant · K/D 1.27 · HS 47% · Lvl 558",
        "Fake Player 5#1005 (Chamber) · Blue · Immortal 3 · K/D 1.07 · HS 39% · Lvl 738",
        "👥 Party of 2",
        "Fake Player 4#1004 (Jett) · Red · Immortal 3 · K/D 0.77 · HS 38% · Lvl 1405",
        "Fake Player 9#1009 (Raze) · Red · Immortal 3 · K/D 0.85 · HS 55% · Lvl 173",
        "Solo",
        "Fake Player 3#1003 (Omen) · Red · Radiant · K/D 1.83 · HS 52% · Lvl 932",
        "Fake Player 6#1006 (Reyna) · Blue · Immortal 3 · K/D 0.42 · HS 26% · Lvl 167",
        "Fake Player 7#1007 (Hush) · Blue · Immortal 3 · K/D 0.53 · HS 31% · Lvl 384",
        "Fake Player 8#1008 (Reyna) · Red · Immortal 3 · K/D 1.25 · HS 36% · Lvl 107",
    ]


def test_the_field_stays_under_the_limit_with_parties() -> None:
    players = tuple(replace(p, name="n" * 200, party_id="same") for p in MATCH.players)
    embed = recap_embed(replace(MATCH, players=players), [recap_player(10, MAIN_PUUID)])
    assert len(embed.fields[0].value or "") <= 1024


def _mixed_lines(match: object) -> list[str]:
    foe = recap_player(11, puuid_of("Fake Player 1"))
    embed = recap_embed(match, [recap_player(10, MAIN_PUUID), foe])  # type: ignore[arg-type]
    return (embed.description or "").splitlines()


def test_friends_on_both_sides_get_a_win_and_a_loss() -> None:
    lines = _mixed_lines(MATCH)
    assert "Win" in lines[0] and "Loss" in lines[1]


def test_a_drawn_game_with_friends_on_both_sides_says_draw_for_both() -> None:
    teams = tuple(replace(t, rounds_won=12, rounds_lost=12, won=False) for t in MATCH.teams)
    lines = _mixed_lines(replace(MATCH, teams=teams))
    assert " · Draw · " in lines[0] and " · Draw · " in lines[1]
    assert "Loss" not in "\n".join(lines)


def test_no_shots_shows_a_dash_for_headshots() -> None:
    players = tuple(
        replace(p, headshots=0, bodyshots=0, legshots=0) if p.team_id == "Blue" else p
        for p in MATCH.players
    )
    embed = recap_embed(replace(MATCH, players=players), [recap_player(10, MAIN_PUUID)])
    assert " · HS - · " in (embed.fields[0].value or "")


def test_riot_ids_in_the_opponents_table_are_escaped() -> None:
    players = tuple(
        replace(p, name="**x**<@1>") if p.puuid == puuid_of("Fake Player 1") else p
        for p in MATCH.players
    )
    embed = recap_embed(replace(MATCH, players=players), [recap_player(10, MAIN_PUUID)])
    assert "**\\*\\*x\\*\\*\\<@1>" not in (embed.fields[0].value or "")
    assert "\\*\\*x\\*\\*\\<@1>#1001" in (embed.fields[0].value or "")


def test_the_opponents_field_never_exceeds_the_embed_limit() -> None:
    players = tuple(replace(p, name="n" * 200) for p in MATCH.players)
    embed = recap_embed(replace(MATCH, players=players), [recap_player(10, MAIN_PUUID)])
    assert len(embed.fields[0].value or "") <= 1024


def test_top_performer_needs_two_linked_players_and_the_best_combat_score() -> None:
    main = recap_player(10, MAIN_PUUID)
    mate = recap_player(11, puuid_of("Fake Player 3"))
    assert top_performer([main]) is None
    assert top_performer([]) is None
    # 6297 against 6091.
    assert top_performer([mate, main]) is main


def test_leaderboard_lines_rank_rr_and_unranked() -> None:
    links = [link(1, "a", "Low", 20, 10), link(2, "b", "High", 25, 0), link(3, "c", "None")]
    lines = leaderboard_lines(links, {1: -12, 2: 30})
    assert lines == [
        "1. T25 · 0 RR · +30 · <@2> · High#TAG",
        "2. T20 · 10 RR · -12 · <@1> · Low#TAG",
        "3. Unranked · <@3> · None#TAG",
    ]


def test_leaderboard_unknown_and_zero_change() -> None:
    lines = leaderboard_lines([link(1, "a", "A", 20, 10), link(2, "b", "B", 20, 5)], {2: 0})
    assert lines[0].endswith("T20 · 10 RR · - · <@1> · A#TAG")
    assert lines[1] == "2. T20 · 5 RR · 0 · <@2> · B#TAG"


def test_leaderboard_ties_break_the_same_way_every_time() -> None:
    a = link(1, "a", "Zed", 20, 10)
    b = link(2, "b", "Amy", 20, 10)
    assert leaderboard_lines([a, b], {}) == leaderboard_lines([b, a], {})


def test_leaderboard_embed_has_an_updated_stamp() -> None:
    embed = leaderboard_embed(["1. x"], 1234, "<#5>")
    assert embed.title == "Valorant leaderboard"
    assert (embed.description or "").endswith("Updated <t:1234:R>")


def test_stats_embed_ranked_and_no_games() -> None:
    embed = stats_embed(link(1, "a", "N"), Rank(27, "Radiant", 5, 3000, "Radiant"), [])
    assert "**Radiant** · 5 RR" in (embed.description or "")
    assert embed.fields[0].value == "No competitive games yet."


def test_stats_embed_unranked_and_unknown_rr() -> None:
    game = StatsGame("Ascent", "Loss", "9-13", "Jett", "10/14/3", None)
    embed = stats_embed(link(1, "a", "N"), Rank(None, None, None, None), [game])
    assert "**Unranked**" in (embed.description or "") and "Peak: **unknown**" in (embed.description or "")
    assert embed.fields[0].value == "Loss 9-13 · Ascent · Jett · 10/14/3 · RR ?"
    assert isinstance(embed, discord.Embed)
