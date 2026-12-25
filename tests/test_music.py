"""Music: the YouTube resolver, the queue, and how music shares Panda's voice.

No network anywhere: yt-dlp's `YoutubeDL` is replaced, the resolver behind
`VoiceManager` is a fake, and `FFmpegOpusAudio` is a stand-in that records what it
was asked to read.
"""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from yt_dlp.utils import DownloadError, ExtractorError

from panda import music as music_mod
from panda import voice as voice_mod
from panda.commands.music import Music, added_line, queue_text
from panda.commands.meta import Meta
from panda.music import (
    NOT_YOUTUBE,
    NOTHING_FOUND,
    PLAYLIST_EMPTY,
    TOO_LONG,
    VIDEO_UNAVAILABLE,
    YOUTUBE_DOWN,
    LIVE_STREAM,
    Lookup,
    MusicError,
    MusicQueue,
    Stream,
    Track,
    YtDlpResolver,
    classify,
    display_title,
    format_length,
)
from panda.voice import (
    AUTO_LEAVE_S,
    LEAVE_MUSIC,
    MUSIC_ELSEWHERE,
    GIVE_UP,
    MUSIC_PLAYING,
    VoiceError,
    VoiceManager,
)
from tests.interaction_fakes import FakeInteraction, FakeUser, forbidden
from tests.test_voice import (
    FakeClock,
    FakeGuild,
    FakeMember,
    FakePackets,
    Perms,
    FakeVoiceChannel,
    arrive,
    dispatch,
    finished,
    human,
    settle,
    update,
)
from tests.test_voice import db as db  # noqa: F401  (fixture)


# ---------------------------------------------------------------- query classes


@pytest.mark.parametrize(
    "host",
    ["youtube.com", "www.youtube.com", "m.youtube.com", "music.youtube.com"],
)
def test_youtube_hosts_are_videos(host):
    url = f"https://{host}/watch?v=abc"
    assert classify(url) == music_mod.Query("video", url)


def test_short_links_and_upper_case_schemes():
    assert classify("https://youtu.be/abc").kind == "video"
    assert classify("HTTPS://WWW.YOUTUBE.COM/watch?v=abc").kind == "video"


@pytest.mark.parametrize(
    "url",
    [
        "http://example.com/song",
        "https://vimeo.com/1",
        "https://youtube.com.evil.example/watch?v=abc",
        "https://youtube.com@evil.example/watch?v=abc",
        "https://notyoutube.com/watch?v=abc",
    ],
)
def test_other_links_are_refused(url):
    with pytest.raises(MusicError) as err:
        classify(url)
    assert err.value.message == NOT_YOUTUBE


def test_list_with_and_without_video_is_a_playlist():
    expected = music_mod.Query("playlist", "https://www.youtube.com/playlist?list=PLabc")
    assert classify("https://www.youtube.com/playlist?list=PLabc") == expected
    assert classify("https://www.youtube.com/watch?v=abc&list=PLabc&index=3") == expected


def test_mixes_play_only_their_video():
    url = "https://www.youtube.com/watch?v=abc&list=RDabc"
    assert classify(url) == music_mod.Query("video", url)


def test_curated_music_playlists_are_playlists():
    expected = music_mod.Query("playlist", "https://www.youtube.com/playlist?list=RDCLAK5uy_x")
    assert classify("https://music.youtube.com/playlist?list=RDCLAK5uy_x") == expected
    assert classify("https://music.youtube.com/watch?v=abc&list=RDCLAK5uy_x") == expected


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/playlist?list=LL",
        "https://www.youtube.com/playlist?list=WL",
        "https://www.youtube.com/watch?v=abc&list=WL",
    ],
)
def test_liked_and_watch_later_lists_are_unavailable(url):
    with pytest.raises(MusicError) as err:
        classify(url)
    assert err.value.message == VIDEO_UNAVAILABLE


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/shorts/abc",
        "https://www.youtube.com/live/abc",
        "https://youtu.be/abc?si=x",
        "https://m.youtube.com/watch?v=abc&t=30",
    ],
)
def test_real_video_links_are_videos(url):
    assert classify(url) == music_mod.Query("video", url)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/@somebody",
        "https://www.youtube.com/@somebody/videos",
        "https://www.youtube.com/channel/UCabc",
        "https://www.youtube.com/c/name/videos",
        "https://www.youtube.com/results?search_query=lofi",
        "https://www.youtube.com/feed/trending",
        "https://www.youtube.com/hashtag/music",
        "https://music.youtube.com/browse/MPREabc",
        "https://www.youtube.com/",
        "https://youtu.be/",
        "https://www.youtube.com/watch",
        "https://www.youtube.com/watch?x=1",
        "https://www.youtube.com/shorts/",
        "https://www.youtube.com/shorts/abc/extra",
        "https://www.youtube.com/live",
        "https://www.youtube.com/watchfoo?v=abc",
    ],
)
def test_other_youtube_pages_are_nothing(url):
    with pytest.raises(MusicError) as err:
        classify(url)
    assert err.value.message == NOTHING_FOUND


def test_a_mix_without_a_video_is_nothing():
    with pytest.raises(MusicError) as err:
        classify("https://www.youtube.com/playlist?list=RDabc")
    assert err.value.message == NOTHING_FOUND


def test_anything_else_is_a_search():
    assert classify("  never gonna give you up ") == music_mod.Query(
        "search", "never gonna give you up"
    )
    assert classify("ftp://x").kind == "search"


# ------------------------------------------------------------------- the resolver


class FakeYDL:
    """Stands in for `yt_dlp.YoutubeDL`: answers from `answers`, records every call."""

    answers: dict[str, Any] = {}
    calls: list[tuple[str, dict[str, Any]]] = []
    delay = 0.0

    def __init__(self, opts: dict[str, Any]) -> None:
        self.opts = opts

    def __enter__(self) -> FakeYDL:
        return self

    def __exit__(self, *exc: Any) -> None:
        return None

    def extract_info(self, url: str, download: bool = True) -> Any:
        assert download is False
        FakeYDL.calls.append((url, self.opts))
        if FakeYDL.delay:
            time.sleep(FakeYDL.delay)
        answer = FakeYDL.answers[url]
        if isinstance(answer, list):
            answer = answer.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


@pytest.fixture
def ydl(monkeypatch):
    FakeYDL.answers = {}
    FakeYDL.calls = []
    FakeYDL.delay = 0.0
    monkeypatch.setattr(music_mod.yt_dlp, "YoutubeDL", FakeYDL)
    return FakeYDL


def entry(vid: str, duration: Any = 200, **extra: Any) -> dict[str, Any]:
    return {"id": vid, "title": f"title {vid}", "duration": duration, **extra}


PLAYLIST_URL = "https://www.youtube.com/playlist?list=PL1"


async def test_playlist_keeps_only_playable_entries(ydl):
    ydl.answers[PLAYLIST_URL] = {
        "title": "Road trip",
        "entries": [
            entry("ok1"),
            entry("edge", 3600),
            entry("long", 3601),
            entry("nodur", None),
            entry("zero", 0),
            entry("live", None, live_status="is_live"),
            entry("islive", 100, is_live=True),
            entry("soon", 100, live_status="is_upcoming"),
            {"title": "no id", "duration": 10},
            None,
            entry("ok2", 61, live_status="not_live"),
        ],
    }
    found = await YtDlpResolver().lookup(PLAYLIST_URL, 7)
    assert [t.video_id for t in found.tracks] == ["ok1", "edge", "ok2"]
    assert found.tracks[0] == Track("ok1", "title ok1", 200, 7)
    assert found.playlist_title == "Road trip"
    # The unplayable ones, but not the None slot, which isn't an entry.
    assert found.skipped == 7
    assert ydl.calls[0][1]["extract_flat"] == "in_playlist"


async def test_playlist_from_a_watch_link_lists_the_playlist(ydl):
    ydl.answers[PLAYLIST_URL] = {"title": "P", "entries": [entry("a")]}
    found = await YtDlpResolver().lookup(
        "https://www.youtube.com/watch?v=zzz&list=PL1", 7
    )
    assert [t.video_id for t in found.tracks] == ["a"]


async def test_playlist_with_nothing_playable(ydl):
    ydl.answers[PLAYLIST_URL] = {"title": "P", "entries": [entry("x", None), entry("y", 5000)]}
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup(PLAYLIST_URL, 7)
    assert err.value.message == PLAYLIST_EMPTY
    ydl.answers[PLAYLIST_URL] = {"title": "P", "entries": []}
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup(PLAYLIST_URL, 7)
    assert err.value.message == PLAYLIST_EMPTY


WATCH = "https://www.youtube.com/watch?v=abc"


async def test_single_video(ydl):
    ydl.answers[WATCH] = entry("abc", 215)
    found = await YtDlpResolver().lookup(WATCH, 7)
    assert found.tracks == [Track("abc", "title abc", 215, 7)]
    assert found.playlist_title is None
    assert ydl.calls[0][1]["noplaylist"] is True
    assert found.stream is None  # this fake info has no format url


