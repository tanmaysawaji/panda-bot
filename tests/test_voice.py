"""voice.py and the /panda summon and leave commands against fake Discord objects and a fake clock.

The fakes model just what VoiceManager reads: the guild's cached voice states
(Panda's own included), the registered voice client, channel permissions and
membership. Connecting, moving and disconnecting update those the way Discord
would, so the manager's "where am I, per Discord" logic is exercised for real.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import discord
import pytest
from discord.oggparse import OggError

from panda import voice as voice_mod
from panda.audio import PacketSource
from panda.commands.meta import Meta
from panda.db import Database
from panda.voice import (
    AUTO_LEAVE_S,
    CONNECT_FAILED,
    NOT_A_VOICE_CHANNEL,
    PLAY_FAILED,
    VoiceError,
    VoiceManager,
)

PANDA_ID = 1
GUILD_ID = 5000


class FakeClock:
    """Replaces asyncio.sleep; time moves only when a test calls `advance`."""

    def __init__(self) -> None:
        self.now = 0.0
        self._sleepers: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, delay: float) -> None:
        fut: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._sleepers.append((self.now + delay, fut))
        await fut

    @property
    def pending(self) -> int:
        return sum(1 for _, f in self._sleepers if not f.done())

    async def advance(self, seconds: float) -> None:
        """Move time forward, waking sleepers in order, including ones that start
        sleeping along the way (a polling loop wakes once per interval)."""
        target = self.now + seconds
        await settle()  # let tasks created just before this start sleeping first
        while True:
            # The tolerance absorbs float drift from repeated 0.1 s polls.
            due = [d for d, f in self._sleepers if not f.done() and d <= target + 1e-9]
            if not due:
                break
            self.now = min(due)
            for d, f in self._sleepers:
                if d <= self.now and not f.done():
                    f.set_result(None)
            self._sleepers = [(d, f) for d, f in self._sleepers if not f.done()]
            await settle()
        self.now = max(self.now, target)
        await settle()


async def settle() -> None:
    for _ in range(20):
        await asyncio.sleep(0)


class FakeMember:
    def __init__(self, member_id: int, *, bot: bool = False) -> None:
        self.id = member_id
        self.bot = bot
        self.voice: SimpleNamespace | None = None


class FakeGuild:
    def __init__(self, clock: FakeClock | None = None, guild_id: int = GUILD_ID) -> None:
        self.id = guild_id
        self.unavailable = False
        # Drives the fakes' own delays (slow connects, reconnecting clients).
        self.clock = clock or FakeClock()
        self.me = FakeMember(PANDA_ID, bot=True)
        self.members: dict[int, FakeMember] = {PANDA_ID: self.me}
        self.voice_client: FakeVoiceClient | None = None
        self.bot = FakeBot(self)
        # Set to dispatch Panda's own voice state update mid-disconnect, as the gateway does.
        self.listener: Any = None

    def place(self, member: FakeMember, channel: Any) -> None:
        """Put a member in a channel (None: out of voice), as Discord's cache would."""
        self.members[member.id] = member
        member.voice = SimpleNamespace(channel=channel) if channel is not None else None


class FakeBot:
    def __init__(self, guild: FakeGuild) -> None:
        self._guild = guild
        self.config = SimpleNamespace(guild_id=GUILD_ID)
        self.settings: dict[str, str] = {}
        self.db: Any = SimpleNamespace(
            get_setting=self.settings.get,
            set_setting=self.settings.__setitem__,
            delete_setting=lambda key: self.settings.pop(key, None),
        )
        self.channels: dict[int, Any] = {}

    def get_channel(self, channel_id: int) -> Any:
        return self.channels.get(channel_id)

    def get_guild(self, guild_id: int) -> Any:
        return self._guild

    @property
    def voice_clients(self) -> list[FakeVoiceClient]:
        vc = self._guild.voice_client
        return [vc] if vc is not None else []


class Perms:
    def __init__(self, connect: bool = True, speak: bool = True, move: bool = False):
        self.connect = connect
        self.speak = speak
        self.move_members = move


def _channel_init(self: Any, guild: FakeGuild, channel_id: int, user_limit: int) -> None:
    self.guild = guild
    self.id = channel_id
    self.name = f"vc{channel_id}"
    self.user_limit = user_limit
    self.perms = Perms()
    self.connect_error: BaseException | None = None
    self.connect_gate: asyncio.Event | None = None
    self.connect_delay = 0.0  # fake-clock seconds the handshake takes
    self.connect_kwargs: dict[str, Any] = {}
    self.dave: Any = None  # the encryption state a client connecting here gets
    self.log: list[str] = []


class FakeVoiceChannel(discord.VoiceChannel):
    """Passes isinstance(…, discord.VoiceChannel) without a gateway payload."""

    def __init__(self, guild: FakeGuild, channel_id: int, *, user_limit: int = 0) -> None:
        _channel_init(self, guild, channel_id, user_limit)

    @property
    def members(self) -> list[FakeMember]:  # type: ignore[override]
        return [
            m
            for m in self.guild.members.values()
            if m.voice is not None and m.voice.channel is self
        ]

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    def __repr__(self) -> str:
        return f"<FakeVoiceChannel {self.id}>"

    def permissions_for(self, obj: Any, /) -> Perms:  # type: ignore[override]
        return self.perms

    async def connect(self, **kwargs: Any) -> FakeVoiceClient:  # type: ignore[override]
        self.log.append("connect")
        self.connect_kwargs = kwargs
        if self.guild.voice_client is not None:
            raise discord.ClientException("Already connected to a voice channel.")
        vc = FakeVoiceClient(self)
        self.guild.voice_client = vc
        if self.connect_gate is not None:
            await self.connect_gate.wait()
        if self.connect_delay:
            await self.guild.clock.sleep(self.connect_delay)
        if self.connect_error is not None:
            # discord.py tears the client down itself after a failed connect.
            self.guild.voice_client = None
            raise self.connect_error
        vc.connected = True
        vc._connection = self.dave
        self.guild.place(self.guild.me, self)
        return vc


