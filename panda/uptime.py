"""When Panda was away, why, and keeping it running.

`Uptime` (`bot.uptime`) notes while Panda is connected, so that after a restart or a lost
session it knows the gap, says so in #panda-admin-log and tells the services that
subscribed. It also feeds systemd's watchdog and gives up on a connection that won't
come back. `supervise` restarts a background loop that died.

It does nothing until `begin` is called, which only a real start does.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from .activity import gateway_open

log = logging.getLogger(__name__)

# Reasons, worded as the admin log shows them.
UPDATE = "update"
RESTART = "restart"
CRASH = "crash"
FROZE = "froze"
PI_RESTARTED = "the Pi restarted"
NO_CONNECTION = "no connection to Discord"
UNKNOWN = "unknown"

LAST_ALIVE_KEY = "uptime_last_alive"
VERSION_KEY = "uptime_version"
BOOT_KEY = "uptime_boot_id"
CLEAN_KEY = "uptime_clean"
GAVE_UP_KEY = "uptime_gave_up"
"""Set just before Panda exits because it can't reach the gateway."""
GAVE_UP_AT_KEY = "uptime_gave_up_at"

# Written by the unit's ExecStopPost when systemd's watchdog killed Panda.
WATCHDOG_MARKER = "watchdog-fired"
VERSION_FILE = Path(__file__).resolve().parent.parent / "VERSION"
BOOT_ID_FILE = Path("/proc/sys/kernel/random/boot_id")

ALIVE_EVERY_S = 30
HEARTBEAT_EVERY_S = 20
RESTART_AFTER_S = 60
# A lost connection shorter than this isn't worth a line in the log.
POST_AFTER_S = 60
# A longer gap, or a negative one, means the clock was wrong at one end.
MAX_GAP_S = 60 * 24 * 3600

WATCH_EVERY_S = 30
GIVE_UP_AFTER_S = 600
GIVE_UP_EVERY_S = 3600
CLOSE_TIMEOUT_S = 30.0
PROBE_URL = "https://discord.com/api/v10/gateway"
PROBE_TIMEOUT_S = 10.0


@dataclass(frozen=True)
class Gap:
    """A time Panda missed events: unix seconds, `end` being when Discord was ready again."""

    start: int
    end: int
    reason: str


GapListener = Callable[[Gap], Awaitable[None]]