@pytest.mark.parametrize(
    ("info", "message"),
    [
        (entry("abc", None, is_live=True), LIVE_STREAM),
        (entry("abc", None, live_status="is_live"), LIVE_STREAM),
        (entry("abc", 100, live_status="is_upcoming"), LIVE_STREAM),
        (entry("abc", 3601), TOO_LONG),
        (entry("abc", None), YOUTUBE_DOWN),
        ({"_type": "playlist", "id": "UCx", "entries": []}, NOTHING_FOUND),
    ],
)
async def test_single_video_refusals(ydl, info, message):
    ydl.answers[WATCH] = info
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup(WATCH, 7)
    assert err.value.message == message


async def test_exactly_an_hour_is_fine(ydl):
    ydl.answers[WATCH] = entry("abc", 3600)
    assert (await YtDlpResolver().lookup(WATCH, 7)).tracks[0].duration_s == 3600


async def test_search_plays_the_top_result_from_the_flat_entry_alone(ydl):
    ydl.answers["ytsearch1:lofi beats"] = {"entries": [entry("top", 180), entry("second")]}
    found = await YtDlpResolver("/opt/deno").lookup("lofi beats", 7)
    assert found.tracks == [Track("top", "title top", 180, 7)]
    assert found.stream is None
    assert [url for url, _ in ydl.calls] == ["ytsearch1:lofi beats"]


@pytest.mark.parametrize(
    ("hit", "message"),
    [
        (entry("top", None, live_status="is_live"), LIVE_STREAM),
        (entry("top", 3601), TOO_LONG),
        (entry("top", None), YOUTUBE_DOWN),
    ],
)
async def test_search_refusals_come_from_the_flat_entry(ydl, hit, message):
    ydl.answers["ytsearch1:x"] = {"entries": [hit]}
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup("x", 7)
    assert err.value.message == message


async def test_search_with_no_results(ydl):
    ydl.answers["ytsearch1:zzzz"] = {"entries": []}
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup("zzzz", 7)
    assert err.value.message == NOTHING_FOUND
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup("   ", 7)
    assert err.value.message == NOTHING_FOUND


async def test_other_links_never_reach_yt_dlp(ydl):
    with pytest.raises(MusicError):
        await YtDlpResolver().lookup("https://example.com/x", 7)
    assert ydl.calls == []


@pytest.mark.parametrize(
    "url",
    [
        "https://www.youtube.com/@somebody",
        "https://www.youtube.com/results?search_query=lofi",
        "https://music.youtube.com/browse/MPREabc",
        "https://www.youtube.com/playlist?list=WL",
    ],
)
async def test_non_video_pages_never_reach_yt_dlp(ydl, url):
    with pytest.raises(MusicError):
        await YtDlpResolver("/opt/deno").lookup(url, 7)
    assert ydl.calls == []


async def test_download_error_means_youtube_is_down(ydl):
    ydl.answers[WATCH] = DownloadError("nope")
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup(WATCH, 7)
    assert err.value.message == YOUTUBE_DOWN
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().stream("abc")
    assert err.value.message == YOUTUBE_DOWN


def unavailable(message="Video unavailable", *, expected=True) -> DownloadError:
    """A DownloadError as yt-dlp builds it: `exc_info` holds the ExtractorError."""
    inner = ExtractorError(message, expected=expected)
    return DownloadError(message, exc_info=(ExtractorError, inner, None))


async def test_an_unavailable_video_says_so(ydl):
    ydl.answers[WATCH] = unavailable("This video is private")
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup(WATCH, 7)
    assert err.value.message == VIDEO_UNAVAILABLE == "That video isn't available."


async def test_an_unavailable_video_is_not_retried_with_deno(ydl):
    ydl.answers[WATCH] = unavailable()
    with pytest.raises(MusicError) as err:
        await YtDlpResolver("/opt/deno").lookup(WATCH, 7)
    assert err.value.message == VIDEO_UNAVAILABLE
    assert len(ydl.calls) == 1


@pytest.mark.parametrize(
    "error",
    [
        unavailable("something broke", expected=False),
        unavailable("Sign in to confirm you're not a bot", expected=True),
        DownloadError("plain"),
        DownloadError("net", exc_info=(OSError, OSError("reset"), None)),
    ],
)
async def test_other_errors_mean_youtube_is_down(ydl, error):
    ydl.answers[WATCH] = error
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup(WATCH, 7)
    assert err.value.message == YOUTUBE_DOWN


async def test_an_unavailable_stream_lookup_is_refused_too(ydl):
    ydl.answers[WATCH] = unavailable()
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().stream("abc")
    assert err.value.message == VIDEO_UNAVAILABLE


async def test_a_slow_youtube_times_out(ydl, monkeypatch):
    monkeypatch.setattr(music_mod, "LOOKUP_TIMEOUT_S", 0.05)
    ydl.delay = 0.3
    ydl.answers[WATCH] = entry("abc")
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().lookup(WATCH, 7)
    assert err.value.message == YOUTUBE_DOWN


async def test_stream_uses_the_chosen_format(ydl):
    ydl.answers[WATCH] = {
        "id": "abc",
        "url": "https://cdn/audio",
        "http_headers": {"User-Agent": "ua", "Accept": "*/*"},
    }
    stream = await YtDlpResolver().stream("abc")
    assert stream == Stream("https://cdn/audio", {"User-Agent": "ua", "Accept": "*/*"})
    opts = ydl.calls[0][1]
    assert opts["format"] == "bestaudio/best"
    assert opts["noplaylist"] is True


async def test_stream_reads_the_first_requested_format(ydl):
    ydl.answers[WATCH] = {
        "id": "abc",
        "requested_formats": [{"url": "https://cdn/a", "http_headers": {"A": "1"}}],
        "http_headers": {"B": "2"},
    }
    assert await YtDlpResolver().stream("abc") == Stream("https://cdn/a", {"A": "1"})


async def test_stream_refuses_a_live_stream_and_a_missing_url(ydl):
    ydl.answers[WATCH] = {"id": "abc", "url": "https://x", "is_live": True}
    with pytest.raises(MusicError) as err:
        await YtDlpResolver().stream("abc")
    assert err.value.message == LIVE_STREAM
    ydl.answers[WATCH] = {"id": "abc"}
    with pytest.raises(MusicError):
        await YtDlpResolver().stream("abc")


WITH_URL = {"id": "abc", "title": "t", "duration": 100, "url": "https://cdn/x"}


async def test_full_extractions_try_no_js_runtime_first(ydl):
    ydl.answers[WATCH] = WITH_URL
    await YtDlpResolver("/opt/deno").lookup(WATCH, 7)
    await YtDlpResolver("/opt/deno").stream("abc")
    assert [opts["js_runtimes"] for _, opts in ydl.calls] == [{}, {}]


async def test_deno_is_the_retry_after_a_download_error(ydl, caplog):
    ydl.answers[WATCH] = [DownloadError("sign in"), WITH_URL]
    with caplog.at_level("INFO", logger="panda.music"):
        found = await YtDlpResolver("/opt/deno").lookup(WATCH, 7)
    assert [opts["js_runtimes"] for _, opts in ydl.calls] == [
        {},
        {"deno": {"path": "/opt/deno"}},
    ]
    assert found.stream == Stream("https://cdn/x", {})
    assert any("Deno" in r.getMessage() and r.levelname == "INFO" for r in caplog.records)


async def test_deno_is_the_retry_when_there_is_no_audio_format(ydl):
    ydl.answers[WATCH] = [{"id": "abc", "title": "t", "duration": 100}, WITH_URL]
    stream = await YtDlpResolver("/opt/deno").stream("abc")
    assert stream.url == "https://cdn/x"
    assert len(ydl.calls) == 2


async def test_deno_is_retried_only_once(ydl):
    ydl.answers[WATCH] = [DownloadError("a"), DownloadError("b"), WITH_URL]
    with pytest.raises(MusicError) as err:
        await YtDlpResolver("/opt/deno").stream("abc")
    assert err.value.message == YOUTUBE_DOWN
    assert len(ydl.calls) == 2


async def test_no_retry_without_a_deno_path(ydl):
    ydl.answers[WATCH] = [DownloadError("a"), WITH_URL]
    with pytest.raises(MusicError):
        await YtDlpResolver().stream("abc")
    assert len(ydl.calls) == 1
    assert "js_runtimes" not in ydl.calls[0][1]


async def test_a_timeout_is_not_retried(ydl, monkeypatch):
    monkeypatch.setattr(music_mod, "LOOKUP_TIMEOUT_S", 0.05)
    ydl.delay = 0.3
    ydl.answers[WATCH] = WITH_URL
    with pytest.raises(MusicError):
        await YtDlpResolver("/opt/deno").stream("abc")
    assert len(ydl.calls) == 1