class FakeStageChannel(discord.StageChannel):
    def __init__(self, guild: FakeGuild, channel_id: int) -> None:
        _channel_init(self, guild, channel_id, 0)

    @property
    def mention(self) -> str:
        return f"<#{self.id}>"

    @property
    def members(self) -> list[FakeMember]:  # type: ignore[override]
        return []

    async def connect(self, **kwargs: Any) -> Any:  # type: ignore[override]
        raise AssertionError("must not connect to a stage channel")


class FakeVoiceClient:
    """discord.py's VoiceClient as far as the manager uses it.

    Like the real one, a finished clip leaves its player in place but not
    playing, and `source = ...` swaps a clip into the running player.
    """

    def __init__(self, channel: Any) -> None:
        self.channel = channel
        self.connected = False
        self.playing = False
        self.has_player = False
        self.calls: list[str] = []
        self.sources: list[Any] = []
        self.pending_after: Any = None
        self.move_error: BaseException | None = None
        self.move_silently_fails = False
        # move_to returns (as on its timeout) while the client is still reconnecting.
        self.move_drops_for: float | None = None
        self.play_error: BaseException | None = None
        # The playing clip ends just as a new one is swapped in.
        self.ends_during_swap = False

    @property
    def guild(self) -> FakeGuild:
        return self.channel.guild

    def is_connected(self) -> bool:
        return self.connected

    def is_playing(self) -> bool:
        return self.playing

    def is_paused(self) -> bool:
        return False

    def fire_after(self, error: Exception | None = None) -> None:
        """Run the playing source's `after` callback, as the player thread does."""
        after, self.pending_after = self.pending_after, None
        if after is not None:
            after(error)

    def stop(self) -> None:
        self.calls.append("stop")
        self.playing = False
        self.has_player = False
        self.fire_after()

    def play(self, source: Any, *, after: Any = None) -> None:
        self.calls.append("play")
        if self.play_error is not None:
            raise self.play_error
        if self.playing:
            raise discord.ClientException("Already playing audio.")
        self.playing = True
        self.has_player = True
        self.sources.append(source)
        self.pending_after = after

    @property
    def source(self) -> Any:
        return self.sources[-1] if self.has_player else None

    @source.setter
    def source(self, value: Any) -> None:
        self.calls.append("swap")
        if not self.has_player:
            raise ValueError("Not playing anything.")
        if self.ends_during_swap:
            self.playing = False
            return
        self.sources.append(value)

    def drop(self, seconds: float) -> None:
        """Report not connected, as discord.py does mid-move or mid-resume, and
        come back after `seconds` on the guild's clock."""
        self.connected = False

        async def come_back() -> None:
            await self.guild.clock.sleep(seconds)
            self.connected = True

        asyncio.get_running_loop().create_task(come_back())

    async def move_to(self, channel: Any, *, timeout: float | None = 30.0) -> None:
        self.calls.append(f"move:{channel.id}")
        if self.move_error is not None:
            raise self.move_error
        if self.move_silently_fails:
            return
        self.channel = channel
        self.guild.place(self.guild.me, channel)
        if self.move_drops_for is not None:
            self.drop(self.move_drops_for)

    async def disconnect(self, *, force: bool = False) -> None:
        self.calls.append(f"disconnect:{force}")
        guild = self.guild
        self.connected = False
        self.playing = False
        guild.place(guild.me, None)
        # The real disconnect calls stop(), which ends the player and its `after`.
        self.fire_after()
        if guild.listener is not None:
            asyncio.create_task(guild.listener(guild.me, None, None))
            await settle()
        if guild.voice_client is self:
            guild.voice_client = None


class FakePackets:
    def __init__(self) -> None:
        self.error: BaseException | None = None
        self.loaded: list[tuple[int, str]] = []

    def get(self, sound_id: int, kind: str) -> tuple[bytes, ...]:
        self.loaded.append((sound_id, kind))
        if self.error is not None:
            raise self.error
        return (b"a", b"b")


@pytest.fixture
def guild(clock: FakeClock) -> FakeGuild:
    return FakeGuild(clock)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def packets() -> FakePackets:
    return FakePackets()


@pytest.fixture
def manager(guild: FakeGuild, packets: FakePackets, clock: FakeClock) -> VoiceManager:
    return VoiceManager(
        guild.bot, packets, sleep=clock.sleep  # type: ignore[arg-type]
    )


def human(guild: FakeGuild, member_id: int, channel: Any) -> FakeMember:
    member = FakeMember(member_id)
    guild.place(member, channel)
    return member


def finished(task: asyncio.Task[Any]) -> Any:
    """The task's result, failing (rather than hanging) if it is still waiting."""
    assert task.done(), "still waiting"
    return task.result()


async def update(manager: VoiceManager, member: FakeMember) -> None:
    """Dispatch a voice state update that isn't an arrival from outside voice."""
    state = SimpleNamespace(channel=member.voice.channel if member.voice else None)
    await manager.on_voice_state_update(member, state, state)  # type: ignore[arg-type]
    await settle()


# play / summon / leave


async def test_play_connects_when_disconnected(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play(a, 7)
    vc = guild.voice_client
    assert a.log == ["connect"]
    assert a.connect_kwargs["timeout"] == voice_mod.CONNECT_TIMEOUT_S == 7.0
    assert vc.calls == ["play"]
    assert isinstance(vc.sources[0], PacketSource)
    assert manager.channel is a


async def test_a_click_loads_the_board_copy(manager, guild, packets):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play(a, 4)
    assert packets.loaded == [(4, "board")]


async def test_play_moves_when_elsewhere(manager, guild):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 100, a)
    human(guild, 101, b)
    await manager.play(a, 1)
    vc = guild.voice_client
    await manager.play(b, 2)
    assert guild.voice_client is vc
    assert a.log == ["connect"] and b.log == []
    assert vc.calls == ["play", "move:20", "swap"]
    assert manager.channel is b


