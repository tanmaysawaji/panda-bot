"""A small client for the unofficial HenrikDev Valorant API.

Every response is parsed into frozen dataclasses. A missing or renamed field is
logged and surfaces as `ValorantUnavailable` (or, inside a list, drops that one
entry), never as a KeyError somewhere downstream.

All requests pass through one `RateLimiter`. HenrikDev charges the key in units
(1 per request, plus 1 for each request it makes to Riot on our behalf), so the
limiter paces from the `X-RateLimit-*` response headers rather than counting calls.
Commands go ahead of background polling and may use the reserve it leaves.
"""

from __future__ import annotations

import asyncio
import enum
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote

import aiohttp
from yarl import URL

log = logging.getLogger(__name__)

BASE_URL = "https://api.henrikdev.xyz"
REQUEST_TIMEOUT_S = 10.0
PLATFORM = "pc"
COMPETITIVE = "competitive"

# Background polling only runs while more than this many units remain in the window.
RESERVE_UNITS = 10
COMMAND_MAX_WAIT_S = 3.0
DEFAULT_BACKOFF_S = 60.0
# A bare 429 or a bogus reset header still has to be a bounded wait.
MAX_BACKOFF_S = 120.0
# Bodies this large are parsed in a worker thread so the event loop stays free.
LARGE_BODY_BYTES = 64 * 1024
# The only 404 body code that means the Riot ID does not exist.
CODE_ACCOUNT_NOT_FOUND = 22
# "No MMR data found for user": a real player who has no rank yet.
CODE_NO_MMR_DATA = 25


class ValorantUnavailable(Exception):
    """The API failed, timed out, rate-limited Panda, or answered with something unreadable."""


class RiotIdNotFound(Exception):
    """The API has no account with that Riot ID."""


class Priority(enum.Enum):
    """Who is asking: a person waiting on a reply, or the background poller."""

    COMMAND = 0
    BACKGROUND = 1


