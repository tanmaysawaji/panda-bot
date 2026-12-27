"""Voice: Panda's one voice connection, playing clips, and leaving empty channels.

Discord allows a bot one voice connection per server, so a single
`VoiceManager` owns it. Every operation that changes the connection (play,
summon, leave, auto-leave, entrances, shutdown) runs under one `asyncio.Lock`:
two clicks landing together would otherwise both try to connect, and discord.py
refuses a second `connect` while the first is still in its handshake.

Where Panda is comes from Discord, never from memory. Someone can drag Panda
to another channel or disconnect it, so the manager reads Panda's own voice
state from the guild cache (updated before any listener runs) every time it
needs to know.

Auto-leave: whenever a voice state changes, the manager counts the humans in
Panda's channel. At zero it starts a timer; anyone joining cancels it; when it
fires it counts again and disconnects only if the channel is still empty.

Failing fast: clicks queue on the lock behind a slow connect. When a connect
fails, every play or summon that was already waiting fails with the same error
instead of retrying in turn. Each operation notes a failure counter before it
waits and compares it once it holds the lock; a counter rather than a timestamp
because it needs no clock and can't tie.

Entrance sounds: when someone joins voice from outside it, Panda plays their
chosen sound, joining them if it is free (not in voice, or alone) and staying
put if it is with other people elsewhere. In an end-to-end encrypted call the
joiner can't decrypt anything sent before the group re-keys to include them, so
an entrance waits, without holding the voice lock, until the joiner is in the group.

Music (see `music.py`) shares the connection and takes priority: while a song is
playing or queued, clips and entrances don't play, and music ends when it runs out,
is stopped, Panda is summoned elsewhere, sent away, or left alone in its channel.
Paused music still counts as on, but lets clips and entrances play in Panda's own
channel; a pause forgotten for 30 minutes ends the music.
A generation counter tells a song that ended on its own (advance the queue) from
one that was skipped or stopped (already handled): the `after` callback runs on
discord.py's player thread, possibly long after the song it belongs to is gone.

A restart doesn't end the music. The queue is stored on every change and every
few seconds while a song plays (`musicsave.py`); stopping the process keeps it,
every way music ends clears it. After a start the stored queue waits in
`_pending` until `start_restore` brings it back, unless someone's own action
gets there first. While it waits and may still come back, it counts as music
that is on.

A lost Discord connection puts the queue back into `_pending` in the same way.
It is recognised by discord.py having replaced the server's cache (a new gateway
session, which also forgets the voice client), or by Discord not answering when a
song or the voice connection fails. A person disconnecting or moving Panda is
neither, and is handled as always.
"""

from __future__ import annotations

import asyncio
import logging
import random
import shlex
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from typing import Any, Literal

import aiohttp
import discord
from discord.ext import commands
from discord.oggparse import OggError

from . import audio, musicsave
from .checks import music_channel_id, stored_id
from .eventsign import EVENT_SIGN_CHANNEL_KEY
from .music import (
    STREAM_URL_MAX_AGE_S,
    MusicQueue,
    Resolver,
    Stream,
    Track,
    YtDlpResolver,
    display_title,
    format_length,
    mention,
)
from .musicsave import SavedQueue
from .setup import STATS_CHANNEL_KEY

log = logging.getLogger(__name__)

AUTO_LEAVE_S = 60.0

# discord.py waits this long again while cleaning up a timed-out connect, so a
# failed connect takes about twice this.
CONNECT_TIMEOUT_S = 7.0

# discord.py reports not-connected during healthy moves and resumes.
RECOVER_S = 3.0
RECOVER_POLL_S = 0.1

# Usually under a second after joining. Until then discord.py sends audio
# unencrypted, which clients in an end-to-end encrypted call silently drop.
ENCRYPTION_WAIT_S = 3.0

# How long an entrance waits for its joiner to be in the encryption group.
JOINER_WAIT_S = 3.0

CANT_JOIN = "I can't join {channel}."
NOT_A_VOICE_CHANNEL = "I can only play in regular voice channels."
CONNECT_FAILED = "I couldn't connect to voice. Try again in a moment."
PLAY_FAILED = "I couldn't play that sound."
MUSIC_PLAYING = "Panda is playing music. Stop the music to use the soundboard."
MUSIC_ELSEWHERE = "Panda is playing music in {channel}. Join it to add songs."
# A soundboard click or entrance from another channel while the music is paused.
PAUSED_ELSEWHERE = "The music is paused in {channel}. Join it to use the soundboard."
LEAVE_MUSIC = (
    "Panda is playing music in {channel}. Run /panda leave from there, or stop the music with"
    " /music stop."
)
NOW_PLAYING = "Now playing: {title} ({length}), requested by {member}"
COULDNT_PLAY = "Couldn't play {title}, skipping."
GIVE_UP = (
    "Couldn't play 3 songs in a row, so I stopped the music."
    " YouTube may be blocking Panda; try again later."
)
MAX_FAILURES_IN_ROW = 3
# An ffmpeg error this soon after a song starts means the stream never worked.
EARLY_FAILURE_S = 10.0

# YouTube masters about 9 dB louder than the soundboard's clips.
MUSIC_GAIN_DB = -9.0
MUSIC_BITRATE = 128
# A forgotten pause ends the music after this long.
PAUSE_LIMIT_S = 30 * 60.0
# A clip is at most 5 s; resuming waits this long for one to finish.
CLIP_WAIT_S = 6.0
PAUSE_EXPIRED = "The music was paused for 30 minutes, so I stopped it."
# How often the position is stored while a song plays.
SAVE_EVERY_S = 10.0
# A queue stored longer ago than this is not brought back.
RESTORE_MAX_AGE_S = 30 * 60.0
# A clock further behind the store than this hasn't synced, so the age means nothing.
CLOCK_SLACK_S = 60.0
# A song with less than this left isn't worth seeking into.
RESTORE_MIN_LEFT_S = 5.0
# Runs that crashed while restoring one queue before it is dropped.
MAX_RESTORES = 2
# Pauses between failed restores; with the connect timeouts, about 2 minutes.
RESTORE_RETRY_PAUSES_S = (5.0, 10.0, 20.0, 30.0)
# How often a restore looks again for the server and the connection.
RESTORE_WAIT_S = 10.0
# Discord not answering for this long counts as a lost connection.
REACH_TIMEOUT_S = 10.0
# A restored queue that lasts this long didn't crash Panda.
RESTORE_PROVEN_S = 60.0
MUSIC_BEFORE_OPTIONS = "-nostdin -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"


