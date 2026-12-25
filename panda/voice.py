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
A generation counter tells a song that ended on its own (advance the queue) from
one that was skipped or stopped (already handled): the `after` callback runs on
discord.py's player thread, possibly long after the song it belongs to is gone.
"""

from __future__ import annotations

import asyncio
import logging
import random
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import discord
from discord.ext import commands
from discord.oggparse import OggError

from . import audio
from .checks import music_channel_id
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
    ) -> None:
        self._bot = bot
        self._packets = packets
        self._sleep = sleep
        self.resolver: Resolver = resolver if resolver is not None else YtDlpResolver()
        self._announce = announce if announce is not None else self._post_to_music
        self._shuffler = shuffler
        self._clock = clock
        self._queue = MusicQueue()
        self._gen = 0
        self._failures = 0
        # A single video's stream from its lookup: (video id, stream, clock reading).
        self._kept: tuple[str, Stream, float] | None = None
        self._music_task: asyncio.Task[None] | None = None
        self._prefetch: _Prefetch | None = None
        self._lock = asyncio.Lock()
        self._timer: asyncio.Task[None] | None = None
        self._timer_channel_id: int | None = None
        self._closed = False
        self._failed_connects = 0
        self._entrances: set[asyncio.Task[None]] = set()
        self._latest_entrance: dict[int, int] = {}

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
        if self._queue.on:
            raise VoiceError(MUSIC_PLAYING)
        # Before connecting, so a broken clip doesn't drag Panda in to play nothing.
        packets = self._load(sound_id, "board")
        failures = self._failed_connects
        async with self._lock:
            if self._queue.on:
                raise VoiceError(MUSIC_PLAYING)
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
                if self._queue.on:
                    log.info("not playing %s's entrance: music is playing", member)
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
                if self._queue.on:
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
            vc = self._voice_client()
            if vc is None:
                self._cancel_timer()
                self._music_reset()
                return None, False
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
            return channel, stopped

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
        self._evaluate()
        if self._queue.on and self._where() is None:
            log.info("music stopped: Panda is no longer in a voice channel")
            self._music_reset()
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
        Called on shutdown."""
        self._closed = True
        timer = self._timer
        self._cancel_timer()
        pending = [
            *self._entrances,
            *([timer] if timer is not None else []),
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
        """Whether a song is playing or any is queued."""
        return self._queue.on

    @property
    def music_channel(self) -> discord.VoiceChannel | discord.StageChannel | None:
        """The channel the music is in, None when music is off."""
        return self._where() if self._queue.on else None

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
            if stream is not None:
                self._kept = (tracks[0].video_id, stream, self._clock())
            place = self._queue.add(tracks)
            if was_on:
                self._ensure_prefetch()
            else:
                self._begin_current()
            return place

    def skip_music(self) -> Track | None:
        """Skip the current song. Returns it, or None when music is off."""
        track = self._queue.current
        if track is None:
            return None
        started = self._queue.started_at
        if started is not None and self._clock() - started >= EARLY_FAILURE_S:
            self._failures = 0
        self._stop_player()
        self._begin_next()
        return track

    def stop_music(self) -> bool:
        """Stop the music and clear the queue. False when music was off."""
        if not self._queue.on:
            return False
        self._music_reset()
        return True

    def shuffle_music(self) -> bool:
        """Shuffle the waiting songs. False when fewer than two are waiting."""
        if not self._queue.shuffle(self._shuffler):
            return False
        self._ensure_prefetch()
        return True

    def music_snapshot(self) -> tuple[Track, float, list[Track]] | None:
        """(current song, seconds left in it, waiting songs), None when music is off."""
        track = self._queue.current
        if track is None:
            return None
        started = self._queue.started_at
        left = track.duration_s if started is None else track.duration_s - (self._clock() - started)
        return track, max(0.0, left), list(self._queue.waiting)

    def _begin_current(self) -> None:
        self._gen += 1
        self._music_task = asyncio.create_task(
            self._play_current(self._gen), name="panda music"
        )

    def _begin_next(self) -> None:
        self._cancel_music_task()
        self._gen += 1
        if self._queue.advance() is None:
            log.info("music finished")
            self._failures = 0
            self._cancel_prefetch()
            return
        self._music_task = asyncio.create_task(
            self._play_current(self._gen), name="panda music"
        )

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
        cancelled = self._cancel_music_task()
        prefetch = self._prefetch
        self._cancel_prefetch()
        if prefetch is not None:
            cancelled.append(prefetch.task)
        return cancelled

    def _cancel_music_task(self) -> list[asyncio.Task[Any]]:
        task = self._music_task
        self._music_task = None
        # The task can reach here itself (a song failing at its turn).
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

    async def _stream_for(self, track: Track) -> Stream:
        kept, self._kept = self._kept, None
        if (
            kept is not None
            and kept[0] == track.video_id
            and self._clock() - kept[2] < STREAM_URL_MAX_AGE_S
        ):
            return kept[1]
        prefetch = self._prefetch
        if prefetch is not None and prefetch.video_id == track.video_id:
            self._prefetch = None
            stream = await prefetch.task
            if stream is not None and self._clock() - prefetch.started < STREAM_URL_MAX_AGE_S:
                return stream
        return await self.resolver.stream(track.video_id)

    async def _play_current(self, gen: int) -> None:
        """Start the current song, or skip it with a note if it can't be played."""
        track = self._queue.current
        if track is None or gen != self._gen:
            return
        try:
            stream = await self._stream_for(track)
            async with self._lock:
                if gen != self._gen:
                    return
                vc = self._voice_client()
                if vc is not None and not vc.is_connected():
                    vc = await self._recovered_client(vc.guild)
                    if gen != self._gen:
                        return
                if vc is None or not vc.is_connected() or self._where() is None:
                    log.info("music stopped: Panda is no longer connected")
                    self._music_reset()
                    return
                await self._await_encryption(vc)
                if gen != self._gen:
                    return
                self._start_music(vc, stream, gen)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.warning("could not play %s: %s", track.video_id, exc, exc_info=True)
            await self._song_failed(gen, track)
            return
        if gen != self._gen:
            return
        await self._announce(
            NOW_PLAYING.format(
                title=display_title(track.title),
                length=format_length(track.duration_s),
                member=mention(track.requester_id),
            )
        )
        self._ensure_prefetch()

    async def _song_failed(self, gen: int, track: Track) -> None:
        """Count a failed song, then skip it with a note, or give up after three in a row."""
        if gen != self._gen:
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

    def _start_music(self, vc: discord.VoiceClient, stream: Stream, gen: int) -> None:
        headers = "".join(
            f"{k}: {str(v).replace(chr(13), '').replace(chr(10), '')}\r\n"
            for k, v in stream.headers.items()
        )
        before = MUSIC_BEFORE_OPTIONS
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
        self._queue.started_at = self._clock()

    def _on_track_end(self, gen: int, error: Exception | None) -> None:
        if gen != self._gen or self._closed:
            return
        if self._where() is None:
            # discord.py stops the player when Panda is disconnected, which can
            # land before the voice state update that resets the music.
            log.info("music stopped: Panda is no longer in a voice channel")
            self._music_reset()
            return
        if error is not None:
            log.warning("music player stopped with an error: %s", error)
        track = self._queue.current
        started = self._queue.started_at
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

    def _check_can_join(self, channel: discord.VoiceChannel) -> None:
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