async def test_a_live_stream_is_not_retried_for_a_missing_format(ydl):
    ydl.answers[WATCH] = {"id": "abc", "is_live": True}
    with pytest.raises(MusicError) as err:
        await YtDlpResolver("/opt/deno").stream("abc")
    assert err.value.message == LIVE_STREAM
    assert len(ydl.calls) == 1


async def test_a_single_video_lookup_keeps_its_stream(ydl):
    ydl.answers[WATCH] = {**WITH_URL, "http_headers": {"UA": "x"}}
    found = await YtDlpResolver("/opt/deno").lookup(WATCH, 7)
    assert found.stream == Stream("https://cdn/x", {"UA": "x"})
    assert len(ydl.calls) == 1


FORBIDDEN_OPTIONS = {
    "cookiefile",
    "cookiesfrombrowser",
    "username",
    "password",
    "usenetrc",
    "netrc_location",
    "netrc_cmd",
    "videopassword",
    "twofactor",
    "ap_username",
    "ap_password",
    "client_certificate",
    "client_certificate_key",
    "client_certificate_password",
}


async def test_options_never_carry_cookies_or_logins(ydl):
    ydl.answers[PLAYLIST_URL] = {"title": "P", "entries": [entry("a")]}
    ydl.answers[WATCH] = {**entry("abc"), "url": "https://u"}
    ydl.answers["ytsearch1:x"] = {"entries": [entry("abc")]}
    resolver = YtDlpResolver("/opt/deno")
    await resolver.lookup(PLAYLIST_URL, 1)
    await resolver.lookup(WATCH, 1)
    await resolver.lookup("x", 1)
    await resolver.stream("abc")
    ydl.answers[WATCH] = [DownloadError("a"), {**entry("abc"), "url": "https://u"}]
    await resolver.stream("abc")
    assert len(ydl.calls) == 6
    for _, opts in ydl.calls:
        assert opts["extract_flat"] == "in_playlist"
        assert not FORBIDDEN_OPTIONS & opts.keys()
        assert opts["quiet"] is True
        assert opts["no_warnings"] is True
        assert not any("cookie" in k or "netrc" in k or "pass" in k for k in opts)


def test_deno_path_is_handed_to_yt_dlp():
    assert YtDlpResolver("/opt/deno").options(deno=True)["js_runtimes"] == {
        "deno": {"path": "/opt/deno"}
    }
    assert YtDlpResolver("/opt/deno").options()["js_runtimes"] == {}
    assert "js_runtimes" not in YtDlpResolver().options()
    assert "js_runtimes" not in YtDlpResolver().options(deno=True)


# ----------------------------------------------------------------- formatting


def test_format_length():
    assert format_length(0) == "0:00"
    assert format_length(59.9) == "0:59"
    assert format_length(215) == "3:35"
    assert format_length(3600) == "1:00:00"
    assert format_length(3725) == "1:02:05"
    assert format_length(-5) == "0:00"


def test_display_title_escapes_and_cuts():
    assert display_title("*bold* <@1>") == "\\*bold\\* \\<@1>"
    assert display_title("x" * 80) == "x" * 80
    cut = display_title("x" * 81)
    assert cut == "x" * 77 + "..."
    assert display_title("y" * 100, 60) == "y" * 57 + "..."


def test_queue_text_limits():
    waiting = [(f"song {i}", 100 + i, 5) for i in range(1, 13)]
    text = queue_text("Now *song*", 9, 125.0, waiting)
    lines = text.split("\n")
    assert lines[0] == "Now playing: Now \\*song\\* (2:05 left), requested by <@9>"
    assert lines[1] == "1. song 1 (1:41) · <@5>"
    assert lines[10] == "10. song 10 (1:50) · <@5>"
    total = format_length(sum(100 + i for i in range(1, 13)))
    assert lines[11] == f"...and 2 more. {total} waiting in all."
    assert len(lines) == 12


def test_queue_text_short_and_empty():
    assert queue_text("A", 9, 5, []) == "Now playing: A (0:05 left), requested by <@9>"
    text = queue_text("A", 9, 5, [("B", 60, 4)] * 10)
    assert "more" not in text


def test_queue_text_stays_under_the_message_limit():
    long = "w" * 300
    text = queue_text(long, 9, 5, [(long, 3700, 123456789012345678)] * 40)
    assert len(text) < 2000
    assert "w" * 61 not in text


def test_added_lines():
    kw = {"title": "Song", "length_s": 215, "playlist_title": None, "count": 1, "skipped": 0}
    assert added_line(7, place=None, **kw) == "<@7> added Song (3:35)."
    assert added_line(7, place=3, **kw) == "<@7> added Song (3:35). #3 in the queue."
    pl = {"title": "x", "length_s": 1, "place": None, "playlist_title": "Mix *1*"}
    assert added_line(7, count=1, skipped=0, **pl) == "<@7> added 1 song from Mix \\*1\\*."
    assert added_line(7, count=12, skipped=0, **pl) == "<@7> added 12 songs from Mix \\*1\\*."
    assert added_line(7, count=12, skipped=3, **pl) == (
        "<@7> added 12 songs from Mix \\*1\\* (3 skipped: unavailable or over 1 hour)."
    )


# --------------------------------------------------------------------- the queue


def song(vid: str, dur: int = 200, requester: int = 100) -> Track:
    return Track(vid, f"Title {vid}", dur, requester)


def test_queue_order_and_places():
    q = MusicQueue()
    assert not q.on
    assert q.add([song("a")]) is None
    assert q.current == song("a")
    assert q.add([song("b")]) == 1
    assert q.add([song("c"), song("d")]) == 2
    assert [t.video_id for t in q.waiting] == ["b", "c", "d"]
    assert q.waiting_seconds() == 600
    assert q.advance() == song("b")
    assert [t.video_id for t in q.waiting] == ["c", "d"]


def test_queue_playlist_into_empty_queue():
    q = MusicQueue()
    assert q.add([song("a"), song("b"), song("c")]) is None
    assert q.current == song("a")
    assert [t.video_id for t in q.waiting] == ["b", "c"]


def test_queue_ends():
    q = MusicQueue()
    q.add([song("a")])
    assert q.advance() is None
    assert not q.on


def test_shuffle_keeps_current_and_reorders_waiting():
    q = MusicQueue()
    q.add([song(c) for c in "abcd"])
    assert q.shuffle(lambda items: items.reverse())
    assert q.current == song("a")
    assert [t.video_id for t in q.waiting] == ["d", "c", "b"]


def test_shuffle_needs_two():
    q = MusicQueue()
    q.add([song("a"), song("b")])
    assert not q.shuffle(lambda items: pytest.fail("shuffled one song"))


# --------------------------------------------------------------- voice fixtures


class FakeResolver:
    """Answers `lookup` and `stream` from dicts, and records stream requests."""

    def __init__(self) -> None:
        self.lookups: dict[str, Lookup | MusicError] = {}
        self.streams: dict[str, Stream | Exception] = {}
        self.stream_calls: list[str] = []
        self.stream_gates: dict[str, asyncio.Event] = {}
        self.lookup_gate: asyncio.Event | None = None

    async def lookup(self, query: str, requester_id: int) -> Lookup:
        if self.lookup_gate is not None:
            await self.lookup_gate.wait()
        result = self.lookups[query]
        if isinstance(result, MusicError):
            raise result
        return result

    async def stream(self, video_id: str) -> Stream:
        self.stream_calls.append(video_id)
        gate = self.stream_gates.get(video_id)
        if gate is not None:
            await gate.wait()
        result = self.streams.get(video_id, Stream(f"https://cdn/{video_id}", {"UA": "ua"}))
        if isinstance(result, Exception):
            raise result
        return result


class FakeSource:
    created: list[FakeSource] = []

    def __init__(self, url: str, **kwargs: Any) -> None:
        self.url = url
        self.kwargs = kwargs
        self.cleaned = False
        FakeSource.created.append(self)

    def cleanup(self) -> None:
        self.cleaned = True


@pytest.fixture(autouse=True)
def fake_ffmpeg(monkeypatch):
    FakeSource.created = []
    monkeypatch.setattr(discord, "FFmpegOpusAudio", FakeSource)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def guild(clock: FakeClock) -> FakeGuild:
    return FakeGuild(clock)


@pytest.fixture
def resolver() -> FakeResolver:
    return FakeResolver()


@pytest.fixture
def notes() -> list[str]:
    return []


@pytest.fixture
def wall() -> list[float]:
    return [0.0]


@pytest.fixture
def manager(guild, clock, resolver, notes, wall) -> VoiceManager:
    async def announce(text: str) -> None:
        notes.append(text)

    return VoiceManager(
        guild.bot,
        FakePackets(),  # type: ignore[arg-type]
        sleep=clock.sleep,  # type: ignore[arg-type]
        resolver=resolver,
        announce=announce,
        shuffler=lambda items: items.reverse(),
        clock=lambda: wall[0],
    )