async def test_cut_off_swaps_into_the_running_player(manager, guild):
    # stop() then play() would overlap two player threads; see the module's play().
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play(a, 1)
    vc = guild.voice_client
    assert vc.is_playing()
    await manager.play(a, 2)
    assert a.log == ["connect"]
    assert vc.calls == ["play", "swap"]
    assert len(vc.sources) == 2 and vc.sources[0] is not vc.sources[1]
    assert isinstance(vc.source, PacketSource) and vc.source is vc.sources[1]


async def test_play_after_the_clip_finished_starts_a_player(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play(a, 1)
    vc = guild.voice_client
    vc.playing = False  # the clip ran out; the finished player is still attached
    await manager.play(a, 2)
    assert vc.calls == ["play", "play"]


async def test_clip_ending_during_the_swap_still_plays(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play(a, 1)
    vc = guild.voice_client
    vc.ends_during_swap = True
    await manager.play(a, 2)
    assert vc.calls == ["play", "swap", "play"]
    assert vc.is_playing() and len(vc.sources) == 2


@pytest.mark.parametrize("error", [OSError("missing"), OggError("corrupt")])
async def test_unloadable_clip(manager, guild, packets, error):
    a = FakeVoiceChannel(guild, 10)
    packets.error = error
    with pytest.raises(VoiceError) as info:
        await manager.play(a, 1)
    assert info.value.message == PLAY_FAILED == "I couldn't play that sound."
    assert a.log == []


@pytest.mark.parametrize(
    "perms",
    [Perms(connect=False), Perms(speak=False)],
    ids=["no-connect", "no-speak"],
)
async def test_missing_permission(manager, guild, perms):
    a = FakeVoiceChannel(guild, 10)
    a.perms = perms
    with pytest.raises(VoiceError) as info:
        await manager.play(a, 1)
    assert info.value.message == "I can't join <#10>."
    assert a.log == []


@pytest.mark.parametrize("key", ["stats_channel_id", "event_sign_channel_id"])
async def test_panda_never_joins_the_locked_signs(manager, guild, key):
    # It has Connect there, but only to be allowed to rename them.
    sign = FakeVoiceChannel(guild, 10)
    guild.bot.settings[key] = "10"
    for join in (manager.play(sign, 1), manager.summon(sign)):
        with pytest.raises(VoiceError) as info:
            await join
        assert info.value.message == "I can't join <#10>."
    assert sign.log == []


async def test_full_channel(manager, guild):
    a = FakeVoiceChannel(guild, 10, user_limit=1)
    human(guild, 100, a)
    with pytest.raises(VoiceError) as info:
        await manager.summon(a)
    assert info.value.message == "I can't join <#10>."
    a.perms = Perms(move=True)
    assert await manager.summon(a) is a


async def test_stage_channel(manager, guild):
    stage = FakeStageChannel(guild, 30)
    for op in (manager.play(stage, 1), manager.summon(stage)):
        with pytest.raises(VoiceError) as info:
            await op
        assert info.value.message == NOT_A_VOICE_CHANNEL
    assert NOT_A_VOICE_CHANNEL == "I can only play in regular voice channels."


@pytest.mark.parametrize(
    "error", [TimeoutError(), discord.ClientException("x"), RuntimeError("x")]
)
async def test_connect_failure(manager, guild, error, caplog):
    a = FakeVoiceChannel(guild, 10)
    a.connect_error = error
    with pytest.raises(VoiceError) as info:
        await manager.play(a, 1)
    assert info.value.message == CONNECT_FAILED
    assert CONNECT_FAILED == "I couldn't connect to voice. Try again in a moment."
    assert any(r.exc_info for r in caplog.records)
    # The next attempt starts clean.
    a.connect_error = None
    await manager.play(a, 1)
    assert manager.channel is a


async def test_move_failure(manager, guild):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 100, a)
    await manager.summon(a)
    guild.voice_client.move_error = TimeoutError()
    with pytest.raises(VoiceError) as info:
        await manager.summon(b)
    assert info.value.message == CONNECT_FAILED


async def test_move_timeout_that_does_not_raise(manager, guild):
    # discord.py's move_to logs and returns on timeout; Panda never arrived.
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc.move_silently_fails = True
    with pytest.raises(VoiceError) as info:
        await manager.play(b, 1)
    assert info.value.message == CONNECT_FAILED
    assert "play" not in vc.calls


async def test_play_failing_after_join(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    guild.voice_client.play_error = discord.ClientException("Not connected to voice.")
    with pytest.raises(VoiceError) as info:
        await manager.play(a, 1)
    assert info.value.message == CONNECT_FAILED


async def test_dead_voice_client_is_replaced_after_the_recovery_wait(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    stale = guild.voice_client
    stale.connected = False
    click = asyncio.create_task(manager.play(a, 1))
    await clock.advance(voice_mod.RECOVER_S - 0.2)
    assert not click.done() and stale.calls == []
    await clock.advance(0.2)
    finished(click)
    assert stale.calls[0] == "disconnect:True"
    assert guild.voice_client is not stale
    assert a.log == ["connect", "connect"]


async def test_external_drag_is_waited_out(manager, guild, clock):
    # discord.py moves the cache first, then re-handshakes with the new voice server.
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 100, a)
    human(guild, 101, b)
    await manager.summon(a)
    vc = guild.voice_client
    guild.place(guild.me, b)
    vc.channel = b
    vc.drop(1.0)
    click = asyncio.create_task(manager.play(b, 1))
    await clock.advance(0.5)
    assert not click.done()
    await clock.advance(0.5 + voice_mod.RECOVER_POLL_S)
    finished(click)
    assert guild.voice_client is vc
    assert vc.calls == ["play"]
    assert a.log == ["connect"] and b.log == []


async def test_resume_is_waited_out(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.play(a, 1)
    vc = guild.voice_client
    vc.drop(2.5)
    click = asyncio.create_task(manager.play(a, 2))
    await clock.advance(2.5 + voice_mod.RECOVER_POLL_S)
    finished(click)
    assert vc.calls == ["play", "swap"]
    assert a.log == ["connect"]


async def test_own_move_still_reconnecting_is_waited_out(manager, guild, clock):
    # move_to returned on its timeout; discord.py finishes the move a moment later.
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 100, a)
    human(guild, 101, b)
    await manager.summon(a)
    vc = guild.voice_client
    vc.move_drops_for = 1.0
    with pytest.raises(VoiceError):
        await manager.play(b, 1)
    click = asyncio.create_task(manager.play(b, 2))
    await clock.advance(1.0 + voice_mod.RECOVER_POLL_S)
    finished(click)
    assert guild.voice_client is vc
    assert vc.calls == ["move:20", "play"]
    assert a.log == ["connect"] and b.log == []


async def test_client_removed_during_the_wait_connects_at_once(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    # Disconnected by someone else: discord.py tears its client down shortly after.
    guild.place(guild.me, None)
    vc.connected = False
    click = asyncio.create_task(manager.play(a, 1))
    await clock.advance(0.3)
    assert not click.done()
    guild.voice_client = None
    await clock.advance(0.1)
    finished(click)
    assert a.log == ["connect", "connect"]
    assert vc.calls == []


async def test_summon_returns_channel(manager, guild):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 100, a)
    assert await manager.summon(a) is a
    assert await manager.summon(a) is a
    assert guild.voice_client.calls == []
    human(guild, 101, b)
    assert await manager.summon(b) is b
    assert guild.voice_client.calls == ["move:20"]


async def test_leave(manager, guild):
    assert await manager.leave() is None
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    assert await manager.leave() is a
    assert vc.calls == ["disconnect:True"]
    assert manager.channel is None
    assert await manager.leave() is None


async def test_follows_external_move_and_disconnect(manager, guild):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 100, a)
    human(guild, 101, b)
    await manager.summon(a)
    vc = guild.voice_client
    # A mod drags Panda to b. Discord's cache moves first; vc.channel lags.
    guild.place(guild.me, b)
    assert manager.channel is b
    await manager.play(b, 1)
    assert vc.calls == ["play"]
    # Disconnected by someone else: Discord says nowhere, before the client is gone.
    guild.place(guild.me, None)
    await update(manager, guild.me)
    assert manager.channel is None
    vc.connected = False
    guild.voice_client = None
    await manager.play(b, 1)
    assert manager.channel is b


async def test_lock_serializes_operations(manager, guild):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 100, a)
    human(guild, 101, b)
    a.connect_gate = asyncio.Event()
    first = asyncio.create_task(manager.play(a, 1))
    await settle()
    second = asyncio.create_task(manager.play(b, 2))
    third = asyncio.create_task(manager.leave())
    await settle()
    vc = guild.voice_client
    # The second click waits for the first connect instead of racing it.
    assert a.log == ["connect"] and b.log == []
    assert vc.calls == []
    a.connect_gate.set()
    left = await asyncio.gather(first, second, third)
    assert vc.calls == ["play", "move:20", "swap", "disconnect:True"]
    assert left[2] is b


