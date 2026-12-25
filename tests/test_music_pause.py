"""Music pause, resume and remove: the stream is torn down on pause and seeked on resume.

Uses the fakes of `test_music`: a fake voice client, a stand-in for ffmpeg that
records its options, a fake clock for timers and a hand-moved wall clock.
"""

from __future__ import annotations

import asyncio
import shlex
from types import SimpleNamespace
from typing import Any

import pytest

from panda import voice as voice_mod
from panda.commands.music import Music
from panda.music import STREAM_URL_MAX_AGE_S, MusicQueue, Track, display_title
from panda.voice import (
    AUTO_LEAVE_S,
    CLIP_WAIT_S,
    MUSIC_ELSEWHERE,
    PAUSED_ELSEWHERE,
    MUSIC_PLAYING,
    PAUSE_EXPIRED,
    PAUSE_LIMIT_S,
    VoiceError,
)
from tests.test_music import (  # noqa: F401  (fixtures and helpers)
    FakeResolver,
    FakeSource,
    clock,
    cog,
    end_song,
    fake_ffmpeg,
    guild,
    inter,
    joiner,
    manager,
    notes,
    resolver,
    song,
    start_music,
    user_in,
    wall,
)
from tests.test_voice import FakeVoiceChannel, arrive, human, settle
from tests.test_voice import db as db  # noqa: F401  (fixture)


def seek_of(source: Any) -> str | None:
    """The `-ss` value in a source's before-options, None when there isn't one."""
    parts = shlex.split(source.kwargs["before_options"])
    return parts[parts.index("-ss") + 1] if "-ss" in parts else None


def said(i: Any) -> list[tuple[str | None, bool | None]]:
    return [(s.content, s.ephemeral) for s in i.response.sent]


async def command(manager, name, channel, *args, user_id=55):
    i = inter(user_in(channel, user_id))
    await getattr(Music, name).callback(cog(manager), i, *args)
    return i


# ------------------------------------------------------------------------ pause