async def start_music(manager, guild, tracks, *, channel=None, listener=7):
    """Music on in `channel` (a new channel 10 by default); returns (channel, vc)."""
    channel = channel or FakeVoiceChannel(guild, 10)
    human(guild, 100, channel)
    place = await manager.play_music(channel, tracks)
    await settle()
    return channel, guild.voice_client, place


def end_song(vc) -> None:
    """The playing song finishes on its own."""
    vc.playing = False
    vc.fire_after()


# --------------------------------------------------------------------- playback


async def test_first_song_joins_and_plays(manager, guild, notes):
    a, vc, place = await start_music(manager, guild, [song("a", 215)])
    assert place is None
    assert manager.channel is a
    assert vc.calls == ["play"]
    assert notes == ["Now playing: Title a (3:35), requested by <@100>"]
    assert manager.music_on and manager.music_channel is a


async def test_ffmpeg_gets_the_stream_headers_and_gain(manager, guild):
    await start_music(manager, guild, [song("a")])
    (source,) = FakeSource.created
    assert source.url == "https://cdn/a"
    assert source.kwargs["bitrate"] == 128
    assert source.kwargs["options"] == "-vn -af volume=-9dB"
    before = source.kwargs["before_options"]
    assert before.startswith("-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5")
    import shlex

    assert shlex.split(before)[-2:] == ["-headers", "UA: ua\r\n"]


async def test_header_values_cannot_inject_lines(manager, guild, resolver):
    resolver.streams["a"] = Stream("https://cdn/a", {"X": "v\r\nEvil: 1"})
    await start_music(manager, guild, [song("a")])
    import shlex

    assert shlex.split(FakeSource.created[0].kwargs["before_options"])[-1] == "X: vEvil: 1\r\n"


async def test_the_titles_in_notes_are_escaped_and_cut(manager, guild, notes):
    await start_music(manager, guild, [Track("a", "*" * 100, 60, 100)])
    assert notes[0] == "Now playing: " + "\\*" * 77 + "... (1:00), requested by <@100>"