async def test_queued_operations_fail_fast_after_a_failed_connect(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    a.connect_delay = 2 * voice_mod.CONNECT_TIMEOUT_S
    a.connect_error = TimeoutError()
    first = asyncio.create_task(manager.play(a, 1))
    await settle()
    queued = [asyncio.create_task(manager.play(a, i)) for i in range(2, 8)]
    queued.append(asyncio.create_task(manager.summon(a)))
    await settle()
    await clock.advance(2 * voice_mod.CONNECT_TIMEOUT_S)
    assert first.done() and all(t.done() for t in queued)
    for task in [first, *queued]:
        assert isinstance(task.exception(), VoiceError)
        assert task.exception().message == CONNECT_FAILED
    assert a.log == ["connect"]
    # A click after the failure tries again.
    a.connect_delay = 0.0
    a.connect_error = None
    await manager.play(a, 9)
    assert a.log == ["connect", "connect"]
    assert manager.channel is a


async def test_queued_operations_fail_fast_after_a_failed_move(manager, guild):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 100, a)
    human(guild, 101, b)
    await manager.summon(a)
    vc = guild.voice_client
    gate = asyncio.Event()
    original = vc.move_to

    async def slow_silent_failure(channel, *, timeout=None):
        await gate.wait()
        await original(channel, timeout=timeout)

    vc.move_silently_fails = True
    vc.move_to = slow_silent_failure
    first = asyncio.create_task(manager.play(b, 1))
    await settle()
    second = asyncio.create_task(manager.summon(b))
    await settle()
    gate.set()
    for task in (first, second):
        with pytest.raises(VoiceError):
            await task
    assert vc.calls == ["move:20"]


