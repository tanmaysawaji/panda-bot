"""Turning Valorant data into Discord embeds: leaderboard, recap and stats.

Pure functions of their inputs, so the wording and ordering are testable
without a gateway. Riot IDs are free text and go through `display_name`, the
same escaping sound names get.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import discord

from ..commands.sounds import display_name
from ..db import ValorantLink
from .api import Match, MatchPlayer, Rank

DESCRIPTION_LIMIT = 4096
FIELD_LIMIT = 1024
STAR = "⭐"

GREEN = discord.Colour.green()
RED = discord.Colour.red()
GREY = discord.Colour.light_grey()


def riot_id(name: str, tag: str) -> str:
    """`Name#TAG`, escaped for display."""
    return display_name(f"{name}#{tag}")


def rr_change_text(change: int | None) -> str:
    """"+21 RR", "-14 RR", "0 RR", or "RR ?" when the API hasn't caught up."""
    if change is None:
        return "RR ?"
    return f"{change:+d} RR" if change else "0 RR"


def _ranked(link: ValorantLink) -> bool:
    return link.tier is not None and link.tier >= 3


def leaderboard_order(links: Sequence[ValorantLink]) -> list[ValorantLink]:
    """Highest tier first, then RR; unranked members last."""
    return sorted(
        links,
        key=lambda link: (
            -(link.tier if _ranked(link) and link.tier is not None else -1),
            -(link.rr or 0),
            link.name.casefold(),
            link.user_id,
        ),
    )


def leaderboard_lines(
    links: Sequence[ValorantLink], changes: dict[int, int | None]
) -> list[str]:
    """One line per linked member, best first."""
    lines = []
    for position, link in enumerate(leaderboard_order(links), start=1):
        if _ranked(link):
            rank = f"{link.tier_name} · {link.rr} RR"
            change = changes.get(link.user_id)
            week = "-" if change is None else (f"{change:+d}" if change else "0")
            rank = f"{rank} · {week}"
        else:
            rank = "Unranked"
        lines.append(
            f"{position}. {rank} · <@{link.user_id}> · {riot_id(link.name, link.tag)}"
        )
    return lines


def leaderboard_embed(
    lines: Sequence[str], updated_at: int, commands_channel: str
) -> discord.Embed:
    """The leaderboard message: header, the lines that fit, and when it was updated."""
    if not lines:
        body = [f"Nobody has linked a Riot ID yet. Use `/valorant link` in {commands_channel}."]
    else:
        body = ["Rank · RR · RR change over the last 7 days"]
    footer = f"\nUpdated <t:{updated_at}:R>"
    kept = list(lines)

    def build(dropped: int) -> str:
        more = [f"...and {dropped} more"] if dropped else []
        return "\n".join(body + ([""] if lines else []) + kept + more) + footer

    description = build(0)
    while len(description) > DESCRIPTION_LIMIT and kept:
        kept.pop()
        description = build(len(lines) - len(kept))
    return discord.Embed(
        title="Valorant leaderboard", description=description, colour=GREY
    )


@dataclass(frozen=True)
class RecapPlayer:
    """A linked member as they played one match."""

    link: ValorantLink
    player: MatchPlayer
    rr_change: int | None


def top_performer(players: Sequence[RecapPlayer]) -> RecapPlayer | None:
    """The linked player with the best combat score, but only when 2+ linked
    players were in the match: a lone player has nobody to beat."""
    if len(players) < 2:
        return None
    return max(players, key=lambda p: (p.player.score, p.player.kills))


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _opponent_line(player: MatchPlayer, *, side: str | None = None) -> str:
    hs = player.headshot_pct
    parts = [
        f"{riot_id(player.name, player.tag)} ({player.agent})",
        player.tier_name,
        f"K/D {player.kd:.2f}",
        f"HS {hs}%" if hs is not None else "HS -",
        f"Lvl {player.level}",
    ]
    if side is not None:
        parts.insert(1, side)
    return " · ".join(parts)


