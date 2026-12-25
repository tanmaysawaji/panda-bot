"""Music from YouTube: finding songs, and the queue that holds them.

Two pieces live here. `YtDlpResolver` turns what someone typed into songs and
songs into stream URLs, always logged out and always off the event loop.
`MusicQueue` is the plain in-memory list of what is playing and what waits.
Playing the songs belongs to `VoiceManager`, which owns the one voice
connection.

The resolver sits behind the small `Resolver` protocol so tests never touch the
network.
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any, Literal, Protocol
from urllib.parse import parse_qs, urlsplit

import yt_dlp
from yt_dlp.utils import DownloadError, ExtractorError

from .commands.sounds import display_name

log = logging.getLogger(__name__)

MAX_SONG_S = 3600
LOOKUP_TIMEOUT_S = 30.0
# yt-dlp's own socket timeout, so a stalled connection ends before the 30 s cap.
SOCKET_TIMEOUT_S = 20.0
STREAM_URL_MAX_AGE_S = 3600.0

TITLE_LIMIT = 80
LIST_TITLE_LIMIT = 60

YOUTUBE_HOSTS = frozenset(
    {"youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com", "youtu.be"}
)

NOT_YOUTUBE = "I can only play YouTube links."
NOTHING_FOUND = "I couldn't find anything on YouTube for that."
VIDEO_UNAVAILABLE = "That video isn't available."
LIVE_STREAM = "Live streams can't be played."
TOO_LONG = "That's longer than 1 hour, so I can't play it."
PLAYLIST_EMPTY = "None of the songs in that playlist can be played (unavailable or over 1 hour)."
YOUTUBE_DOWN = "YouTube isn't answering right now. Try again in a bit."


class MusicError(Exception):
    """A music failure the requester should hear about. `message` is the exact text."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


@dataclass(frozen=True)
class Track:
    """One song in the queue."""

    video_id: str
    title: str
    duration_s: int
    requester_id: int

    @property
    def url(self) -> str:
        """The watch URL, derived from the id."""
        return f"https://www.youtube.com/watch?v={self.video_id}"


@dataclass(frozen=True)
class Stream:
    """Where ffmpeg can read a song from, and the headers YouTube wants with it."""

    url: str
    headers: dict[str, str]


@dataclass(frozen=True)
class Lookup:
    """What a query turned into.

    `playlist_title` is set only for a playlist link. `skipped` counts playlist
    entries that were unavailable, over an hour, or live. `stream` is set when a
    single video's own extraction already produced a stream for `tracks[0]`.
    """

    tracks: list[Track]
    playlist_title: str | None = None
    skipped: int = 0
    stream: Stream | None = None


class Resolver(Protocol):
    """Everything Panda needs from YouTube."""

    async def lookup(self, query: str, requester_id: int) -> Lookup:
        """Songs for a link or search words. Raises `MusicError`."""
        ...

    async def stream(self, video_id: str) -> Stream:
        """A fresh stream URL for one song. Raises `MusicError`."""
        ...


@dataclass(frozen=True)
class Query:
    """A classified query: a `video` or `playlist` URL, or search `words`."""

    kind: Literal["video", "playlist", "search"]
    value: str


def _is_video_path(host: str, path: str, params: dict[str, list[str]]) -> bool:
    if host == "youtu.be":
        return bool(path.strip("/").split("/")[0])
    parts = path.strip("/").split("/")
    if parts[0] == "watch" and len(parts) == 1:
        return bool((params.get("v") or [""])[0])
    return len(parts) == 2 and parts[0] in ("shorts", "live") and bool(parts[1])


def classify(query: str) -> Query:
    """Decide what `query` is. Raises `MusicError` for links Panda can't play.

    A `list=` parameter makes a playlist, even next to a `v=` (a link copied
    while watching one), except auto-generated mixes (ids starting `RD` but not
    `RDCLAK`, YouTube Music's curated playlists), which play only their `v=`
    video. Watch-later and liked-videos lists are never available. Only watch,
    shorts, live and youtu.be links are videos; any other YouTube page (a
    channel, search results, a feed) is refused without asking yt-dlp.
    """
    text = query.strip()
    if not text.lower().startswith(("http://", "https://")):
        return Query("search", text)
    parts = urlsplit(text)
    host = (parts.hostname or "").lower()
    if host not in YOUTUBE_HOSTS:
        raise MusicError(NOT_YOUTUBE)
    params = parse_qs(parts.query)
    playlist_id = (params.get("list") or [""])[0]
    if playlist_id in ("LL", "WL"):
        raise MusicError(VIDEO_UNAVAILABLE)
    is_mix = playlist_id.startswith("RD") and not playlist_id.startswith("RDCLAK")
    if playlist_id and not is_mix:
        return Query("playlist", f"https://www.youtube.com/playlist?list={playlist_id}")
    if not _is_video_path(host, parts.path, params):
        raise MusicError(NOTHING_FOUND)
    return Query("video", text)


