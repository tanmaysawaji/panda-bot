"""The Valorant service: linking, stats, the polling loop, the leaderboard and recaps.

One loop walks the linked members round-robin and asks the API for each one's
MMR history. That single response gives the current rank and the ids of their
latest competitive games, so a new game costs one match fetch shared by every
linked member in it. Recaps are a permanent log. The leaderboard is a single
message kept in step with the stored ranks, edited at most once a minute, and
reposted below each new recap so it stays the newest message.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import discord

from ..catchup import surely_unsent
from ..checks import commands_channel_id, stored_id
from ..db import Database, ValorantLink
from ..setup import VALORANT_CHANNEL_KEY
from .api import (
    HistoryEntry,
    Match,
    MatchPlayer,
    Priority,
    Rank,
    ValorantClient,
    ValorantUnavailable,
)
from .render import (
    RecapPlayer,
    StatsGame,
    leaderboard_embed,
    leaderboard_lines,
    recap_embed,
)

log = logging.getLogger(__name__)

LEADERBOARD_MESSAGE_KEY = "valorant_leaderboard_message_id"

# A game that started this long before the last check may still have been in play then.
GAME_SLACK_S = 2 * 3600
# How far back HenrikDev's stored copy is read when the live page doesn't reach the last check.
CATCH_UP_GAMES = 100
# A game that fails this many times (six hours at a cycle a minute) is given up on.
MAX_FAILURES = 360
CHECKED_KEY = "valorant_checked:{}"
FAILURES_KEY = "valorant_failures:{}"
LEADERBOARD_EDIT_INTERVAL_S = 60.0
LEADERBOARD_TICK_S = 5.0
# How often to look for #panda-valorant again while it is unknown.
CHANNEL_RETRY_S = 300.0
# A cycle takes at least this long, so a handful of members isn't polled in a burst
# every few seconds.
MIN_CYCLE_S = 60.0
FAILURE_PAUSE_S = 30.0
CLEANUP_HISTORY_LIMIT = 50
STATS_GAMES = 5
# Stored history entries to fetch, with slack beyond the games shown.
STATS_HISTORY_SIZE = 10


class _Outcome(enum.Enum):
    """What became of a new match."""

    POSTED = 1
    DONE = 2
    BLOCKED = 3
    """It couldn't be posted now, and neither could any other."""


@dataclass(frozen=True)
class _Found:
    """One member's poll: the games not yet handled and the RR changes seen."""

    link: ValorantLink
    fetched_at: int
    new: tuple[HistoryEntry, ...]
    changes: dict[str, int]
    complete: bool
    """False if older games may exist that couldn't be fetched."""


@dataclass(frozen=True)
class Stats:
    """What `/valorant stats` shows."""

    link: ValorantLink
    rank: Rank
    games: tuple[StatsGame, ...]