def _opponent_lines(
    players: Sequence[MatchPlayer], *, with_side: bool
) -> list[str]:
    """Opponent lines, grouped by party when any 2+ queued together."""

    def line(p: MatchPlayer) -> str:
        return _opponent_line(p, side=p.team_id if with_side else None)

    parties: dict[str, list[MatchPlayer]] = {}
    for p in players:
        if p.party_id:
            parties.setdefault(p.party_id, []).append(p)
    groups = [g for g in parties.values() if len(g) >= 2]
    if not groups:
        return [line(p) for p in players]
    # sorted is stable, so equal-sized parties keep the scoreboard order.
    groups.sort(key=len, reverse=True)
    grouped = {id(p) for g in groups for p in g}
    lines: list[str] = []
    for group in groups:
        lines.append(f"👥 Party of {len(group)}")
        lines.extend(line(p) for p in group)
    solos = [p for p in players if id(p) not in grouped]
    if solos:
        lines.append("Solo")
        lines.extend(line(p) for p in solos)
    return lines


def recap_embed(match: Match, linked: Sequence[RecapPlayer]) -> discord.Embed:
    """A match recap: result, one line per linked player, then the unlinked
    teammates (when all linked players are on one team), then the opponents."""
    team_ids = {p.player.team_id for p in linked}
    results = {tid: match.team(tid) for tid in team_ids}
    mixed = len(team_ids) > 1
    star = top_performer(linked)

    if mixed or any(r is None for r in results.values()):
        # Linked players on both sides: nobody's win or loss is the headline.
        top = max(match.teams, key=lambda t: t.rounds_won, default=None)
        title = (
            f"{top.rounds_won}-{top.rounds_lost} on {match.map_name}"
            if top
            else f"Match on {match.map_name}"
        )
        colour = GREY
    else:
        result = next(iter(results.values()))
        assert result is not None
        score = f"{result.rounds_won}-{result.rounds_lost}"
        if result.won:
            verdict, colour = "Victory", GREEN
        elif result.rounds_won == result.rounds_lost:
            verdict, colour = "Draw", GREY
        else:
            verdict, colour = "Defeat", RED
        title = f"{verdict} {score} on {match.map_name}"

    lines = []
    for entry in linked:
        p = entry.player
        stats = f"{p.kills}/{p.deaths}/{p.assists}"
        parts = [f"<@{entry.link.user_id}>"]
        if mixed:
            result = match.team(p.team_id)
            if result and result.won:
                parts.append("Win")
            elif result and result.rounds_won == result.rounds_lost:
                parts.append("Draw")
            else:
                parts.append("Loss")
        parts += [p.agent, stats, rr_change_text(entry.rr_change)]
        lines.append((f"{STAR} " if entry is star else "") + " · ".join(parts))

    linked_ids = {p.player.puuid for p in linked}
    if not mixed:
        teammates = [
            p for p in match.players if p.team_id in team_ids and p.puuid not in linked_ids
        ]
        lines.extend(_opponent_lines(teammates, with_side=False))
    lines.append(f"Started <t:{match.started_at}:R>")

    embed = discord.Embed(title=title, description="\n".join(lines), colour=colour)

    if mixed:
        others = [p for p in match.players if p.puuid not in linked_ids]
        opponent_lines = _opponent_lines(others, with_side=True)
    else:
        opponent_lines = _opponent_lines(
            [p for p in match.players if p.team_id not in team_ids], with_side=False
        )
    if opponent_lines:
        embed.add_field(
            name="Opponents",
            value=_truncate("\n".join(opponent_lines), FIELD_LIMIT),
            inline=False,
        )
    return embed


@dataclass(frozen=True)
class StatsGame:
    """One of the last competitive games shown by /valorant stats."""

    map_name: str
    outcome: str
    score: str
    agent: str
    kda: str
    rr_change: int | None


def stats_embed(link: ValorantLink, rank: Rank, games: Sequence[StatsGame]) -> discord.Embed:
    """Rank, RR, peak and the last games for `/valorant stats`."""
    if rank.ranked:
        current = f"**{rank.tier_name}** · {rank.rr} RR"
    else:
        current = "**Unranked**"
    peak = rank.peak_tier_name or "unknown"
    embed = discord.Embed(
        title=riot_id(link.name, link.tag),
        description=f"{current}\nPeak: **{peak}**",
        colour=GREY,
    )
    if games:
        value = "\n".join(
            f"{g.outcome} {g.score} · {g.map_name} · {g.agent} · {g.kda}"
            f" · {rr_change_text(g.rr_change)}"
            for g in games
        )
    else:
        value = "No competitive games yet."
    embed.add_field(
        name=f"Last {len(games)} competitive games" if games else "Competitive games",
        value=_truncate(value, FIELD_LIMIT),
        inline=False,
    )
    return embed