def _live(entry: dict[str, Any]) -> bool:
    return bool(entry.get("is_live")) or entry.get("live_status") in ("is_live", "is_upcoming")


def _playable(entry: dict[str, Any] | None) -> bool:
    if not entry or not entry.get("id"):
        return False
    duration = entry.get("duration")
    return (
        isinstance(duration, (int, float))
        and 0 < duration <= MAX_SONG_S
        and not _live(entry)
    )


def _track(entry: dict[str, Any], requester_id: int) -> Track:
    return Track(
        video_id=str(entry["id"]),
        title=str(entry.get("title") or "Untitled"),
        duration_s=int(entry["duration"]),
        requester_id=requester_id,
    )


def _unavailable(exc: DownloadError) -> bool:
    """Whether yt-dlp refused because the video itself can't be had.

    That is an `ExtractorError` with `expected` set (private, removed,
    age-restricted, geo-blocked). A network failure is not: yt-dlp wraps those
    as expected too, but exposes the network error itself in `exc_info`. The
    bot check is also expected, yet it means YouTube is blocking Panda.
    """
    info = exc.exc_info
    inner = info[1] if info else None
    return (
        isinstance(inner, ExtractorError)
        and inner.expected
        and "not a bot" not in str(inner)
    )


def _stream_of(info: dict[str, Any]) -> Stream | None:
    chosen = (info.get("requested_formats") or [info])[0]
    url = chosen.get("url")
    if not url:
        return None
    headers = chosen.get("http_headers") or info.get("http_headers") or {}
    return Stream(url=str(url), headers={str(k): str(v) for k, v in headers.items()})


def _single(info: dict[str, Any], requester_id: int) -> Track:
    """The track for one video's info, or the specific refusal."""
    if info.get("_type") == "playlist" or not info.get("id"):
        raise MusicError(NOTHING_FOUND)
    if _live(info):
        raise MusicError(LIVE_STREAM)
    duration = info.get("duration")
    if not isinstance(duration, (int, float)) or duration <= 0:
        raise MusicError(YOUTUBE_DOWN)
    if duration > MAX_SONG_S:
        raise MusicError(TOO_LONG)
    return _track(info, requester_id)


class YtDlpResolver:
    """`Resolver` backed by yt-dlp's Python API.

    Never logged in: no cookies, no account, no credentials of any kind.
    `deno_path` points yt-dlp at a Deno binary for its YouTube JavaScript
    challenges. Deno makes a full extraction several times slower, so with a
    path set every full extraction first runs with no JS runtime and retries
    with Deno only when that fails or yields no audio.
    """

    def __init__(self, deno_path: str | None = None) -> None:
        self._deno_path = deno_path

    def options(self, *, deno: bool = False, **extra: Any) -> dict[str, Any]:
        """The yt-dlp options for one call, `extra` on top of the fixed base.

        `extract_flat` is always on, so no URL can make yt-dlp fully extract
        every video of a list. With a Deno path configured, `deno` picks
        whether it is used; without one yt-dlp's default lookup applies.
        """
        opts: dict[str, Any] = {
            "quiet": True,
            "no_warnings": True,
            "socket_timeout": SOCKET_TIMEOUT_S,
            "extract_flat": "in_playlist",
        }
        if self._deno_path:
            opts["js_runtimes"] = {"deno": {"path": self._deno_path}} if deno else {}
        opts.update(extra)
        return opts

    async def _run(self, url: str, *, deno: bool = False, **opts: Any) -> dict[str, Any]:
        def run() -> dict[str, Any]:
            with yt_dlp.YoutubeDL(self.options(deno=deno, **opts)) as ydl:
                info = ydl.extract_info(url, download=False)
            if not isinstance(info, dict):
                raise MusicError(NOTHING_FOUND)
            return info

        return await asyncio.wait_for(asyncio.to_thread(run), LOOKUP_TIMEOUT_S)

    @staticmethod
    def _refusal(url: str, exc: BaseException) -> MusicError:
        if isinstance(exc, DownloadError) and _unavailable(exc):
            log.info("youtube says %s is unavailable: %s", url, exc)
            return MusicError(VIDEO_UNAVAILABLE)
        log.warning("youtube did not answer for %s", url, exc_info=exc)
        return MusicError(YOUTUBE_DOWN)

    async def _extract(self, url: str, **opts: Any) -> dict[str, Any]:
        """One listing call, no JS runtime."""
        try:
            return await self._run(url, **opts)
        except (asyncio.TimeoutError, DownloadError) as exc:
            raise self._refusal(url, exc) from None

    async def _full(self, url: str) -> tuple[dict[str, Any], Stream | None]:
        """Fully extract one video: its info and the stream to play it from.

        Tried without a JS runtime first; with a Deno path set, retried once with
        Deno after a `DownloadError` (other than the video being unavailable) or
        when there is no audio format. A timeout is never retried.
        """
        attempts = [False, True] if self._deno_path else [False]
        for deno in attempts:
            last = deno or len(attempts) == 1
            try:
                info = await self._run(url, deno=deno, noplaylist=True, format="bestaudio/best")
            except (asyncio.TimeoutError, DownloadError) as exc:
                retry = (
                    not last
                    and isinstance(exc, DownloadError)
                    and not _unavailable(exc)
                )
                if not retry:
                    raise self._refusal(url, exc) from None
                log.info("retrying %s with Deno after: %s", url, exc)
                continue
            stream = _stream_of(info)
            if stream is None and not last and not _live(info):
                log.info("no audio format for %s, retrying with Deno", url)
                continue
            return info, stream
        raise AssertionError("unreachable")  # pragma: no cover

    async def lookup(self, query: str, requester_id: int) -> Lookup:
        """Songs for a link or search words. Raises `MusicError`."""
        parsed = classify(query)
        if parsed.kind == "playlist":
            return await self._playlist(parsed.value, requester_id)
        if parsed.kind == "search":
            if not parsed.value:
                raise MusicError(NOTHING_FOUND)
            found = await self._extract(f"ytsearch1:{parsed.value}")
            entries = [e for e in found.get("entries") or [] if e and e.get("id")]
            if not entries:
                raise MusicError(NOTHING_FOUND)
            return Lookup(tracks=[_single(entries[0], requester_id)])
        info, stream = await self._full(parsed.value)
        return Lookup(tracks=[_single(info, requester_id)], stream=stream)

    async def _playlist(self, url: str, requester_id: int) -> Lookup:
        info = await self._extract(url)
        entries = [e for e in info.get("entries") or [] if e is not None]
        tracks = [_track(e, requester_id) for e in entries if _playable(e)]
        if not tracks:
            raise MusicError(PLAYLIST_EMPTY)
        return Lookup(
            tracks=tracks,
            playlist_title=str(info.get("title") or "a playlist"),
            skipped=len(entries) - len(tracks),
        )

    async def stream(self, video_id: str) -> Stream:
        """A fresh stream URL for one song. Raises `MusicError`."""
        info, stream = await self._full(f"https://www.youtube.com/watch?v={video_id}")
        if _live(info):
            raise MusicError(LIVE_STREAM)
        if stream is None:
            raise MusicError(YOUTUBE_DOWN)
        return stream


