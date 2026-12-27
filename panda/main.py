"""Client construction and startup."""

from __future__ import annotations

import asyncio
import faulthandler
import inspect
import itertools
import logging
from collections.abc import Callable
from typing import Any

import discord
from discord.ext import commands

from . import __version__
from .bamboo import BambooService
from .adminlog import AdminLog
from .audio import PacketCache, backfill_loop
from .birthdays import BirthdayService
from .blackjack import BlackjackButton, BlackjackTable
from .board import Board, PlayButton
from .checks import PandaTree
from .commandsync import sync_commands
from .config import Config
from .counting import Counting
from .db import Database
from .events import EventReminders
from .eventsign import EventSign
from .failures import FailureMonitor
from .games import GameService
from .modmail import Modmail
from .music import YtDlpResolver
from .news import NewsService
from .quotes import QuoteService
from .recap import RecapService
from .reminders import ReminderService
from .setup import ensure_server
from .stats import ServerStats
from .stockboard import StockBoard, StockButton, StockMenu
from .stocks import StockService
from .uptime import Uptime, supervise
from .valorant.api import ValorantClient
from .valorant.service import ValorantService
from .voice import VoiceManager
from .welcome import Welcome

log = logging.getLogger(__name__)

# Pauses before trying a service that failed to start again; the last one repeats.
START_RETRY_S = (60.0, 300.0, 900.0, 3600.0)

EXTENSIONS = (
    "panda.commands.meta",
    "panda.commands.fun",
    "panda.commands.sounds",
    "panda.commands.music",
    "panda.commands.entrance",
    "panda.commands.valorant",
    "panda.commands.quotes",
    "panda.commands.modmail",
    "panda.commands.birthday",
    "panda.commands.remind",
    "panda.commands.bamboo",
    "panda.commands.games",
)


def _intents() -> discord.Intents:
    """Exactly the intents Panda uses, and no others.

    `members` is privileged and must be enabled in the developer portal. It is
    not optional: VoiceChannel.members resolves each voice state through the
    member cache and silently skips anyone missing from it, and GUILD_CREATE
    does not populate that cache without it. Everyone already sitting in voice
    when Panda boots would be invisible (which breaks /pick teams today and
    "disconnect when the last human leaves" later). `message_content` is the
    other privileged one: without it every message's text arrives empty.
    """
    intents = discord.Intents.none()
    intents.guilds = True
    intents.voice_states = True
    intents.members = True
    # Delivers message deletes and edits, so a deleted board message is
    # noticed and reposted and the admin log can record both.
    intents.guild_messages = True
    # DMs to Panda are relayed to the admins as modmail.
    intents.dm_messages = True
    # Privileged, and enabled in the developer portal: the admin log shows the
    # text of deleted and edited messages.
    intents.message_content = True
    intents.guild_scheduled_events = True
    # Privileged, and enabled in the developer portal: /games records what members
    # are playing. The server is small, so the guild create event carries everyone's
    # presence and no member chunking is needed for it.
    intents.presences = True
    return intents