class ValorantService:
    """Owns the API client, the poller and the two kinds of messages Panda posts."""

    def __init__(
        self,
        bot: Any,
        client: ValorantClient,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._bot = bot
        self.client = client
        self._clock = clock
        self._sleep = sleep
        self._tasks: list[asyncio.Task[None]] = []
        self._leaderboard_lock = asyncio.Lock()
        self._dirty = True
        self._last_lines: list[str] | None = None
        self._last_edit: float | None = None
        # A recap was posted and the leaderboard hasn't been moved below it yet.
        self._board_stale = False
        self._channel_missing_logged = False
        # The match endpoint answered during the current round of recaps.
        self._match_answered = False
        self.caught_up = False
        """Whether a polling cycle has finished, so games missed while off are posted."""

    @property
    def _db(self) -> Database:
        return self._bot.db

    def _now(self) -> int:
        return int(self._clock())

    def _channel(self) -> discord.TextChannel | None:
        channel_id = stored_id(self._db, VALORANT_CHANNEL_KEY)
        if channel_id is None:
            return None
        channel = self._bot.get_channel(channel_id)
        return channel if isinstance(channel, discord.TextChannel) else None

    def _channel_or_log(self, what: str) -> discord.TextChannel | None:
        """The channel, or None after logging once per outage."""
        channel = self._channel()
        if channel is not None:
            self._channel_missing_logged = False
        elif not self._channel_missing_logged:
            self._channel_missing_logged = True
            log.error("valorant: #panda-valorant is unknown, so %s can't be posted", what)
        return channel

    # Lifecycle

    async def start(self) -> None:
        """Publish the leaderboard, clear strays, and start polling.

        Call once at startup, after server setup.
        """
        await self.publish_leaderboard(force=True)
        channel = self._channel()
        if channel is not None:
            await self._delete_strays(channel)
        self._tasks = [
            asyncio.create_task(self._poll_loop(), name="valorant-poll"),
            asyncio.create_task(self._leaderboard_loop(), name="valorant-leaderboard"),
        ]

    async def close(self) -> None:
        """Stop the loops and close the HTTP session."""
        for task in self._tasks:
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks = []
        await self.client.close()

    # Commands

    async def link(self, user_id: int, name: str, tag: str) -> ValorantLink:
        """Link `user_id` to a Riot ID.

        Raises `RiotIdNotFound`, `ValorantUnavailable` or `db.RiotIdTaken`. Their
        existing games are recorded as seen so none of them gets a recap.
        """
        account = await self.client.account(name, tag)
        rank, history = await asyncio.gather(
            self.client.rank(account.region, account.puuid),
            self.client.history(account.region, account.puuid, Priority.COMMAND),
        )
        self._db.link_valorant(
            user_id,
            puuid=account.puuid,
            name=account.name,
            tag=account.tag,
            region=account.region,
            linked_at=self._now(),
            match_ids=[e.match_id for e in history.entries],
        )
        self._db.set_setting(CHECKED_KEY.format(user_id), str(self._now()))
        self._store_rank(user_id, rank)
        self.mark_dirty()
        link = self._db.get_valorant_link(user_id)
        assert link is not None
        return link

    def unlink(self, user_id: int) -> ValorantLink | None:
        """Remove the member's link. None if they had none."""
        link = self._db.unlink_valorant(user_id)
        if link is not None:
            self.mark_dirty()
        return link

    async def stats(self, link: ValorantLink) -> Stats:
        """Stored rank and peak, plus the last 5 competitive games.

        The rank is whatever the poller last stored; this never writes it.
        Raises `ValorantUnavailable` if the matches can't be fetched.
        """
        matches, rr_by_match = await asyncio.gather(
            self.client.competitive_matches(link.region, link.puuid, STATS_GAMES),
            self._stored_rr_changes(link),
        )
        games: list[StatsGame] = []
        for match in matches:
            me = next((p for p in match.players if p.puuid == link.puuid), None)
            result = match.team(me.team_id) if me else None
            if me is None or result is None:
                continue
            if result.won:
                outcome = "Win"
            elif result.rounds_won == result.rounds_lost:
                outcome = "Draw"
            else:
                outcome = "Loss"
            games.append(
                StatsGame(
                    map_name=match.map_name,
                    outcome=outcome,
                    score=f"{result.rounds_won}-{result.rounds_lost}",
                    agent=me.agent,
                    kda=f"{me.kills}/{me.deaths}/{me.assists}",
                    rr_change=rr_by_match.get(match.match_id),
                )
            )
        fresh = self._db.get_valorant_link(link.user_id) or link
        stored = Rank(fresh.tier, fresh.tier_name, fresh.rr, fresh.elo, fresh.peak_tier_name)
        return Stats(link=fresh, rank=stored, games=tuple(games))

    async def _stored_rr_changes(self, link: ValorantLink) -> dict[str, int]:
        """RR change by match id from the stored history; empty if it fails, so
        the games still show with "RR ?"."""
        try:
            history = await self.client.stored_history(
                link.region, link.puuid, STATS_HISTORY_SIZE, Priority.COMMAND
            )
        except ValorantUnavailable as exc:
            log.warning("valorant: no stored history for %s: %s", link.riot_id, exc)
            return {}
        return {e.match_id: e.rr_change for e in history.entries}

    def _store_rank(self, user_id: int, rank: Rank) -> None:
        # An unranked player has no meaningful elo, and a zero would make their
        # first real rank look like a huge climb.
        tier = (rank.tier, rank.tier_name, rank.rr, rank.elo) if rank.ranked else (None,) * 4
        changed = self._db.update_valorant_rank(
            user_id,
            tier=tier[0],
            tier_name=tier[1],
            rr=tier[2],
            elo=tier[3],
            now=self._now(),
            peak_tier_name=rank.peak_tier_name,
            peak_tier=rank.peak_tier,
        )
        if changed:
            self.mark_dirty()

    # Polling

    async def _poll_loop(self) -> None:
        while True:
            started = self._clock()
            await self.run_cycle()
            await self._sleep(max(MIN_CYCLE_S - (self._clock() - started), 1.0))

    async def run_cycle(self) -> None:
        """Poll every linked member once, then recap what is new across all of them,
        oldest first. Never raises: failures are logged and the next one carries on."""
        found: list[_Found] = []
        unsure = False
        for link in self._db.list_valorant_links():
            try:
                found.append(await self._refresh(link))
            except asyncio.CancelledError:
                raise
            except ValorantUnavailable as exc:
                log.warning("valorant: polling %s failed: %s", link.riot_id, exc)
                unsure = True
                await self._sleep(FAILURE_PAUSE_S)
            except Exception:
                log.exception("valorant: polling %s crashed", link.riot_id)
                unsure = True
        try:
            if await self._recap_new(found, unsure=unsure) is not None:
                await self._sleep(FAILURE_PAUSE_S)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("valorant: posting the new games crashed")
        self.caught_up = True
        self.mark_dirty()

    async def poll_player(self, link: ValorantLink) -> None:
        """Refresh one member's rank and recap any games that are new."""
        failure = await self._recap_new([await self._refresh(link)])
        if failure is not None:
            raise failure

    async def _refresh(self, link: ValorantLink) -> _Found:
        """Store the member's rank and name, and collect the games not yet handled."""
        fetched_at = self._now()
        history = await self.client.history(link.region, link.puuid, Priority.BACKGROUND)
        current = self._db.get_valorant_link(link.user_id)
        if current is None or current.puuid != link.puuid:
            return _Found(link, fetched_at, (), {}, False)
        if history.name and history.tag and self._db.update_valorant_identity(
            link.user_id, history.name, history.tag
        ):
            self.mark_dirty()
        rank = history.rank
        if rank is not None:
            self._store_rank(link.user_id, rank)
        current = self._db.get_valorant_link(link.user_id) or current
        entries = list(history.entries)
        complete = True
        checked = stored_id(self._db, CHECKED_KEY.format(link.user_id))
        since = None if checked is None else checked - GAME_SLACK_S
        # The live page is short. If even its oldest game is newer than the last
        # check, a long outage has pushed some off it.
        if since is not None and entries and entries[-1].started_at > since:
            try:
                older = await self.client.stored_history(
                    link.region, link.puuid, CATCH_UP_GAMES, Priority.BACKGROUND
                )
            except ValorantUnavailable as exc:
                log.warning("valorant: no older games for %s: %s", link.riot_id, exc)
                complete = False
            else:
                on_page = {e.match_id for e in entries}
                entries += [
                    e
                    for e in older.entries
                    if e.match_id not in on_page and e.started_at >= since
                ]
        new = tuple(e for e in entries if not self._db.has_valorant_match(e.match_id))
        changes = {e.match_id: e.rr_change for e in history.entries}
        changes.update({e.match_id: e.rr_change for e in new})
        return _Found(current, fetched_at, new, changes, complete)

    async def _recap_new(
        self, found: list[_Found], *, unsure: bool = False
    ) -> ValorantUnavailable | None:
        """Recap the new games, oldest first, and note who is now up to date. Returns
        the first API failure. `unsure` is set when some member couldn't be polled."""
        # One entry per match. Links come oldest first, so it is from a member who was
        # linked when the game was played, if any was.
        games: dict[str, tuple[ValorantLink, HistoryEntry]] = {}
        for one in found:
            for entry in one.new:
                games.setdefault(entry.match_id, (one.link, entry))
        changes = {one.link.user_id: one.changes for one in found}
        # A failing match stays unrecorded and is retried.
        owed: set[str] = set()
        failure: ValorantUnavailable | None = None
        posted = False
        unanswered: list[tuple[ValorantLink, str]] = []
        self._match_answered = False
        for link, entry in sorted(games.values(), key=lambda g: g[1].started_at):
            try:
                outcome = await self._handle_new_match(link, entry, changes, unsure)
            except asyncio.CancelledError:
                raise
            except ValorantUnavailable as exc:
                log.warning("valorant: match %s failed: %s", entry.match_id, exc)
                failure = failure or exc
                unanswered.append((link, entry.match_id))
                continue
            except Exception:
                log.exception("valorant: match %s crashed", entry.match_id)
                if not self._give_up(entry.match_id):
                    owed.add(entry.match_id)
                continue
            if outcome is _Outcome.BLOCKED:
                # Nothing later goes out ahead of it.
                owed.update(games)
                break
            posted = posted or outcome is _Outcome.POSTED
            self._db.delete_setting(FAILURES_KEY.format(entry.match_id))
        # A try only counts against a game if the endpoint was working: while it is
        # down for everyone, nothing is learnt about the game.
        if unanswered and not self._match_answered:
            self._match_answered = await self._match_endpoint_up(unanswered[0][0].region)
        for _, match_id in unanswered:
            if not (self._match_answered and self._give_up(match_id)):
                owed.add(match_id)
        for one in found:
            if one.complete and not any(e.match_id in owed for e in one.new):
                self._db.set_setting(CHECKED_KEY.format(one.link.user_id), str(one.fetched_at))
        if posted:
            # Once after the last recap, not once per recap.
            await self.repost_leaderboard()
        return failure

    async def _match_endpoint_up(self, region: str) -> bool:
        """Whether a match that has been recapped before can still be fetched."""
        known = self._db.last_posted_valorant_match()
        if known is None:
            return False
        try:
            await self.client.match(region, known, Priority.BACKGROUND)
        except ValorantUnavailable:
            return False
        return True

    def _give_up(self, match_id: str) -> bool:
        """Count a failure of the match; True, recording it as seen, after too many."""
        key = FAILURES_KEY.format(match_id)
        failures = (stored_id(self._db, key) or 0) + 1
        if failures < MAX_FAILURES:
            self._db.set_setting(key, str(failures))
            return False
        log.error("valorant: giving up on match %s after %d tries", match_id, failures)
        self._db.record_valorant_match(match_id, self._now())
        self._db.delete_setting(key)
        return True

    async def _handle_new_match(
        self,
        link: ValorantLink,
        entry: HistoryEntry,
        changes: dict[int, dict[str, int]],
        unsure: bool,
    ) -> _Outcome:
        """Recap the match if it should be."""
        now = self._now()
        linked = self._db.list_valorant_links()
        before_linking = entry.started_at < link.linked_at
        if before_linking:
            # Someone else who was linked by then may have played it too.
            if not any(l.linked_at <= entry.started_at for l in linked):
                self._db.record_valorant_match(entry.match_id, now)
                return _Outcome.DONE
            # Left unrecorded: the member who couldn't be polled may have played it.
            if unsure:
                return _Outcome.DONE

        match = await self.client.match(link.region, entry.match_id, Priority.BACKGROUND)
        self._match_answered = True
        links = {l.puuid: l for l in self._db.list_valorant_links()}
        in_match = [(links[p.puuid], p) for p in match.players if p.puuid in links]
        if before_linking and all(m.linked_at > entry.started_at for m, _ in in_match):
            self._db.record_valorant_match(entry.match_id, now)
            return _Outcome.DONE
        if not match.competitive or not in_match:
            self._db.record_valorant_match(entry.match_id, now)
            return _Outcome.DONE

        recap: list[RecapPlayer] = []
        for member, player in in_match:
            if member.user_id == link.user_id:
                change: int | None = entry.rr_change
            else:
                change = changes.get(member.user_id, {}).get(entry.match_id)
                if change is None:
                    change = await self._rr_change(member, entry.match_id)
            recap.append(RecapPlayer(member, player, change))
        embed = recap_embed(match, recap)

        # A leaderboard must exist before the first recap. Without one nothing is
        # recorded and the match is retried.
        if stored_id(self._db, LEADERBOARD_MESSAGE_KEY) is None:
            await self.publish_leaderboard(force=True)
        if stored_id(self._db, LEADERBOARD_MESSAGE_KEY) is None:
            return _Outcome.BLOCKED
        channel = self._channel_or_log("the recap")
        if channel is None:
            return _Outcome.BLOCKED

        # Recorded before posting: a crash between the two loses a recap, which
        # beats posting it twice. It also is what stops a second linked member
        # in the same match from posting it again.
        if not self._db.record_valorant_match(entry.match_id, now):
            return _Outcome.DONE
        self._record_results(match, in_match)
        try:
            message = await channel.send(embed=embed)
        except Exception as exc:
            log.error("valorant: could not post the recap for %s: %s", entry.match_id, exc)
            if not surely_unsent(exc):
                return _Outcome.DONE
            # Let go of the claim, so the next poll tries again.
            self._db.forget_valorant_match(entry.match_id)
            return _Outcome.BLOCKED
        self._db.set_valorant_match_message(entry.match_id, message.id)
        self._board_stale = True
        return _Outcome.POSTED

    def _record_results(self, match: Match, in_match: list[tuple[ValorantLink, MatchPlayer]]) -> None:
        """Store whether each linked member won, for the weekly recap. Never raises:
        the recap goes out whether or not this works."""
        try:
            for member, player in in_match:
                team = match.team(player.team_id)
                if team is None:
                    continue
                self._db.add_valorant_result(
                    match.match_id, member.user_id, team.won, match.started_at
                )
        except Exception:
            log.exception("valorant: could not store the results of %s", match.match_id)

    async def _delete_message(self, channel: discord.TextChannel, message_id: int) -> None:
        try:
            await channel.get_partial_message(message_id).delete()
        except discord.NotFound:
            pass
        except discord.HTTPException as exc:
            log.error("valorant: could not delete the old leaderboard %d: %s", message_id, exc)

    async def _rr_change(self, member: ValorantLink, match_id: str) -> int | None:
        """The member's own RR change for the match, or None if it isn't there yet."""
        try:
            history = await self.client.history(member.region, member.puuid, Priority.BACKGROUND)
        except ValorantUnavailable as exc:
            log.warning("valorant: no RR history for %s: %s", member.riot_id, exc)
            return None
        return next((e.rr_change for e in history.entries if e.match_id == match_id), None)

    # Leaderboard

    def mark_dirty(self) -> None:
        """Note that the leaderboard may be out of date. The loop publishes it."""
        self._dirty = True

    async def _leaderboard_loop(self) -> None:
        while True:
            await self.publish_leaderboard()
            known = self._channel() is not None
            await self._sleep(LEADERBOARD_TICK_S if known else CHANNEL_RETRY_S)

    async def publish_leaderboard(self, *, force: bool = False) -> None:
        """Edit the leaderboard if it changed and the last edit is over a minute old.

        `force` skips the wait, for startup and for a deleted message. Never raises.
        """
        async with self._leaderboard_lock:
            try:
                await self._publish(force)
            except Exception:
                log.exception("valorant: leaderboard update failed")

    async def _publish(self, force: bool) -> None:
        if not self._dirty and not force and not self._board_stale:
            return
        links = self._db.list_valorant_links()
        now = self._now()
        changes = {l.user_id: self._db.valorant_elo_change(l.user_id, now) for l in links}
        lines = leaderboard_lines(links, changes)
        message_id = stored_id(self._db, LEADERBOARD_MESSAGE_KEY)
        moving = self._board_stale and message_id is not None
        if lines == self._last_lines and message_id is not None and not force and not moving:
            self._dirty = False
            return
        if (
            message_id is not None
            and not force
            and self._last_edit is not None
            and self._clock() - self._last_edit < LEADERBOARD_EDIT_INTERVAL_S
        ):
            return
        channel = self._channel_or_log("the leaderboard")
        if channel is None:
            return
        self._last_edit = self._clock()
        if moving:
            await self._repost(channel, lines, now, message_id)
            return
        embed = leaderboard_embed(lines, now, self._commands_mention())
        if message_id is not None:
            try:
                await channel.get_partial_message(message_id).edit(embed=embed)
            except discord.NotFound:
                log.info("valorant: the leaderboard message is gone; posting a new one")
            except discord.HTTPException as exc:
                log.error("valorant: could not edit the leaderboard: %s", exc)
                return
            else:
                self._last_lines, self._dirty = lines, False
                return
        await self._post_leaderboard(channel, embed, lines)

    async def _post_leaderboard(
        self, channel: discord.TextChannel, embed: discord.Embed, lines: list[str]
    ) -> bool:
        try:
            message = await channel.send(embed=embed)
        except discord.HTTPException as exc:
            log.error("valorant: could not post the leaderboard: %s", exc)
            return False
        self._db.set_setting(LEADERBOARD_MESSAGE_KEY, str(message.id))
        self._last_lines, self._dirty, self._board_stale = lines, False, False
        log.info("valorant: posted the leaderboard (%d)", message.id)
        return True

    async def repost_leaderboard(self) -> None:
        """Move the leaderboard below the newest recap. If that fails it stays
        pending and the leaderboard loop retries. Never raises."""
        async with self._leaderboard_lock:
            try:
                links = self._db.list_valorant_links()
                now = self._now()
                changes = {l.user_id: self._db.valorant_elo_change(l.user_id, now) for l in links}
                channel = self._channel_or_log("the leaderboard")
                if channel is None:
                    return
                self._last_edit = self._clock()
                await self._repost(
                    channel,
                    leaderboard_lines(links, changes),
                    now,
                    stored_id(self._db, LEADERBOARD_MESSAGE_KEY),
                )
            except Exception:
                log.exception("valorant: leaderboard repost failed")

    async def _repost(
        self,
        channel: discord.TextChannel,
        lines: list[str],
        now: int,
        old_id: int | None,
    ) -> None:
        embed = leaderboard_embed(lines, now, self._commands_mention())
        # The new message is posted and stored before the old one is deleted, so the
        # delete event for the old id is not mistaken for losing the leaderboard.
        if await self._post_leaderboard(channel, embed, lines) and old_id is not None:
            await self._delete_message(channel, old_id)

    def _commands_mention(self) -> str:
        channel_id = commands_channel_id(self._db)
        return f"<#{channel_id}>" if channel_id is not None else "#panda"

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.message_id == stored_id(self._db, LEADERBOARD_MESSAGE_KEY):
            log.info("valorant: the leaderboard message was deleted; posting a new one")
            await self.publish_leaderboard(force=True)

    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        if stored_id(self._db, LEADERBOARD_MESSAGE_KEY) in payload.message_ids:
            log.info("valorant: the leaderboard message was bulk-deleted; posting a new one")
            await self.publish_leaderboard(force=True)

    # Channel hygiene

    async def on_message(self, message: discord.Message) -> None:
        """Delete anything posted in #panda-valorant except Panda's own messages."""
        if message.channel.id != stored_id(self._db, VALORANT_CHANNEL_KEY):
            return
        if message.author.id == self._bot.user.id:
            return
        try:
            await message.delete()
        except discord.HTTPException as exc:
            log.error("valorant: could not delete message %d: %s", message.id, exc)

    async def _delete_strays(self, channel: discord.TextChannel) -> None:
        """Delete everyone else's messages; Panda's own leaderboard and recaps stay."""
        try:
            async for message in channel.history(limit=CLEANUP_HISTORY_LIMIT):
                if message.author.id == self._bot.user.id:
                    continue
                try:
                    await message.delete()
                except discord.HTTPException as exc:
                    log.error("valorant: could not delete stray message %d: %s", message.id, exc)
        except discord.HTTPException as exc:
            log.error("valorant: could not read #panda-valorant history: %s", exc)