class RateLimiter:
    """Header-driven pacing with two priorities and a shared 429 back-off.

    `note` feeds it each response's remaining units and seconds to reset.
    Background requests wait for the reset whenever `reserve` or fewer units
    remain; commands wait only when none remain. `clock` and `sleep` are
    injectable so tests run on virtual time.
    """

    def __init__(
        self,
        *,
        reserve: int = RESERVE_UNITS,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._reserve = reserve
        self._clock = clock
        self._sleep = sleep
        self._remaining: int | None = None
        self._reset_at = 0.0
        self._blocked_until = 0.0
        self._commands_waiting = 0

    def back_off(self, seconds: float) -> None:
        """Refuse every request for `seconds`, after the API said 429."""
        seconds = min(max(seconds, 0.0), MAX_BACKOFF_S)
        self._blocked_until = max(self._blocked_until, self._clock() + seconds)

    def note(self, remaining: int, reset_s: float | None) -> None:
        """Record the units left in the window and the seconds until it resets."""
        reset_s = DEFAULT_BACKOFF_S if reset_s is None else min(max(reset_s, 0.0), MAX_BACKOFF_S)
        self._remaining = remaining
        self._reset_at = self._clock() + reset_s

    def _wait_needed(self, priority: Priority) -> float:
        """Seconds until a request of `priority` may go; 0 if it may go now."""
        now = self._clock()
        if self._remaining is not None and now >= self._reset_at:
            self._remaining = None
        wait = max(self._blocked_until - now, 0.0)
        floor = self._reserve if priority is Priority.BACKGROUND else 0
        if self._remaining is not None and self._remaining <= floor:
            wait = max(wait, self._reset_at - now)
        return wait

    def _take(self) -> None:
        # Responses carry the true figure; this only keeps concurrent callers
        # from all seeing the same stale count.
        if self._remaining is not None:
            self._remaining -= 1

    async def acquire(self, priority: Priority) -> None:
        """Wait until a request may go, then claim it.

        A command waits at most `COMMAND_MAX_WAIT_S` and then raises
        `ValorantUnavailable`. Background work waits as long as it takes, and
        also while any command is waiting, so commands always go first.
        """
        if priority is Priority.COMMAND:
            self._commands_waiting += 1
            try:
                deadline = self._clock() + COMMAND_MAX_WAIT_S
                while True:
                    wait = self._wait_needed(priority)
                    if wait <= 0:
                        break
                    if self._clock() + wait > deadline:
                        raise ValorantUnavailable("rate limit: no units within the wait cap")
                    await self._sleep(wait)
            finally:
                self._commands_waiting -= 1
        else:
            while True:
                wait = self._wait_needed(priority)
                if wait <= 0 and self._commands_waiting == 0:
                    break
                await self._sleep(wait if wait > 0 else 0.05)
        self._take()


@dataclass(frozen=True)
class Account:
    """A Riot account as the account endpoint describes it."""

    puuid: str
    region: str
    name: str
    tag: str
    level: int


@dataclass(frozen=True)
class Rank:
    """Current competitive standing. All None for a player who has none."""

    tier: int | None
    tier_name: str | None
    rr: int | None
    elo: int | None
    peak_tier_name: str | None = None
    peak_tier: int | None = None

    @property
    def ranked(self) -> bool:
        # Tier ids 0 to 2 are "Unrated" and unused slots; Iron 1 is 3.
        return self.tier is not None and self.tier >= 3


@dataclass(frozen=True)
class HistoryEntry:
    """One competitive game's effect on the rank, newest first in `MmrHistory`."""

    match_id: str
    map_name: str
    started_at: int
    rr_change: int
    tier: int
    tier_name: str
    rr: int
    elo: int


@dataclass(frozen=True)
class MmrHistory:
    """Recent competitive games, newest first, with the account name as of now."""

    name: str | None
    tag: str | None
    entries: tuple[HistoryEntry, ...]

    @property
    def rank(self) -> Rank | None:
        """The rank after the newest game, or None with no history."""
        if not self.entries:
            return None
        newest = self.entries[0]
        return Rank(newest.tier, newest.tier_name, newest.rr, newest.elo)


@dataclass(frozen=True)
class MatchPlayer:
    """One player's line in a match."""

    puuid: str
    name: str
    tag: str
    team_id: str
    agent: str
    tier: int
    tier_name: str
    level: int
    score: int
    kills: int
    deaths: int
    assists: int
    headshots: int
    bodyshots: int
    legshots: int
    # Players sharing a party id queued together. Empty if the API omits it.
    party_id: str = ""

    @property
    def riot_id(self) -> str:
        return f"{self.name}#{self.tag}"

    @property
    def kd(self) -> float:
        return self.kills / self.deaths if self.deaths else float(self.kills)

    @property
    def headshot_pct(self) -> int | None:
        """Headshots as a percentage of shots that hit; None with no shots."""
        shots = self.headshots + self.bodyshots + self.legshots
        return round(100 * self.headshots / shots) if shots else None


@dataclass(frozen=True)
class TeamResult:
    """A team's round score and whether it won."""

    team_id: str
    rounds_won: int
    rounds_lost: int
    won: bool


@dataclass(frozen=True)
class Match:
    """A finished match: its teams and all ten players."""

    match_id: str
    map_name: str
    started_at: int
    queue: str
    teams: tuple[TeamResult, ...]
    players: tuple[MatchPlayer, ...]

    @property
    def competitive(self) -> bool:
        return self.queue == COMPETITIVE

    def team(self, team_id: str) -> TeamResult | None:
        return next((t for t in self.teams if t.team_id == team_id), None)


class _NotFound(Exception):
    """An HTTP 404 whose body says the account does not exist."""


class _Malformed(Exception):
    """A response lacked a field Panda needs."""


def _field(obj: Any, *path: str) -> Any:
    """`obj[path[0]][path[1]]...`, raising `_Malformed` if any step is missing."""
    cur = obj
    for key in path:
        if not isinstance(cur, dict) or cur.get(key) is None:
            raise _Malformed(".".join(path))
        cur = cur[key]
    return cur


def _int(obj: Any, *path: str) -> int:
    value = _field(obj, *path)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise _Malformed(".".join(path))
    return int(value)


def _str(obj: Any, *path: str) -> str:
    value = _field(obj, *path)
    if not isinstance(value, str):
        raise _Malformed(".".join(path))
    return value


def _optional_str(obj: Any, key: str) -> str:
    value = obj.get(key) if isinstance(obj, dict) else None
    return value if isinstance(value, str) else ""


def _timestamp(obj: Any, *path: str) -> int:
    raw = _str(obj, *path)
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError as exc:
        raise _Malformed(".".join(path)) from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return int(parsed.timestamp())


def _list(obj: Any, *path: str) -> list[Any]:
    value = _field(obj, *path)
    if not isinstance(value, list):
        raise _Malformed(".".join(path))
    return value


def parse_account(body: Any) -> Account:
    """Parse an account response."""
    return Account(
        puuid=_str(body, "data", "puuid"),
        region=_str(body, "data", "region").lower(),
        name=_str(body, "data", "name"),
        tag=_str(body, "data", "tag"),
        level=_int(body, "data", "account_level"),
    )


def parse_rank(body: Any) -> Rank:
    """Parse an MMR response into the current rank and peak."""
    peak = _field(body, "data").get("peak")
    return Rank(
        tier=_int(body, "data", "current", "tier", "id"),
        tier_name=_str(body, "data", "current", "tier", "name"),
        rr=_int(body, "data", "current", "rr"),
        elo=_int(body, "data", "current", "elo"),
        peak_tier_name=_peak_name(peak),
        peak_tier=_peak_tier(peak),
    )


def _peak_tier(peak: Any) -> int | None:
    try:
        return _int(peak, "tier", "id")
    except _Malformed:
        return None


def _peak_name(peak: Any) -> str | None:
    try:
        return _str(peak, "tier", "name")
    except _Malformed:
        return None


def parse_history(body: Any) -> MmrHistory:
    """Parse an MMR history response, skipping entries it cannot read.

    Handles both shapes: the live endpoint's `data.history` with `data.account`,
    and the stored endpoint's bare `data` list, which carries no account.
    """
    data = _field(body, "data")
    raw_entries = data if isinstance(data, list) else _list(body, "data", "history")
    entries: list[HistoryEntry] = []
    for raw in raw_entries:
        try:
            queue = raw.get("queue_id") if isinstance(raw, dict) else None
            if queue not in (None, COMPETITIVE):
                continue
            entries.append(
                HistoryEntry(
                    match_id=_str(raw, "match_id"),
                    map_name=_str(raw, "map", "name"),
                    started_at=_timestamp(raw, "date"),
                    rr_change=_int(raw, "last_change"),
                    tier=_int(raw, "tier", "id"),
                    tier_name=_str(raw, "tier", "name"),
                    rr=_int(raw, "rr"),
                    elo=_int(raw, "elo"),
                )
            )
        except _Malformed as exc:
            log.error("valorant api: skipping an MMR history entry without %s", exc)
    account = data.get("account") if isinstance(data, dict) else None
    account = account if isinstance(account, dict) else {}
    entries.sort(key=lambda e: e.started_at, reverse=True)
    return MmrHistory(
        name=account.get("name") if isinstance(account.get("name"), str) else None,
        tag=account.get("tag") if isinstance(account.get("tag"), str) else None,
        entries=tuple(entries),
    )


def _parse_player(raw: Any) -> MatchPlayer:
    return MatchPlayer(
        puuid=_str(raw, "puuid"),
        name=_str(raw, "name"),
        tag=_str(raw, "tag"),
        team_id=_str(raw, "team_id"),
        agent=_str(raw, "agent", "name"),
        tier=_int(raw, "tier", "id"),
        tier_name=_str(raw, "tier", "name"),
        level=_int(raw, "account_level"),
        score=_int(raw, "stats", "score"),
        kills=_int(raw, "stats", "kills"),
        deaths=_int(raw, "stats", "deaths"),
        assists=_int(raw, "stats", "assists"),
        headshots=_int(raw, "stats", "headshots"),
        bodyshots=_int(raw, "stats", "bodyshots"),
        legshots=_int(raw, "stats", "legshots"),
        party_id=_optional_str(raw, "party_id"),
    )


def parse_match(raw: Any) -> Match:
    """One match object, as returned by the match endpoint or inside a match list."""
    players: list[MatchPlayer] = []
    for entry in _list(raw, "players"):
        try:
            players.append(_parse_player(entry))
        except _Malformed as exc:
            log.error("valorant api: skipping a match player without %s", exc)
    teams: list[TeamResult] = []
    for entry in _list(raw, "teams"):
        try:
            won = _field(entry, "won")
            if not isinstance(won, bool):
                raise _Malformed("won")
            teams.append(
                TeamResult(
                    team_id=_str(entry, "team_id"),
                    rounds_won=_int(entry, "rounds", "won"),
                    rounds_lost=_int(entry, "rounds", "lost"),
                    won=won,
                )
            )
        except _Malformed as exc:
            log.error("valorant api: skipping a match team without %s", exc)
    return Match(
        match_id=_str(raw, "metadata", "match_id"),
        map_name=_str(raw, "metadata", "map", "name"),
        started_at=_timestamp(raw, "metadata", "started_at"),
        queue=_str(raw, "metadata", "queue", "id"),
        teams=tuple(teams),
        players=tuple(players),
    )


def parse_match_list(body: Any) -> list[Match]:
    """Parse a match list response, dropping matches it cannot read."""
    matches: list[Match] = []
    for raw in _list(body, "data"):
        try:
            matches.append(parse_match(raw))
        except _Malformed as exc:
            log.error("valorant api: skipping a listed match without %s", exc)
    return matches


class ValorantClient:
    """The HenrikDev endpoints Panda uses, behind one limiter and one HTTP session."""

    def __init__(
        self,
        api_key: str,
        *,
        limiter: RateLimiter | None = None,
        session: aiohttp.ClientSession | None = None,
    ) -> None:
        self._key = api_key
        self.limiter = limiter or RateLimiter()
        self._session = session

    async def close(self) -> None:
        if self._session is not None and not self._session.closed:
            await self._session.close()

    def _http(self) -> aiohttp.ClientSession:
        # Created on first use so it belongs to the running loop.
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_S)
            )
        return self._session

    async def _get(
        self,
        path: str,
        priority: Priority,
        params: dict[str, str] | None = None,
        *,
        missing_ok: bool = False,
        account_lookup: bool = False,
    ) -> Any:
        """GET and decode JSON.

        A 404 is `_NotFound` only for body error code 22 and only when
        `account_lookup`; with `missing_ok`, code 25 (no MMR data) returns None.
        Every other failure, any other 404 included, is `ValorantUnavailable`.
        """
        await self.limiter.acquire(priority)
        url = URL(BASE_URL + path, encoded=True)
        if params:
            url = url.with_query(params)
        try:
            async with self._http().get(
                url, headers={"Authorization": self._key}
            ) as response:
                self._note_headers(response)
                if response.status == 429:
                    self.limiter.back_off(
                        _header_float(response, "Retry-After")
                        or _header_float(response, "X-RateLimit-Reset")
                        or DEFAULT_BACKOFF_S
                    )
                    raise ValorantUnavailable("HTTP 429")
                if response.status in (401, 403):
                    log.error(
                        "valorant api: HTTP %d, is HENRIKDEV_API_KEY valid?", response.status
                    )
                    raise ValorantUnavailable(f"HTTP {response.status}")
                if response.status == 404:
                    code = _error_code(await _decode(response))
                    if code == CODE_ACCOUNT_NOT_FOUND and account_lookup:
                        raise _NotFound()
                    if code == CODE_NO_MMR_DATA and missing_ok:
                        return None
                    raise ValorantUnavailable(f"HTTP 404 (error code {code})")
                if response.status != 200:
                    raise ValorantUnavailable(f"HTTP {response.status}")
                return await _decode(response)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as exc:
            raise ValorantUnavailable(f"{type(exc).__name__}: {exc}") from exc

    def _note_headers(self, response: aiohttp.ClientResponse) -> None:
        remaining = _header_float(response, "X-RateLimit-Remaining")
        if remaining is not None:
            self.limiter.note(int(remaining), _header_float(response, "X-RateLimit-Reset"))

    @staticmethod
    def _parsed(what: str, parse: Callable[[Any], Any], body: Any) -> Any:
        try:
            return parse(body)
        except _Malformed as exc:
            log.error("valorant api: %s response lacks %s", what, exc)
            raise ValorantUnavailable(f"{what}: missing {exc}") from exc
        except (AttributeError, TypeError) as exc:
            log.error("valorant api: %s response has an unexpected shape: %s", what, exc)
            raise ValorantUnavailable(f"{what}: unexpected shape") from exc

    async def account(
        self, name: str, tag: str, priority: Priority = Priority.COMMAND
    ) -> Account:
        """Look up a Riot ID. Raises `RiotIdNotFound` or `ValorantUnavailable`."""
        path = f"/valorant/v2/account/{quote(name, safe='')}/{quote(tag, safe='')}"
        try:
            body = await self._get(path, priority, account_lookup=True)
        except _NotFound as exc:
            raise RiotIdNotFound(f"{name}#{tag}") from exc
        return self._parsed("account", parse_account, body)

    async def rank(
        self, region: str, puuid: str, priority: Priority = Priority.COMMAND
    ) -> Rank:
        """Current rank and peak. A player with no MMR data gets an empty `Rank`."""
        path = f"/valorant/v3/by-puuid/mmr/{quote(region)}/{PLATFORM}/{quote(puuid)}"
        body = await self._get(path, priority, missing_ok=True)
        if body is None:
            return Rank(None, None, None, None)
        return self._parsed("mmr", parse_rank, body)

    async def history(
        self, region: str, puuid: str, priority: Priority = Priority.BACKGROUND
    ) -> MmrHistory:
        """Recent competitive games with their RR changes, newest first."""
        path = f"/valorant/v2/by-puuid/mmr-history/{quote(region)}/{PLATFORM}/{quote(puuid)}"
        body = await self._get(path, priority, missing_ok=True)
        if body is None:
            return MmrHistory(None, None, ())
        return self._parsed("mmr history", parse_history, body)

    async def stored_history(
        self, region: str, puuid: str, size: int, priority: Priority = Priority.COMMAND
    ) -> MmrHistory:
        """The same history from HenrikDev's stored copy, newest first.

        Its `data` is a bare list of entries rather than `data.history`, and a copy that
        may be slightly stale. Commands use it, and so does the poller to find the games
        an outage pushed off the live page. The docs don't say whether it avoids a Riot
        request.
        """
        path = (
            f"/valorant/v2/by-puuid/stored-mmr-history/{quote(region)}/{PLATFORM}/{quote(puuid)}"
        )
        body = await self._get(path, priority, {"size": str(size)}, missing_ok=True)
        if body is None:
            return MmrHistory(None, None, ())
        return self._parsed("stored mmr history", parse_history, body)

    async def competitive_matches(
        self, region: str, puuid: str, size: int, priority: Priority = Priority.COMMAND
    ) -> list[Match]:
        """The player's latest competitive matches in full, newest first."""
        path = f"/valorant/v4/by-puuid/matches/{quote(region)}/{PLATFORM}/{quote(puuid)}"
        body = await self._get(
            path, priority, {"mode": COMPETITIVE, "size": str(size)}, missing_ok=True
        )
        if body is None:
            return []
        matches = self._parsed("matches", parse_match_list, body)
        matches.sort(key=lambda m: m.started_at, reverse=True)
        return matches

    async def match(
        self, region: str, match_id: str, priority: Priority = Priority.BACKGROUND
    ) -> Match:
        """One match in full. Raises `ValorantUnavailable`, including for a missing one."""
        path = f"/valorant/v4/match/{quote(region)}/{quote(match_id)}"
        body = await self._get(path, priority)
        return self._parsed("match", lambda b: parse_match(_field(b, "data")), body)


def _header_float(response: aiohttp.ClientResponse, name: str) -> float | None:
    try:
        return float(response.headers[name])
    except (KeyError, ValueError):
        return None


async def _decode(response: aiohttp.ClientResponse) -> Any:
    """The JSON body, parsed in a worker thread when it is large."""
    raw = await response.read()
    if len(raw) >= LARGE_BODY_BYTES:
        return await asyncio.to_thread(json.loads, raw)
    return json.loads(raw)


def _error_code(body: Any) -> int | None:
    """`errors[0].code` of an error body, or None if it isn't there."""
    try:
        code = body["errors"][0]["code"]
    except (KeyError, IndexError, TypeError):
        return None
    return code if isinstance(code, int) and not isinstance(code, bool) else None
