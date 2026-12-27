"""The stored music queue, so a restart doesn't end the music.

One setting holds the whole queue as JSON. A second, small one holds how far
the current song has got, so that a long queue isn't rewritten every few
seconds. Every write is a single statement, and the position names the queue
write it belongs to, so a crash at any moment leaves the two in agreement.
`VoiceManager` decides when to write them and whether to bring the queue back.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from dataclasses import asdict, dataclass, replace
from typing import Any

from .music import Track

log = logging.getLogger(__name__)

MUSIC_QUEUE_KEY = "music_queue"
MUSIC_POSITION_KEY = "music_position"


@dataclass(frozen=True)
class SavedQueue:
    """The music as it was last stored. Times are unix seconds."""

    channel_id: int
    current: Track
    position_s: float
    waiting: tuple[Track, ...]
    # None while playing.
    paused_at: float | None
    # Whether the current song's "Now playing" line has been posted.
    announced: bool
    saved_at: float
    # Restores of this queue that failed or never proved themselves.
    attempts: int = 0


def _track(data: Any) -> Track:
    track = Track(
        video_id=data["video_id"],
        title=data["title"],
        duration_s=data["duration_s"],
        requester_id=data["requester_id"],
    )
    if not (
        isinstance(track.video_id, str)
        and isinstance(track.title, str)
        and type(track.duration_s) is int
        and type(track.requester_id) is int
    ):
        raise ValueError("bad track")
    return track


def _number(value: Any) -> float:
    if type(value) not in (int, float) or not math.isfinite(value):
        raise ValueError(f"not a number: {value!r}")
    return float(value)


_UNREADABLE = (ValueError, KeyError, TypeError, OverflowError, RecursionError)


def _decode(text: str) -> SavedQueue:
    data = json.loads(text)
    paused_at = data["paused_at"]
    if type(data["channel_id"]) is not int or type(data["attempts"]) is not int:
        raise ValueError("bad channel or attempts")
    return SavedQueue(
        channel_id=data["channel_id"],
        current=_track(data["current"]),
        position_s=max(0.0, _number(data["position_s"])),
        waiting=tuple(_track(t) for t in data["waiting"]),
        paused_at=None if paused_at is None else _number(paused_at),
        announced=bool(data["announced"]),
        saved_at=_number(data["saved_at"]),
        attempts=data["attempts"],
    )


def load(db: Any) -> SavedQueue | None:
    """The stored queue. None when there is none; an unreadable one is deleted."""
    text = db.get_setting(MUSIC_QUEUE_KEY)
    if text is None:
        return None
    try:
        saved = _decode(text)
        revision = json.loads(text).get("revision")
    except _UNREADABLE:
        log.warning("dropping an unreadable stored music queue", exc_info=True)
        clear(db)
        return None
    return _with_position(db, saved, revision)


def _with_position(db: Any, saved: SavedQueue, revision: Any) -> SavedQueue:
    text = db.get_setting(MUSIC_POSITION_KEY)
    if text is None:
        return saved
    try:
        data = json.loads(text)
        # One left by an earlier queue, or an earlier song, says nothing about this one.
        if data["revision"] != revision:
            return saved
        return replace(
            saved,
            position_s=max(0.0, _number(data["position_s"])),
            saved_at=_number(data["saved_at"]),
        )
    except _UNREADABLE:
        log.warning("ignoring an unreadable stored music position", exc_info=True)
        return saved


def store(db: Any, saved: SavedQueue) -> str:
    """Replace the stored queue. Returns the revision `store_position` needs."""
    revision = uuid.uuid4().hex
    db.set_setting(MUSIC_QUEUE_KEY, json.dumps(asdict(saved) | {"revision": revision}))
    return revision


def store_position(db: Any, revision: str, position_s: float, saved_at: float) -> None:
    """Move on the position of the queue stored as `revision`."""
    data = {"revision": revision, "position_s": position_s, "saved_at": saved_at}
    db.set_setting(MUSIC_POSITION_KEY, json.dumps(data))


def clear(db: Any) -> None:
    """Forget the stored queue."""
    db.delete_setting(MUSIC_QUEUE_KEY)
    db.delete_setting(MUSIC_POSITION_KEY)