class Panda(commands.Bot):
    def __init__(self, config: Config) -> None:
        self.config = config
        super().__init__(
            command_prefix=commands.when_mentioned,
            intents=_intents(),
            # Non-negotiable. Testing happens live on the real server, and this
            # is what makes that safe: the bot becomes structurally incapable of
            # pinging anyone, including an @everyone inside text it echoes back.
            allowed_mentions=discord.AllowedMentions.none(),
            help_command=None,
            # The default 1000 would make "from before Panda's last restart" far
            # too common for the admin log on a server this busy.
            max_messages=10000,
            activity=discord.Game(name="/panda help"),
            tree_cls=PandaTree,
        )
        self.db = Database(config.db_path)
        self.uptime = Uptime(self)
        self.failures = FailureMonitor(self)
        self.packets = PacketCache(config.sounds_dir)
        self.voice = VoiceManager(
            self, self.packets, resolver=YtDlpResolver(config.deno_path)
        )
        self.board = Board(self)
        # None switches every Valorant feature off.
        self.valorant: ValorantService | None = (
            ValorantService(self, ValorantClient(config.henrikdev_api_key))
            if config.henrikdev_api_key
            else None
        )
        self.quotes = QuoteService(self)
        self.birthdays = BirthdayService(self)
        self.reminders = ReminderService(self)
        self.bamboo = BambooService(self)
        self.stocks = StockService(self)
        self.news = NewsService(self)
        self.stockboard = StockBoard(self)
        self.blackjack = BlackjackTable(self)
        self.games = GameService(self)
        self.recap = RecapService(self)
        self.events = EventReminders(self)
        self.welcome = Welcome(self)
        self.adminlog = AdminLog(self)
        self.modmail = Modmail(self)
        self.stats = ServerStats(self)
        self.event_sign = EventSign(self)
        self.counting = Counting(self)
        # Until the first catch-up has run, a live number would be judged against
        # a count that missed whatever was posted while Panda was down.
        self.counting.hold()
        self._counting_catch_up: asyncio.Task[None] | None = None
        self._starting: set[asyncio.Task[None]] = set()
        self._closing = False
        self._preparing: asyncio.Task[Any] | None = None
        self._server_prepared = False
        self._ready_seen = False
        self._backfill: asyncio.Task[None] | None = None

    @property
    def guild(self) -> discord.Object:
        return discord.Object(id=self.config.guild_id)

    async def start(self, token: str, *, reconnect: bool = True) -> None:
        # Before login: systemd's watchdog is already counting, and login can be slow.
        self.uptime.begin()
        self.failures.install()
        await super().start(token, reconnect=reconnect)

    async def setup_hook(self) -> None:
        self.add_listener(self.uptime.on_connect, "on_connect")
        self.add_listener(self.uptime.on_disconnect, "on_disconnect")
        self.add_listener(self.uptime.on_resumed, "on_resumed")
        # Registered before anything can be clicked, so every board button,
        # including those on messages from before this restart, is routed.
        self.add_dynamic_items(PlayButton, StockButton, StockMenu, BlackjackButton)
        self.add_listener(self.blackjack.on_raw_message_delete, "on_raw_message_delete")
        self.add_listener(
            self.blackjack.on_raw_bulk_message_delete, "on_raw_bulk_message_delete"
        )
        self.add_listener(self.stockboard.on_raw_message_delete, "on_raw_message_delete")
        self.add_listener(
            self.stockboard.on_raw_bulk_message_delete, "on_raw_bulk_message_delete"
        )
        self.add_listener(self.voice.on_voice_state_update, "on_voice_state_update")
        self.add_listener(self.bamboo.on_voice_state_update, "on_voice_state_update")
        self.add_listener(self.bamboo.on_member_join, "on_member_join")
        self.add_listener(self.bamboo.on_member_update, "on_member_update")
        self.add_listener(self.board.on_raw_message_delete, "on_raw_message_delete")
        self.add_listener(
            self.board.on_raw_bulk_message_delete, "on_raw_bulk_message_delete"
        )

        self.add_listener(self.events.on_scheduled_event_create, "on_scheduled_event_create")
        self.add_listener(self.events.on_scheduled_event_update, "on_scheduled_event_update")
        self.add_listener(self.events.on_scheduled_event_delete, "on_scheduled_event_delete")

        self.add_listener(
            self.event_sign.on_scheduled_event_create, "on_scheduled_event_create"
        )
        self.add_listener(
            self.event_sign.on_scheduled_event_update, "on_scheduled_event_update"
        )
        self.add_listener(
            self.event_sign.on_scheduled_event_delete, "on_scheduled_event_delete"
        )
        self.add_listener(self.event_sign.on_guild_channel_update, "on_guild_channel_update")

        self.add_listener(self.welcome.on_member_join, "on_member_join")
        self.add_listener(self.welcome.on_member_update, "on_member_update")
        self.add_listener(self.welcome.on_raw_member_remove, "on_raw_member_remove")

        self.add_listener(self.adminlog.on_member_join, "on_member_join")
        self.add_listener(self.adminlog.on_raw_member_remove, "on_raw_member_remove")
        self.add_listener(self.adminlog.on_message_delete, "on_message_delete")
        self.add_listener(self.adminlog.on_raw_message_delete, "on_raw_message_delete")
        self.add_listener(
            self.adminlog.on_raw_bulk_message_delete, "on_raw_bulk_message_delete"
        )
        self.add_listener(self.adminlog.on_message_edit, "on_message_edit")
        self.add_listener(self.adminlog.on_raw_message_edit, "on_raw_message_edit")

        self.add_listener(self.stats.on_member_join, "on_member_join")
        self.add_listener(self.stats.on_raw_member_remove, "on_raw_member_remove")

        if self.valorant is not None:
            self.add_listener(self.valorant.on_raw_message_delete, "on_raw_message_delete")
            self.add_listener(
                self.valorant.on_raw_bulk_message_delete, "on_raw_bulk_message_delete"
            )

        # Not a scheduled job: it is what gives existing sounds their playback
        # copies, so it runs whatever PANDA_BACKGROUND_JOBS says.
        self._backfill = supervise(
            "volume-backfill",
            lambda: backfill_loop(self.db, self.config.sounds_dir, self.packets),
        )

        # Before any interaction can arrive. A dev session must not join a channel by itself.
        if self.config.background_jobs:
            self.voice.load_stored()

        for ext in EXTENSIONS:
            await self.load_extension(ext)
            log.debug("loaded extension %s", ext)

        # Guild-scoped rather than global: commands appear instantly instead of
        # taking up to an hour to propagate.
        self.tree.copy_global_to(guild=self.guild)
        await sync_commands(self)
        # Only now: a sync that Discord rate limits mustn't look like a lost connection.
        self.uptime.watch_gateway()

    async def on_guild_join(self, guild: discord.Guild) -> None:
        # Being removed took the commands with it.
        if guild.id == self.config.guild_id:
            try:
                await sync_commands(self, force=True)
            except Exception:
                log.exception("commands: sync after joining failed")

    async def on_guild_available(self, guild: discord.Guild) -> None:
        if guild.id == self.config.guild_id:
            try:
                await self._prepare_server(guild)
                self._resync_events()
                # After a reconnect, joins and leaves missed while away are not
                # replayed; checking the count again catches them.
                try:
                    self.stats.start()
                except Exception:
                    log.exception("stats: startup failed")
                # The same for events: a fresh cache comes without create or delete events.
                try:
                    self.event_sign.start()
                except Exception:
                    log.exception("event sign: startup failed")
            finally:
                # Even if the above failed: live counting is held until this runs.
                self._start_counting_catch_up(guild)

    def _start_counting_catch_up(self, guild: discord.Guild) -> None:
        """Judge #counting's missed messages in a task, so startup doesn't wait on it."""
        running = self._counting_catch_up
        if running is not None and not running.done():
            return
        self.counting.hold()
        self._counting_catch_up = asyncio.create_task(self.counting.catch_up(guild))

    async def _start_service(self, part: str, start: Callable[[], Any]) -> None:
        """Run a service's `start`. If it raises, keep trying in the background."""
        # Startup may still be running when a stop comes: a closed service stays closed.
        if self._closing:
            return
        if not await self._try_start(part, start) and not self._closing:
            task = asyncio.create_task(self._retry_start(part, start), name=f"start-{part}")
            self._starting.add(task)
            task.add_done_callback(self._starting.discard)

    async def _try_start(self, part: str, start: Callable[[], Any]) -> bool:
        try:
            result = start()
            if inspect.isawaitable(result):
                await result
        except Exception:
            log.exception("%s: startup failed", part, extra={"panda_part": part})
            return False
        return True

    async def _retry_start(self, part: str, start: Callable[[], Any]) -> None:
        for delay in itertools.chain(START_RETRY_S, itertools.repeat(START_RETRY_S[-1])):
            await asyncio.sleep(delay)
            if await self._try_start(part, start):
                log.info("%s: started after a retry", part)
                return

    async def _prepare_server(self, guild: discord.Guild) -> None:
        """Find or create the channels and role, then post the board. Once per process.

        Only ever called with an available guild: during an outage discord.py
        hands out an empty placeholder, and setup would create duplicates.
        """
        if self._server_prepared or guild.unavailable:
            return
        # Set before the first await, so a concurrent call can't run setup twice.
        self._server_prepared = True
        self._preparing = asyncio.current_task()
        try:
            await self._start_everything(guild)
        finally:
            self._preparing = None

    async def _start_everything(self, guild: discord.Guild) -> None:
        try:
            await ensure_server(guild, self.db)
        except Exception:
            log.exception("setup: server setup failed")
        # Corrects state rather than posting, so it runs whatever background_jobs says.
        try:
            await self.welcome.give_gamer_to_everyone(guild)
        except Exception:
            log.exception("welcome: Gamer backfill failed")
        await self._start_service("board", self.board.start)
        # Not a post, and a dev session sees the same count, so it runs whatever
        # background_jobs says.
        await self._start_service("stats", self.stats.start)
        # A channel name, not a post, like the member count.
        await self._start_service("event sign", self.event_sign.start)
        # Opens the market the first time; the clock runs, and trades are accepted, only
        # with background jobs on.
        await self._start_service("stocks", self.stocks.start)
        # Does nothing with background jobs off.
        await self._start_service("news", self.news.start)
        # With background jobs off it is only posted if there is none.
        await self._start_service("stock board", self.stockboard.start)
        # Gives back any stakes first. A dev session posts only in a demo channel.
        await self._start_service("blackjack", self.blackjack.start)
        if not self.config.background_jobs:
            log.warning(
                "background jobs are off (PANDA_BACKGROUND_JOBS): no monthly quote, "
                "birthday posts, reminders, bamboo, stock ticks or news, game tracking, "
                "Valorant polling, recaps, leaderboard updates or event reminders"
            )
            self.uptime.server_prepared()
            return
        # A task of its own; nothing is loaded with background jobs off.
        self.voice.start_restore()
        await self._start_service("welcome", self.welcome.start)
        # First: Valorant startup can be slow, and a reminder may be nearly due.
        await self._start_service("events", self.events.start)
        if self.valorant is not None:
            await self._start_service("valorant", self.valorant.start)
        await self._start_service("quotes", self.quotes.start)
        await self._start_service("birthdays", self.birthdays.start)
        await self._start_service("reminders", self.reminders.start)
        await self._start_service("bamboo", self.bamboo.start)
        await self._start_service("games", self.games.start)
        await self._start_service("recap", self.recap.start)
        # After every service, so each has subscribed to the gaps.
        self.uptime.server_prepared()

    def _resync_events(self) -> None:
        try:
            self.events.resync()
        except Exception:
            log.exception("events: resync failed")

    async def on_message(self, message: discord.Message) -> None:
        # Overrides commands.Bot's prefix-command handling: Panda has none, and
        # every @Panda would otherwise log CommandNotFound.
        # First: it judges a number before its first await, and anything awaited
        # ahead of it could let a later message be judged before an earlier one.
        try:
            await self.counting.on_message(message)
        except Exception:
            log.exception("counting: failed to handle a message")
        await self.board.on_message(message)
        await self.stockboard.on_message(message)
        await self.blackjack.on_message(message)
        await self.modmail.on_message(message)
        if self.valorant is not None:
            await self.valorant.on_message(message)
        # Last, after counting too, and walled off: its failure stops nothing above.
        try:
            await self.bamboo.on_message(message)
        except Exception:
            log.exception("bamboo: failed to handle a message")

    async def close(self) -> None:
        self._closing = True
        # First: stopping the service also ends ffmpeg, which must not move the queue.
        self.voice.hold_queue()
        self.uptime.stopping()
        await self.uptime.stop_listeners()
        starting = [*self._starting, *([self._preparing] if self._preparing else [])]
        for task in starting:
            task.cancel()
        await asyncio.gather(*starting, return_exceptions=True)
        # Early: it gives back open stakes, and nothing below should be able to hold that up.
        try:
            await self.blackjack.close()
        except Exception:
            log.exception("blackjack: shutdown failed")
        if self._counting_catch_up is not None:
            self._counting_catch_up.cancel()
            await asyncio.gather(self._counting_catch_up, return_exceptions=True)
            self._counting_catch_up = None
        if self._backfill is not None:
            self._backfill.cancel()
            await asyncio.gather(self._backfill, return_exceptions=True)
            self._backfill = None
        try:
            await self.voice.close()
        except Exception:
            log.exception("voice: shutdown failed")
        try:
            await self.welcome.close()
        except Exception:
            log.exception("welcome: shutdown failed")
        try:
            await self.stats.close()
        except Exception:
            log.exception("stats: shutdown failed")
        try:
            await self.event_sign.close()
        except Exception:
            log.exception("event sign: shutdown failed")
        try:
            await self.birthdays.close()
        except Exception:
            log.exception("birthdays: shutdown failed")
        try:
            await self.reminders.close()
        except Exception:
            log.exception("reminders: shutdown failed")
        try:
            await self.bamboo.close()
        except Exception:
            log.exception("bamboo: shutdown failed")
        try:
            await self.news.close()
        except Exception:
            log.exception("news: shutdown failed")
        try:
            await self.stockboard.close()
        except Exception:
            log.exception("stock board: shutdown failed")
        try:
            await self.stocks.close()
        except Exception:
            log.exception("stocks: shutdown failed")
        try:
            await self.games.close()
        except Exception:
            log.exception("games: shutdown failed")
        try:
            await self.recap.close()
        except Exception:
            log.exception("recap: shutdown failed")
        try:
            await self.quotes.close()
        except Exception:
            log.exception("quotes: shutdown failed")
        try:
            await self.events.close()
        except Exception:
            log.exception("events: shutdown failed")
        if self.valorant is not None:
            try:
                await self.valorant.close()
            except Exception:
                log.exception("valorant: shutdown failed")
        try:
            await self.board.close()
        except Exception:
            log.exception("board: shutdown failed")
        self.failures.close()
        await super().close()
        await self.uptime.close()
        self.db.close()

    async def on_ready(self) -> None:
        assert self.user is not None
        log.info("Panda %s is up as %s (%d)", __version__, self.user, self.user.id)
        await self.uptime.on_ready()
        guild = self.get_guild(self.config.guild_id)
        if guild is None:
            log.error(
                "setup: guild %d is not in the cache; is Panda in that server?",
                self.config.guild_id,
            )
        elif guild.unavailable:
            log.warning("setup: guild %d is unavailable; waiting for it", guild.id)
        else:
            # Usually already done from on_guild_available, which fires first.
            await self._prepare_server(guild)
            self._resync_events()
            # Counting is held from construction; if guild_available never came,
            # this is the only place that would ever let it go.
            if self._counting_catch_up is None:
                self._start_counting_catch_up(guild)
            if self._ready_seen and self._server_prepared:
                await self.board.recheck()
                await self.stockboard.recheck()
                await self.blackjack.recheck()
        if self._ready_seen:
            # A second READY is a new session, which forgets the voice client.
            self.voice.check_session()
        self._ready_seen = True


def _setup_logging(level: str) -> None:
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)-8s %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )
    # discord.py is chatty about the gateway at INFO.
    logging.getLogger("discord").setLevel(logging.WARNING)


def run(config: Config) -> None:
    _setup_logging(config.log_level)
    # The watchdog kills with SIGABRT: this puts where Panda was stuck in the journal.
    faulthandler.enable()
    bot = Panda(config)
    bot.run(config.token, log_handler=None)
    if bot.uptime.gave_up:
        raise SystemExit(1)
