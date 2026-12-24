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
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

import discord
from discord.ext import commands
from discord.oggparse import OggError

from . import audio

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


class VoiceError(Exception):
    """A voice failure the user should hear about. `message` is the exact text."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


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
    ) -> None:
        self._bot = bot
        self._packets = packets
        self._sleep = sleep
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
        # Before connecting, so a broken clip doesn't drag Panda in to play nothing.
        packets = self._load(sound_id, "board")
        failures = self._failed_connects
        async with self._lock:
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
        """Join or move to `channel` and return it. Raises `VoiceError`."""
        failures = self._failed_connects
        async with self._lock:
            await self._join(channel, failures)
            assert isinstance(channel, discord.VoiceChannel)  # _join checked
            return channel

    async def leave(self) -> discord.VoiceChannel | discord.StageChannel | None:
        """Disconnect. Returns the channel left, or None if Panda wasn't in one."""
        async with self._lock:
            self._cancel_timer()
            vc = self._voice_client()
            if vc is None:
                return None
            channel = self.channel
            await self._disconnect(vc)
            log.info("left %s on request", channel)
            return channel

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
        """Cancel the auto-leave timer and pending entrances, and disconnect.
        Called on shutdown."""
        self._closed = True
        timer = self._timer
        self._cancel_timer()
        pending = [*self._entrances, *([timer] if timer is not None else [])]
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