async def test_leave_is_not_failed_by_a_failed_connect(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    a.connect_delay = 1.0
    a.connect_error = TimeoutError()
    click = asyncio.create_task(manager.play(a, 1))
    await settle()
    leave = asyncio.create_task(manager.leave())
    await clock.advance(1.0)
    with pytest.raises(VoiceError):
        await click
    assert await leave is None


async def test_closed_manager_refuses(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    await manager.close()
    assert vc.calls == ["disconnect:True"]
    with pytest.raises(VoiceError):
        await manager.play(a, 1)


# auto-leave


async def test_auto_leave_after_a_minute(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    user = human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    assert clock.pending == 0

    guild.place(user, None)
    await update(manager, user)
    assert clock.pending == 1
    await clock.advance(AUTO_LEAVE_S - 1)
    assert vc.is_connected()
    await clock.advance(1)
    assert vc.calls == ["disconnect:True"]
    assert manager.channel is None


async def test_auto_leave_survives_its_own_voice_state_update(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    user = human(guild, 100, a)
    await manager.summon(a)
    guild.listener = manager.on_voice_state_update
    guild.place(user, None)
    await update(manager, user)
    await clock.advance(AUTO_LEAVE_S)
    await settle()
    assert guild.voice_client is None


async def test_join_cancels_timer(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    user = human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    guild.place(user, None)
    await update(manager, user)
    await clock.advance(30)
    guild.place(user, a)
    await update(manager, user)
    assert clock.pending == 0
    await clock.advance(120)
    assert vc.is_connected()


async def test_bots_do_not_count(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    user = human(guild, 100, a)
    await manager.summon(a)
    other_bot = FakeMember(200, bot=True)
    guild.place(other_bot, a)
    guild.place(user, None)
    await update(manager, user)
    await clock.advance(AUTO_LEAVE_S)
    assert manager.channel is None


async def test_recheck_on_fire(manager, guild, clock):
    # Someone joins without the event reaching the manager: the fire rechecks.
    a = FakeVoiceChannel(guild, 10)
    user = human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    guild.place(user, None)
    await update(manager, user)
    guild.place(user, a)
    await clock.advance(AUTO_LEAVE_S)
    assert vc.is_connected()
    assert clock.pending == 0


async def test_move_restarts_timer_for_new_channel(manager, guild, clock):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    user = human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    guild.place(user, None)
    await update(manager, user)
    await clock.advance(40)
    # Moved by a mod into another empty channel: a fresh minute there.
    guild.place(guild.me, b)
    vc.channel = b
    await update(manager, guild.me)
    await clock.advance(30)
    assert vc.is_connected()
    await clock.advance(30)
    assert vc.calls == ["disconnect:True"]


async def test_move_into_occupied_channel_cancels_timer(manager, guild, clock):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    user = human(guild, 100, a)
    human(guild, 101, b)
    await manager.summon(a)
    guild.place(user, None)
    await update(manager, user)
    assert clock.pending == 1
    await manager.play(b, 1)
    assert clock.pending == 0
    await clock.advance(120)
    assert manager.channel is b


async def test_joining_an_empty_channel_starts_timer(manager, guild, clock):
    # The clicker left between clicking and Panda arriving.
    a = FakeVoiceChannel(guild, 10)
    await manager.play(a, 1)
    await settle()
    assert clock.pending == 1
    await clock.advance(AUTO_LEAVE_S)
    assert manager.channel is None


async def test_external_disconnect_cancels_timer(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    user = human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    guild.place(user, None)
    await update(manager, user)
    await vc.disconnect(force=True)
    await update(manager, guild.me)
    assert clock.pending == 0


async def test_leave_cancels_timer(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    user = human(guild, 100, a)
    await manager.summon(a)
    guild.place(user, None)
    await update(manager, user)
    await manager.leave()
    assert clock.pending == 0


async def test_timer_waits_for_lock(manager, guild, clock):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    user = human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    guild.place(user, None)
    await update(manager, user)
    # A click into b holds the lock across the timer firing.
    human(guild, 101, b)
    gate = asyncio.Event()
    original = vc.move_to

    async def slow_move(channel, *, timeout=None):
        await gate.wait()
        await original(channel, timeout=timeout)

    vc.move_to = slow_move
    click = asyncio.create_task(manager.play(b, 1))
    await settle()
    await clock.advance(AUTO_LEAVE_S)
    assert "disconnect:True" not in vc.calls
    gate.set()
    await click
    await settle()
    assert vc.is_connected() and manager.channel is b
    assert "disconnect:True" not in vc.calls


async def test_unrelated_update_does_not_restart_the_timer(manager, guild, clock):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    user = human(guild, 100, a)
    other = human(guild, 101, b)
    await manager.summon(a)
    vc = guild.voice_client
    guild.place(user, None)
    await update(manager, user)
    await clock.advance(40)
    # Someone mutes in another channel: a voice state update unrelated to Panda.
    await update(manager, other)
    await clock.advance(20)
    assert vc.calls == ["disconnect:True"]


async def test_close_waits_for_the_timer_to_finish(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    user = human(guild, 100, a)
    await manager.summon(a)
    guild.place(user, None)
    await update(manager, user)
    timers = [t for t in asyncio.all_tasks() if t.get_name() == "panda auto-leave"]
    assert len(timers) == 1
    await manager.close()
    assert timers[0].done()


async def test_close_cancels_timer_and_disconnects(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    user = human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    guild.place(user, None)
    await update(manager, user)
    await manager.close()
    assert clock.pending == 0
    assert vc.calls == ["disconnect:True"]
    await manager.close()


# commands


class FakeResponse:
    def __init__(self, log: list[tuple[str, Any, dict]]) -> None:
        self._log = log

    async def send_message(self, content: str, **kwargs: Any) -> None:
        self._log.append(("send", content, kwargs))

    async def defer(self, **kwargs: Any) -> None:
        self._log.append(("defer", None, kwargs))


class FakeFollowup:
    def __init__(self, log: list[tuple[str, Any, dict]]) -> None:
        self._log = log

    async def send(self, content: str, **kwargs: Any) -> None:
        self._log.append(("followup", content, kwargs))


def interaction(user: Any) -> SimpleNamespace:
    log: list[tuple[str, Any, dict]] = []
    return SimpleNamespace(
        user=user, response=FakeResponse(log), followup=FakeFollowup(log), log=log
    )


def cog_for(manager: VoiceManager) -> Meta:
    return Meta(SimpleNamespace(voice=manager))  # type: ignore[arg-type]


async def call(command: Any, cog: Meta, inter: Any) -> None:
    await command.callback(cog, inter)


async def test_summon_command_not_in_voice(manager, guild):
    inter = interaction(FakeMember(100))
    await call(Meta.summon, cog_for(manager), inter)
    assert inter.log == [("send", "Join a voice channel first.", {"ephemeral": True})]


async def test_summon_command_success(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    inter = interaction(human(guild, 100, a))
    await call(Meta.summon, cog_for(manager), inter)
    assert inter.log[0] == ("defer", None, {"ephemeral": True, "thinking": True})
    assert inter.log[1] == ("followup", "Joined <#10>.", {"ephemeral": True})


async def test_summon_command_voice_error(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    a.perms = Perms(connect=False)
    inter = interaction(human(guild, 100, a))
    await call(Meta.summon, cog_for(manager), inter)
    assert inter.log[-1] == ("followup", "I can't join <#10>.", {"ephemeral": True})


async def test_summon_command_unexpected_error(manager, guild, monkeypatch):
    a = FakeVoiceChannel(guild, 10)
    inter = interaction(human(guild, 100, a))

    async def boom(channel):
        raise ValueError("bug")

    monkeypatch.setattr(manager, "summon_and_stop_music", boom)
    await call(Meta.summon, cog_for(manager), inter)
    assert inter.log[-1] == ("followup", CONNECT_FAILED, {"ephemeral": True})


async def test_leave_command(manager, guild):
    cog = cog_for(manager)
    inter = interaction(FakeMember(100))
    await call(Meta.leave, cog, inter)
    assert inter.log == [
        ("defer", None, {"ephemeral": True, "thinking": True}),
        ("followup", "I'm not in a voice channel.", {"ephemeral": True}),
    ]
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    inter = interaction(FakeMember(100))
    await call(Meta.leave, cog, inter)
    assert inter.log[-1] == ("followup", "Left <#10>.", {"ephemeral": True})


async def test_dragged_into_a_stage_channel(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    stage = FakeStageChannel(guild, 30)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    guild.place(guild.me, stage)
    vc.channel = stage
    assert manager.channel is stage
    inter = interaction(FakeMember(100))
    await call(Meta.leave, cog_for(manager), inter)
    assert inter.log[-1] == ("followup", "Left <#30>.", {"ephemeral": True})
    assert vc.calls == ["disconnect:True"]
    assert manager.channel is None


async def test_leave_returns_the_stage_channel(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    stage = FakeStageChannel(guild, 30)
    human(guild, 100, a)
    await manager.summon(a)
    guild.place(guild.me, stage)
    guild.voice_client.channel = stage
    assert await manager.leave() is stage


async def test_leave_command_unexpected_error(manager, guild, monkeypatch):
    inter = interaction(FakeMember(100))

    async def boom(caller_channel):
        raise ValueError("bug")

    monkeypatch.setattr(manager, "leave_from", boom)
    await call(Meta.leave, cog_for(manager), inter)
    assert inter.log[-1] == (
        "followup",
        "I couldn't leave voice. Try again in a moment.",
        {"ephemeral": True},
    )


def test_messages_exact():
    assert voice_mod.CANT_JOIN.format(channel="<#1>") == "I can't join <#1>."



class FakeDaveConnection:
    """The slice of discord.py's VoiceConnectionState that encryption readiness reads."""

    def __init__(
        self, *, version: int = 1, ready: bool = False, members: tuple[int, ...] = ()
    ) -> None:
        self.dave_protocol_version = version
        self.can_encrypt = ready
        self.members: set[str] = {str(m) for m in members}
        self.dave_pending_transitions: dict[int, int] = {}
        self.dave_session = SimpleNamespace(get_user_ids=lambda: sorted(self.members))

    def add(self, member_id: int) -> None:
        self.members.add(str(member_id))


async def test_play_waits_for_voice_encryption(manager, guild, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=False)
    click = asyncio.create_task(manager.play(a, 1))
    await clock.advance(0.5)
    assert not click.done() and vc.calls == []
    vc._connection.can_encrypt = True
    await clock.advance(voice_mod.RECOVER_POLL_S)
    finished(click)
    assert vc.calls == ["play"]


async def test_play_gives_up_waiting_for_encryption(manager, guild, clock, caplog):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=False)
    click = asyncio.create_task(manager.play(a, 1))
    await clock.advance(voice_mod.ENCRYPTION_WAIT_S - 0.2)
    assert not click.done()
    await clock.advance(0.2)
    finished(click)
    assert vc.calls == ["play"]
    assert "before voice encryption was ready" in caplog.text


async def test_unencrypted_call_plays_at_once(manager, guild):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 100, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(version=0, ready=False)
    await manager.play(a, 1)
    assert vc.calls == ["play"]



@pytest.fixture
def db(guild: FakeGuild) -> Any:
    database = Database(":memory:")
    guild.bot.db = database
    yield database
    database.close()


def with_entrance(db: Database, member: FakeMember, name: str = "hi") -> int:
    sound_id = db.add_sound(name=name, emoji="🐸", duration_ms=1000, added_by=member.id)
    db.set_entrance(member.id, sound_id)
    return sound_id


async def dispatch(
    manager: VoiceManager, member: FakeMember, channel: Any, *, before: Any = None
) -> None:
    """`member` arrives in `channel`, from `before` (None: from outside voice).

    Returns as soon as the listener does, before any entrance task has run.
    """
    member.voice = SimpleNamespace(channel=channel) if channel is not None else None
    await manager.on_voice_state_update(
        member,  # type: ignore[arg-type]
        SimpleNamespace(channel=before),  # type: ignore[arg-type]
        SimpleNamespace(channel=channel),  # type: ignore[arg-type]
    )


async def arrive(
    manager: VoiceManager, member: FakeMember, channel: Any, *, before: Any = None
) -> None:
    """`dispatch`, then let any entrance run."""
    await dispatch(manager, member, channel, before=before)
    await settle()


async def assert_no_entrance(
    manager: VoiceManager, member: FakeMember, channel: Any, *, before: Any = None
) -> None:
    # Checked before settling: a task that started and then gave up would also
    # leave nothing behind.
    await dispatch(manager, member, channel, before=before)
    assert entrance_tasks() == []
    await settle()


async def depart(manager: VoiceManager, member: FakeMember) -> None:
    before = member.voice.channel if member.voice else None
    member.voice = None
    await manager.on_voice_state_update(
        member,  # type: ignore[arg-type]
        SimpleNamespace(channel=before),  # type: ignore[arg-type]
        SimpleNamespace(channel=None),  # type: ignore[arg-type]
    )
    await settle()


def entrance_tasks() -> list[asyncio.Task[Any]]:
    return [t for t in asyncio.all_tasks() if t.get_name() == "panda entrance"]


def joiner(guild: FakeGuild, db: Database, member_id: int = 100) -> FakeMember:
    member = FakeMember(member_id)
    guild.members[member_id] = member
    with_entrance(db, member, name=f"hi{member_id}")
    return member


async def test_entrance_joins_when_panda_is_out_of_voice(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    member = joiner(guild, db)
    await arrive(manager, member, a)
    vc = guild.voice_client
    assert a.log == ["connect"]
    assert vc.calls == ["play"] and isinstance(vc.sources[0], PacketSource)
    assert manager.channel is a


async def test_an_entrance_loads_the_entrance_copy(manager, guild, db, packets):
    a = FakeVoiceChannel(guild, 10)
    member = joiner(guild, db)
    await arrive(manager, member, a)
    assert [kind for _, kind in packets.loaded] == ["entrance"]


async def test_entrance_plays_where_panda_already_is(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    await arrive(manager, joiner(guild, db), a)
    assert a.log == ["connect"]
    assert vc.calls == ["play"]


async def test_entrance_skipped_when_panda_is_with_people_elsewhere(
    manager, guild, db, caplog
):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 101, b)
    await manager.summon(b)
    vc = guild.voice_client
    caplog.set_level("INFO", logger="panda.voice")
    await arrive(manager, joiner(guild, db), a)
    assert vc.calls == []
    assert manager.channel is b
    assert any(
        r.levelname == "INFO" and "busy" in r.getMessage() for r in caplog.records
    )


@pytest.mark.parametrize("company", ["nobody", "a bot"])
async def test_entrance_moves_panda_when_it_is_alone(manager, guild, db, company):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    await manager.summon(b)
    if company == "a bot":
        guild.place(FakeMember(200, bot=True), b)
    vc = guild.voice_client
    await arrive(manager, joiner(guild, db), a)
    assert vc.calls == ["move:10", "play"]
    assert manager.channel is a


async def test_entrance_needs_a_sound(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    member = FakeMember(100)
    await assert_no_entrance(manager, member, a)
    assert guild.voice_client is None


async def test_switching_channels_plays_the_entrance_in_the_new_one(manager, guild, db):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    member = joiner(guild, db)
    await arrive(manager, member, a)
    await arrive(manager, member, b, before=a)
    vc = guild.voice_client
    assert vc.channel is b
    assert vc.calls == ["play", "move:20", "swap"]


async def test_switching_away_from_friends_leaves_panda_with_them(manager, guild, db):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 101, a)
    member = joiner(guild, db)
    await arrive(manager, member, a)
    await arrive(manager, member, b, before=a)
    vc = guild.voice_client
    assert vc.channel is a
    assert vc.calls == ["play"]


async def test_a_change_within_the_same_channel_is_not_an_entrance(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    member = joiner(guild, db)
    await arrive(manager, member, a)
    await assert_no_entrance(manager, member, a, before=a)
    assert guild.voice_client.calls == ["play"]


async def test_leaving_is_not_an_entrance(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    member = joiner(guild, db)
    member.voice = SimpleNamespace(channel=a)
    await depart(manager, member)
    assert entrance_tasks() == []
    assert guild.voice_client is None


async def test_bots_have_no_entrance(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    bot = FakeMember(200, bot=True)
    with_entrance(db, bot)
    await assert_no_entrance(manager, bot, a)
    assert guild.voice_client is None


async def test_other_guilds_have_no_entrance(manager, guild, db, clock):
    elsewhere = FakeGuild(clock, guild_id=6000)
    a = FakeVoiceChannel(elsewhere, 10)
    member = FakeMember(100)
    with_entrance(db, member)
    await assert_no_entrance(manager, member, a)
    assert a.log == []


async def test_stage_channels_have_no_entrance(manager, guild, db):
    stage = FakeStageChannel(guild, 30)
    await assert_no_entrance(manager, joiner(guild, db), stage)


async def test_every_join_plays_the_entrance(manager, guild, db):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 101, a)  # keeps Panda from auto-leaving between arrivals
    member = joiner(guild, db)
    await arrive(manager, member, a)
    vc = guild.voice_client
    await depart(manager, member)
    await arrive(manager, member, a)
    assert vc.calls == ["play", "swap"]


async def test_each_person_gets_their_own_entrance(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    await arrive(manager, joiner(guild, db, 100), a)
    await arrive(manager, joiner(guild, db, 101), a)
    assert guild.voice_client.calls == ["play", "swap"]


async def test_quick_rejoin_while_the_first_entrance_waits_plays_once(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    a.connect_gate = asyncio.Event()
    member = joiner(guild, db)
    await arrive(manager, member, a)
    await depart(manager, member)
    await arrive(manager, member, a)
    assert len(entrance_tasks()) == 2
    a.connect_gate.set()
    await settle()
    assert guild.voice_client.calls == ["play"]


async def test_quick_rejoin_elsewhere_plays_once_in_the_new_channel(manager, guild, db):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    a.connect_gate = asyncio.Event()
    member = joiner(guild, db)
    await arrive(manager, member, a)
    await depart(manager, member)
    await arrive(manager, member, b)
    a.connect_gate.set()
    await settle()
    vc = guild.voice_client
    assert vc.channel is b
    assert vc.calls.count("play") + vc.calls.count("swap") == 1


async def test_entrance_skipped_if_the_joiner_left_before_it_ran(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    a.connect_gate = asyncio.Event()
    clicker = human(guild, 101, a)
    click = asyncio.create_task(manager.summon(a))
    await settle()
    member = joiner(guild, db)
    await arrive(manager, member, a)
    member.voice = None  # gone again before Panda got to it
    a.connect_gate.set()
    await click
    await settle()
    assert guild.voice_client.calls == []
    assert clicker.voice is not None


async def test_listener_does_not_wait_for_the_connect(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    a.connect_gate = asyncio.Event()
    await asyncio.wait_for(dispatch(manager, joiner(guild, db), a), timeout=1)
    await settle()
    assert a.log == ["connect"] and guild.voice_client.calls == []
    a.connect_gate.set()
    await settle()
    assert guild.voice_client.calls == ["play"]


@pytest.mark.parametrize(
    "fail", ["connect", "permission", "clip", "unexpected"]
)
async def test_entrance_failures_are_logged_not_raised(
    manager, guild, db, packets, caplog, fail
):
    a = FakeVoiceChannel(guild, 10)
    if fail == "connect":
        a.connect_error = TimeoutError()
    elif fail == "permission":
        a.perms = Perms(connect=False)
    elif fail == "clip":
        packets.error = OSError("missing")
    else:
        human(guild, 101, a)
        await manager.summon(a)
        guild.voice_client.play_error = RuntimeError("bug")
    await dispatch(manager, joiner(guild, db), a)
    [task] = entrance_tasks()
    await settle()
    assert task.done() and task.exception() is None
    [record] = [r for r in caplog.records if "entrance" in r.getMessage()]
    if fail == "unexpected":
        assert record.levelname == "ERROR" and record.exc_info
    else:
        # A user-facing voice failure is expected noise, not a bug.
        assert record.levelname == "WARNING" and not record.exc_info


async def test_entrance_waits_until_the_joiner_is_in_the_group(manager, guild, db, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True, members=(101,))
    await arrive(manager, joiner(guild, db), a)
    await clock.advance(1.0)
    assert vc.calls == []
    vc._connection.add(100)
    await clock.advance(voice_mod.RECOVER_POLL_S)
    assert vc.calls == ["play"]


async def test_entrance_waits_while_a_transition_is_pending(manager, guild, db, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True, members=(100, 101))
    vc._connection.dave_pending_transitions[7] = 1
    await arrive(manager, joiner(guild, db), a)
    await clock.advance(1.0)
    assert vc.calls == []
    vc._connection.dave_pending_transitions.clear()
    await clock.advance(voice_mod.RECOVER_POLL_S)
    assert vc.calls == ["play"]


async def test_entrance_plays_anyway_if_the_joiner_never_gets_keys(
    manager, guild, db, clock, caplog
):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True, members=(101,))
    caplog.set_level("INFO", logger="panda.voice")
    await arrive(manager, joiner(guild, db), a)
    await clock.advance(voice_mod.JOINER_WAIT_S - 0.2)
    assert vc.calls == []
    await clock.advance(0.2)
    assert vc.calls == ["play"]
    assert "encryption group" in caplog.text
    assert voice_mod.JOINER_WAIT_S == 3


async def test_entrance_in_an_unencrypted_call_plays_at_once(manager, guild, db, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(version=0, ready=False)
    await arrive(manager, joiner(guild, db), a)
    assert vc.calls == ["play"]


async def test_entrance_plays_at_once_if_the_state_cannot_be_read(manager, guild, db):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True)
    vc._connection.dave_session = None
    await arrive(manager, joiner(guild, db), a)
    assert vc.calls == ["play"]


async def test_a_click_during_the_entrance_wait_plays_promptly(manager, guild, db, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True, members=(101,))
    await arrive(manager, joiner(guild, db), a)
    click = asyncio.create_task(manager.play(a, 42))
    await settle()
    assert click.done() and vc.calls == ["play"]
    vc._connection.add(100)
    await clock.advance(voice_mod.RECOVER_POLL_S)
    assert vc.calls == ["play", "swap"]


async def test_entrance_waits_after_panda_just_joined(manager, guild, db, clock):
    a = FakeVoiceChannel(guild, 10)
    a.dave = FakeDaveConnection(ready=True)
    await arrive(manager, joiner(guild, db), a)
    vc = guild.voice_client
    await clock.advance(1.0)
    assert vc.calls == []
    a.dave.add(100)
    await clock.advance(voice_mod.RECOVER_POLL_S)
    assert vc.calls == ["play"]


async def test_entrance_waits_after_panda_moved(manager, guild, db, clock):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    await manager.summon(b)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True)
    await arrive(manager, joiner(guild, db), a)
    await clock.advance(1.0)
    assert vc.calls == ["move:10"]
    vc._connection.add(100)
    await clock.advance(voice_mod.RECOVER_POLL_S)
    assert vc.calls == ["move:10", "play"]


async def test_another_member_in_the_group_does_not_satisfy_the_wait(manager, guild, db, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True, members=(101,))
    await arrive(manager, joiner(guild, db), a)
    vc._connection.add(102)
    await clock.advance(voice_mod.JOINER_WAIT_S - 0.2)
    assert vc.calls == []
    await clock.advance(0.2)
    assert vc.calls == ["play"]


async def test_entrance_skipped_if_panda_moved_during_the_wait(manager, guild, db, clock):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True, members=(101,))
    await arrive(manager, joiner(guild, db), a)
    human(guild, 102, b)
    await manager.play(b, 42)
    assert vc.calls == ["move:20", "play"]
    vc._connection.add(100)
    await clock.advance(voice_mod.JOINER_WAIT_S)
    assert vc.calls == ["move:20", "play"]
    assert manager.channel is b


async def test_entrance_skipped_if_the_joiner_left_during_the_wait(manager, guild, db, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True, members=(101,))
    member = joiner(guild, db)
    await arrive(manager, member, a)
    await depart(manager, member)
    await clock.advance(voice_mod.JOINER_WAIT_S)
    assert vc.calls == []


async def test_entrance_does_not_leave_someone_who_arrived_during_recovery(
    manager, guild, db, clock
):
    a, b = FakeVoiceChannel(guild, 10), FakeVoiceChannel(guild, 20)
    await manager.summon(b)
    vc = guild.voice_client
    vc.drop(1.0)
    await arrive(manager, joiner(guild, db), a)
    human(guild, 101, b)
    await clock.advance(2.0)
    assert vc.calls == []
    assert manager.channel is b


async def test_close_cancels_pending_entrances(manager, guild, db, clock):
    a = FakeVoiceChannel(guild, 10)
    human(guild, 101, a)
    await manager.summon(a)
    vc = guild.voice_client
    vc._connection = FakeDaveConnection(ready=True, members=(101,))
    await arrive(manager, joiner(guild, db), a)
    [task] = entrance_tasks()
    await asyncio.wait_for(manager.close(), timeout=1)
    assert task.cancelled()
    assert vc.calls == ["disconnect:True"]


async def test_no_entrances_after_close(manager, guild, db):
    await manager.close()
    a = FakeVoiceChannel(guild, 10)
    await assert_no_entrance(manager, joiner(guild, db), a)
