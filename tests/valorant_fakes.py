"""Fakes for the Valorant tests: recorded API fixtures, an HTTP session, a client,
a clock and a channel. Nothing here touches the network or Discord."""

from __future__ import annotations

import asyncio
import copy
import json
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
from multidict import CIMultiDict

from panda.valorant.api import (
    Account,
    Match,
    MmrHistory,
    Priority,
    Rank,
    ValorantUnavailable,
    parse_history,
    parse_match,
    parse_match_list,
)
from tests.interaction_fakes import forbidden, not_found

FIXTURES = Path(__file__).parent / "fixtures" / "valorant"

# The linked "main" player of the fixture set, and the match recorded for it.
MAIN_PUUID = "7ecd91e7-6bd7-5b27-a8ca-f0bf97ee4815"
MATCH_ID = "e96ca1b8-1693-513f-a937-ab757708cddf"
OLDER_MATCH_ID = "325e4da3-9d39-5445-bfec-abbe53da5f4d"


def load(name: str) -> Any:
    """A recorded response body, deep-copied so tests can mutate it."""
    return copy.deepcopy(json.loads((FIXTURES / f"{name}.json").read_text()))


def puuid_of(name: str) -> str:
    """The PUUID of a player in the fixture match, by display name."""
    for player in load("match")["data"]["players"]:
        if player["name"] == name:
            return player["puuid"]
    raise KeyError(name)


def fixture_match() -> Match:
    return parse_match(load("match")["data"])


def fixture_history() -> MmrHistory:
    return parse_history(load("mmr_history"))


def fixture_matches() -> list[Match]:
    return parse_match_list(load("matches_competitive"))


class Clock:
    """Virtual time: `sleep` advances it instead of waiting."""

    def __init__(self, start: float = 1_000_000.0) -> None:
        self.t = start
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.t += seconds
        await asyncio.sleep(0)


class FakeResponse:
    def __init__(self, status: int, body: Any, headers: dict[str, str]) -> None:
        self.status = status
        self._body = body
        self.headers = CIMultiDict(headers)

    async def read(self) -> bytes:
        if isinstance(self._body, Exception):
            raise self._body
        return json.dumps(self._body).encode()

    async def json(self, content_type: Any = None) -> Any:
        if isinstance(self._body, Exception):
            raise self._body
        return self._body

    async def __aenter__(self) -> FakeResponse:
        return self

    async def __aexit__(self, *exc: Any) -> None:
        return None