def supervise(
    name: str,
    factory: Callable[[], Awaitable[None]],
    *,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> asyncio.Task[None]:
    """Run `factory()` as a task, starting it again `RESTART_AFTER_S` after it dies.

    A loop that returns has died too. Cancelling the task stops the loop for good.
    """

    async def run() -> None:
        task = asyncio.current_task()
        assert task is not None
        while True:
            error: BaseException | None = None
            try:
                await factory()
            except asyncio.CancelledError as exc:
                if task.cancelling():
                    raise
                error = exc
            except Exception as exc:
                error = exc
            # A loop that swallowed its own cancellation must still stay stopped.
            if task.cancelling():
                raise asyncio.CancelledError
            log.error(
                "%s: the loop died; starting it again in %d seconds",
                name,
                RESTART_AFTER_S,
                exc_info=error,
                extra={"panda_part": name},
            )
            await sleep(RESTART_AFTER_S)

    return asyncio.create_task(run(), name=name)


def duration_text(seconds: int) -> str:
    """"20 seconds", "4 minutes", "2 hours 5 minutes" or "3 days 4 hours"."""

    def part(count: int, unit: str) -> str:
        return f"{count} {unit}" + ("" if count == 1 else "s")

    if seconds < 60:
        return part(seconds, "second")
    if seconds < 3600:
        return part(seconds // 60, "minute")
    if seconds < 86400:
        big, small = (seconds // 3600, "hour"), (seconds % 3600 // 60, "minute")
    else:
        big, small = (seconds // 86400, "day"), (seconds % 86400 // 3600, "hour")
    return part(*big) + (f" {part(*small)}" if small[0] else "")


def off_text(seconds: int | None, reason: str) -> str:
    """The admin log's line. `seconds` is None when the clock can't be trusted."""
    length = "an unknown time" if seconds is None else duration_text(seconds)
    return f"Panda was off for {length} ({reason})."


def notify_watchdog(address: str) -> None:
    """Tell systemd Panda's event loop is turning. Never raises."""
    # A leading @ is how systemd writes a socket in Linux's abstract namespace.
    if address.startswith("@"):
        address = "\0" + address[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as sock:
            sock.setblocking(False)
            sock.sendto(b"WATCHDOG=1", address)
    except OSError as exc:
        log.warning("uptime: could not reach systemd's watchdog: %s", exc)


async def discord_answers() -> bool:
    """Whether discord.com answers a plain web request."""
    try:
        timeout = aiohttp.ClientTimeout(total=PROBE_TIMEOUT_S)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get(PROBE_URL) as response:
                return response.status == 200
    except (aiohttp.ClientError, OSError, asyncio.TimeoutError):
        return False


def _read(path: Path) -> str | None:
    try:
        return path.read_text().strip() or None
    except OSError:
        return None


def _leave() -> None:
    logging.shutdown()
    os._exit(1)


@dataclass
class _Previous:
    """What the last run left behind, read before this one overwrites any of it."""

    last_alive: int | None
    version: str | None
    boot_id: str | None
    clean: str | None
    gave_up: bool
    froze: bool


@dataclass
class _Pending:
    """A new session whose gap is waiting for the server to be prepared."""

    start: int | None
    end: int
    reason: str
    # The length the log line shows; None posts nothing.
    off: int | None


class Uptime:
    """Owned by the bot as `bot.uptime`."""

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        version_file: Path = VERSION_FILE,
        boot_id_file: Path = BOOT_ID_FILE,
        probe: Callable[[], Awaitable[bool]] = discord_answers,
        leave: Callable[[], None] = _leave,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._monotonic = monotonic
        self._sleep = sleep
        self._version_file = version_file
        self._boot_id_file = boot_id_file
        self._probe = probe
        self._leave = leave
        self._listeners: list[GapListener] = []
        self._prepared = asyncio.Event()
        self._tasks: set[asyncio.Task[Any]] = set()
        self._previous: _Previous | None = None
        self._version: str | None = None
        self._boot_id: str | None = None
        self._pending: _Pending | None = None
        self._ready_once = False
        # A gap has been dealt with, so `last_alive` may move on.
        self._delivered = False
        # The session is new and `on_ready` hasn't come yet.
        self._lost = False
        # (monotonic, wall) time of the disconnect, while disconnected.
        self._down: tuple[float, int] | None = None
        self._watching = False
        self._stopped = False
        self._exit_task: asyncio.Task[None] | None = None
        self.gave_up = False
        """Panda is exiting because it couldn't get back to Discord."""

    def subscribe(self, listener: GapListener) -> None:
        """Call `await listener(gap)` after every gap, once the server is prepared."""
        self._listeners.append(listener)

    @property
    def connected(self) -> bool:
        """Ready, prepared and not cut off."""
        return (
            self._delivered
            and self._pending is None
            and self._down is None
            and not self._lost
            and not self._stopped
        )

    # Lifecycle

    def begin(self) -> None:
        """Read what the last run left, then start the watchdog and `last_alive` tasks.

        Call once, before logging in: the watchdog is already counting then.
        """
        if self._previous is not None:
            return
        db = self._bot.db
        alive = db.get_setting(LAST_ALIVE_KEY)
        self._previous = _Previous(
            last_alive=int(alive) if alive and alive.isdigit() else None,
            version=db.get_setting(VERSION_KEY),
            boot_id=db.get_setting(BOOT_KEY),
            clean=db.get_setting(CLEAN_KEY),
            gave_up=db.get_setting(GAVE_UP_KEY) is not None,
            froze=self._marker.exists(),
        )
        self._version = _read(self._version_file)
        self._boot_id = _read(self._boot_id_file)
        db.set_setting(CLEAN_KEY, "0")
        address = os.environ.get("NOTIFY_SOCKET")
        if address:
            # Not supervised: if this ever dies, systemd restarting Panda is right.
            self._spawn(self._heartbeat(address), "watchdog")
        self._tasks.add(supervise("last-alive", self._keep_alive))

    def watch_gateway(self) -> None:
        """Exit if the gateway stays closed. Call once login and command sync are done."""
        if self._previous is None or self._watching or not self._bot.config.background_jobs:
            return
        self._watching = True
        self._tasks.add(supervise("gateway-watch", self._watch))

    def stopping(self) -> None:
        """Record a stop. Call first thing in `close`.

        A close that happens because something raised is not a clean stop.
        """
        if self._previous is None or self._stopped:
            return
        error = sys.exception()
        crashed = self.gave_up or (
            error is not None
            and not isinstance(error, (asyncio.CancelledError, KeyboardInterrupt))
        )
        try:
            db = self._bot.db
            if not self._delivered:
                # Stopped while starting: the last run's ending is still unreported.
                keep = self._previous.clean == "1" and not crashed
                db.set_setting(CLEAN_KEY, "1" if keep else "0")
            else:
                if self.connected and gateway_open(self._bot):
                    self._store_alive(int(self._clock()))
                db.set_setting(CLEAN_KEY, "0" if crashed else "1")
        except Exception:
            log.exception("uptime: could not record the stop")
        self._stopped = True

    async def close(self) -> None:
        """Stop every task. Call before the database closes."""
        self._stopped = True
        current = asyncio.current_task()
        tasks = [t for t in self._tasks if t is not current]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    # Gateway events

    async def on_connect(self) -> None:
        """A new session (never a resumed one): events since the last one are gone."""
        if self._ready_once:
            self._lost = True

    async def on_disconnect(self) -> None:
        """Note when the connection was lost; repeats during one outage are ignored."""
        if self._down is None:
            self._down = (self._monotonic(), int(self._clock()))

    async def on_resumed(self) -> None:
        """Discord replays what was missed, so there is no gap, only perhaps a log line."""
        # A resume of a brand new session: on_ready is still to come and reports it.
        if self._previous is None or self._lost or self._down is None:
            return
        since, wall = self._down
        down_for = self._monotonic() - since
        self._down = None
        if not self.connected:
            return
        self._store_alive(int(self._clock()))
        if down_for >= POST_AFTER_S and self._bot.config.background_jobs:
            await self._post(off_text(max(int(self._clock()) - wall, 0), NO_CONNECTION))

    async def on_ready(self) -> None:
        """Work out what was missed. It is reported once the server is prepared."""
        if self._previous is None or self._stopped:
            return
        first, lost, down = not self._ready_once, self._lost, self._down
        self._ready_once = True
        self._lost = False
        self._down = None
        if not first and not lost:
            return
        now = int(self._clock())
        if self._pending is not None:
            self._pending.end = now
            return
        if first:
            previous = self._previous
            off = None if previous.last_alive is None else now - previous.last_alive
            self._pending = _Pending(previous.last_alive, now, self._reason(previous), off)
        else:
            alive = self._bot.db.get_setting(LAST_ALIVE_KEY)
            start = int(alive) if alive and alive.isdigit() else None
            off = None
            if down is not None and self._monotonic() - down[0] >= POST_AFTER_S:
                off = now - down[1]
            self._pending = _Pending(start, now, NO_CONNECTION, off)
        self._spawn(self._deliver(), "gap")

    def server_prepared(self) -> None:
        """Channels, roles and services are set up; waiting gaps can go out."""
        self._prepared.set()

    # Internals

    @property
    def _marker(self) -> Path:
        return self._bot.config.data_dir / WATCHDOG_MARKER  # type: ignore[no-any-return]

    def _reason(self, previous: _Previous) -> str:
        if previous.version and self._version and previous.version != self._version:
            return UPDATE
        if previous.boot_id and self._boot_id and previous.boot_id != self._boot_id:
            return PI_RESTARTED
        if previous.froze:
            return FROZE
        if previous.gave_up:
            return NO_CONNECTION
        if previous.clean == "1":
            return RESTART
        return UNKNOWN if previous.clean is None else CRASH

    def _spawn(self, coro: Any, name: str) -> None:
        task = asyncio.create_task(coro, name=f"uptime-{name}")
        self._tasks.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[Any]) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            log.error("uptime: %s failed", task.get_name(), exc_info=task.exception())

    def _store_alive(self, now: int) -> None:
        self._bot.db.set_setting(LAST_ALIVE_KEY, str(now))

    async def _deliver(self) -> None:
        await self._prepared.wait()
        pending, self._pending = self._pending, None
        if pending is None:
            return
        db = self._bot.db
        self._delivered = True
        # Cut off again already: the next gap starts where this one ended.
        self._store_alive(int(self._clock()) if self._down is None else pending.end)
        if self._version:
            db.set_setting(VERSION_KEY, self._version)
        if self._boot_id:
            db.set_setting(BOOT_KEY, self._boot_id)
        db.delete_setting(GAVE_UP_KEY)
        self._marker.unlink(missing_ok=True)
        if not self._bot.config.background_jobs or pending.start is None:
            return
        trusted = 0 <= pending.end - pending.start <= MAX_GAP_S
        if trusted:
            gap = Gap(pending.start, pending.end, pending.reason)
            for listener in self._listeners:
                self._spawn(self._tell(listener, gap), "listener")
        else:
            log.warning(
                "uptime: not catching up over a gap from %d to %d; the clock was wrong",
                pending.start,
                pending.end,
            )
        if pending.off is not None:
            usable = trusted and 0 <= pending.off <= MAX_GAP_S
            await self._post(off_text(pending.off if usable else None, pending.reason))

    async def _tell(self, listener: GapListener, gap: Gap) -> None:
        try:
            await listener(gap)
        except Exception:
            name = str(getattr(listener, "__module__", "uptime")).rsplit(".", 1)[-1]
            log.exception("%s: catching up failed", name, extra={"panda_part": name})

    async def _post(self, text: str) -> None:
        log.info("uptime: %s", text)
        try:
            await self._bot.adminlog.note(text)
        except Exception:
            log.exception("uptime: could not post in the admin log")

    async def _heartbeat(self, address: str) -> None:
        while True:
            notify_watchdog(address)
            await self._sleep(HEARTBEAT_EVERY_S)

    async def _keep_alive(self) -> None:
        while True:
            await self._sleep(ALIVE_EVERY_S)
            if self.connected and gateway_open(self._bot):
                self._store_alive(int(self._clock()))

    async def _watch(self) -> None:
        closed_since: float | None = None
        while True:
            await self._sleep(WATCH_EVERY_S)
            if self._down is None and gateway_open(self._bot):
                closed_since = None
                continue
            if closed_since is None:
                closed_since = self._monotonic()
            if self._monotonic() - closed_since < GIVE_UP_AFTER_S:
                continue
            db = self._bot.db
            last = db.get_setting(GAVE_UP_AT_KEY)
            if last and last.isdigit() and abs(self._clock() - int(last)) < GIVE_UP_EVERY_S:
                continue
            if not await self._probe():
                continue
            db.set_setting(GAVE_UP_AT_KEY, str(int(self._clock())))
            db.set_setting(GAVE_UP_KEY, "1")
            # Its own task: closing the bot cancels this one.
            self._exit_task = asyncio.create_task(self._give_up(), name="uptime-give-up")
            await asyncio.Event().wait()

    async def _give_up(self) -> None:
        self.gave_up = True
        log.error("uptime: no connection to Discord for 10 minutes; exiting to start fresh")
        try:
            await asyncio.wait_for(self._bot.close(), CLOSE_TIMEOUT_S)
        except Exception:
            log.exception("uptime: closing failed")
        # discord.py can still be asleep in its reconnect backoff, for many minutes.
        self._leave()