class VoiceError(Exception):
    """A voice failure the user should hear about. `message` is the exact text."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message
        # Set by `summon_and_stop_music` when it stopped the music before failing.
        self.music_stopped = False


def _humans(channel: discord.abc.GuildChannel) -> int:
    members = getattr(channel, "members", [])
    return sum(1 for m in members if not m.bot)


def _in_channel(member: discord.Member, channel: discord.abc.GuildChannel) -> bool:
    state = member.voice
    return state is not None and state.channel is not None and state.channel.id == channel.id


def _encryption_ready(vc: discord.VoiceClient) -> bool:
    # discord.py exposes no public check for this.
    connection = getattr(vc, "_connection", None)
    if connection is None or not getattr(connection, "dave_protocol_version", 0):
        return True
    return bool(getattr(connection, "can_encrypt", True))


def _joiner_keyed(vc: discord.VoiceClient, user_id: int) -> bool:
    """Whether `user_id` is in the encryption group with no transition pending.

    True when the call isn't end-to-end encrypted or the state can't be read,
    so callers never wait on something they can't observe.
    """
    connection = getattr(vc, "_connection", None)
    if connection is None or not getattr(connection, "dave_protocol_version", 0):
        return True
    try:
        members = connection.dave_session.get_user_ids()
        pending = connection.dave_pending_transitions
        return str(user_id) in members and not pending
    except Exception:
        return True


@dataclass
class _Prefetch:
    video_id: str
    task: asyncio.Task[Stream | None]
    started: float


class _Busy(Exception):
    """Panda turned out to be with people in another channel."""


async def _discard(vc: discord.VoiceClient) -> None:
    """Close a voice client whose session is gone, without waiting for Discord to confirm."""
    connection = getattr(vc, "_connection", None)
    if connection is None:
        await vc.disconnect(force=True)
        return
    # discord.py leaves these running: one asleep between reconnects would later leave
    # the channel and rejoin, taking the new client down.
    for name in ("_runner", "_connector"):
        task = getattr(connection, name, None)
        if task is not None:
            task.cancel()
    vc.stop()
    await connection.disconnect(force=True, wait=False)


class VoiceManager:
    """Panda's voice connection. Owned by the bot as `bot.voice`.

    The bot must also carry `db` (entrance sounds are looked up there) and
    `config.guild_id`. `sleep` exists so tests can drive the timers and the
    waits with a fake clock.
    """

    def __init__(
        self,
        bot: commands.Bot,
        packets: audio.PacketCache,
        *,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        resolver: Resolver | None = None,
        announce: Callable[[str], Awaitable[None]] | None = None,
        shuffler: Callable[[list[Track]], None] = random.shuffle,
        clock: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        reachable: Callable[[], Awaitable[bool]] | None = None,
    ) -> None:
        self._bot = bot
        self._packets = packets
        self._sleep = sleep
        self.resolver: Resolver = resolver if resolver is not None else YtDlpResolver()
        self._announce = announce if announce is not None else self._post_to_music
        self._shuffler = shuffler
        self._clock = clock
        self._wall = wall
        self._reachable = reachable if reachable is not None else self._discord_reachable
        self._queue = MusicQueue()
        self._gen = 0
        self._failures = 0
        # A single video's stream from its lookup: (video id, stream, clock reading).
        self._kept: tuple[str, Stream, float] | None = None
        self._music_task: asyncio.Task[None] | None = None
        # The playing song's stream and when it was fetched, kept for a resume.
        self._stream_in_use: tuple[str, Stream, float] | None = None
        # Clock reading when the current song's player started, for the early-failure
        # check; `started_at` is the position clock and runs back by a resume's offset.
        self._play_started: float | None = None
        # Whether the current song's "Now playing" line has been posted.
        self._now_playing_posted = False
        self._pause_task: asyncio.Task[None] | None = None
        self._prefetch: _Prefetch | None = None
        self._lock = asyncio.Lock()
        self._timer: asyncio.Task[None] | None = None
        self._timer_channel_id: int | None = None
        self._closed = False
        self._failed_connects = 0
        self._entrances: set[asyncio.Task[None]] = set()
        self._latest_entrance: dict[int, int] = {}
        # The queue stored before this start, until it is restored or dropped.
        self._pending: SavedQueue | None = None
        # Set once the process is stopping: the stored queue is then final.
        self._held = False
        self._music_channel_id: int | None = None
        self._paused_at: float | None = None
        self._restores = 0
        # Set by `load_stored`: whether a stored queue may ever be brought back.
        self._restore_enabled = False
        # The voice client the music is on, and the server cache it belongs to.
        self._session: tuple[discord.VoiceClient, discord.Guild] | None = None
        # A client left over from a lost connection, to be disconnected.
        self._lost_client: discord.VoiceClient | None = None
        # Names the queue write that position updates belong to.
        self._revision: str | None = None
        self._restore_task: asyncio.Task[None] | None = None
        self._save_task: asyncio.Task[None] | None = None
        self._proving_task: asyncio.Task[None] | None = None

    def _voice_client(self) -> discord.VoiceClient | None:
        # Panda is in one server, so it holds at most one connection.
        clients = self._bot.voice_clients
        return clients[0] if clients else None  # type: ignore[return-value]

    def _where(self) -> discord.VoiceChannel | discord.StageChannel | None:
        # Panda's cached voice state, not vc.channel: the cache is updated before
        # listeners run, while the voice client catches up in a task of its own.
        vc = self._voice_client()
        if vc is None:
            return None
        guild = getattr(vc.channel, "guild", None)
        if guild is None:
            return None
        state = guild.me.voice
        return state.channel if state is not None else None

    @property
    def channel(self) -> discord.VoiceChannel | discord.StageChannel | None:
        """Where Panda is, per Discord; None when not in voice.

        A stage channel only if someone dragged Panda there.
        """
        return self._where()

    async def play(self, channel: discord.abc.Connectable, sound_id: int) -> None:
        """Play a sound in `channel`, joining or moving there first.

        A new play cuts off whatever is playing. Raises `VoiceError` for every
        failure the clicker should be told about.
        """
        # Checked before the lock too, so a click never waits to be told no.
        self._check_music_allows(channel)
        # Before connecting, so a broken clip doesn't drag Panda in to play nothing.
        packets = self._load(sound_id, "board")
        failures = self._failed_connects
        async with self._lock:
            self._check_music_allows(channel)
            vc = await self._join(channel, failures)
            await self._await_encryption(vc)
            self._start(vc, packets, sound_id)

    async def play_entrance(
        self, member: discord.Member, channel: discord.VoiceChannel, sound_id: int
    ) -> None:
        """Play `member`'s entrance sound for their arrival in `channel`.

        Joins or moves to `channel` if Panda is out of voice or alone; plays
        there if Panda is already in it; does nothing if Panda is with people
        in another channel. The wait for the joiner's encryption keys happens
        without the voice lock, so board clicks never queue behind it. Never
        raises: nobody asked for this sound, so failures are only logged.
        """
        # A rejoin while this entrance is still pending supersedes it, so a quick
        # leave and rejoin plays once, in the channel they ended up in.
        ticket = self._latest_entrance.get(member.id, 0) + 1
        self._latest_entrance[member.id] = ticket
        try:
            packets = self._load(sound_id, "entrance")
            failures = self._failed_connects
            async with self._lock:
                if not self._entrance_wanted(member, channel, ticket):
                    return
                try:
                    self._check_music_allows(channel)
                except VoiceError:
                    log.info("not playing %s's entrance: music is on", member)
                    return
                where = self._where()
                if where is not None and where.id != channel.id and _humans(where) > 0:
                    log.info("not playing %s's entrance: Panda is busy in %s", member, where)
                    return
                try:
                    vc = await self._join(channel, failures, free_only=True)
                except _Busy:
                    log.info("not playing %s's entrance: Panda is busy elsewhere", member)
                    return
            await self._await_encryption(vc)
            await self._await_joiner(vc, member)
            async with self._lock:
                if not self._entrance_wanted(member, channel, ticket):
                    return
                try:
                    self._check_music_allows(channel)
                except VoiceError:
                    log.info("not playing %s's entrance: music started meanwhile", member)
                    return
                vc = self._voice_client()
                where = self._where()
                if vc is None or not vc.is_connected() or where is None or where.id != channel.id:
                    log.info("not playing %s's entrance: Panda left %s", member, channel)
                    return
                self._start(vc, packets, sound_id)
                log.info("played %s's entrance in %s", member, channel)
        except VoiceError as exc:
            log.warning("could not play %s's entrance in %s: %s", member, channel, exc.message)
        except Exception:
            log.exception("could not play %s's entrance in %s", member, channel)

    def _check_music_allows(self, channel: discord.abc.Connectable) -> None:
        """Raise `VoiceError` unless a clip may play in `channel` given the music.

        Playing music refuses every clip. Paused music lets them through in
        Panda's own channel only, so the pause keeps Panda where it is. A queue
        about to be restored counts the same, so Panda isn't pulled away mid-clip.
        """
        saved = self._restorable()
        if saved is not None:
            if saved.paused_at is None:
                raise VoiceError(MUSIC_PLAYING)
            if saved.channel_id != getattr(channel, "id", None):
                raise VoiceError(PAUSED_ELSEWHERE.format(channel=f"<#{saved.channel_id}>"))
        if not self._queue.on:
            return
        if not self._queue.paused:
            raise VoiceError(MUSIC_PLAYING)
        where = self._where()
        if where is None:
            # Stale: Panda is no longer in voice, so nothing is left to keep it here.
            self._music_reset()
            return
        if where.id != getattr(channel, "id", None):
            raise VoiceError(PAUSED_ELSEWHERE.format(channel=where.mention))

    def _entrance_wanted(
        self, member: discord.Member, channel: discord.VoiceChannel, ticket: int
    ) -> bool:
        if self._latest_entrance.get(member.id) != ticket:
            return False
        if not _in_channel(member, channel):
            log.info("not playing %s's entrance: they already left %s", member, channel)
            return False
        return True

    async def summon(self, channel: discord.abc.Connectable) -> discord.VoiceChannel:
        """Join or move to `channel` and return it. Raises `VoiceError`.

        Music playing in another channel is stopped first.
        """
        return (await self.summon_and_stop_music(channel))[0]

    async def summon_and_stop_music(
        self, channel: discord.abc.Connectable
    ) -> tuple[discord.VoiceChannel, bool]:
        """Like `summon`, also saying whether music had to be stopped for it."""
        failures = self._failed_connects
        async with self._lock:
            stopped = False
            where = self._where()
            saved = self._restorable()
            if (
                saved is not None
                and isinstance(channel, discord.VoiceChannel)
                and channel.id != saved.channel_id
            ):
                self._check_can_join(channel)
                self._drop_pending()
                stopped = True
                log.info("stored music dropped: Panda was summoned to %s", channel)
            if (
                self._queue.on
                and isinstance(channel, discord.VoiceChannel)
                and (where is None or where.id != channel.id)
            ):
                self._check_can_join(channel)
                self._music_reset()
                stopped = True
                log.info("music stopped: Panda was summoned to %s", channel)
            try:
                await self._join(channel, failures)
            except VoiceError as exc:
                exc.music_stopped = stopped
                raise
            assert isinstance(channel, discord.VoiceChannel)  # _join checked
            return channel, stopped

    async def leave(self) -> discord.VoiceChannel | discord.StageChannel | None:
        """Disconnect. Returns the channel left, or None if Panda wasn't in one."""
        return (await self._leave(None, check=False))[0]

    async def leave_from(
        self, caller_channel: discord.abc.GuildChannel | None
    ) -> tuple[discord.VoiceChannel | discord.StageChannel | None, bool]:
        """Disconnect on behalf of someone in `caller_channel` (None: not in voice).

        Returns the channel left and whether music was stopped. While music is on,
        only someone in its channel may send Panda away: anyone else gets a
        `VoiceError` and Panda stays.
        """
        return await self._leave(caller_channel, check=True)

    async def _leave(
        self, caller_channel: discord.abc.GuildChannel | None, *, check: bool
    ) -> tuple[discord.VoiceChannel | discord.StageChannel | None, bool]:
        async with self._lock:
            dropped = False
            saved = self._restorable()
            if saved is not None:
                if check and getattr(caller_channel, "id", None) != saved.channel_id:
                    there = self._bot.get_channel(saved.channel_id)
                    raise VoiceError(LEAVE_MUSIC.format(channel=there.mention))  # type: ignore[union-attr]
                self._drop_pending()
                dropped = True
            vc = self._voice_client()
            if vc is None:
                self._cancel_timer()
                self._music_reset()
                # Dropping the stored queue answers like leaving the music's channel.
                there = self._bot.get_channel(saved.channel_id) if saved is not None else None
                return there, dropped  # type: ignore[return-value]
            channel = self.channel
            stopped = self._queue.on
            if (
                stopped
                and check
                and channel is not None
                and (caller_channel is None or caller_channel.id != channel.id)
            ):
                raise VoiceError(LEAVE_MUSIC.format(channel=channel.mention))
            self._cancel_timer()
            await self._disconnect(vc)
            log.info("left %s on request", channel)
            return channel, stopped or dropped

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        """Listener: any join, leave or move may change who's with Panda.

        Covers Panda's own moves and disconnects too, since those arrive as
        voice state updates for Panda's member. A human arriving in a channel,
        from outside voice or from another channel, gets their entrance sound,
        in a task of its own so the gateway is never held up by a connect.
        """
        self.check_session()
        self._evaluate()
        if self._queue.on and self._where() is None:
            log.info("music stopped: Panda is no longer in a voice channel")
            self._music_reset()
        where = self._where()
        if self._queue.on and where is not None and where.id != self._music_channel_id:
            self._save()
        if self._closed or member.bot:
            return
        channel = after.channel
        if not isinstance(channel, discord.VoiceChannel):
            return
        if before.channel is not None and before.channel.id == channel.id:
            return  # mute, deafen, video or stream changes
        if channel.guild.id != self._bot.config.guild_id:  # type: ignore[attr-defined]
            return
        sound = self._bot.db.get_entrance(member.id)  # type: ignore[attr-defined]
        if sound is None:
            return
        task = asyncio.create_task(
            self.play_entrance(member, channel, sound.id), name="panda entrance"
        )
        self._entrances.add(task)
        task.add_done_callback(self._entrances.discard)

    async def close(self) -> None:
        """Cancel the auto-leave timer, pending entrances and music, and disconnect.
        Called on shutdown. The stored queue is kept."""
        self.hold_queue()
        self._closed = True
        timer = self._timer
        self._cancel_timer()
        pending = [
            *self._entrances,
            *([timer] if timer is not None else []),
            *([self._restore_task] if self._restore_task is not None else []),
            *self._music_reset(),
        ]
        for task in pending:
            task.cancel()
        if pending:
            # wait(), not await: a re-raised CancelledError would look like close()
            # itself being cancelled.
            await asyncio.wait(pending)
        async with self._lock:
            vc = self._voice_client()
            if vc is not None:
                await self._disconnect(vc)

    @property
    def music_on(self) -> bool:
        """Whether a song is playing or any is queued, a queue to be restored included."""
        return self._restorable() is not None or self._queue.on

    @property
    def music_channel(self) -> discord.VoiceChannel | discord.StageChannel | None:
        """The channel the music is in, None when music is off."""
        saved = self._restorable()
        if saved is not None:
            return self._bot.get_channel(saved.channel_id)  # type: ignore[return-value]
        return self._where() if self._queue.on else None

    @property
    def returning_to(self) -> int | None:
        """The channel id of a queue waiting to be restored, None when there is none."""
        saved = self._restorable()
        return saved.channel_id if saved is not None else None

    async def play_music(
        self,
        channel: discord.abc.Connectable,
        tracks: list[Track],
        stream: Stream | None = None,
    ) -> int | None:
        """Queue `tracks`, starting the music in `channel` if it was off.

        With music off, Panda joins or moves to `channel` like a click does. With
        it on, `channel` must be the music's channel, else `VoiceError`. Returns
        the first track's place among the waiting songs (1 is next), None when it
        began playing at once. `stream`, when given, is a fresh stream for
        `tracks[0]` that its turn uses instead of extracting again.
        """
        failures = self._failed_connects
        async with self._lock:
            saved = self._restorable()
            if saved is not None and saved.channel_id != getattr(channel, "id", None):
                raise VoiceError(MUSIC_ELSEWHERE.format(channel=f"<#{saved.channel_id}>"))
            where = self._where()
            if self._queue.on and where is None:
                self._music_reset()  # stale: Panda is no longer in voice
            if self._queue.on:
                assert where is not None
                if where.id != getattr(channel, "id", None):
                    raise VoiceError(MUSIC_ELSEWHERE.format(channel=where.mention))
            else:
                vc = await self._join(channel, failures)
                await self._await_encryption(vc)
                if self._closed:
                    raise VoiceError(CONNECT_FAILED)
            was_on = self._queue.on
            saved = None if was_on else self._restorable()
            if not was_on:
                self._bind_session(vc)
            if saved is not None:
                # Their songs go after the stored ones, so nothing is lost.
                self._adopt(saved, tracks)
                if self._queue.current is tracks[0]:
                    return None
                return len(self._queue.waiting) - len(tracks) + 1
            if stream is not None:
                self._kept = (tracks[0].video_id, stream, self._clock())
            place = self._queue.add(tracks)
            if was_on:
                self._ensure_prefetch()
            else:
                self._begin_current()
            self._save()
            return place

    def skip_music(self) -> Track | None:
        """Skip the current song. Returns it, or None when music is off."""
        track = self._queue.current
        if track is None:
            return None
        started = self._play_started
        if started is not None and self._clock() - started >= EARLY_FAILURE_S:
            self._failures = 0
        self._stop_player()
        self._begin_next()
        return track

    def stop_music(self) -> bool:
        """Stop the music and clear the queue. False when music was off."""
        if self._restorable() is not None:
            self._drop_pending()
            return True
        if not self._queue.on:
            return False
        self._music_reset()
        return True

    def shuffle_music(self) -> bool:
        """Shuffle the waiting songs. False when fewer than two are waiting."""
        if not self._queue.shuffle(self._shuffler):
            return False
        self._ensure_prefetch()
        self._save()
        return True

    def music_snapshot(self) -> tuple[Track, float, list[Track]] | None:
        """(current song, seconds left in it, waiting songs), None when music is off."""
        saved = self._restorable()
        if saved is not None:
            left = saved.current.duration_s - saved.position_s
            return saved.current, max(0.0, left), list(saved.waiting)
        track = self._queue.current
        if track is None:
            return None
        started = self._queue.started_at
        if started is None:
            left = track.duration_s - self._queue.position_s
        else:
            left = track.duration_s - (self._clock() - started)
        return track, max(0.0, left), list(self._queue.waiting)

    @property
    def music_paused(self) -> bool:
        """Whether the music is paused (and so still on)."""
        saved = self._restorable()
        if saved is not None:
            return saved.paused_at is not None
        return self._queue.paused

    def pause_music(self) -> Literal["paused", "already", "nothing"]:
        """Pause the current song where it is, tearing its stream down.

        The queue is not advanced: the generation moves first, so the stopped
        player's `after` callback is stale. A resume seeks back to the position.
        """
        queue = self._queue
        if queue.current is None:
            return "nothing"
        if queue.paused:
            return "already"
        started = queue.started_at
        if started is not None:
            queue.position_s = max(0.0, self._clock() - started)
        self._stop_player()
        queue.started_at = None
        self._play_started = None
        queue.paused = True
        self._paused_at = self._wall()
        self._cancel_pause_timer()
        self._pause_task = asyncio.create_task(self._pause_expired(), name="panda pause")
        self._save()
        log.info("music paused at %.0f s", queue.position_s)
        return "paused"

    def resume_music(self) -> bool:
        """Carry the paused song on from where it stopped. False when not paused."""
        queue = self._queue
        if not queue.paused or queue.current is None:
            return False
        queue.paused = False
        self._paused_at = None
        self._cancel_pause_timer()
        self._cancel_music_task()
        self._gen += 1
        # The paused song's own stream, not `_kept`, which a later /music play may
        # have overwritten.
        known = None
        in_use = self._stream_in_use
        if (
            in_use is not None
            and in_use[0] == queue.current.video_id
            and self._clock() - in_use[2] < STREAM_URL_MAX_AGE_S
        ):
            known = (in_use[1], in_use[2])
        self._music_task = asyncio.create_task(
            self._play_current(self._gen, offset=queue.position_s, resumed=True, known=known),
            name="panda music",
        )
        self._save()
        return True

    def remove_music(self, number: int) -> Track | None:
        """Remove waiting song `number` (1 is next). None when there is no such song."""
        track = self._queue.remove(number)
        if track is None:
            return None
        if self._queue.waiting:
            self._ensure_prefetch()
        else:
            self._cancel_prefetch()
        self._save()
        return track

    async def _pause_expired(self, limit: float = PAUSE_LIMIT_S) -> None:
        await self._sleep(limit)
        if self._pause_task is not asyncio.current_task() or not self._queue.paused:
            return
        self._pause_task = None
        log.info("music stopped: paused for %.0f s", PAUSE_LIMIT_S)
        self._music_reset()
        await self.announce(PAUSE_EXPIRED)

    def _cancel_pause_timer(self) -> asyncio.Task[None] | None:
        """Cancel the forgotten-pause timer; returns it if it was running."""
        task = self._pause_task
        self._pause_task = None
        # The timer reaches here itself when it stops the music.
        if task is None or task is asyncio.current_task():
            return None
        task.cancel()
        return task

    def _begin_current(self) -> None:
        self._now_playing_posted = False
        self._gen += 1
        self._music_task = asyncio.create_task(
            self._play_current(self._gen), name="panda music"
        )

    def _begin_next(self) -> None:
        self._cancel_music_task()
        self._cancel_pause_timer()
        self._stream_in_use = None
        self._kept = None
        self._play_started = None
        self._now_playing_posted = False
        self._paused_at = None
        self._cancel_save_task()
        self._gen += 1
        if self._queue.advance() is None:
            log.info("music finished")
            self._failures = 0
            # The next queue was never restored, so has nothing to prove.
            self._restores = 0
            self._cancel_proving()
            self._cancel_prefetch()
            self._save()
            return
        self._music_task = asyncio.create_task(
            self._play_current(self._gen), name="panda music"
        )
        self._save()

    def _stop_player(self) -> None:
        # The generation moves first, so the stop's own `after` callback is stale.
        self._gen += 1
        vc = self._voice_client()
        if vc is not None and self._queue.started_at is not None:
            vc.stop()

    def _music_reset(self) -> list[asyncio.Task[Any]]:
        """End the music: stop the player, clear the queue, cancel background work.

        Returns the tasks it cancelled, for a caller that needs to wait for them.
        """
        self._stop_player()
        self._queue.clear()
        self._failures = 0
        self._kept = None
        self._stream_in_use = None
        self._play_started = None
        self._now_playing_posted = False
        self._paused_at = None
        self._music_channel_id = None
        self._restores = 0
        self._session = None
        cancelled = self._cancel_music_task()
        cancelled += self._cancel_save_task()
        cancelled += self._cancel_proving()
        pause_timer = self._cancel_pause_timer()
        if pause_timer is not None:
            cancelled.append(pause_timer)
        prefetch = self._prefetch
        self._cancel_prefetch()
        if prefetch is not None:
            cancelled.append(prefetch.task)
        self._save()
        return cancelled

    def _cancel_music_task(self) -> list[asyncio.Task[Any]]:
        task = self._music_task
        self._music_task = None
        # The task can reach here itself (a song failing at its turn).
        if task is None or task is asyncio.current_task():
            return []
        task.cancel()
        return [task]

    def _cancel_proving(self) -> list[asyncio.Task[Any]]:
        task, self._proving_task = self._proving_task, None
        if task is None or task is asyncio.current_task():
            return []
        task.cancel()
        return [task]

    def _cancel_prefetch(self) -> None:
        prefetch = self._prefetch
        self._prefetch = None
        if prefetch is not None:
            prefetch.task.cancel()

    def _ensure_prefetch(self) -> None:
        """Resolve the next waiting song's stream URL while the current one plays."""
        if self._closed or self._queue.started_at is None or not self._queue.waiting:
            return
        upcoming = self._queue.waiting[0]
        if self._prefetch is not None and self._prefetch.video_id == upcoming.video_id:
            return
        self._cancel_prefetch()
        self._prefetch = _Prefetch(
            upcoming.video_id,
            asyncio.create_task(self._prefetch_stream(upcoming.video_id), name="panda prefetch"),
            self._clock(),
        )

    async def _prefetch_stream(self, video_id: str) -> Stream | None:
        try:
            return await self.resolver.stream(video_id)
        except Exception as exc:
            log.info("could not prefetch %s: %s", video_id, exc)
            return None

    async def _stream_for(
        self, track: Track, known: tuple[Stream, float] | None = None
    ) -> tuple[Stream, float]:
        """The song's stream and the clock reading when it was fetched."""
        if known is not None:
            return known
        kept, self._kept = self._kept, None
        if (
            kept is not None
            and kept[0] == track.video_id
            and self._clock() - kept[2] < STREAM_URL_MAX_AGE_S
        ):
            return kept[1], kept[2]
        prefetch = self._prefetch
        if prefetch is not None and prefetch.video_id == track.video_id:
            self._prefetch = None
            stream = await prefetch.task
            if stream is not None and self._clock() - prefetch.started < STREAM_URL_MAX_AGE_S:
                return stream, prefetch.started
        fetched = self._clock()
        return await self.resolver.stream(track.video_id), fetched

    async def _play_current(
        self,
        gen: int,
        *,
        offset: float = 0.0,
        resumed: bool = False,
        known: tuple[Stream, float] | None = None,
    ) -> None:
        """Start the current song, or skip it with a note if it can't be played.

        A resume starts `offset` seconds in and waits for a clip in progress to end
        rather than cutting it off; it posts "Now playing" only if the song never did.
        """
        track = self._queue.current
        if track is None or gen != self._gen:
            return
        try:
            stream, fetched = await self._stream_for(track, known)
            async with self._lock:
                if gen != self._gen:
                    return
                vc = self._voice_client()
                if vc is not None and not vc.is_connected():
                    vc = await self._recovered_client(vc.guild)
                    if gen != self._gen:
                        return
                if vc is None or not vc.is_connected() or self._where() is None:
                    self.check_session()
                    lost = gen == self._gen and await self._network_lost()
                    if gen != self._gen or (lost and self._suspend("voice is down")):
                        return
                    log.info("music stopped: Panda is no longer connected")
                    self._music_reset()
                    return
                await self._await_encryption(vc)
                if resumed:
                    await self._await_clip(vc)
                if gen != self._gen:
                    return
                self._stream_in_use = (track.video_id, stream, fetched)
                self._start_music(vc, stream, gen, offset)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("could not play %s: %s", track.video_id, exc, exc_info=True)
            await self._song_failed(gen, track)
            return
        if gen != self._gen:
            return
        if not self._now_playing_posted:
            self._now_playing_posted = True
            self._save()
            await self._announce(
                NOW_PLAYING.format(
                    title=display_title(track.title),
                    length=format_length(track.duration_s),
                    member=mention(track.requester_id),
                )
            )
        self._ensure_prefetch()

    async def _song_failed(self, gen: int, track: Track) -> None:
        """Count a failed song, then skip it with a note, or give up after three in a row.

        A song that failed because Discord can't be reached either isn't counted:
        the whole queue is kept for when the connection is back.
        """
        if gen != self._gen:
            return
        lost = await self._network_lost()
        if gen != self._gen or (lost and self._suspend("the network is down")):
            return
        self._failures += 1
        if self._failures >= MAX_FAILURES_IN_ROW:
            log.warning("music stopped: %d songs in a row could not be played", self._failures)
            self._music_reset()
            await self._announce(GIVE_UP)
            return
        await self._announce(COULDNT_PLAY.format(title=display_title(track.title)))
        if gen == self._gen:
            self._begin_next()

    async def _await_clip(self, vc: discord.VoiceClient) -> None:
        for _ in range(round(CLIP_WAIT_S / RECOVER_POLL_S)):
            if not vc.is_playing():
                return
            await self._sleep(RECOVER_POLL_S)

    def _start_music(
        self, vc: discord.VoiceClient, stream: Stream, gen: int, offset: float = 0.0
    ) -> None:
        headers = "".join(
            f"{k}: {str(v).replace(chr(13), '').replace(chr(10), '')}\r\n"
            for k, v in stream.headers.items()
        )
        before = MUSIC_BEFORE_OPTIONS
        if offset > 0:
            before += f" -ss {offset:.3f}"
        if headers:
            before += f" -headers {shlex.quote(headers)}"
        source = discord.FFmpegOpusAudio(
            stream.url,
            bitrate=MUSIC_BITRATE,
            before_options=before,
            options=f"-vn -af volume={MUSIC_GAIN_DB:g}dB",
        )
        loop = asyncio.get_running_loop()

        def after(error: Exception | None) -> None:
            # Runs on the player thread.
            try:
                loop.call_soon_threadsafe(self._on_track_end, gen, error)
            except RuntimeError:
                pass  # the loop is closed: shutting down

        try:
            # Clips have no `after`, so a stopped clip's player can't advance the queue.
            if vc.is_playing():
                vc.stop()
            vc.play(source, after=after)
        except Exception:
            source.cleanup()
            raise
        self._bind_session(vc)
        self._play_started = self._clock()
        self._queue.started_at = self._play_started - offset
        self._queue.position_s = 0.0
        self._cancel_save_task()
        self._save()
        self._save_task = asyncio.create_task(self._save_while_playing(gen), name="panda save")

    def _on_track_end(self, gen: int, error: Exception | None) -> None:
        # Stopping the service also ends ffmpeg, which must not count as the song ending.
        if gen != self._gen or self._closed or self._held:
            return
        self.check_session()
        if gen != self._gen:
            return
        if self._where() is None:
            # A person's disconnect arrives over the gateway, so one can't have with it shut.
            if not self._gateway_open() and self._suspend("the gateway is down"):
                return
            # discord.py stops the player when Panda is disconnected, which can
            # land before the voice state update that resets the music.
            log.info("music stopped: Panda is no longer in a voice channel")
            self._music_reset()
            return
        vc = self._voice_client()
        # A dead connection ends the player without an error, as a finished song does.
        cut_off = vc is None or not vc.is_connected() or not self._gateway_open()
        if cut_off and self._suspend("cut off mid-song"):
            return
        if error is not None:
            log.warning("music player stopped with an error: %s", error)
        track = self._queue.current
        started = self._play_started
        if (
            error is not None
            and track is not None
            and started is not None
            and self._clock() - started < EARLY_FAILURE_S
        ):
            self._cancel_music_task()
            self._gen += 1
            self._music_task = asyncio.create_task(
                self._song_failed(self._gen, track), name="panda music"
            )
            return
        self._failures = 0
        self._begin_next()

    def load_stored(self) -> None:
        """Read the queue stored before this start, to be brought back.

        Called before any interaction can arrive. Never called with background
        jobs off, so a dev session joins nothing by itself.
        """
        self._restore_enabled = True
        try:
            self._pending = musicsave.load(self._bot.db)  # type: ignore[attr-defined]
        except Exception:
            log.exception("could not read the stored music queue")

    def start_restore(self) -> None:
        """Bring the stored queue back in a task. Needs the server to be ready."""
        running = self._restore_task is not None and not self._restore_task.done()
        if self._pending is None or running or self._closed:
            return
        self._restore_task = asyncio.create_task(self._restore(), name="panda restore")

    def hold_queue(self) -> None:
        """Store the queue a last time and freeze it: the process is stopping."""
        if self._held:
            return
        if self._pending is not None:
            # Undoes the mark of an attempt in progress: a clean stop isn't a failure.
            self._write(self._pending)
        elif self._queue.on:
            self._restores = 0
            self._save()
        self._held = True

    def check_session(self) -> None:
        """Keep the queue for a restore if Discord has started a new gateway session.

        discord.py forgets every voice client then, without anyone disconnecting Panda.
        """
        if self._session is None or not self._queue.on:
            return
        guild = self._bot.get_guild(self._bot.config.guild_id)  # type: ignore[attr-defined]
        if guild is not None and guild is not self._session[1]:
            self._suspend("Discord started a new session")

    def _bind_session(self, vc: discord.VoiceClient) -> None:
        self._session = (vc, vc.channel.guild)

    def _suspend(self, why: str) -> bool:
        """Put the live queue back into `_pending` and start a restore.

        False when there is nothing to keep, or restores are off, and the caller
        should end the music as usual.
        """
        if not self._restore_enabled or self._held or self._closed:
            return False
        saved = self._snapshot()
        if saved is None:
            return False
        log.warning("keeping the music queue to restore: %s", why)
        saved = replace(saved, attempts=0)
        lost = self._session[0] if self._session is not None else None
        self._pending = saved
        self._write(saved)
        self._music_reset()
        if lost is not None:
            # After the reset, so this stop's `after` callback is already stale.
            lost.stop()
            self._lost_client = lost
        self.start_restore()
        return True

    def _gateway_open(self) -> bool:
        ws = getattr(self._bot, "ws", None)
        return ws is None or ws.open

    async def _discord_reachable(self) -> bool:
        if not self._gateway_open():
            return False
        try:
            await asyncio.wait_for(
                self._bot.fetch_user(self._bot.user.id),  # type: ignore[union-attr]
                REACH_TIMEOUT_S,
            )
        except (OSError, asyncio.TimeoutError, aiohttp.ClientError, discord.DiscordServerError):
            return False
        except Exception:
            # Anything else is an answer, or no evidence: carry on as if connected.
            log.debug("could not check the connection to Discord", exc_info=True)
        return True

    async def _network_lost(self) -> bool:
        return self._restore_enabled and not await self._reachable()

    def _write(self, saved: SavedQueue) -> None:
        if self._held:
            return
        self._revision = None
        try:
            self._revision = musicsave.store(self._bot.db, saved)  # type: ignore[attr-defined]
        except Exception:
            log.exception("could not store the music queue")

    def _snapshot(self) -> SavedQueue | None:
        """The live queue as it would be stored, None when there is none."""
        queue = self._queue
        if queue.current is None:
            return None
        where = self._where()
        if where is not None:
            self._music_channel_id = where.id
        if self._music_channel_id is None:
            return None
        return SavedQueue(
            channel_id=self._music_channel_id,
            current=queue.current,
            position_s=self._position(),
            waiting=tuple(queue.waiting),
            paused_at=self._paused_at if queue.paused else None,
            announced=self._now_playing_posted,
            saved_at=self._wall(),
            attempts=self._restores,
        )

    def _position(self) -> float:
        started = self._queue.started_at
        if started is None:
            return self._queue.position_s
        return max(0.0, self._clock() - started)

    def _save(self) -> None:
        """Store the music as it is now; music that is off clears the store."""
        # A queue still waiting to be restored belongs to the store, not to us.
        if self._held or self._pending is not None:
            return
        if self._queue.current is None:
            self._revision = None
            try:
                musicsave.clear(self._bot.db)  # type: ignore[attr-defined]
            except Exception:
                log.exception("could not clear the stored music queue")
            return
        saved = self._snapshot()
        if saved is not None:
            self._write(saved)

    def _save_position(self) -> None:
        """Store only how far the song has got: a long queue is costly to rewrite."""
        if self._held or self._pending is not None:
            return
        if self._revision is None:
            self._save()
            return
        try:
            musicsave.store_position(
                self._bot.db,  # type: ignore[attr-defined]
                self._revision,
                self._position(),
                self._wall(),
            )
        except Exception:
            log.exception("could not store the music position")

    async def _save_while_playing(self, gen: int) -> None:
        while True:
            await self._sleep(SAVE_EVERY_S)
            if gen != self._gen:
                return
            self.check_session()
            if gen != self._gen:
                return
            self._save_position()

    def _cancel_save_task(self) -> list[asyncio.Task[Any]]:
        task, self._save_task = self._save_task, None
        if task is None:
            return []
        task.cancel()
        return [task]

    async def _prove_restore(self) -> None:
        await self._sleep(RESTORE_PROVEN_S)
        self._restores = 0
        self._save()

    def _why_not_restore(self, saved: SavedQueue) -> str | None:
        """Why `saved` must not come back, or None if it may."""
        now = self._wall()
        if saved.attempts >= MAX_RESTORES:
            return "restoring it failed too often"
        if not -CLOCK_SLACK_S <= now - saved.saved_at < RESTORE_MAX_AGE_S:
            return "it is too old"
        if saved.paused_at is not None and now - saved.paused_at >= PAUSE_LIMIT_S:
            return "its pause ran out"
        guild = self._bot.get_guild(self._bot.config.guild_id)  # type: ignore[attr-defined]
        if guild is None or guild.unavailable:
            return None  # its channel and who is in it aren't known yet
        channel = self._bot.get_channel(saved.channel_id)
        if (
            not isinstance(channel, discord.VoiceChannel)
            or channel.guild.id != self._bot.config.guild_id  # type: ignore[attr-defined]
        ):
            return "its channel is gone"
        if _humans(channel) == 0:
            return "nobody is in its channel"
        if (
            saved.paused_at is None
            and not saved.waiting
            and saved.current.duration_s - saved.position_s < RESTORE_MIN_LEFT_S
        ):
            return "it had all but finished"
        return None

    def _restorable(self) -> SavedQueue | None:
        """The stored queue waiting to be restored; drops it if it no longer may be."""
        self.check_session()
        saved = self._pending
        if saved is None:
            return None
        reason = self._why_not_restore(saved)
        if reason is not None:
            log.info("stored music dropped: %s", reason)
            self._drop_pending()
            return None
        return saved

    def _drop_pending(self) -> None:
        self._pending = None
        self._save()

    async def _restore(self) -> None:
        """Bring `_pending` back, retrying failed connects, until it is dropped."""
        failed = 0
        while not self._held:
            guild = self._bot.get_guild(self._bot.config.guild_id)  # type: ignore[attr-defined]
            if self._lost_client is not None and guild is not None:
                # At once, connected or not: it ends discord.py's own attempts to rejoin.
                async with self._lock:
                    await self._end_lost_session(guild)
            if guild is None or guild.unavailable or not await self._reachable():
                if self._restorable() is None:
                    return
                await self._sleep(RESTORE_WAIT_S)
                continue
            async with self._lock:
                saved = self._restorable()
                if saved is None or self._held:
                    return
                # Stored before trying, so a crash on the way counts, once per run.
                self._write(replace(saved, attempts=saved.attempts + 1))
                try:
                    channel = self._bot.get_channel(saved.channel_id)
                    await self._end_lost_session(channel.guild)  # type: ignore[union-attr]
                    await self._end_stale_session(channel.guild)  # type: ignore[union-attr]
                    vc = await self._join(channel, self._failed_connects)  # type: ignore[arg-type]
                    await self._await_encryption(vc)
                    # /music stop needs no lock and may have come in meanwhile.
                    if self._pending is saved and not self._held:
                        self._bind_session(vc)
                        self._adopt(saved)
                        log.info("restored the music in %s", channel)
                    return
                except Exception as exc:
                    log.warning("could not restore the music: %s", exc, exc_info=True)
                    if self._pending is not saved:
                        return
            if failed >= len(RESTORE_RETRY_PAUSES_S):
                log.warning("stored music dropped: restoring it kept failing")
                self._drop_pending()
                return
            await self._sleep(RESTORE_RETRY_PAUSES_S[failed])
            failed += 1

    async def _end_lost_session(self, guild: discord.Guild) -> None:
        """Disconnect the client a lost connection left, before any new connect.

        Left alone, it can later take the new client's place in discord.py down with it.
        """
        lost, self._lost_client = self._lost_client, None
        if lost is None:
            return
        try:
            await _discard(lost)
            await self._end_stale_session(guild)
        except Exception:
            # Offline, Discord can't be told; the restore leaves the session again.
            log.warning("could not fully drop the lost voice client", exc_info=True)

    async def _end_stale_session(self, guild: discord.Guild) -> None:
        """Leave the voice session a crashed process left behind, before connecting.

        Waits for Discord to confirm, or the late confirmation would be taken
        for a disconnect of the new connection.
        """
        if guild.voice_client is not None:
            return
        state = guild.me.voice
        if state is None or state.channel is None:
            return
        log.info("leaving a stale voice session in %s", state.channel)
        await guild.change_voice_state(channel=None)
        for _ in range(round(RECOVER_S / RECOVER_POLL_S)):
            state = guild.me.voice
            if state is None or state.channel is None:
                return
            await self._sleep(RECOVER_POLL_S)

    def _adopt(self, saved: SavedQueue, extra: list[Track] | None = None) -> None:
        """Make `saved` the queue, with `extra` after it. Panda must be in voice."""
        self._pending = None
        queue = self._queue
        queue.current = saved.current
        queue.waiting = deque([*saved.waiting, *(extra or [])])
        queue.position_s = saved.position_s
        queue.started_at = None
        self._now_playing_posted = saved.announced
        self._music_channel_id = saved.channel_id
        self._restores = saved.attempts + 1
        self._proving_task = asyncio.create_task(self._prove_restore(), name="panda proving")
        if saved.paused_at is not None:
            queue.paused = True
            self._paused_at = saved.paused_at
            left = PAUSE_LIMIT_S - max(0.0, self._wall() - saved.paused_at)
            self._pause_task = asyncio.create_task(self._pause_expired(left), name="panda pause")
        elif saved.current.duration_s - saved.position_s < RESTORE_MIN_LEFT_S:
            self._begin_next()
        else:
            self._gen += 1
            self._music_task = asyncio.create_task(
                self._play_current(self._gen, offset=saved.position_s, resumed=True),
                name="panda music",
            )
        self._save()

    async def announce(self, text: str) -> None:
        """Say `text` publicly in #panda-music. A failure is logged, never raised."""
        try:
            await self._announce(text)
        except Exception as exc:
            log.warning("could not announce %r: %s", text, exc)

    async def _post_to_music(self, text: str) -> None:
        channel_id = music_channel_id(self._bot.db)  # type: ignore[attr-defined]
        channel = self._bot.get_channel(channel_id) if channel_id is not None else None
        if channel is None or not hasattr(channel, "send"):
            log.warning("could not post %r: #panda-music is unknown", text)
            return
        try:
            await channel.send(text, suppress_embeds=True)  # type: ignore[union-attr]
        except discord.HTTPException as exc:
            log.warning("could not post to #panda-music: %s", exc)

    async def _join(
        self, channel: discord.abc.Connectable, failures: int, *, free_only: bool = False
    ) -> discord.VoiceClient:
        """Make sure Panda is connected in `channel`, connecting or moving.

        With `free_only`, raises `_Busy` instead of moving Panda out of another
        channel that has humans in it once any wait for a reconnecting client ends.

        `failures` is the failed-connect count from before the caller waited for
        the lock; a different count now means a connect failed while it waited.
        """
        if self._closed:
            raise VoiceError(CONNECT_FAILED)
        if not isinstance(channel, discord.VoiceChannel):
            raise VoiceError(NOT_A_VOICE_CHANNEL)
        if self._failed_connects != failures:
            log.info("not connecting to %s: a connect failed while this waited", channel)
            raise VoiceError(CONNECT_FAILED)

        await self._end_lost_session(channel.guild)
        vc = await self._recovered_client(channel.guild)
        where = self._where()
        if vc is not None and vc.is_connected() and where is not None and where.id == channel.id:
            return vc
        if free_only and where is not None and where.id != channel.id and _humans(where) > 0:
            raise _Busy

        self._check_can_join(channel)
        try:
            if vc is not None and not vc.is_connected():
                log.info("discarding a voice client that did not reconnect in %.0f s", RECOVER_S)
                await vc.disconnect(force=True)
                vc = None
            if vc is None:
                vc = await channel.connect(timeout=CONNECT_TIMEOUT_S, reconnect=True)
                log.info("joined %s", channel)
            else:
                await vc.move_to(channel, timeout=CONNECT_TIMEOUT_S)
                log.info("moved to %s", channel)
        except Exception:
            log.exception("could not connect to %s", channel)
            self._failed_connects += 1
            await self._discard_failed(channel.guild)
            raise VoiceError(CONNECT_FAILED) from None

        # move_to logs and returns on timeout instead of raising.
        where = self._where()
        if not vc.is_connected() or where is None or where.id != channel.id:
            log.error(
                "voice did not settle in %s (connected=%s, in %s)",
                channel,
                vc.is_connected(),
                where,
            )
            self._failed_connects += 1
            raise VoiceError(CONNECT_FAILED)

        self._evaluate()
        return vc

    def _load(self, sound_id: int, kind: audio.Kind) -> tuple[bytes, ...]:
        try:
            return self._packets.get(sound_id, kind)
        except (OSError, OggError):
            log.exception("could not load sound %d", sound_id)
            raise VoiceError(PLAY_FAILED) from None

    def _start(self, vc: discord.VoiceClient, packets: tuple[bytes, ...], sound_id: int) -> None:
        source = audio.PacketSource(packets)
        try:
            # stop() then play() would overlap the old player thread with the
            # new one, putting its trailing silence into the new clip.
            if vc.is_playing():
                vc.source = source
            # The player can finish between the check and the swap.
            if not vc.is_playing():
                vc.play(source)
        except discord.ClientException:
            log.exception("could not start sound %d", sound_id)
            raise VoiceError(CONNECT_FAILED) from None
        log.debug("playing sound %d in %s", sound_id, vc.channel)

    async def _await_joiner(self, vc: discord.VoiceClient, member: discord.Member) -> None:
        """Wait up to JOINER_WAIT_S for `member` to be in the encryption group.

        Plays anyway after that: a late handshake costs the joiner their own
        entrance, but everyone else still hears it.
        """
        for _ in range(round(JOINER_WAIT_S / RECOVER_POLL_S)):
            if _joiner_keyed(vc, member.id):
                return
            await self._sleep(RECOVER_POLL_S)
        log.info("playing %s's entrance before they were in the encryption group", member)

    async def _await_encryption(self, vc: discord.VoiceClient) -> None:
        """Wait up to ENCRYPTION_WAIT_S for end-to-end voice encryption keys.

        Plays anyway after that, so a stuck handshake still leaves the clicker
        with a green ring and a log line rather than nothing at all.
        """
        for _ in range(round(ENCRYPTION_WAIT_S / RECOVER_POLL_S)):
            if _encryption_ready(vc):
                return
            await self._sleep(RECOVER_POLL_S)
        log.warning("playing in %s before voice encryption was ready", vc.channel)

    async def _recovered_client(self, guild: discord.Guild) -> discord.VoiceClient | None:
        """The guild's voice client, given up to RECOVER_S to finish reconnecting.

        Returns it connected, still not connected (dead), or None if discord.py
        removed it meanwhile.
        """
        for _ in range(round(RECOVER_S / RECOVER_POLL_S)):
            vc: discord.VoiceClient | None = guild.voice_client  # type: ignore[assignment]
            if vc is None or vc.is_connected():
                return vc
            await self._sleep(RECOVER_POLL_S)
        return guild.voice_client  # type: ignore[return-value]

    def _is_sign(self, channel: discord.VoiceChannel) -> bool:
        db = self._bot.db  # type: ignore[attr-defined]
        return channel.id in (
            stored_id(db, STATS_CHANNEL_KEY),
            stored_id(db, EVENT_SIGN_CHANNEL_KEY),
        )

    def _check_can_join(self, channel: discord.VoiceChannel) -> None:
        # An admin can join these, and Panda has Connect there only to rename them.
        if self._is_sign(channel):
            raise VoiceError(CANT_JOIN.format(channel=channel.mention))
        perms = channel.permissions_for(channel.guild.me)
        # Discord admits only move_members holders to a full channel; anyone else's
        # connect just times out.
        full = (
            channel.user_limit > 0
            and len(channel.members) >= channel.user_limit
            and not perms.move_members
        )
        if not (perms.connect and perms.speak) or full:
            raise VoiceError(CANT_JOIN.format(channel=channel.mention))

    async def _discard_failed(self, guild: discord.Guild) -> None:
        # A leftover half-connection would make the next connect() fail with
        # "already connected".
        vc = guild.voice_client
        if vc is not None and not vc.is_connected():  # type: ignore[attr-defined]
            await self._disconnect(vc)  # type: ignore[arg-type]

    async def _disconnect(self, vc: discord.VoiceClient) -> None:
        # Without force, discord.py skips cleanup for a client that isn't fully
        # connected, leaving it registered and blocking reconnects.
        self._music_reset()
        try:
            await vc.disconnect(force=True)
        except Exception:
            log.exception("error disconnecting from voice")
        self._evaluate()

    def _evaluate(self) -> None:
        # Synchronous, so it can't interleave with anything and needs no lock.
        where = self._where()
        if where is None or _humans(where) > 0:
            self._cancel_timer()
            return
        if self._timer is not None and self._timer_channel_id == where.id:
            return
        # A timer for a channel Panda was moved out of restarts for this one.
        self._cancel_timer()
        self._timer_channel_id = where.id
        self._timer = asyncio.create_task(
            self._auto_leave(where.id), name="panda auto-leave"
        )
        log.debug("%s is empty; leaving in %.0f s", where, AUTO_LEAVE_S)

    def _cancel_timer(self) -> None:
        timer = self._timer
        self._timer = None
        self._timer_channel_id = None
        # The timer re-evaluates from inside itself; cancelling it there would abort it.
        if timer is not None and timer is not asyncio.current_task():
            timer.cancel()

    async def _auto_leave(self, channel_id: int) -> None:
        await self._sleep(AUTO_LEAVE_S)
        async with self._lock:
            if self._timer is not asyncio.current_task():
                return
            # Detach first: our own disconnect fires a voice state update whose
            # re-evaluation must not cancel this task mid-disconnect.
            self._timer = None
            self._timer_channel_id = None
            where = self._where()
            vc = self._voice_client()
            if vc is None or where is None or where.id != channel_id or _humans(where) > 0:
                self._evaluate()
                return
            log.info("leaving %s: nobody there for %.0f s", where, AUTO_LEAVE_S)
            await self._disconnect(vc)