class FakeSession:
    """Stands in for `aiohttp.ClientSession`. `routes` maps a path fragment to
    `(status, body, headers)`, or to an exception to raise."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[tuple[str, dict[str, str]]] = []
        self.closed = False

    def get(self, url: Any, headers: dict[str, str]) -> FakeResponse:
        text = str(url)
        self.calls.append((text, headers))
        for fragment, route in self.routes.items():
            if fragment in text:
                if isinstance(route, BaseException):
                    raise route
                if callable(route):
                    route = route(text)
                status, body, *rest = route
                return FakeResponse(status, body, rest[0] if rest else {})
        raise AssertionError(f"unexpected request: {text}")

    async def close(self) -> None:
        self.closed = True


class FakeQuota:
    """HenrikDev's unit accounting on virtual time: a window of `limit` units that
    resets `window` seconds after its first request, with `x-ratelimit-*` headers
    in lower case, as the real API sends them."""

    def __init__(self, clock: Clock, limit: int = 30, window: float = 60.0) -> None:
        self.clock = clock
        self.limit = limit
        self.window = window
        self.used = 0
        self.reset_at = 0.0
        # (path fragment, units remaining before the request) of every request.
        self.seen: list[tuple[str, int]] = []

    def respond(self, text: str, body: Any, cost: int = 1) -> tuple[int, Any, dict[str, str]]:
        now = self.clock()
        if now >= self.reset_at:
            self.used, self.reset_at = 0, now + self.window
        self.seen.append((text, self.limit - self.used))
        self.used += cost
        headers = {
            "x-ratelimit-limit": str(self.limit),
            "x-ratelimit-remaining": str(max(self.limit - self.used, 0)),
            "x-ratelimit-reset": str(max(int(self.reset_at - now), 1)),
        }
        if self.used > self.limit:
            return 429, {"errors": [{"code": 0}]}, headers
        return 200, body, headers


class FakeClient:
    """A `ValorantClient` double. Set the attributes to script the API; set `fail`
    to a set of method names that raise `ValorantUnavailable`."""

    def __init__(self) -> None:
        self.accounts: dict[tuple[str, str], Account] = {}
        self.ranks: dict[str, Rank] = {}
        self.histories: dict[str, MmrHistory] = {}
        self.matches: dict[str, Match] = {}
        self.recent: dict[str, list[Match]] = {}
        self.stored: dict[str, MmrHistory] = {}
        self.fail: set[str] = set()
        self.calls: list[tuple[str, str, Priority | None]] = []
        self.closed = False

    def _record(self, method: str, key: str, priority: Priority | None) -> None:
        self.calls.append((method, key, priority))
        if method in self.fail:
            raise ValorantUnavailable(method)

    async def account(self, name: str, tag: str, priority: Priority = Priority.COMMAND) -> Account:
        self._record("account", f"{name}#{tag}", priority)
        from panda.valorant.api import RiotIdNotFound

        if (name, tag) not in self.accounts:
            raise RiotIdNotFound(f"{name}#{tag}")
        return self.accounts[(name, tag)]

    async def rank(self, region: str, puuid: str, priority: Priority = Priority.COMMAND) -> Rank:
        self._record("rank", puuid, priority)
        return self.ranks.get(puuid, Rank(None, None, None, None))

    async def history(
        self, region: str, puuid: str, priority: Priority = Priority.BACKGROUND
    ) -> MmrHistory:
        self._record("history", puuid, priority)
        return self.histories.get(puuid, MmrHistory(None, None, ()))

    async def stored_history(
        self, region: str, puuid: str, size: int, priority: Priority = Priority.COMMAND
    ) -> MmrHistory:
        self._record("stored_history", puuid, priority)
        return self.stored.get(puuid, MmrHistory(None, None, ()))

    async def competitive_matches(
        self, region: str, puuid: str, size: int, priority: Priority = Priority.COMMAND
    ) -> list[Match]:
        self._record("competitive_matches", puuid, priority)
        return self.recent.get(puuid, [])

    async def match(
        self, region: str, match_id: str, priority: Priority = Priority.BACKGROUND
    ) -> Match:
        self._record("match", match_id, priority)
        if match_id not in self.matches:
            raise ValorantUnavailable(match_id)
        return self.matches[match_id]

    async def close(self) -> None:
        self.closed = True

    def called(self, method: str) -> list[str]:
        return [key for m, key, _ in self.calls if m == method]


class FakeMessage:
    def __init__(self, message_id: int, channel: FakeChannel, **kwargs: Any) -> None:
        self.id = message_id
        self.channel = channel
        self.kwargs = kwargs
        self.author = SimpleNamespace(id=1)
        self.deleted = False

    async def delete(self) -> None:
        self.deleted = True


class FakePartial:
    def __init__(self, channel: FakeChannel, message_id: int) -> None:
        self._channel = channel
        self._id = message_id

    async def edit(self, **kwargs: Any) -> None:
        if self._id in self._channel.gone:
            raise not_found()
        self._channel.edits.append((self._id, kwargs))

    async def delete(self) -> None:
        if self._id in self._channel.gone:
            raise not_found()
        self._channel.deleted.append(self._id)
        self._channel.gone.add(self._id)


class FakeChannel(discord.TextChannel):
    """Just enough of a text channel; subclassing satisfies the service's isinstance check."""

    def __init__(self, channel_id: int = 700) -> None:  # noqa: D107 - test fake
        self.id = channel_id
        self.sent: list[FakeMessage] = []
        self.edits: list[tuple[int, dict[str, Any]]] = []
        self.gone: set[int] = set()
        self.deleted: list[int] = []
        self.stray: list[Any] = []
        self.send_error: Exception | None = None
        self._next = 5000

    async def send(self, *args: Any, **kwargs: Any) -> FakeMessage:  # type: ignore[override]
        if self.send_error is not None:
            raise self.send_error
        self._next += 1
        message = FakeMessage(self._next, self, **kwargs)
        self.sent.append(message)
        return message

    def get_partial_message(self, message_id: int) -> FakePartial:  # type: ignore[override]
        return FakePartial(self, message_id)

    async def history(self, *, limit: int | None = None, **_: Any) -> AsyncIterator[Any]:  # type: ignore[override]
        for message in list(self.stray)[: limit or None]:
            yield message


class StrayMessage:
    def __init__(self, message_id: int, author_id: int, channel_id: int = 700) -> None:
        self.id = message_id
        self.author = SimpleNamespace(id=author_id)
        self.channel = SimpleNamespace(id=channel_id)
        self.deleted = False
        self.delete_error: Exception | None = None

    async def delete(self) -> None:
        if self.delete_error is not None:
            raise self.delete_error
        self.deleted = True


def make_forbidden() -> Exception:
    return forbidden()
