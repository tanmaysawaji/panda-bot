"""Stand-ins for the Discord objects the command and board code touches.

Each fake records what was sent through it, so tests assert on the exact
wording and on whether a reply was ephemeral, without a gateway or HTTP.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord

from panda.db import Database, Sound


@dataclass
class Sent:
    content: str | None
    kwargs: dict[str, Any]

    @property
    def ephemeral(self) -> bool:
        return bool(self.kwargs.get("ephemeral"))


class FakeResponse:
    def __init__(self) -> None:
        self.sent: list[Sent] = []
        self.deferred: dict[str, Any] | None = None
        self.edited: list[dict[str, Any]] = []
        self.choices: list[Any] | None = None

    def is_done(self) -> bool:
        return bool(self.sent or self.deferred is not None or self.edited or self.choices is not None)

    async def send_message(self, content: str | None = None, **kwargs: Any) -> None:
        assert not self.is_done(), "responded twice"
        self.sent.append(Sent(content, kwargs))

    async def defer(self, **kwargs: Any) -> None:
        assert not self.is_done(), "responded twice"
        self.deferred = kwargs

    async def edit_message(self, **kwargs: Any) -> None:
        assert not self.is_done(), "responded twice"
        self.edited.append(kwargs)

    async def autocomplete(self, choices: list[Any]) -> None:
        assert not self.is_done(), "responded twice"
        self.choices = choices


class FakeFollowup:
    def __init__(self, log: list[str]) -> None:
        self.sent: list[Sent] = []
        self._log = log

    async def send(self, content: str | None = None, **kwargs: Any) -> None:
        self._log.append("followup")
        self.sent.append(Sent(content, kwargs))


@dataclass
class FakeRole:
    id: int
    name: str = "role"


@dataclass
class FakeUser:
    id: int = 1000
    roles: list[FakeRole] = field(default_factory=list)
    voice: Any = None
    bot: bool = False

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"


class FakeBoard:
    def __init__(self) -> None:
        self.refreshes = 0

    async def refresh(self) -> None:
        self.refreshes += 1


class FakePackets:
    def __init__(self) -> None:
        self.evicted: list[int] = []

    def evict(self, sound_id: int) -> None:
        self.evicted.append(sound_id)


class FakeBot:
    def __init__(self, db: Database, sounds_dir: Path | None = None) -> None:
        self.db = db
        self.voice: Any = None
        self.board = FakeBoard()
        self.packets = FakePackets()
        self.config = SimpleNamespace(sounds_dir=sounds_dir or Path("/nonexistent"))
        self.user = SimpleNamespace(id=1)


class FakeInteraction:
    def __init__(
        self,
        client: Any,
        *,
        user: FakeUser | None = None,
        channel_id: int = 500,
        type: discord.InteractionType = discord.InteractionType.application_command,
        root: str | None = None,
    ) -> None:
        self.client = client
        # The payload's top-level name is the root command, which the channel gate reads.
        self.data: dict[str, Any] | None = {"name": root} if root is not None else None
        self.user = user or FakeUser()
        self.channel_id = channel_id
        self.created_at = datetime(2026, 12, 24, 20, tzinfo=timezone.utc)
        self.type = type
        self.response = FakeResponse()
        self.command: Any = None
        # Order of followups and original-response edits, for "delete before followup".
        self.calls: list[str] = []
        self.followup = FakeFollowup(self.calls)
        self.original_edits: list[dict[str, Any]] = []
        self.original_deleted = False

    async def edit_original_response(self, **kwargs: Any) -> None:
        self.calls.append("edit_original")
        self.original_edits.append(kwargs)

    async def delete_original_response(self) -> None:
        self.calls.append("delete_original")
        self.original_deleted = True


def make_sound(
    sound_id: int,
    name: str | None = None,
    *,
    emoji: str = "🐸",
    position: int | None = None,
    board: str | None = None,
    duration_ms: int = 1500,
    added_by: int = 42,
    added_at: datetime | None = None,
) -> Sound:
    return Sound(
        id=sound_id,
        name=name if name is not None else f"s{sound_id}",
        emoji=emoji,
        duration_ms=duration_ms,
        added_by=added_by,
        added_at=added_at or datetime(2026, 12, 18, tzinfo=timezone.utc),
        position=position,
        board=board if board is not None else ("memes" if position is not None else None),
    )


def not_found() -> discord.NotFound:
    return discord.NotFound(SimpleNamespace(status=404, reason="Not Found"), "gone")


def forbidden() -> discord.Forbidden:
    return discord.Forbidden(SimpleNamespace(status=403, reason="Forbidden"), "no")


def bad_request() -> discord.HTTPException:
    return discord.HTTPException(
        SimpleNamespace(status=400, reason="Bad Request"), "Invalid emoji"
    )


def server_error() -> discord.HTTPException:
    """A failure after which a message may or may not have been sent."""
    return discord.HTTPException(SimpleNamespace(status=500, reason="Server Error"), "oops")