async def test_added_songs_wait_their_turn(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    assert await manager.play_music(a, [song("b")]) == 1
    assert await manager.play_music(a, [song("c"), song("d")]) == 2
    await settle()
    assert vc.calls == ["play"]
    end_song(vc)
    await settle()
    assert vc.calls == ["play", "play"]
    assert notes[-1].startswith("Now playing: Title b")
    assert [s.url for s in FakeSource.created] == ["https://cdn/a", "https://cdn/b"]


async def test_the_last_song_ending_turns_music_off(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    end_song(vc)
    await settle()
    assert not manager.music_on
    assert manager.music_channel is None
    assert manager.channel is a  # Panda stays put
    assert manager.skip_music() is None


async def test_natural_end_advances_once(manager, guild, resolver):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b"), song("c")])
    end_song(vc)
    vc.fire_after()  # a second, duplicate callback for the same song
    await settle()
    assert vc.calls == ["play", "play"]
    assert manager.music_snapshot()[0].video_id == "b"


async def test_a_stale_callback_does_not_advance(manager, guild):
    """A song's `after` that arrives after the song was skipped must be ignored."""
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b"), song("c")])
    first_after = vc.pending_after
    manager.skip_music()
    await settle()
    assert manager.music_snapshot()[0].video_id == "b"
    first_after(None)
    await settle()
    assert manager.music_snapshot()[0].video_id == "b"
    assert [t.video_id for t in manager.music_snapshot()[2]] == ["c"]


async def test_skip_plays_the_next_song_once(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b"), song("c")])
    skipped = manager.skip_music()
    await settle()
    assert skipped.video_id == "a"
    assert vc.calls == ["play", "stop", "play"]
    assert manager.music_snapshot()[0].video_id == "b"
    assert notes[-1].startswith("Now playing: Title b")


async def test_skipping_the_last_song_ends_the_music(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    assert manager.skip_music().video_id == "a"
    await settle()
    assert not manager.music_on
    assert vc.calls == ["play", "stop"]


async def test_stop_clears_everything_and_does_not_advance(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    assert manager.stop_music() is True
    await settle()
    assert vc.calls == ["play", "stop"]
    assert not manager.music_on
    assert manager.stop_music() is False


async def test_a_failing_stream_posts_a_note_and_moves_on(manager, guild, resolver, notes):
    resolver.streams["a"] = MusicError("gone")
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    assert notes == ["Couldn't play Title a, skipping.", "Now playing: Title b (3:20), requested by <@100>"]
    assert manager.music_snapshot()[0].video_id == "b"
    assert vc.calls == ["play"]


async def test_every_song_failing_ends_the_music(manager, guild, resolver, notes):
    resolver.streams["a"] = MusicError("gone")
    resolver.streams["b"] = RuntimeError("boom")
    await start_music(manager, guild, [song("a"), song("b")])
    assert notes == ["Couldn't play Title a, skipping.", "Couldn't play Title b, skipping."]
    assert not manager.music_on


async def test_ffmpeg_failing_to_start_is_a_failed_song(manager, guild, notes, monkeypatch):
    def broken(*args, **kwargs):
        raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(discord, "FFmpegOpusAudio", broken)
    await start_music(manager, guild, [song("a")])
    assert notes == ["Couldn't play Title a, skipping."]
    assert not manager.music_on


async def test_a_refused_play_cleans_up_the_source(manager, guild, notes):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    guild.voice_client.play_error = discord.ClientException("no")
    await manager.play_music(a, [song("a")])
    await settle()
    assert FakeSource.created[0].cleaned
    assert notes == ["Couldn't play Title a, skipping."]


async def test_skip_while_the_stream_is_still_resolving(manager, guild, resolver):
    resolver.stream_gates["a"] = asyncio.Event()
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    assert vc.calls == []
    manager.skip_music()
    resolver.stream_gates["a"].set()
    await settle()
    assert vc.calls == ["play"]
    assert FakeSource.created[-1].url == "https://cdn/b"
    assert len(FakeSource.created) == 1


async def test_a_song_resolved_after_a_stop_never_plays(manager, guild, resolver):
    resolver.stream_gates["a"] = asyncio.Event()
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.stop_music()
    resolver.stream_gates["a"].set()
    await settle()
    assert vc.calls == []
    assert FakeSource.created == []


async def test_music_stops_a_playing_clip_first(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play(a, 1)
    vc = guild.voice_client
    assert vc.playing
    await manager.play_music(a, [song("a")])
    await settle()
    assert vc.calls == ["play", "stop", "play"]
    assert vc.pending_after is not None
    assert manager.music_snapshot()[0].video_id == "a"


async def test_a_stopped_clip_cannot_advance_the_music(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play(a, 1)
    await manager.play_music(a, [song("a"), song("b")])
    await settle()
    # The clip's own callback is None, and nothing the clip's player does moves the queue.
    assert guild.voice_client.calls.count("play") == 2
    assert manager.music_snapshot()[0].video_id == "a"


async def test_a_track_end_during_shutdown_is_ignored(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    after = vc.pending_after
    await manager.close()
    after(None)
    await settle()
    assert FakeSource.created[-1].url == "https://cdn/a"
    assert len(FakeSource.created) == 1


async def test_after_callback_hops_to_the_loop(manager, guild):
    """`after` runs on another thread and must not touch the queue there."""
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    vc.playing = False
    await asyncio.to_thread(vc.fire_after)
    await settle()
    assert manager.music_snapshot()[0].video_id == "b"


# ------------------------------------------------------------------ the snapshot


async def test_snapshot_time_left(manager, guild, wall):
    a, vc, _ = await start_music(manager, guild, [song("a", 200), song("b", 60)])
    wall[0] = 50.0
    track, left, waiting = manager.music_snapshot()
    assert (track.video_id, left, [t.video_id for t in waiting]) == ("a", 150.0, ["b"])
    wall[0] = 999.0
    assert manager.music_snapshot()[1] == 0.0


async def test_snapshot_before_the_song_starts_is_its_full_length(manager, guild, resolver):
    resolver.stream_gates["a"] = asyncio.Event()
    await start_music(manager, guild, [song("a", 200)])
    assert manager.music_snapshot()[1] == 200.0


async def test_snapshot_when_off(manager):
    assert manager.music_snapshot() is None


async def test_shuffle_reorders_only_the_waiting_songs(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song(c) for c in "abcd"])
    assert manager.shuffle_music() is True
    track, _, waiting = manager.music_snapshot()
    assert track.video_id == "a"
    assert [t.video_id for t in waiting] == ["d", "c", "b"]
    assert vc.calls == ["play"]


async def test_shuffle_with_fewer_than_two_waiting(manager, guild):
    await start_music(manager, guild, [song("a"), song("b")])
    assert manager.shuffle_music() is False


# ---------------------------------------------------------------------- prefetch


async def test_the_next_stream_is_resolved_while_a_song_plays(manager, guild, resolver):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    assert resolver.stream_calls == ["a", "b"]
    end_song(vc)
    await settle()
    assert resolver.stream_calls == ["a", "b"]  # b's prefetched URL was used
    assert FakeSource.created[-1].url == "https://cdn/b"


async def test_a_song_added_later_is_prefetched_too(manager, guild, resolver):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    assert resolver.stream_calls == ["a"]
    await manager.play_music(a, [song("b")])
    await settle()
    assert resolver.stream_calls == ["a", "b"]


async def test_nothing_is_prefetched_while_the_first_song_resolves(manager, guild, resolver):
    resolver.stream_gates["a"] = asyncio.Event()
    await start_music(manager, guild, [song("a"), song("b")])
    assert resolver.stream_calls == ["a"]


async def test_an_old_prefetched_url_is_resolved_again(manager, guild, resolver, wall):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    wall[0] = music_mod.STREAM_URL_MAX_AGE_S + 1
    end_song(vc)
    await settle()
    assert resolver.stream_calls == ["a", "b", "b"]


async def test_a_failed_prefetch_is_tried_again_at_the_songs_turn(manager, guild, resolver, notes):
    resolver.streams["b"] = MusicError("blip")
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    resolver.streams["b"] = Stream("https://cdn/b2", {})
    end_song(vc)
    await settle()
    assert FakeSource.created[-1].url == "https://cdn/b2"
    assert notes == [
        "Now playing: Title a (3:20), requested by <@100>",
        "Now playing: Title b (3:20), requested by <@100>",
    ]


async def test_a_shuffle_moves_the_prefetch_to_the_new_next_song(manager, guild, resolver):
    await start_music(manager, guild, [song(c) for c in "abc"])
    assert resolver.stream_calls == ["a", "b"]
    manager.shuffle_music()
    await settle()
    assert resolver.stream_calls == ["a", "b", "c"]  # reversed: c is next


async def test_close_stops_music_and_cancels_the_prefetch(manager, guild, resolver):
    resolver.stream_gates["b"] = asyncio.Event()
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    prefetch = manager._prefetch.task
    await manager.close()
    assert prefetch.cancelled()
    assert vc.calls[:2] == ["play", "stop"]
    assert not manager.music_on
    assert manager._prefetch is None


# --------------------------------------------------------------------- priority


async def test_clicks_are_refused_while_music_is_on_and_work_after(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    with pytest.raises(VoiceError) as err:
        await manager.play(a, 1)
    assert err.value.message == MUSIC_PLAYING
    assert err.value.message == "Panda is playing music. Stop the music to use the soundboard."
    assert vc.calls == ["play"]
    manager.stop_music()
    await manager.play(a, 1)
    assert vc.calls == ["play", "stop", "play"]


async def test_a_click_from_another_channel_is_refused_and_nothing_moves(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)
    with pytest.raises(VoiceError) as err:
        await manager.play(b, 1)
    assert err.value.message == MUSIC_PLAYING
    assert manager.channel is a
    assert b.log == []


async def test_a_click_is_refused_without_waiting_for_the_lock(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    async with manager._lock:
        click = asyncio.create_task(manager.play(a, 1))
        await settle()
        with pytest.raises(VoiceError):
            finished(click)


async def test_a_click_waiting_on_the_lock_is_refused_if_music_starts_meanwhile(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    async with manager._lock:
        click = asyncio.create_task(manager.play(a, 1))
        await settle()
        assert not click.done()
        manager._queue.add([song("a")])
    await settle()
    with pytest.raises(VoiceError) as err:
        finished(click)
    assert err.value.message == MUSIC_PLAYING
    assert guild.voice_client is None


def joiner(guild, db, member_id=101):
    member = FakeMember(member_id)
    sound_id = db.add_sound(name=f"hi{member_id}", emoji="🐸", duration_ms=1000, added_by=member_id)
    db.set_entrance(member_id, sound_id)
    return member


async def test_entrances_do_not_play_while_music_is_on(manager, guild, db):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    await arrive(manager, joiner(guild, db), a)
    assert vc.calls == ["play"]  # only the song
    b = FakeVoiceChannel(guild, 20)
    await arrive(manager, joiner(guild, db, 102), b)
    assert manager.channel is a and b.log == []


async def test_an_entrance_pending_when_music_starts_does_not_play(manager, guild, db, clock):
    from tests.test_voice import FakeDaveConnection

    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True, members=(100,))
    await arrive(manager, joiner(guild, db), a)
    await clock.advance(0.5)  # the entrance is waiting for its joiner's keys
    await manager.play_music(a, [song("a")])
    await settle()
    vc._connection.add(101)
    await clock.advance(voice_mod.RECOVER_POLL_S)
    assert vc.calls == ["play"]
    assert manager.music_snapshot()[0].video_id == "a"


async def test_entrances_work_again_after_the_music(manager, guild, db):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    end_song(vc)
    await settle()
    await arrive(manager, joiner(guild, db), a)
    assert vc.calls == ["play", "play"]


async def test_summon_from_another_channel_stops_the_music_and_moves(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    b = FakeVoiceChannel(guild, 20)
    human(guild, 101, b)
    channel, stopped = await manager.summon_and_stop_music(b)
    await settle()
    assert (channel, stopped) == (b, True)
    assert not manager.music_on
    assert manager.channel is b
    assert vc.calls == ["play", "stop", "move:20"]


async def test_summon_to_the_same_channel_keeps_playing(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    channel, stopped = await manager.summon_and_stop_music(a)
    assert (channel, stopped) == (a, False)
    assert manager.music_on
    assert vc.calls == ["play"]


async def test_summon_to_a_stage_channel_leaves_the_music_alone(manager, guild):
    from tests.test_voice import FakeStageChannel

    a, vc, _ = await start_music(manager, guild, [song("a")])
    with pytest.raises(VoiceError):
        await manager.summon_and_stop_music(FakeStageChannel(guild, 30))
    assert manager.music_on


async def test_leave_from_another_channel_is_refused(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)
    for caller in (b, None):
        with pytest.raises(VoiceError) as err:
            await manager.leave_from(caller)
        assert err.value.message == LEAVE_MUSIC.format(channel="<#10>")
    assert manager.music_on and manager.channel is a
    assert vc.calls == ["play"]


async def test_leave_from_the_music_channel_stops_and_leaves(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    assert await manager.leave_from(a) == (a, True)
    assert not manager.music_on
    assert manager.channel is None


async def test_leave_without_music_needs_no_channel_check(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    assert await manager.leave_from(None) == (a, False)
    assert await manager.leave_from(None) == (None, False)


async def test_auto_leave_clears_the_music(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    guild.place(guild.members[100], None)
    await update(manager, guild.members[100])
    await clock.advance(AUTO_LEAVE_S + 1)
    assert manager.channel is None
    assert not manager.music_on
    assert manager.skip_music() is None


async def test_music_does_not_stop_auto_leave_but_company_does(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    await clock.advance(AUTO_LEAVE_S + 1)
    assert manager.music_on and manager.channel is a


async def test_an_external_disconnect_clears_the_music(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    guild.place(guild.me, None)
    await update(manager, guild.me)
    assert not manager.music_on
    assert manager.skip_music() is None


async def test_being_dragged_to_another_channel_keeps_the_music(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)
    guild.place(guild.me, b)
    vc.channel = b
    await update(manager, guild.me)
    assert manager.music_on
    assert manager.music_channel is b


# ----------------------------------------------------------------- /music play


async def test_play_from_another_channel_is_refused_and_queues_nothing(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)
    with pytest.raises(VoiceError) as err:
        await manager.play_music(b, [song("x")])
    assert err.value.message == MUSIC_ELSEWHERE.format(channel="<#10>")
    assert manager.music_snapshot()[2] == []
    assert manager.channel is a


async def test_play_with_music_off_moves_panda_to_the_requester(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    await manager.play(a, 1)  # just played a clip
    b = FakeVoiceChannel(guild, 20)
    human(guild, 101, b)
    await manager.play_music(b, [song("a")])
    await settle()
    assert manager.channel is b
    assert manager.music_snapshot()[0].video_id == "a"


async def test_a_failed_join_starts_no_music(manager, guild):
    b = FakeVoiceChannel(guild, 20)
    b.connect_error = RuntimeError("no")
    human(guild, 101, b)
    with pytest.raises(VoiceError):
        await manager.play_music(b, [song("a")])
    assert not manager.music_on


async def test_play_waits_for_voice_encryption(manager, guild, clock):
    from tests.test_voice import FakeDaveConnection

    a = FakeVoiceChannel(guild, 10)
    a.dave = FakeDaveConnection(ready=False)
    human(guild, 100, a)
    task = asyncio.create_task(manager.play_music(a, [song("a")]))
    await clock.advance(0.5)
    assert not task.done()
    a.dave.can_encrypt = True
    await clock.advance(voice_mod.RECOVER_POLL_S)
    finished(task)
    await settle()
    assert guild.voice_client.calls == ["play"]


# ------------------------------------------------------------------- commands


def cog(manager) -> Music:
    return Music(SimpleNamespace(voice=manager))  # type: ignore[arg-type]


def user_in(channel, user_id=100) -> FakeUser:
    return FakeUser(id=user_id, voice=SimpleNamespace(channel=channel) if channel else None)


def inter(user: FakeUser) -> FakeInteraction:
    return FakeInteraction(SimpleNamespace(), user=user)


async def run_play(manager, user, query):
    i = inter(user)
    await Music.play.callback(cog(manager), i, query)
    return i


async def test_play_not_in_voice(manager, resolver):
    i = await run_play(manager, user_in(None), "x")
    assert [(s.content, s.ephemeral) for s in i.response.sent] == [
        ("Join a voice channel first.", True)
    ]


async def test_play_single_song(manager, guild, resolver):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    resolver.lookups["lofi"] = Lookup([Track("a", "Lofi *1*", 215, 100)])
    i = await run_play(manager, user_in(a), "lofi")
    assert i.response.deferred == {"thinking": True}
    (sent,) = i.followup.sent
    assert sent.content == "<@100> added Lofi \\*1\\* (3:35)."
    assert not sent.ephemeral


async def test_play_second_song_reports_its_place(manager, guild, resolver):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    resolver.lookups["q"] = Lookup([Track("b", "Next", 60, 100)])
    i = await run_play(manager, user_in(a), "q")
    assert i.followup.sent[0].content == "<@100> added Next (1:00). #1 in the queue."


async def test_play_playlist(manager, guild, resolver):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    resolver.lookups["pl"] = Lookup([song("a"), song("b")], playlist_title="Mix", skipped=2)
    i = await run_play(manager, user_in(a), "pl")
    assert i.followup.sent[0].content == (
        "<@100> added 2 songs from Mix (2 skipped: unavailable or over 1 hour)."
    )


@pytest.mark.parametrize(
    "error",
    [NOT_YOUTUBE, NOTHING_FOUND, LIVE_STREAM, TOO_LONG, PLAYLIST_EMPTY, YOUTUBE_DOWN],
)
async def test_play_errors_are_private(manager, guild, resolver, error):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    resolver.lookups["q"] = MusicError(error)
    i = await run_play(manager, user_in(a), "q")
    assert i.calls == ["delete_original", "followup"]
    (sent,) = i.followup.sent
    assert (sent.content, sent.ephemeral) == (error, True)
    assert not manager.music_on


def test_error_wording():
    assert NOT_YOUTUBE == "I can only play YouTube links."
    assert NOTHING_FOUND == "I couldn't find anything on YouTube for that."
    assert LIVE_STREAM == "Live streams can't be played."
    assert TOO_LONG == "That's longer than 1 hour, so I can't play it."
    assert PLAYLIST_EMPTY == (
        "None of the songs in that playlist can be played (unavailable or over 1 hour)."
    )
    assert YOUTUBE_DOWN == "YouTube isn't answering right now. Try again in a bit."
    assert MUSIC_ELSEWHERE.format(channel="<#1>") == (
        "Panda is playing music in <#1>. Join it to add songs."
    )
    assert LEAVE_MUSIC.format(channel="<#1>") == (
        "Panda is playing music in <#1>. Run /panda leave from there, or stop the music with"
        " /music stop."
    )


async def test_play_unexpected_error_is_a_youtube_error(manager, guild, resolver):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    i = await run_play(manager, user_in(a), "never registered")
    (sent,) = i.followup.sent
    assert (sent.content, sent.ephemeral) == (YOUTUBE_DOWN, True)


async def test_play_from_another_channel_is_refused_before_youtube(manager, guild, resolver):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)
    human(guild, 101, b)
    resolver.lookups["q"] = Lookup([song("x")])
    i = await run_play(manager, user_in(b, 101), "q")
    assert [(s.content, s.ephemeral) for s in i.response.sent] == [
        ("Panda is playing music in <#10>. Join it to add songs.", True)
    ]
    assert i.response.deferred is None
    assert manager.music_snapshot()[2] == []


async def test_music_started_elsewhere_during_the_lookup_is_noticed(manager, guild, resolver):
    b = FakeVoiceChannel(guild, 20)
    human(guild, 101, b)
    resolver.lookups["q"] = Lookup([song("x")])
    resolver.lookup_gate = asyncio.Event()
    task = asyncio.create_task(run_play(manager, user_in(b, 101), "q"))
    await settle()
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play_music(a, [song("a")])
    resolver.lookup_gate.set()
    i = await task
    (sent,) = i.followup.sent
    assert (sent.content, sent.ephemeral) == (
        "Panda is playing music in <#10>. Join it to add songs.",
        True,
    )
    assert manager.music_snapshot()[2] == []
    assert manager.channel is a


async def test_music_stopped_during_the_lookup_is_noticed(manager, guild, resolver):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    resolver.lookups["q"] = Lookup([Track("x", "X", 60, 100)])
    resolver.lookup_gate = asyncio.Event()
    task = asyncio.create_task(run_play(manager, user_in(a), "q"))
    await settle()
    manager.stop_music()
    resolver.lookup_gate.set()
    i = await task
    assert i.followup.sent[0].content == "<@100> added X (1:00)."  # no queue position: it plays now
    await settle()
    assert manager.music_snapshot()[0].video_id == "x"


async def test_skip_command(manager, guild):
    a, vc, _ = await start_music(manager, guild, [Track("a", "Big *Song*", 60, 100), song("b")])
    i = inter(user_in(a, 55))
    await Music.skip.callback(cog(manager), i)
    (sent,) = i.response.sent
    assert (sent.content, sent.ephemeral) == ("<@55> skipped Big \\*Song\\*.", False)


async def test_stop_command(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    i = inter(user_in(a, 55))
    await Music.stop.callback(cog(manager), i)
    (sent,) = i.response.sent
    assert (sent.content, sent.ephemeral) == ("<@55> stopped the music.", False)
    assert not manager.music_on


async def test_shuffle_command(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b"), song("c")])
    i = inter(user_in(a, 55))
    await Music.shuffle.callback(cog(manager), i)
    (sent,) = i.response.sent
    assert (sent.content, sent.ephemeral) == ("<@55> shuffled the queue.", False)


async def test_shuffle_command_with_nothing_to_shuffle(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    i = inter(user_in(a))
    await Music.shuffle.callback(cog(manager), i)
    assert [(s.content, s.ephemeral) for s in i.response.sent] == [
        ("There's nothing to shuffle.", True)
    ]


@pytest.mark.parametrize("name", ["skip", "stop", "queue"])
async def test_commands_with_no_music(manager, name):
    i = inter(user_in(None))
    await getattr(Music, name).callback(cog(manager), i)
    assert [(s.content, s.ephemeral) for s in i.response.sent] == [("Nothing is playing.", True)]


async def test_queue_command(manager, guild, wall):
    a, vc, _ = await start_music(
        manager, guild, [Track("a", "One", 200, 100), Track("b", "Two", 60, 101)]
    )
    wall[0] = 20.0
    i = inter(user_in(a))
    await Music.queue.callback(cog(manager), i)
    (sent,) = i.response.sent
    assert sent.ephemeral
    assert sent.content == (
        "Now playing: One (3:00 left), requested by <@100>\n1. Two (1:00) · <@101>"
    )


def test_music_group_shape():
    assert Music.music.name == "music"
    assert Music.music.description == "Play music from YouTube"
    names = {c.name: c for c in Music.music.commands}
    assert set(names) == {
        "play", "skip", "stop", "queue", "shuffle", "pause", "resume", "remove"
    }
    assert names["play"].description == "Play a YouTube song or playlist, or search for one"
    assert names["skip"].description == "Skip the current song"
    assert names["stop"].description == "Stop the music and clear the queue"
    assert names["queue"].description == "Show what's playing and what's next"
    assert names["shuffle"].description == "Shuffle the songs waiting in the queue"
    assert names["pause"].description == "Pause the music"
    assert names["resume"].description == "Carry on with the paused music"
    assert names["remove"].description == "Remove a song from the queue"
    (param,) = names["play"].parameters
    assert param.description == "A YouTube link, a playlist link, or search words"
    (number,) = names["remove"].parameters
    assert number.description == "The song's number in /music queue"


# ---------------------------------------------------------- /panda summon and /panda leave


def voice_inter(user: FakeUser) -> FakeInteraction:
    return FakeInteraction(SimpleNamespace(), user=user)


async def test_summon_command_announces_a_stopped_song(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)
    user = user_in(b, 55)
    i = voice_inter(user)
    await Meta.summon.callback(Meta(SimpleNamespace(voice=manager)), i)
    assert [(s.content, s.ephemeral) for s in i.followup.sent] == [("Joined <#20>.", True)]
    assert notes[-1] == "<@55> stopped the music."


async def test_a_failing_announcement_never_breaks_summon_or_leave(manager, guild, caplog):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)

    async def broken(text: str) -> None:
        raise forbidden()

    manager._announce = broken
    i = voice_inter(user_in(b, 55))
    await Meta.summon.callback(Meta(SimpleNamespace(voice=manager)), i)
    assert [(s.content, s.ephemeral) for s in i.followup.sent] == [("Joined <#20>.", True)]
    assert not manager.music_on
    assert any("could not announce" in r.getMessage() for r in caplog.records)


async def test_summon_command_without_music_says_only_joined(manager, guild, notes):
    b = FakeVoiceChannel(guild, 20)
    i = voice_inter(user_in(b, 55))
    await Meta.summon.callback(Meta(SimpleNamespace(voice=manager)), i)
    assert [s.content for s in i.followup.sent] == ["Joined <#20>."]
    assert not any("stopped the music" in n for n in notes)


async def test_leave_command_from_the_music_channel(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    i = voice_inter(user_in(a, 55))
    await Meta.leave.callback(Meta(SimpleNamespace(voice=manager)), i)
    assert [(s.content, s.ephemeral) for s in i.followup.sent] == [("Left <#10>.", True)]
    assert notes[-1] == "<@55> stopped the music."
    assert not manager.music_on


async def test_leave_command_from_elsewhere_is_refused(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)
    for user in (user_in(b, 55), user_in(None, 56)):
        i = voice_inter(user)
        await Meta.leave.callback(Meta(SimpleNamespace(voice=manager)), i)
        (sent,) = i.followup.sent
        assert (sent.content, sent.ephemeral) == (LEAVE_MUSIC.format(channel="<#10>"), True)
    assert manager.music_on and manager.channel is a


# ------------------------------------------- guards that cancellation also covers


async def test_an_idle_panda_does_not_move_for_an_entrance_during_music(manager, guild, db):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    guild.place(guild.members[100], None)  # nobody left with Panda: it is free to move
    b = FakeVoiceChannel(guild, 20)
    await arrive(manager, joiner(guild, db), b)
    assert manager.channel is a
    assert b.log == []


async def test_a_stale_callback_after_a_stop_does_not_advance_a_refilled_queue(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    stale = vc.pending_after
    manager.stop_music()
    manager._queue.add([song("x"), song("y")])
    stale(None)
    await settle()
    assert manager._queue.current == song("x")


async def test_the_generation_alone_discards_a_song_resolved_after_a_stop(
    manager, guild, resolver, monkeypatch
):
    monkeypatch.setattr(manager, "_cancel_music_task", lambda: [])
    resolver.stream_gates["a"] = asyncio.Event()
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.stop_music()
    resolver.stream_gates["a"].set()
    await settle()
    assert vc.calls == []


async def test_the_generation_alone_discards_a_song_whose_turn_was_taken_while_waiting(
    manager, guild, resolver, monkeypatch
):
    monkeypatch.setattr(manager, "_cancel_music_task", lambda: [])
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    async with manager._lock:
        manager._queue.add([song("a")])
        manager._begin_current()
        await settle()  # resolved, now waiting for the lock
        manager.stop_music()
    await settle()
    assert vc.calls == []


async def test_the_generation_alone_discards_a_song_when_stopped_during_the_key_wait(
    manager, guild, resolver, monkeypatch, clock
):
    from tests.test_voice import FakeDaveConnection

    monkeypatch.setattr(manager, "_cancel_music_task", lambda: [])
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=False)
    manager._queue.add([song("a")])
    manager._begin_current()
    await clock.advance(0.5)  # holding the lock, waiting for encryption keys
    manager.stop_music()
    vc._connection.can_encrypt = True
    await clock.advance(voice_mod.RECOVER_POLL_S)
    assert vc.calls == []


async def test_a_stale_song_does_not_reset_music_started_after_it(
    manager, guild, resolver, monkeypatch
):
    monkeypatch.setattr(manager, "_cancel_music_task", lambda: [])
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    async with manager._lock:
        manager._queue.add([song("a")])
        manager._begin_current()
        await settle()  # resolved, waiting for the lock
        manager.stop_music()
        manager._queue.add([song("x")])
        guild.voice_client = None  # nothing to play into
    await settle()
    assert manager._queue.current == song("x")


# ------------------------------------------------- failures, grace and give-up


async def test_an_early_ffmpeg_error_is_a_failed_song(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    vc.playing = False
    vc.fire_after(RuntimeError("403"))
    await settle()
    assert notes[1:] == ["Couldn't play Title a, skipping.", "Now playing: Title b (3:20), requested by <@100>"]
    assert manager.music_snapshot()[0].video_id == "b"
    assert vc.calls == ["play", "play"]


async def test_a_late_ffmpeg_error_just_advances(manager, guild, notes, wall):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    wall[0] += voice_mod.EARLY_FAILURE_S
    vc.playing = False
    vc.fire_after(RuntimeError("connection reset"))
    await settle()
    assert notes[1:] == ["Now playing: Title b (3:20), requested by <@100>"]


async def test_an_early_error_on_the_last_song_ends_the_music(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    vc.playing = False
    vc.fire_after(RuntimeError("403"))
    await settle()
    assert notes[1:] == ["Couldn't play Title a, skipping."]
    assert not manager.music_on


async def test_early_end_without_an_error_is_not_a_failure(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    end_song(vc)
    await settle()
    assert notes[1:] == ["Now playing: Title b (3:20), requested by <@100>"]


async def test_three_failures_in_a_row_stop_the_music(manager, guild, resolver, notes):
    for vid in "abc":
        resolver.streams[vid] = MusicError("gone")
    await start_music(manager, guild, [song(v) for v in "abcde"])
    assert notes == ["Couldn't play Title a, skipping.", "Couldn't play Title b, skipping.", GIVE_UP]
    assert GIVE_UP == (
        "Couldn't play 3 songs in a row, so I stopped the music."
        " YouTube may be blocking Panda; try again later."
    )
    assert not manager.music_on
    assert "d" not in resolver.stream_calls
    await manager.play(FakeVoiceChannel(guild, 10), 1)  # the soundboard is back


async def test_ffmpeg_and_lookup_failures_count_together(manager, guild, resolver, notes):
    resolver.streams["b"] = MusicError("gone")
    resolver.streams["c"] = MusicError("gone")
    a, vc, _ = await start_music(manager, guild, [song(v) for v in "abcd"])
    vc.playing = False
    vc.fire_after(RuntimeError("403"))
    await settle()
    assert notes[-1] == GIVE_UP
    assert not manager.music_on


async def test_a_song_that_plays_resets_the_count(manager, guild, resolver, notes):
    for vid in "acd":
        resolver.streams[vid] = MusicError("gone")
    a, vc, _ = await start_music(manager, guild, [song(v) for v in "abcdef"])
    end_song(vc)
    await settle()
    assert GIVE_UP not in notes
    assert manager.music_snapshot()[0].video_id == "e"


async def test_a_skipped_song_that_played_resets_the_count(manager, guild, resolver, notes, wall):
    for vid in "acd":
        resolver.streams[vid] = MusicError("gone")
    await start_music(manager, guild, [song(v) for v in "abcde"])
    assert manager.music_snapshot()[0].video_id == "b"
    wall[0] += 60
    manager.skip_music()
    await settle()
    assert GIVE_UP not in notes
    assert manager.music_snapshot()[0].video_id == "e"


async def test_stopping_resets_the_count(manager, guild, resolver, notes):
    resolver.streams["a"] = MusicError("gone")
    resolver.streams["b"] = MusicError("gone")
    a = FakeVoiceChannel(guild, 10)
    await start_music(manager, guild, [song("a"), song("b"), song("c")], channel=a)
    manager.stop_music()
    resolver.streams["d"] = MusicError("gone")
    await manager.play_music(a, [song("d"), song("e")])
    await settle()
    assert GIVE_UP not in notes
    assert manager.music_snapshot()[0].video_id == "e"


async def test_a_summon_that_cannot_join_leaves_the_music_playing(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    b = FakeVoiceChannel(guild, 20)
    b.perms = Perms(connect=False)
    with pytest.raises(VoiceError) as err:
        await manager.summon_and_stop_music(b)
    assert err.value.message == "I can't join <#20>."
    assert err.value.music_stopped is False
    assert manager.music_on and manager.channel is a
    assert vc.calls == ["play"]


async def test_a_join_failing_after_the_music_stopped_still_says_so(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)
    vc.move_error = RuntimeError("no")
    i = voice_inter(user_in(b, 55))
    await Meta.summon.callback(Meta(SimpleNamespace(voice=manager)), i)
    assert [(s.content, s.ephemeral) for s in i.followup.sent] == [
        ("I couldn't connect to voice. Try again in a moment.", True),
    ]
    assert notes[-1] == "<@55> stopped the music."
    assert not manager.music_on


async def test_a_summon_command_that_cannot_join_says_nothing_public(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    b = FakeVoiceChannel(guild, 20)
    b.perms = Perms(connect=False)
    i = voice_inter(user_in(b, 55))
    await Meta.summon.callback(Meta(SimpleNamespace(voice=manager)), i)
    assert [(s.content, s.ephemeral) for s in i.followup.sent] == [("I can't join <#20>.", True)]
    assert manager.music_on


async def test_a_dropped_connection_between_songs_gets_the_grace(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    vc.drop(1.0)
    end_song(vc)
    await settle()
    await clock.advance(1.5)
    await settle()
    assert manager.music_snapshot()[0].video_id == "b"
    assert vc.calls == ["play", "play"]


async def test_a_connection_that_never_returns_ends_the_music(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    vc.drop(60.0)
    end_song(vc)
    await settle()
    await clock.advance(voice_mod.RECOVER_S + 1)
    await settle()
    assert not manager.music_on


# --------------------------------------------- a lookup's stream, and stale state


async def test_the_first_song_uses_the_lookups_stream(manager, guild, resolver):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play_music(a, [song("a")], Stream("https://kept/a", {"K": "1"}))
    await settle()
    assert resolver.stream_calls == []
    assert FakeSource.created[0].url == "https://kept/a"


async def test_an_old_lookup_stream_is_resolved_again(manager, guild, resolver, wall):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play_music(a, [song("x")])
    await settle()
    await manager.play_music(a, [song("a")], Stream("https://kept/a", {}))
    wall[0] += music_mod.STREAM_URL_MAX_AGE_S + 1
    end_song(guild.voice_client)
    await settle()
    assert FakeSource.created[-1].url == "https://cdn/a"


async def test_a_lookup_stream_is_for_its_own_song_only(manager, guild, resolver):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play_music(a, [song("a")], Stream("https://kept/a", {}))
    await settle()
    await manager.play_music(a, [song("b")])
    end_song(guild.voice_client)
    await settle()
    assert FakeSource.created[-1].url == "https://cdn/b"


async def test_a_lookup_stream_is_not_used_for_another_song(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("x")])
    await manager.play_music(a, [song("b"), song("c")], Stream("https://kept/b", {}))
    manager.shuffle_music()  # the test shuffler reverses: c is next
    end_song(vc)
    await settle()
    assert FakeSource.created[-1].url == "https://cdn/c"


async def test_the_count_starts_over_after_the_queue_runs_out(manager, guild, resolver, notes):
    for vid in "abc":
        resolver.streams[vid] = MusicError("gone")
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    assert not manager.music_on
    await manager.play_music(a, [song("c"), song("d")])
    await settle()
    assert notes[-2:] == ["Couldn't play Title c, skipping.", "Now playing: Title d (3:20), requested by <@100>"]


async def test_the_command_hands_the_lookups_stream_on(manager, guild, resolver):
    a = FakeVoiceChannel(guild, 10)
    resolver.lookups["x"] = Lookup([song("a")], stream=Stream("https://kept/a", {}))
    await run_play(manager, user_in(a), "x")
    await settle()
    assert resolver.stream_calls == []
    assert FakeSource.created[0].url == "https://kept/a"


async def test_music_on_but_panda_out_of_voice_does_not_block_play(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    guild.place(guild.me, None)  # gone, with no voice state update delivered yet
    b = FakeVoiceChannel(guild, 20)
    human(guild, 101, b)
    assert await manager.play_music(b, [song("x")]) is None
    await settle()
    assert manager.channel is b
    assert manager.music_snapshot()[0].video_id == "x"
    assert manager.music_snapshot()[2] == []


async def test_play_music_during_shutdown_starts_nothing(manager, guild, clock):
    from tests.test_voice import FakeDaveConnection

    a = FakeVoiceChannel(guild, 10)
    a.dave = FakeDaveConnection(ready=False)
    human(guild, 100, a)
    task = asyncio.create_task(manager.play_music(a, [song("a")]))
    await clock.advance(0.5)
    manager._closed = True
    a.dave.can_encrypt = True
    await clock.advance(voice_mod.RECOVER_POLL_S)
    with pytest.raises(VoiceError):
        finished(task)
    await settle()
    assert not manager.music_on
    assert FakeSource.created == []


async def test_a_track_end_after_shutdown_began_is_ignored(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager._closed = True
    end_song(vc)
    await settle()
    assert manager.music_snapshot()[0].video_id == "a"
    assert len(FakeSource.created) == 1


async def test_a_song_added_while_the_first_resolves_is_not_prefetched(
    manager, guild, resolver
):
    resolver.stream_gates["a"] = asyncio.Event()
    a, vc, _ = await start_music(manager, guild, [song("a")])
    await manager.play_music(a, [song("b")])
    await settle()
    assert resolver.stream_calls == ["a"]
    manager.shuffle_music()
    assert resolver.stream_calls == ["a"]


async def test_an_external_disconnect_neither_advances_nor_resolves(manager, guild, resolver):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    await vc.disconnect()  # discord.py's disconnect stops the player first
    await settle()
    assert not manager.music_on
    assert resolver.stream_calls == ["a", "b"]  # nothing new after the disconnect
    assert len(FakeSource.created) == 1


async def test_the_player_ending_before_the_disconnect_update_does_not_advance(
    manager, guild, resolver, wall
):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b"), song("c")])
    wall[0] += music_mod.STREAM_URL_MAX_AGE_S + 1  # b's prefetched URL is too old to use
    resolver.stream_calls.clear()
    guild.place(guild.me, None)  # the state update has not reached the listener yet
    end_song(vc)
    await settle()
    assert not manager.music_on
    assert resolver.stream_calls == []


# ------------------------------------------------------------- no embeds


async def test_public_lines_are_posted_without_embeds(manager, guild, monkeypatch):
    sent: list[tuple[str, dict[str, Any]]] = []

    class Channel:
        async def send(self, text: str, **kwargs: Any) -> None:
            sent.append((text, kwargs))

    monkeypatch.setattr(voice_mod, "music_channel_id", lambda db: 5)
    manager._bot = SimpleNamespace(db=None, get_channel=lambda _id: Channel())
    await manager._post_to_music("Now playing: https://example.com")
    assert sent == [("Now playing: https://example.com", {"suppress_embeds": True})]


async def test_the_default_announcer_posts_to_the_music_channel_only(manager, monkeypatch):
    asked: list[int] = []
    sent: list[str] = []

    class Channel:
        async def send(self, text: str, **kwargs: Any) -> None:
            sent.append(text)

    def get_channel(channel_id: int):
        asked.append(channel_id)
        return Channel()

    # #panda is 5 and #panda-music is 6: the announcement must go to 6.
    db = SimpleNamespace(get_setting=lambda key: {"commands_channel_id": "5", "music_channel_id": "6"}.get(key))
    manager._bot = SimpleNamespace(db=db, get_channel=get_channel)
    manager._announce = manager._post_to_music
    await manager.announce("hello")
    assert (asked, sent) == ([6], ["hello"])


async def test_a_failed_post_to_the_music_channel_is_logged_not_raised(manager, caplog):
    class Channel:
        async def send(self, text: str, **kwargs: Any) -> None:
            raise forbidden()

    db = SimpleNamespace(get_setting=lambda key: "6" if key == "music_channel_id" else None)
    manager._bot = SimpleNamespace(db=db, get_channel=lambda _id: Channel())
    manager._announce = manager._post_to_music
    await manager.announce("hello")
    assert any("#panda-music" in r.getMessage() for r in caplog.records)
    # An unknown channel is logged too.
    caplog.clear()
    manager._bot = SimpleNamespace(
        db=SimpleNamespace(get_setting=lambda key: None), get_channel=lambda _id: None
    )
    await manager.announce("again")
    assert any("#panda-music is unknown" in r.getMessage() for r in caplog.records)


async def test_an_announcer_that_raises_never_reaches_the_caller(manager, caplog):
    async def broken(text: str) -> None:
        raise RuntimeError("boom")

    manager._announce = broken
    await manager.announce("hello")
    assert any("could not announce" in r.getMessage() for r in caplog.records)


async def test_added_and_skip_lines_suppress_embeds(manager, guild, resolver):
    a = FakeVoiceChannel(guild, 10)
    resolver.lookups["x"] = Lookup([song("a")])
    i = await run_play(manager, user_in(a), "x")
    assert i.followup.sent[0].kwargs["suppress_embeds"] is True
    i = inter(user_in(a))
    await Music.skip.callback(cog(manager), i)
    assert i.response.sent[0].kwargs["suppress_embeds"] is True
