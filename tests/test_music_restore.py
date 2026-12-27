"""The music queue survives a restart.

Uses the fakes of `test_music` and `test_voice`. A "restart" is a second
`VoiceManager` on a fresh fake guild that shares the first one's settings.
`wall` drives both the monotonic clock and the wall clock.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest

from panda import musicsave
from panda import voice as voice_mod
from panda.music import Track
from panda.musicsave import MUSIC_QUEUE_KEY, SavedQueue
from panda.voice import (
    AUTO_LEAVE_S,
    COULDNT_PLAY,
    GIVE_UP,
    LEAVE_MUSIC,
    MUSIC_PLAYING,
    PAUSE_EXPIRED,
    PAUSE_LIMIT_S,
    RESTORE_PROVEN_S,
    RESTORE_RETRY_S,
    SAVE_EVERY_S,
    VoiceError,
    VoiceManager,
)
from tests.test_music import (  # noqa: F401  (fixtures and helpers)
    FakeSource,
    FakeResolver,
    clock,
    end_song,
    fake_ffmpeg,
    notes,
    resolver,
    song,
    start_music,
    wall,
)
from tests.test_music_pause import seek_of
from tests.test_voice import (
    FakeClock,
    FakeGuild,
    FakeMember,
    FakePackets,
    FakeVoiceChannel,
    human,
    settle,
    update,
)

NOW = 100_000.0
CHANNEL = 10


class Guild(FakeGuild):
    """FakeGuild that also takes the raw voice state change a stale session needs."""

    def __init__(self, clock: FakeClock) -> None:
        super().__init__(clock)
        self.voice_changes: list[Any] = []

    async def change_voice_state(self, *, channel: Any) -> None:
        self.voice_changes.append(channel)
        self.place(self.me, channel)


@pytest.fixture
def guild(clock: FakeClock) -> Guild:
    return Guild(clock)


@pytest.fixture(autouse=True)
def start_the_wall(wall):
    wall[0] = NOW


@pytest.fixture
def make(clock, resolver, notes, wall):
    def build(guild: FakeGuild) -> VoiceManager:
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
            wall=lambda: wall[0],
        )

    return build


@pytest.fixture
def manager(make, guild) -> VoiceManager:
    return make(guild)


def room(guild: FakeGuild, channel_id: int = CHANNEL, *, listener: bool = True) -> FakeVoiceChannel:
    channel = FakeVoiceChannel(guild, channel_id)
    guild.bot.channels[channel_id] = channel
    if listener:
        human(guild, 100 + channel_id, channel)
    return channel


def stored(guild: FakeGuild) -> SavedQueue | None:
    return musicsave.load(guild.bot.db)


def seed(guild: FakeGuild, **changes: Any) -> SavedQueue:
    values: dict[str, Any] = dict(
        channel_id=CHANNEL,
        current=song("a", 200),
        position_s=40.0,
        waiting=(song("b", requester=101), song("c")),
        paused_at=None,
        announced=True,
        saved_at=NOW,
        attempts=0,
    )
    saved = SavedQueue(**(values | changes))
    musicsave.store(guild.bot.db, saved)
    return saved


async def boot(manager: VoiceManager) -> None:
    manager.load_stored()
    manager.start_restore()
    await settle()


def ids(manager: VoiceManager) -> list[str]:
    snapshot = manager.music_snapshot()
    if snapshot is None:
        return []
    return [snapshot[0].video_id, *(t.video_id for t in snapshot[2])]


# ---------------------------------------------------------------------- storing


async def test_every_change_is_stored(manager, guild, wall):
    a = room(guild)
    await start_music(manager, guild, [song("a"), song("b", requester=101)], channel=a)
    saved = stored(guild)
    assert saved == SavedQueue(
        CHANNEL, song("a"), 0.0, (song("b", requester=101),), None, True, NOW, 0
    )
    await manager.play_music(a, [song("c"), song("d")])
    assert [t.video_id for t in stored(guild).waiting] == ["b", "c", "d"]
    manager.shuffle_music()
    assert [t.video_id for t in stored(guild).waiting] == ["d", "c", "b"]
    manager.remove_music(1)
    assert [t.video_id for t in stored(guild).waiting] == ["c", "b"]
    wall[0] += 5
    manager.pause_music()
    assert (stored(guild).position_s, stored(guild).paused_at) == (5.0, NOW + 5)
    manager.resume_music()
    assert stored(guild).paused_at is None
    assert stored(guild).position_s == 5.0
    await settle()
    manager.skip_music()
    assert stored(guild).current.video_id == "c"
    assert stored(guild).position_s == 0.0


async def test_the_position_is_stored_while_playing(manager, guild, clock, wall):
    await start_music(manager, guild, [song("a")], channel=room(guild))
    for n in (1, 2):
        wall[0] = NOW + n * SAVE_EVERY_S
        await clock.advance(SAVE_EVERY_S)
        assert stored(guild).position_s == n * SAVE_EVERY_S
        assert stored(guild).saved_at == wall[0]


async def test_position_after_several_pauses(manager, guild, clock, wall):
    await start_music(manager, guild, [song("a")], channel=room(guild))
    for play, pause in ((20, 300), (15, 60), (7, 5)):
        wall[0] += play
        manager.pause_music()
        wall[0] += pause
        manager.resume_music()
        await settle()
    wall[0] += 3
    manager.hold_queue()
    assert stored(guild).position_s == 45.0


async def test_a_drag_to_another_channel_is_stored(manager, guild):
    await start_music(manager, guild, [song("a")], channel=room(guild))
    b = room(guild, 20)
    guild.place(guild.me, b)
    guild.voice_client.channel = b
    await update(manager, guild.me)
    assert stored(guild).channel_id == 20


# --------------------------------------------------------- normal ends clear it


async def stop(m, g, c):
    m.stop_music()


async def queue_ends(m, g, c):
    end_song(g.voice_client)


async def last_skip(m, g, c):
    m.skip_music()


async def remove_and_end(m, g, c):
    end_song(g.voice_client)


async def leave(m, g, c):
    await m.leave()


async def leave_command(m, g, c):
    await m.leave_from(g.bot.channels[CHANNEL])


async def empty_channel(m, g, c):
    listener = g.bot.channels[CHANNEL].members[0]
    g.place(listener, None)
    await update(m, listener)
    await c.advance(AUTO_LEAVE_S)


async def pause_limit(m, g, c):
    m.pause_music()
    await c.advance(PAUSE_LIMIT_S)


async def disconnected_by_someone(m, g, c):
    g.place(g.me, None)
    await update(m, g.me)


async def player_stops_after_a_disconnect(m, g, c):
    g.place(g.me, None)
    end_song(g.voice_client)


async def summoned_elsewhere(m, g, c):
    await m.summon(room(g, 20))


async def stale_click(m, g, c):
    m.pause_music()
    g.place(g.me, None)
    await m.play(g.bot.channels[CHANNEL], 1)


@pytest.mark.parametrize(
    "end",
    [
        stop,
        queue_ends,
        last_skip,
        leave,
        leave_command,
        empty_channel,
        pause_limit,
        disconnected_by_someone,
        player_stops_after_a_disconnect,
        summoned_elsewhere,
        stale_click,
    ],
)
async def test_every_way_music_ends_clears_the_store(manager, guild, clock, end):
    await start_music(manager, guild, [song("a")], channel=room(guild))
    assert stored(guild) is not None
    await end(manager, guild, clock)
    await settle()
    assert MUSIC_QUEUE_KEY not in guild.bot.settings


async def test_giving_up_clears_the_store(manager, guild, resolver, notes):
    for vid in "abc":
        resolver.streams[vid] = RuntimeError("no")
    await start_music(manager, guild, [song("a"), song("b"), song("c")], channel=room(guild))
    assert notes[-1] == GIVE_UP
    assert MUSIC_QUEUE_KEY not in guild.bot.settings


async def test_a_song_lost_before_it_started_clears_the_store(manager, guild, resolver):
    resolver.stream_gates["a"] = asyncio.Event()
    await start_music(manager, guild, [song("a")], channel=room(guild))
    guild.voice_client.connected = False
    guild.voice_client = None
    resolver.stream_gates["a"].set()
    await settle()
    assert MUSIC_QUEUE_KEY not in guild.bot.settings


# --------------------------------------------------------- stopping keeps it


@pytest.mark.parametrize("paused", [False, True])
async def test_close_keeps_the_store(manager, guild, wall, paused):
    await start_music(manager, guild, [song("a"), song("b")], channel=room(guild))
    wall[0] += 33
    if paused:
        manager.pause_music()
    await manager.close()
    assert stored(guild).position_s == 33.0
    assert [t.video_id for t in stored(guild).waiting] == ["b"]
    assert (stored(guild).paused_at is not None) is paused
    assert guild.voice_client is None


async def test_ffmpeg_dying_with_the_service_does_not_move_the_queue(manager, guild, wall, notes):
    await start_music(manager, guild, [song("a"), song("b")], channel=room(guild))
    wall[0] += 50
    manager.hold_queue()
    end_song(guild.voice_client)
    await settle()
    assert stored(guild).current.video_id == "a"
    assert len(notes) == 1


async def test_nothing_is_written_after_the_hold(manager, guild):
    await start_music(manager, guild, [song("a")], channel=room(guild))
    manager.hold_queue()
    await manager.leave()
    assert stored(guild).current.video_id == "a"


async def test_close_with_music_off_stores_nothing(manager, guild):
    await manager.close()
    assert MUSIC_QUEUE_KEY not in guild.bot.settings


async def test_a_crash_leaves_the_last_store_to_restore(make, clock, wall, notes):
    first_guild = Guild(clock)
    first = make(first_guild)
    await start_music(first, first_guild, [song("a"), song("b")], channel=room(first_guild))
    wall[0] += 25
    await clock.advance(20)

    second_guild = Guild(clock)
    second_guild.bot.settings.update(first_guild.bot.settings)
    a = room(second_guild)
    wall[0] += 60
    second = make(second_guild)
    await boot(second)
    assert second.channel is a
    assert seek_of(FakeSource.created[-1]) == "25.000"
    assert ids(second) == ["a", "b"]
    assert len(notes) == 1  # not announced again


# ---------------------------------------------------------------------- restore


async def test_restore_while_playing(manager, guild, resolver, notes):
    a = room(guild)
    seed(guild)
    await boot(manager)
    assert manager.channel is a
    assert not manager.music_paused
    assert ids(manager) == ["a", "b", "c"]
    assert [t.requester_id for t in manager.music_snapshot()[2]] == [101, 100]
    assert resolver.stream_calls[0] == "a"
    assert seek_of(FakeSource.created[-1]) == "40.000"
    assert notes == []
    with pytest.raises(VoiceError) as info:
        await manager.play(a, 1)
    assert info.value.message == MUSIC_PLAYING
    end_song(guild.voice_client)
    await settle()
    assert notes == ["Now playing: Title b (3:20), requested by <@101>"]


async def test_a_song_never_announced_is_announced(manager, guild, notes):
    room(guild)
    seed(guild, announced=False, position_s=0.0)
    await boot(manager)
    assert notes == ["Now playing: Title a (3:20), requested by <@100>"]


async def test_restore_while_paused(manager, guild, clock, resolver, notes, wall):
    a = room(guild)
    seed(guild, paused_at=NOW - 600, saved_at=NOW - 600)
    await boot(manager)
    assert manager.channel is a and manager.music_paused
    assert resolver.stream_calls == []
    assert FakeSource.created == []
    assert stored(guild).paused_at == NOW - 600
    await clock.advance(PAUSE_LIMIT_S - 601)
    assert manager.music_on
    await clock.advance(1)
    assert not manager.music_on
    assert notes == [PAUSE_EXPIRED]
    assert MUSIC_QUEUE_KEY not in guild.bot.settings


async def test_a_restored_pause_resumes_at_the_same_spot(manager, guild, notes):
    room(guild)
    seed(guild, paused_at=NOW - 60, position_s=198.0, waiting=())
    await boot(manager)
    assert manager.music_snapshot()[1] == 2.0
    assert manager.resume_music()
    await settle()
    assert seek_of(FakeSource.created[-1]) == "198.000"
    assert notes == []


@pytest.mark.parametrize(("minutes", "back"), [(29, True), (31, False)])
async def test_the_age_limit(manager, guild, minutes, back):
    a = room(guild)
    seed(guild, saved_at=NOW - minutes * 60)
    await boot(manager)
    assert manager.music_on is back
    assert a.log == (["connect"] if back else [])
    assert (stored(guild) is not None) is back


async def test_a_clock_that_has_not_synced_restores_nothing(manager, guild):
    a = room(guild)
    seed(guild, saved_at=NOW + 3600)
    await boot(manager)
    assert a.log == [] and stored(guild) is None


async def test_an_expired_pause_is_not_restored(manager, guild, notes):
    a = room(guild)
    seed(guild, paused_at=NOW - 31 * 60, saved_at=NOW - 60)
    await boot(manager)
    assert a.log == [] and stored(guild) is None and notes == []


@pytest.mark.parametrize("who", ["nobody", "bots"])
async def test_an_empty_channel_is_not_joined(manager, guild, who):
    a = room(guild, listener=False)
    if who == "bots":
        guild.place(FakeMember(900, bot=True), a)
    seed(guild)
    await boot(manager)
    assert a.log == [] and not manager.music_on
    assert MUSIC_QUEUE_KEY not in guild.bot.settings


async def test_deafened_listeners_count_like_the_empty_channel_rule(manager, guild):
    a = room(guild)
    a.members[0].voice.self_deaf = True
    seed(guild)
    await boot(manager)
    assert manager.channel is a and manager.music_on


async def test_a_deleted_channel(manager, guild):
    seed(guild)
    await boot(manager)
    assert guild.voice_client is None and stored(guild) is None


@pytest.mark.parametrize(("position", "playing"), [(196.0, "b"), (190.0, "a")])
async def test_a_song_all_but_over_goes_to_the_next(manager, guild, notes, position, playing):
    room(guild)
    seed(guild, position_s=position)
    await boot(manager)
    assert ids(manager)[0] == playing
    assert bool(notes) is (playing == "b")


async def test_an_all_but_finished_last_song_is_not_worth_joining(manager, guild):
    a = room(guild)
    seed(guild, position_s=196.0, waiting=())
    await boot(manager)
    assert a.log == [] and stored(guild) is None


async def test_a_failed_lookup_goes_to_the_next_song(manager, guild, resolver, notes):
    room(guild)
    resolver.streams["a"] = RuntimeError("gone")
    seed(guild)
    await boot(manager)
    assert ids(manager) == ["b", "c"]
    assert notes == [
        COULDNT_PLAY.format(title="Title a"),
        "Now playing: Title b (3:20), requested by <@101>",
    ]


async def test_a_stale_session_is_left_before_connecting(manager, guild):
    a = room(guild)
    guild.place(guild.me, a)
    seed(guild)
    await boot(manager)
    assert guild.voice_changes == [None]
    assert a.log == ["connect"] and manager.music_on


async def test_the_connect_waits_for_discord_to_confirm_the_stale_leave(manager, guild, clock):
    a = room(guild)
    guild.place(guild.me, a)

    async def unconfirmed(*, channel: Any) -> None:
        guild.voice_changes.append(channel)

    guild.change_voice_state = unconfirmed
    seed(guild)
    await boot(manager)
    await clock.advance(1)
    assert a.log == []
    guild.place(guild.me, None)
    await clock.advance(1)
    assert a.log == ["connect"]


async def test_nothing_is_restored_unless_loaded(manager, guild):
    a = room(guild)
    seed(guild)
    manager.start_restore()
    await settle()
    assert a.log == [] and stored(guild) is not None


@pytest.mark.parametrize(
    "text",
    [
        "",
        "{",
        "null",
        "[]",
        "{}",
        '{"channel_id": "10"}',
        "[" * 100_000,
    ],
)
async def test_a_corrupted_value_is_dropped(manager, guild, text):
    a = room(guild)
    guild.bot.settings[MUSIC_QUEUE_KEY] = text
    await boot(manager)
    assert a.log == [] and MUSIC_QUEUE_KEY not in guild.bot.settings


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("position_s", "40"),
        ("position_s", float("nan")),
        ("saved_at", None),
        ("attempts", "0"),
        ("channel_id", 10.5),
        ("current", {"video_id": "a", "title": "t", "duration_s": "9", "requester_id": 1}),
        ("waiting", [None]),
    ],
)
async def test_a_wrong_field_is_dropped(manager, guild, field, value):
    seed(guild)
    data = json.loads(guild.bot.settings[MUSIC_QUEUE_KEY])
    data[field] = value
    guild.bot.settings[MUSIC_QUEUE_KEY] = json.dumps(data)
    manager.load_stored()
    assert MUSIC_QUEUE_KEY not in guild.bot.settings


# ------------------------------------------------------------- crash-loop guard


async def test_a_failing_restore_is_tried_twice_then_dropped(manager, guild, clock):
    a = room(guild)
    a.connect_error = TimeoutError()
    seed(guild)
    await boot(manager)
    assert stored(guild).attempts == 1
    assert stored(guild).saved_at == NOW  # an attempt doesn't make it any younger
    await clock.advance(RESTORE_RETRY_S)
    assert a.log == ["connect", "connect"]
    assert stored(guild) is None
    await clock.advance(RESTORE_RETRY_S * 3)
    assert a.log == ["connect", "connect"]


async def test_the_second_try_can_succeed(manager, guild, clock):
    a = room(guild)
    a.connect_error = TimeoutError()
    seed(guild)
    await boot(manager)
    a.connect_error = None
    await clock.advance(RESTORE_RETRY_S)
    assert manager.music_on and stored(guild).attempts == 2


async def test_a_crash_during_the_attempt_is_counted(make, clock):
    for expected in (1, 2):
        guild = Guild(clock)
        a = room(guild)
        a.connect_gate = asyncio.Event()  # the process dies while connecting
        if expected == 1:
            seed(guild)
        else:
            guild.bot.settings[MUSIC_QUEUE_KEY] = text
        await boot(make(guild))
        assert stored(guild).attempts == expected
        text = guild.bot.settings[MUSIC_QUEUE_KEY]
    guild = Guild(clock)
    a = room(guild)
    guild.bot.settings[MUSIC_QUEUE_KEY] = text
    await boot(make(guild))
    assert a.log == [] and stored(guild) is None


async def test_a_restore_is_proven_after_a_while(manager, guild, clock):
    room(guild)
    seed(guild, attempts=1)
    await boot(manager)
    assert stored(guild).attempts == 2
    manager.shuffle_music()
    assert stored(guild).attempts == 2
    await clock.advance(RESTORE_PROVEN_S)
    assert stored(guild).attempts == 0


async def test_a_clean_stop_is_not_a_failure(manager, guild):
    room(guild)
    seed(guild, attempts=1)
    await boot(manager)
    await manager.close()
    assert stored(guild).attempts == 0


async def test_a_clean_stop_during_an_attempt_is_not_a_failure(manager, guild):
    a = room(guild)
    a.connect_gate = asyncio.Event()
    seed(guild)
    await boot(manager)
    await manager.close()
    assert stored(guild).attempts == 0
    assert stored(guild).position_s == 40.0


# ------------------------------------------------------- user actions meanwhile


async def test_play_before_the_restore_keeps_the_stored_queue(manager, guild):
    room(guild)
    b = room(guild, 20)
    seed(guild)
    manager.load_stored()
    assert await manager.play_music(b, [song("x"), song("y")]) == 3
    await settle()
    assert manager.channel is b
    assert ids(manager) == ["a", "b", "c", "x", "y"]
    assert seek_of(FakeSource.created[-1]) == "40.000"
    manager.start_restore()
    await settle()
    assert guild.voice_client.calls == ["play"]
    assert stored(guild).channel_id == 20


async def test_play_before_the_restore_of_an_all_but_finished_song(manager, guild):
    a = room(guild)
    seed(guild, position_s=196.0)
    manager.load_stored()
    assert await manager.play_music(a, [song("x")]) == 2
    assert ids(manager) == ["b", "c", "x"]


async def test_play_before_a_paused_restore_stays_paused(manager, guild):
    a = room(guild)
    seed(guild, paused_at=NOW - 60)
    manager.load_stored()
    assert await manager.play_music(a, [song("x")]) == 3
    await settle()
    assert manager.music_paused and FakeSource.created == []


async def test_play_with_a_stale_stored_queue_starts_fresh(manager, guild):
    a = room(guild)
    seed(guild, saved_at=NOW - 31 * 60)
    manager.load_stored()
    assert await manager.play_music(a, [song("x")]) is None
    await settle()
    assert ids(manager) == ["x"]
    assert stored(guild).current.video_id == "x"


async def test_play_during_the_connect_adds_to_the_restored_queue(manager, guild):
    a = room(guild)
    a.connect_gate = asyncio.Event()
    seed(guild)
    await boot(manager)
    adding = asyncio.create_task(manager.play_music(a, [song("x")]))
    await settle()
    a.connect_gate.set()
    await settle()
    assert adding.result() == 3
    assert ids(manager) == ["a", "b", "c", "x"]
    assert guild.voice_client.calls == ["play"]


async def test_a_failed_play_before_the_restore_loses_nothing(manager, guild):
    a = room(guild)
    a.connect_error = TimeoutError()
    seed(guild)
    manager.load_stored()
    with pytest.raises(VoiceError):
        await manager.play_music(a, [song("x")])
    assert [t.video_id for t in stored(guild).waiting] == ["b", "c"]


async def test_stop_before_the_restore(manager, guild):
    a = room(guild)
    seed(guild)
    manager.load_stored()
    assert manager.stop_music()
    manager.start_restore()
    await settle()
    assert a.log == [] and stored(guild) is None


async def test_stop_while_the_restore_connects(manager, guild):
    a = room(guild)
    a.connect_gate = asyncio.Event()
    seed(guild)
    await boot(manager)
    assert manager.stop_music()
    a.connect_gate.set()
    await settle()
    assert not manager.music_on and FakeSource.created == []
    assert stored(guild) is None


async def test_stop_while_a_failing_attempt_connects_is_not_undone(manager, guild, clock):
    a = room(guild)
    a.connect_gate = asyncio.Event()
    a.connect_error = TimeoutError()
    seed(guild)
    await boot(manager)
    manager.stop_music()
    a.connect_gate.set()
    await clock.advance(RESTORE_RETRY_S)
    assert a.log == ["connect"] and stored(guild) is None


async def test_summon_elsewhere_drops_the_stored_queue(manager, guild):
    a = room(guild)
    b = room(guild, 20)
    seed(guild)
    manager.load_stored()
    assert await manager.summon_and_stop_music(b) == (b, True)
    manager.start_restore()
    await settle()
    assert a.log == [] and manager.channel is b and stored(guild) is None


async def test_summon_to_the_music_channel_still_restores(manager, guild):
    a = room(guild)
    seed(guild)
    manager.load_stored()
    assert await manager.summon_and_stop_music(a) == (a, False)
    assert stored(guild) is not None
    manager.start_restore()
    await settle()
    assert ids(manager) == ["a", "b", "c"] and a.log == ["connect"]


async def test_leave_before_the_restore(manager, guild):
    a = room(guild)
    b = room(guild, 20)
    seed(guild)
    manager.load_stored()
    with pytest.raises(VoiceError) as info:
        await manager.leave_from(b)
    assert info.value.message == LEAVE_MUSIC.format(channel=a.mention)
    assert stored(guild) is not None
    assert await manager.leave_from(a) == (None, True)
    manager.start_restore()
    await settle()
    assert a.log == [] and stored(guild) is None


@pytest.mark.parametrize("where", [CHANNEL, 20])
async def test_a_click_before_the_restore_plays_and_the_music_still_returns(
    manager, guild, clock, where
):
    a = room(guild)
    clicked = a if where == CHANNEL else room(guild, where)
    seed(guild)
    manager.load_stored()
    await manager.play(clicked, 1)
    assert stored(guild) is not None
    manager.start_restore()
    await settle()
    vc = guild.voice_client
    assert manager.channel is a
    assert len(vc.sources) == 1  # the clip is left to finish
    with pytest.raises(VoiceError) as info:
        await manager.play(a, 2)
    assert info.value.message == MUSIC_PLAYING
    vc.playing = False
    await clock.advance(1)
    assert len(vc.sources) == 2 and vc.sources[-1] is FakeSource.created[-1]


async def test_leaving_the_voice_channel_of_a_click_keeps_the_stored_queue(manager, guild, clock):
    room(guild)
    b = room(guild, 20)
    seed(guild)
    manager.load_stored()
    await manager.play(b, 1)
    await manager.leave()
    assert stored(guild) is None  # /panda leave is a user's end of it

    seed(guild)
    manager.load_stored()
    await manager.play(b, 1)
    listener = b.members[0] if not b.members[0].bot else b.members[1]
    guild.place(listener, None)
    await update(manager, listener)
    await clock.advance(AUTO_LEAVE_S)
    assert stored(guild) is not None  # an empty channel elsewhere isn't