async def test_pause_stops_the_player_without_advancing(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    assert manager.pause_music() == "paused"
    await settle()
    assert vc.calls == ["play", "stop"]
    assert manager.music_paused and manager.music_on
    track, _, waiting = manager.music_snapshot()
    assert (track.video_id, [t.video_id for t in waiting]) == ("a", ["b"])
    assert notes == ["Now playing: Title a (3:20), requested by <@100>"]
    vc.fire_after()  # a second callback from the stopped player
    await settle()
    assert vc.calls == ["play", "stop"]


async def test_pause_with_nothing_playing_or_already_paused(manager, guild):
    assert manager.pause_music() == "nothing"
    await start_music(manager, guild, [song("a")])
    assert manager.pause_music() == "paused"
    assert manager.pause_music() == "already"


async def test_pause_before_the_song_started_keeps_it_from_starting(manager, guild, resolver, notes):
    resolver.stream_gates["a"] = asyncio.Event()
    a, vc, _ = await start_music(manager, guild, [song("a", 200)])
    assert manager.pause_music() == "paused"
    resolver.stream_gates["a"].set()
    await settle()
    assert vc is None or vc.calls == []
    assert notes == []
    assert manager.music_snapshot()[1] == 200.0
    assert manager.resume_music()
    await settle()
    assert guild.voice_client.calls == ["play"]
    assert seek_of(FakeSource.created[-1]) is None


async def test_a_stale_callback_from_before_the_pause_never_advances(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    old_after = vc.pending_after
    manager.pause_music()
    manager.resume_music()
    await settle()
    old_after(None)
    await settle()
    assert manager.music_snapshot()[0].video_id == "a"
    assert vc.calls == ["play", "stop", "play"]


# ----------------------------------------------------------------------- resume


async def test_resume_seeks_to_where_it_paused(manager, guild, wall, notes):
    a, vc, _ = await start_music(manager, guild, [song("a", 200)])
    wall[0] = 40.0
    manager.pause_music()
    wall[0] = 500.0
    assert manager.resume_music()
    await settle()
    assert vc.calls == ["play", "stop", "play"]
    first, second = FakeSource.created
    assert seek_of(first) is None
    assert seek_of(second) == "40.000"
    assert second.url == "https://cdn/a"
    assert notes == ["Now playing: Title a (3:20), requested by <@100>"]
    assert not manager.music_paused
    wall[0] = 560.0
    assert manager.music_snapshot()[1] == pytest.approx(100.0)


async def test_resume_options_keep_the_headers_after_the_seek(manager, guild, wall):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    wall[0] = 12.5
    manager.pause_music()
    manager.resume_music()
    await settle()
    before = shlex.split(FakeSource.created[-1].kwargs["before_options"])
    assert before[-4:] == ["-ss", "12.500", "-headers", "UA: ua\r\n"]


async def test_resume_reuses_the_stream_while_fresh(manager, guild, resolver, wall):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    wall[0] = STREAM_URL_MAX_AGE_S - 10
    manager.pause_music()
    manager.resume_music()
    await settle()
    assert resolver.stream_calls == ["a"]


async def test_resume_resolves_a_stale_stream_again(manager, guild, resolver, wall):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    wall[0] = STREAM_URL_MAX_AGE_S + 10
    manager.pause_music()
    manager.resume_music()
    await settle()
    assert resolver.stream_calls == ["a", "a"]
    assert vc.calls == ["play", "stop", "play"]


async def test_a_prefetched_stream_older_than_the_limit_is_not_reused_by_resume(
    manager, guild, resolver, wall
):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    await settle()
    wall[0] = STREAM_URL_MAX_AGE_S - 1
    end_song(vc)  # b starts from a prefetch made at time 0
    await settle()
    manager.pause_music()
    wall[0] = STREAM_URL_MAX_AGE_S + 5
    manager.resume_music()
    await settle()
    assert resolver.stream_calls == ["a", "b", "b"]


async def test_resume_when_not_paused(manager, guild):
    assert not manager.resume_music()
    await start_music(manager, guild, [song("a")])
    assert not manager.resume_music()


async def test_resume_waits_for_a_clip_instead_of_cutting_it_off(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    await manager.play(a, 1)
    assert vc.playing and vc.calls == ["play", "stop", "play"]
    manager.resume_music()
    await clock.advance(1.0)
    assert vc.calls == ["play", "stop", "play"]  # no stop, no second player yet
    vc.playing = False  # the clip ends
    await clock.advance(voice_mod.RECOVER_POLL_S)
    assert vc.calls == ["play", "stop", "play", "play"]
    assert len(FakeSource.created) == 2


async def test_resume_stops_waiting_for_a_clip_that_never_ends(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    await manager.play(a, 1)
    manager.resume_music()
    await clock.advance(CLIP_WAIT_S + 1)
    assert vc.calls[-2:] == ["stop", "play"]


async def test_skipping_during_the_clip_wait_wins(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager.pause_music()
    await manager.play(a, 1)
    manager.resume_music()
    await clock.advance(0.5)
    manager.skip_music()
    vc.playing = False
    await clock.advance(1.0)
    assert [s.url for s in FakeSource.created] == ["https://cdn/a", "https://cdn/b"]


async def test_a_clip_is_refused_the_moment_resume_is_called(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    manager.resume_music()
    with pytest.raises(VoiceError) as err:
        await manager.play(a, 1)
    assert err.value.message == MUSIC_PLAYING


# ----------------------------------------------------- the rest of the queue ops


async def test_skip_while_paused_starts_the_next_song(manager, guild, notes, wall):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager.pause_music()
    track = manager.skip_music()
    await settle()
    assert track.video_id == "a"
    assert not manager.music_paused
    assert manager.music_snapshot()[0].video_id == "b"
    assert vc.calls == ["play", "stop", "play"]
    assert seek_of(FakeSource.created[-1]) is None
    assert notes[-1].startswith("Now playing: Title b")


async def test_skip_while_paused_with_nothing_next_ends_the_music(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    manager.skip_music()
    await settle()
    assert not manager.music_on and not manager.music_paused
    await clock.advance(PAUSE_LIMIT_S + 1)
    assert manager.channel is a  # Panda stays, and no stale timer did anything


async def test_skip_while_paused_leaves_a_clip_playing_alone(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    await manager.play(a, 1)
    stops = vc.calls.count("stop")
    manager.skip_music()
    assert vc.calls.count("stop") == stops


async def test_play_while_paused_queues_and_stays_paused(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    assert await manager.play_music(a, [song("b")]) == 1
    await settle()
    assert manager.music_paused
    assert vc.calls == ["play", "stop"]
    assert [t.video_id for t in manager.music_snapshot()[2]] == ["b"]


async def test_stop_while_paused_clears_everything(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager.pause_music()
    assert manager.stop_music()
    assert not manager.music_on and not manager.music_paused
    assert manager.music_snapshot() is None
    await clock.advance(PAUSE_LIMIT_S + 1)


async def test_the_song_after_a_resumed_one_plays_normally(manager, guild, wall):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    wall[0] = 30.0
    manager.pause_music()
    manager.resume_music()
    await settle()
    end_song(vc)
    await settle()
    assert manager.music_snapshot()[0].video_id == "b"
    assert seek_of(FakeSource.created[-1]) is None


# ---------------------------------------------------------- clips and entrances


async def test_a_clip_in_pandas_channel_plays_while_paused(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    await manager.play(a, 1)
    assert vc.calls == ["play", "stop", "play"]
    assert manager.music_paused


async def test_a_clip_from_another_channel_is_refused_while_paused(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    b = FakeVoiceChannel(guild, 20)
    with pytest.raises(VoiceError) as err:
        await manager.play(b, 1)
    assert err.value.message == PAUSED_ELSEWHERE.format(channel="<#10>")
    assert manager.channel is a and b.log == []
    assert vc.calls == ["play", "stop"]


async def test_a_clip_waiting_on_the_lock_is_checked_again_for_the_pause(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    b = FakeVoiceChannel(guild, 20)
    async with manager._lock:
        click = asyncio.create_task(manager.play(a, 1))
        await settle()
        manager.resume_music()
    await settle()
    with pytest.raises(VoiceError) as err:
        click.result()
    assert err.value.message == MUSIC_PLAYING
    assert b.log == []


async def test_an_entrance_in_pandas_channel_plays_while_paused(manager, guild, db):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    await arrive(manager, joiner(guild, db), a)
    assert vc.calls == ["play", "stop", "play"]


async def test_an_entrance_from_another_channel_is_refused_while_paused(manager, guild, db):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    guild.place(guild.members[100], None)  # Panda is alone, so it would normally move
    b = FakeVoiceChannel(guild, 20)
    await arrive(manager, joiner(guild, db), b)
    assert manager.channel is a and b.log == []
    assert vc.calls == ["play", "stop"]


async def test_music_play_from_another_channel_is_refused_while_paused(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    b = FakeVoiceChannel(guild, 20)
    with pytest.raises(VoiceError) as err:
        await manager.play_music(b, [song("b")])
    assert err.value.message == MUSIC_ELSEWHERE.format(channel="<#10>")
    assert manager.music_channel is a
    assert [t.video_id for t in manager.music_snapshot()[2]] == []


# ------------------------------------------------------------------ the 30 minutes


async def test_a_forgotten_pause_stops_the_music_with_a_line(manager, guild, clock, notes):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager.pause_music()
    await clock.advance(PAUSE_LIMIT_S - 1)
    assert manager.music_on and notes[-1:] != [PAUSE_EXPIRED]
    await clock.advance(2)
    assert notes[-1] == "The music was paused for 30 minutes, so I stopped it."
    assert not manager.music_on and manager.music_snapshot() is None
    assert manager.channel is a
    assert vc.calls == ["play", "stop"]


async def test_a_resume_cancels_the_pause_timer(manager, guild, clock, notes):
    a, vc, _ = await start_music(manager, guild, [song("a", 3600)])
    manager.pause_music()
    await clock.advance(600)
    manager.resume_music()
    await clock.advance(PAUSE_LIMIT_S)
    assert manager.music_on and PAUSE_EXPIRED not in notes


async def test_a_second_pause_gets_a_full_new_timer(manager, guild, clock, notes):
    a, vc, _ = await start_music(manager, guild, [song("a", 3600)])
    manager.pause_music()
    await clock.advance(PAUSE_LIMIT_S - 60)
    manager.resume_music()
    await settle()
    manager.pause_music()
    await clock.advance(PAUSE_LIMIT_S - 60)
    assert manager.music_on
    await clock.advance(61)
    assert notes[-1] == PAUSE_EXPIRED


async def test_a_skip_cancels_the_pause_timer(manager, guild, clock, notes):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b", 7200)])
    manager.pause_music()
    manager.skip_music()
    await clock.advance(PAUSE_LIMIT_S + 1)
    assert manager.music_on and PAUSE_EXPIRED not in notes


async def test_a_stop_cancels_the_pause_timer(manager, guild, clock, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    timer = manager._pause_task
    manager.stop_music()
    await settle()
    assert timer.cancelled() and manager._pause_task is None
    await clock.advance(PAUSE_LIMIT_S + 1)
    assert PAUSE_EXPIRED not in notes


async def test_leaving_cancels_the_pause_timer(manager, guild, clock, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    timer = manager._pause_task
    await manager.leave()
    await settle()
    assert timer.cancelled()
    await clock.advance(PAUSE_LIMIT_S + 1)
    assert PAUSE_EXPIRED not in notes


async def test_a_timer_that_fires_after_new_music_started_does_nothing(manager, guild, clock, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    manager.stop_music()
    await manager.play_music(a, [song("b", 7200)])
    await settle()
    await clock.advance(PAUSE_LIMIT_S + 1)
    assert manager.music_on and PAUSE_EXPIRED not in notes


async def test_close_cancels_the_pause_timer(manager, guild, clock, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    timer = manager._pause_task
    await manager.close()
    assert timer.cancelled()
    await clock.advance(PAUSE_LIMIT_S + 1)
    assert notes == ["Now playing: Title a (3:20), requested by <@100>"]


async def test_an_empty_channel_still_empties_the_music_while_paused(manager, guild, clock):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    timer = manager._pause_task
    guild.place(guild.members[100], None)
    await manager.on_voice_state_update(guild.members[100], SimpleNamespace(channel=a), SimpleNamespace(channel=None))
    await clock.advance(AUTO_LEAVE_S + 1)
    assert manager.channel is None and not manager.music_on
    assert timer.cancelled()


async def test_a_failed_announcement_of_the_expiry_is_only_logged(manager, guild, clock, caplog):
    async def broken(text: str) -> None:
        raise RuntimeError("no")

    manager._announce = broken
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    await clock.advance(PAUSE_LIMIT_S + 1)
    assert not manager.music_on


# ----------------------------------------------------------------------- remove


async def test_remove_takes_a_waiting_song_out(manager, guild, resolver):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b"), song("c"), song("d")])
    assert manager.remove_music(2).video_id == "c"
    assert [t.video_id for t in manager.music_snapshot()[2]] == ["b", "d"]
    assert manager.music_snapshot()[0].video_id == "a"


@pytest.mark.parametrize("number", [0, -1, 3, 99])
async def test_remove_with_a_number_outside_the_queue(manager, guild, number):
    await start_music(manager, guild, [song("a"), song("b"), song("c")])
    assert manager.remove_music(number) is None
    assert [t.video_id for t in manager.music_snapshot()[2]] == ["b", "c"]


async def test_the_current_song_cannot_be_removed(manager, guild):
    await start_music(manager, guild, [song("a"), song("b")])
    assert manager.remove_music(0) is None
    assert manager.music_snapshot()[0].video_id == "a"


async def test_removing_the_next_song_prefetches_the_new_next(manager, guild, resolver):
    await start_music(manager, guild, [song("a"), song("b"), song("c")])
    await settle()
    assert resolver.stream_calls == ["a", "b"]
    manager.remove_music(1)
    await settle()
    assert resolver.stream_calls == ["a", "b", "c"]


async def test_removing_the_last_waiting_song_drops_the_prefetch(manager, guild, resolver):
    resolver.stream_gates["b"] = asyncio.Event()
    await start_music(manager, guild, [song("a"), song("b")])
    prefetch = manager._prefetch.task
    manager.remove_music(1)
    await settle()
    assert prefetch.cancelled() and manager._prefetch is None


async def test_remove_while_paused(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager.pause_music()
    assert manager.remove_music(1).video_id == "b"
    assert manager.music_paused


def test_queue_remove():
    q = MusicQueue()
    q.add([song("a"), song("b"), song("c")])
    assert q.remove(1) == song("b")
    assert [t.video_id for t in q.waiting] == ["c"]
    assert q.remove(2) is None and q.remove(0) is None


def test_queue_pause_state_resets_on_advance_and_clear():
    q = MusicQueue()
    q.add([song("a"), song("b")])
    q.paused, q.position_s = True, 12.0
    q.advance()
    assert (q.paused, q.position_s) == (False, 0.0)
    q.paused, q.position_s = True, 12.0
    q.clear()
    assert (q.paused, q.position_s) == (False, 0.0)


# -------------------------------------------------------------------- the commands


async def test_pause_command(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    i = await command(manager, "pause", a)
    assert said(i) == [("<@55> paused the music.", False)]
    assert manager.music_paused


async def test_pause_command_refusals(manager, guild):
    i = await command(manager, "pause", None)
    assert said(i) == [("Nothing is playing.", True)]
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    i = await command(manager, "pause", a)
    assert said(i) == [("The music is already paused.", True)]


async def test_resume_command(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    i = await command(manager, "resume", a)
    assert said(i) == [("<@55> resumed the music.", False)]
    assert not manager.music_paused


async def test_resume_command_refusals(manager, guild):
    i = await command(manager, "resume", None)
    assert said(i) == [("The music isn't paused.", True)]
    a, vc, _ = await start_music(manager, guild, [song("a")])
    i = await command(manager, "resume", a)
    assert said(i) == [("The music isn't paused.", True)]


async def test_pause_and_resume_work_from_any_channel(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    elsewhere = FakeVoiceChannel(guild, 20)
    assert said(await command(manager, "pause", elsewhere)) == [("<@55> paused the music.", False)]
    assert said(await command(manager, "resume", None)) == [("<@55> resumed the music.", False)]


async def test_remove_command(manager, guild):
    a, vc, _ = await start_music(
        manager, guild, [song("a"), Track("b", "Big *Song*", 60, 100), song("c")]
    )
    i = await command(manager, "remove", a, 1)
    assert said(i) == [("<@55> removed Big \\*Song\\* from the queue.", False)]
    assert i.response.sent[0].kwargs["suppress_embeds"] is True
    assert [t.video_id for t in manager.music_snapshot()[2]] == ["c"]


async def test_remove_command_cuts_long_titles_like_the_other_lines(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), Track("b", "x" * 100, 60, 100)])
    i = await command(manager, "remove", a, 1)
    assert said(i) == [(f"<@55> removed {display_title('x' * 100)} from the queue.", False)]


async def test_remove_command_refusals(manager, guild):
    i = await command(manager, "remove", None, 1)
    assert said(i) == [("Nothing is playing.", True)]
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    for number in (0, 2, -3):
        i = await command(manager, "remove", a, number)
        assert said(i) == [(f"There's no song {number} in the queue.", True)]
    assert [t.video_id for t in manager.music_snapshot()[2]] == ["b"]


async def test_queue_command_while_paused_freezes_the_time_left(manager, guild, wall):
    a, vc, _ = await start_music(
        manager, guild, [Track("a", "One", 200, 100), Track("b", "Two", 60, 101)]
    )
    wall[0] = 20.0
    manager.pause_music()
    texts = []
    for now in (20.0, 500.0):
        wall[0] = now
        texts.append(said(await command(manager, "queue", a))[0][0])
    assert texts[0] == texts[1] == (
        "Paused: One (3:00 left), requested by <@100>\n1. Two (1:00) · <@101>"
    )
    manager.resume_music()
    await settle()
    wall[0] = 560.0
    assert said(await command(manager, "queue", a))[0][0].startswith(
        "Now playing: One (2:00 left)"
    )


async def test_help_lists_the_new_commands(manager):
    from panda.commands.meta import split_listing

    names = {c.name: c.description for c in Music.music.commands}
    assert names["pause"] and names["resume"] and names["remove"]
    public, _ = split_listing([Music.music])
    assert {"music pause", "music resume", "music remove"} <= {c.qualified_name for c in public}


# ------------------------------------------------- guards that overlap with others


async def test_resume_and_skip_cancel_the_timer_task_itself(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager.pause_music()
    timer = manager._pause_task
    manager.resume_music()
    await settle()
    assert timer.cancelled() and manager._pause_task is None
    manager.pause_music()
    timer = manager._pause_task
    manager.skip_music()
    await settle()
    assert timer.cancelled() and manager._pause_task is None


async def test_a_detached_timer_does_nothing_when_it_fires(manager, guild, clock, notes):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    manager.pause_music()
    manager._pause_task = None
    await clock.advance(PAUSE_LIMIT_S + 1)
    assert manager.music_on and PAUSE_EXPIRED not in notes


async def test_a_resumed_stream_keeps_its_original_age(manager, guild, resolver, wall):
    a, vc, _ = await start_music(manager, guild, [song("a")])
    wall[0] = 3000.0
    manager.pause_music()
    wall[0] = 3500.0
    manager.resume_music()
    await settle()
    assert resolver.stream_calls == ["a"]
    manager.pause_music()
    wall[0] = STREAM_URL_MAX_AGE_S + 100
    manager.resume_music()
    await settle()
    assert resolver.stream_calls == ["a", "a"]


# ------------------------------------------------------------ review follow-ups


async def test_play_while_paused_does_not_cost_the_paused_song_its_stream(
    manager, guild, resolver, wall
):
    a, vc, _ = await start_music(manager, guild, [song("a", 200)])
    wall[0] = 30.0
    manager.pause_music()
    await manager.play_music(a, [song("c")], stream=voice_mod.Stream("https://cdn/c", {}))
    manager.resume_music()
    await settle()
    assert resolver.stream_calls.count("a") == 1  # only the first start; "c" is the prefetch
    assert FakeSource.created[-1].url == "https://cdn/a"
    assert seek_of(FakeSource.created[-1]) == "30.000"


async def test_play_while_paused_with_a_failing_resolver_still_resumes(
    manager, guild, resolver, wall, notes
):
    a, vc, _ = await start_music(manager, guild, [song("a", 200)])
    manager.pause_music()
    await manager.play_music(a, [song("c")], stream=voice_mod.Stream("https://cdn/c", {}))
    resolver.streams["a"] = RuntimeError("gone")
    manager.resume_music()
    await settle()
    assert FakeSource.created[-1].url == "https://cdn/a"
    assert manager.music_snapshot()[0].video_id == "a"
    assert not any("Couldn't play" in n for n in notes)


async def test_pausing_before_the_first_start_posts_now_playing_on_resume(
    manager, guild, resolver, notes
):
    resolver.stream_gates["a"] = asyncio.Event()
    await start_music(manager, guild, [song("a", 200)])
    manager.pause_music()
    resolver.stream_gates["a"].set()
    await settle()
    assert notes == []
    manager.resume_music()
    await settle()
    assert notes == ["Now playing: Title a (3:20), requested by <@100>"]
    manager.pause_music()
    manager.resume_music()
    await settle()
    assert len(notes) == 1


async def test_the_next_song_posts_its_own_now_playing_after_a_resume(manager, guild, notes):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager.pause_music()
    manager.resume_music()
    await settle()
    end_song(vc)
    await settle()
    assert notes == [
        "Now playing: Title a (3:20), requested by <@100>",
        "Now playing: Title b (3:20), requested by <@100>",
    ]


async def test_a_resumed_song_failing_at_once_counts_as_a_failure(manager, guild, wall, notes):
    a, vc, _ = await start_music(manager, guild, [song("a", 300), song("b")])
    wall[0] = 120.0
    manager.pause_music()
    manager.resume_music()
    await settle()
    wall[0] = 121.0
    vc.fire_after(RuntimeError("ffmpeg died"))
    await settle()
    assert "Couldn't play Title a, skipping." in notes
    assert manager._failures == 1


async def test_skipping_a_resumed_song_at_once_does_not_reset_the_failures(manager, guild, wall):
    a, vc, _ = await start_music(manager, guild, [song("a", 300), song("b")])
    manager._failures = 1
    wall[0] = 120.0
    manager.pause_music()
    manager.resume_music()
    await settle()
    wall[0] = 121.0
    manager.skip_music()
    assert manager._failures == 1


async def test_rapid_pause_resume_cycles_leave_one_song_playing(manager, guild, resolver):
    a, vc, _ = await start_music(manager, guild, [song("a", 200)])
    resolver.stream_gates["a"] = asyncio.Event()
    wall_calls = len(resolver.stream_calls)
    manager.pause_music()
    manager._stream_in_use = None  # force a resolve, so a task can be in flight
    manager.resume_music()
    first = manager._music_task
    await settle()
    manager.pause_music()
    manager.resume_music()
    await settle()
    assert first.cancelled() or first.done()
    assert manager._music_task is not first
    resolver.stream_gates["a"].set()
    await settle()
    assert len(resolver.stream_calls) - wall_calls == 2
    assert vc.calls.count("play") == 2  # the original and exactly one resumed player
    assert vc.playing


async def test_a_click_while_paused_and_disconnected_resets_the_music_and_plays(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager.pause_music()
    guild.voice_client = None  # the voice state reset has not landed yet
    other = FakeVoiceChannel(guild, 20)
    manager._check_music_allows(other)
    assert not manager.music_on and not manager.music_paused
    assert manager.music_snapshot() is None


async def test_a_song_advance_forgets_the_old_songs_kept_stream(manager, guild):
    a, vc, _ = await start_music(manager, guild, [song("a"), song("b")])
    manager._kept = ("zzz", voice_mod.Stream("https://cdn/zzz", {}), 0.0)
    end_song(vc)
    await asyncio.sleep(0)  # the advance has run, the next song's task has not
    assert manager._kept is None


def test_the_paused_elsewhere_line_is_word_for_word() -> None:
    assert PAUSED_ELSEWHERE.format(channel="<#10>") == (
        "The music is paused in <#10>. Join it to use the soundboard."
    )