class MusicQueue:
    """The song playing now and the songs waiting, in memory only."""

    def __init__(self) -> None:
        self.current: Track | None = None
        self.waiting: deque[Track] = deque()
        # Clock reading when the current song actually started, None before then.
        self.started_at: float | None = None
        # While paused: how far into the current song playback got.
        self.paused = False
        self.position_s = 0.0

    @property
    def on(self) -> bool:
        """Music is on while a song is current or any is waiting."""
        return self.current is not None or bool(self.waiting)

    def add(self, tracks: Sequence[Track]) -> int | None:
        """Queue `tracks`. Returns the first one's place among the waiting songs
        (1 is next), or None when it became the current song."""
        became_current = False
        first_place: int | None = None
        for index, track in enumerate(tracks):
            if self.current is None and not self.waiting and index == 0:
                self.current = track
                self.started_at = None
                became_current = True
                continue
            self.waiting.append(track)
            if first_place is None:
                first_place = len(self.waiting)
        return None if became_current else first_place

    def advance(self) -> Track | None:
        """Make the next waiting song current. None (and nothing current) if none is."""
        self.started_at = None
        self.paused = False
        self.position_s = 0.0
        self.current = self.waiting.popleft() if self.waiting else None
        return self.current

    def clear(self) -> None:
        """Forget everything."""
        self.current = None
        self.waiting.clear()
        self.started_at = None
        self.paused = False
        self.position_s = 0.0

    def remove(self, number: int) -> Track | None:
        """Take waiting song `number` (1 is next) out of the queue; None if there is none."""
        if not 1 <= number <= len(self.waiting):
            return None
        track = self.waiting[number - 1]
        del self.waiting[number - 1]
        return track

    def shuffle(self, shuffler: Callable[[list[Track]], None] = random.shuffle) -> bool:
        """Reorder the waiting songs. False when fewer than two are waiting."""
        if len(self.waiting) < 2:
            return False
        items = list(self.waiting)
        shuffler(items)
        self.waiting = deque(items)
        return True

    def waiting_seconds(self) -> int:
        """Summed length of every waiting song."""
        return sum(t.duration_s for t in self.waiting)


def format_length(seconds: float) -> str:
    """`m:ss`, or `h:mm:ss` from one hour."""
    total = max(0, int(seconds))
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"


def display_title(title: str, limit: int = TITLE_LIMIT) -> str:
    """A YouTube title safe to show in a message, cut to `limit` characters.

    Escaped like sound names. The cut happens first so an escape is never split,
    and a cut title ends in "..." within the limit.
    """
    if len(title) > limit:
        title = title[: limit - 3].rstrip() + "..."
    return display_name(title)


def mention(user_id: int) -> str:
    """`<@id>`: renders as a name and never pings, whatever the allowed mentions."""
    return f"<@{user_id}>"
