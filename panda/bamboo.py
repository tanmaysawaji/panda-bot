"""Bamboo: the currency earned by activity, and the rank roles that follow its balance.

A minute in voice, a message (at most one a minute) and a bonus for the first activity of
each Pacific day pay out bamboo. Voice and messages pay less the more of them a member has
had that day, so that idling and spamming aren't worth it. Ranks are roles Panda makes, directly below its own role so
that their colour shows over Gamer's. A member's rank is set once a day, at 8pm Pacific, from
their valuation (bamboo plus stocks). Rank and valuation are stored together: they are what
others see until the next 8pm.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

import discord

from .activity import COUNTED_TYPES, PACIFIC, TICK_S, gateway_open
from .catchup import Gap, Retry, add_range, drop_range, older_version_until, ranges
from .checks import COMMANDS_CHANNEL_KEY, stored_id
from .db import Database
from .uptime import supervise

log = logging.getLogger(__name__)

MESSAGE_GAP_S = 60
# (up to how many that Pacific day, bamboo for each); past the last step, the rest.
VOICE_STEPS = ((4 * 60, 10), (8 * 60, 5))
VOICE_REST = 1
MESSAGE_STEPS = ((50, 5), (100, 2))
MESSAGE_REST = 0
DAILY_BAMBOO = 250
ROLE_REASON = "Panda bamboo rank"
# After a Forbidden, role changes wait this long: every later one would fail the
# same way, and a tick every minute would log it for every member.
BLOCKED_FOR_S = 600.0
RANK_HOUR = 20
# The Pacific date of the last 8pm whose ranks are stored. Unset until the first run.
RANK_DAY_KEY = "bamboo_rank_day"

# Who was earning at each of the last few ticks, as [unix time, [user ids]].
VOICE_TICKS_KEY = "bamboo_voice_ticks"
VOICE_TICKS_KEPT = 10
# Voice time up to here has been paid by a catch-up.
VOICE_PAID_KEY = "bamboo_voice_paid_through"
VOICE_GAP_MAX_MIN = 60
VOICE_RANGES_KEY = "bamboo_voice_ranges"
# A gap interrupted before it was paid is still paid this long after it ended. Later
# than that, who is earning now says nothing about who was just after it.
VOICE_LATE_S = 900
# A tick older than this when the gap began says nothing about who was earning then.
TICK_STALE_S = 150
# A gap begins when Discord was last heard from, noted every 30 s. On a quiet server that
# is up to 71 s before a crash, so ticks this long after it may still belong before it.
ALIVE_S = 150

MESSAGE_RANGES_KEY = "bamboo_message_ranges"
# A dead connection takes up to a minute to notice, so messages from before the gap
# began may be missing too.
HISTORY_MARGIN_S = 120
HISTORY_LIMIT = 10_000
HISTORY_KEEP_S = 7 * 86400

# The 8pm ranks wait this long, at most, for missed voice time and messages.
RANK_WAIT_S = 600


def step_pay(steps: tuple[tuple[int, int], ...], rest: int, before: int, count: int) -> int:
    """Bamboo for `count` more after `before` that day."""
    total, done, end = 0, before, before + count
    for limit, each in steps:
        paid = max(min(end, limit) - done, 0)
        total += paid * each
        done += paid
    return total + (end - done) * rest


def voice_pay(before: int, minutes: int) -> int:
    return step_pay(VOICE_STEPS, VOICE_REST, before, minutes)


def message_pay(before: int, messages: int) -> int:
    return step_pay(MESSAGE_STEPS, MESSAGE_REST, before, messages)


def format_bamboo(amount: int) -> str:
    return f"{amount:,} \N{TANABATA TREE}"


@dataclass(frozen=True)
class Tier:
    name: str
    bamboo: int
    colour: int
    old_names: tuple[str, ...] = ()
    """Names the role had before, so that a role still carrying one is renamed, not duplicated."""

    @property
    def key(self) -> str:
        return f"tier_role_id:{self.name}"


TIERS: tuple[Tier, ...] = (
    Tier("Rookie", 1_500, 0x95A5A6),
    Tier("Regular", 10_000, 0x3498DB),
    Tier("Hustler", 35_000, 0x1ABC9C, ("Grinder",)),
    Tier("Veteran", 65_000, 0x9B59B6),
    Tier("Elite", 145_000, 0xE91E63),
    Tier("Legend", 215_000, 0xF39C12),
    Tier("Mythic", 290_000, 0xE74C3C),
    Tier("Immortal", 580_000, 0xFFD700),
)


def tier_index(balance: int) -> int | None:
    """The index in `TIERS` of the highest rank `balance` reaches, or None below Rookie."""
    reached = None
    for index, tier in enumerate(TIERS):
        if balance >= tier.bamboo:
            reached = index
    return reached


def next_tier(balance: int) -> Tier | None:
    """The first rank `balance` hasn't reached, or None at the top."""
    for tier in TIERS:
        if balance < tier.bamboo:
            return tier
    return None


def tier_up_text(mention: str, tier: Tier) -> str:
    article = "an" if tier.name[0] in "AEIOU" else "a"
    return f"{mention} is now {article} **{tier.name}**."


def tier_down_text(mention: str, tier: Tier | None) -> str:
    if tier is None:
        return f"{mention} dropped out of the ranks."
    return f"{mention} dropped to **{tier.name}**."


def tier_named(name: str | None) -> int | None:
    """The index in `TIERS` of the rank called `name`, or None."""
    return next((i for i, t in enumerate(TIERS) if t.name == name), None)


def held_index(db: Database, user_id: int) -> int | None:
    """The stored rank of a member: what they hold until the next 8pm."""
    return tier_named(db.bamboo_ranks().get(user_id))


def _rank(role: Any) -> tuple[int, int]:
    """Sorts roles bottom to top the way discord.py compares them: by position, and
    at the same position the higher id is the lower role."""
    return (role.position, -role.id)


def _why(exc: discord.HTTPException) -> str:
    if isinstance(exc, discord.Forbidden):
        return "Panda lacks Manage Roles"
    return f"Discord refused (HTTP {exc.status}, code {exc.code})"



class BambooService:
    """Owned by the bot. `on_message` is called from `Panda.on_message`."""

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._sleep = sleep
        self._task: asyncio.Task[None] | None = None
        # Creating and ordering the tier roles must not run twice at once.
        self._lock = asyncio.Lock()
        self._blocked_until = 0.0
        self._warned: set[int] = set()
        self._reconcile_pending = False
        self._unchunked_day = ""
        self._history_lock = asyncio.Lock()
        self._history_retry = Retry("missed messages", self._catch_up_messages, sleep)
        self._voice_retry = Retry("missed voice time", self._retry_voice, sleep)
        # Ranges that found the server unavailable: they don't go stale while they wait.
        self._waited: set[tuple[int, int]] = set()
        # The last tick of this run, and whether one has been skipped since.
        self._last_tick_at: int | None = None
        self._missed = False
        # (Pacific day, when its ranks first had to wait).
        self._rank_wait: tuple[str, int] | None = None

    async def start(self) -> None:
        """Start the tick loop. Call once at startup, after server setup."""
        uptime = getattr(self._bot, "uptime", None)
        if uptime is not None:
            uptime.subscribe(self.catch_up)
        self._task = supervise("bamboo", self._run)

    async def close(self) -> None:
        await self._history_retry.close()
        await self._voice_retry.close()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    def _guild(self) -> discord.Guild | None:
        guild = self._bot.get_guild(self._bot.config.guild_id)
        if guild is None or guild.unavailable:
            return None
        return guild  # type: ignore[no-any-return]

    def _today(self) -> str:
        return datetime.fromtimestamp(self._clock(), PACIFIC).date().isoformat()

    async def _run(self) -> None:
        # Here rather than in startup, so a long reconcile doesn't hold the bot up.
        await self._reconcile_logged()
        while True:
            # Before the sleep, so an 8pm missed earlier today is made up at once.
            try:
                await self.daily_ranks()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("bamboo: the daily rank check failed")
            await self._sleep(TICK_S)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("bamboo: a tick failed")
            if self._reconcile_pending and self._clock() >= self._blocked_until:
                await self._reconcile_logged()

    async def _reconcile_logged(self) -> None:
        """Run `reconcile`; if a block cut it short it runs again once the block expires."""
        guild = self._guild()
        if guild is None:
            return
        self._reconcile_pending = False
        try:
            self._reconcile_pending = not await self.reconcile(guild)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("bamboo: the role check failed")

    # Counting

    def voice_members_to_count(self, guild: discord.Guild) -> list[int]:
        """Who earns a voice minute now: humans in a channel with at least two humans,
        not deafened by themselves or the server, outside the AFK channel."""
        afk = guild.afk_channel
        counted: list[int] = []
        for channel in guild.voice_channels:
            if afk is not None and channel.id == afk.id:
                continue
            humans = [m for m in channel.members if not m.bot]
            # A deafened person still keeps the other one company.
            if len(humans) < 2:
                continue
            for member in humans:
                voice = member.voice
                if voice is not None and not (voice.self_deaf or voice.deaf):
                    counted.append(member.id)
        return counted

    async def tick(self) -> None:
        """Pay every member who has earned it a minute of voice, after first making up
        any ticks that a lost connection skipped."""
        guild = self._guild()
        if guild is None or not gateway_open(self._bot):
            self._missed = True
            return
        db: Database = self._bot.db
        now = int(self._clock())
        # A resumed connection fires no gap, so this is all that pays it.
        if self._missed and self._last_tick_at is not None:
            add_range(db, VOICE_RANGES_KEY, self._last_tick_at, now)
            self._catch_up_voice()
        self._missed = False
        self._last_tick_at = now
        counted = self.voice_members_to_count(guild)
        settings = {VOICE_TICKS_KEY: self._with_tick(now, counted, self._present(guild))}
        # A catch-up already paid part of the minute that ends now.
        paid = now - TICK_S < int(db.get_setting(VOICE_PAID_KEY) or 0)
        if not counted or paid:
            db.set_setting(VOICE_TICKS_KEY, settings[VOICE_TICKS_KEY])
            return
        db.record_voice_minute(
            counted,
            self._today(),
            voice_pay,
            DAILY_BAMBOO,
            now,
            settings,
        )

    def _present(self, guild: discord.Guild) -> list[int]:
        """Every human in a channel where voice time can earn, earning or not."""
        afk = guild.afk_channel
        return [
            m.id
            for channel in guild.voice_channels
            if afk is None or channel.id != afk.id
            for m in channel.members
            if not m.bot
        ]

    def _ticks(self) -> list[tuple[int, list[int], list[int]]]:
        """The last few ticks as (unix time, who earned, who was in voice)."""
        raw = self._bot.db.get_setting(VOICE_TICKS_KEY)
        return [(at, ids, present) for at, ids, present in json.loads(raw)] if raw else []

    def _with_tick(self, at: int, user_ids: list[int], present: list[int]) -> str:
        ticks = sorted([*self._ticks(), (at, user_ids, present)], key=lambda t: t[0])
        return json.dumps(ticks[-VOICE_TICKS_KEPT:])

    # Catching up

    async def catch_up(self, gap: Gap) -> None:
        """Pay for what a gap hid: voice minutes, then messages from channel history."""
        if not self._bot.config.background_jobs:
            return
        # Stored before anything that can fail or wait, so a crash leaves it to run again.
        add_range(self._bot.db, VOICE_RANGES_KEY, gap.start, gap.end)
        add_range(self._bot.db, MESSAGE_RANGES_KEY, gap.start, gap.end)
        try:
            if not self._catch_up_voice():
                self._voice_retry.schedule()
        except Exception:
            log.exception("bamboo: could not pay voice time for the gap")
        if not await self._catch_up_messages():
            self._history_retry.schedule()

    async def _retry_voice(self) -> bool:
        return self._catch_up_voice()

    def _catch_up_voice(self) -> bool:
        """Pay the voice time of every gap still owed, oldest first. False if it has to
        wait because nobody can be seen."""
        db: Database = self._bot.db
        guild = self._guild()
        owed = sorted(ranges(db, VOICE_RANGES_KEY))
        if guild is None or not gateway_open(self._bot):
            self._waited.update(owed)
            if owed:
                log.warning("bamboo: the server is unavailable, so missed voice time waits")
            return not owed
        for start, end in owed:
            if (start, end) in self._waited or end >= self._clock() - VOICE_LATE_S:
                self._pay_voice_gap(guild, start, end)
            self._waited.discard((start, end))
            drop_range(db, VOICE_RANGES_KEY, start, end)
        return True

    def _pay_voice_gap(self, guild: discord.Guild, gap_start: int, gap_end: int) -> None:
        """Pay up to an hour from the last tick to now, to whoever was earning then and
        is now. Whoever has come into voice since that tick gets the day's bonus."""
        db: Database = self._bot.db
        older = older_version_until(db)
        if older >= gap_end:
            return
        gap_start = max(gap_start, older)
        ticks = self._ticks()
        before = [t for t in ticks if t[0] <= gap_start + ALIVE_S and t[0] < gap_end]
        last = before[-1] if before and before[-1][0] >= gap_start - TICK_STALE_S else None
        now = int(self._clock())
        now_earning = self.voice_members_to_count(guild)
        present = self._present(guild)
        seen: dict[str, str] = {}
        # What is true now is what was true "before" a gap that follows before the next tick.
        if not any(t[0] >= gap_end for t in ticks):
            seen[VOICE_TICKS_KEY] = self._with_tick(gap_end, now_earning, present)
        start = minutes = 0
        earners: list[int] = []
        joined = present
        if last is not None:
            tick_at, ids, were_present = last
            start = max(tick_at, older, int(db.get_setting(VOICE_PAID_KEY) or 0))
            # A later tick has paid the minute before it.
            later = [t[0] - TICK_S for t in ticks if t[0] > tick_at]
            minutes = max(min([now, *later]) - start, 0) // TICK_S
            earners = [u for u in now_earning if u in ids]
            joined = [u for u in present if u not in were_present]
        if minutes:
            # The whole stretch is marked, so running again cannot pay a second hour.
            seen[VOICE_PAID_KEY] = str(start + minutes * TICK_S)
        days: dict[str, int] = {}
        for n in range(1, min(minutes, VOICE_GAP_MAX_MIN) + 1):
            day = datetime.fromtimestamp(start + n * TICK_S, PACIFIC).date().isoformat()
            days[day] = days.get(day, 0) + 1
        db.record_voice_gap(
            earners,
            days.items(),
            pay=voice_pay,
            daily=DAILY_BAMBOO,
            now=now,
            settings=seen,
            joined=joined,
            joined_day=self._today(),
        )
        if earners and days:
            log.info(
                "bamboo: paid %d member(s) %d missed voice minute(s)",
                len(earners), sum(days.values()),
            )

    async def _catch_up_messages(self) -> bool:
        """Count the messages of every range still owed. False if any is still owed."""
        async with self._history_lock:
            db: Database = self._bot.db
            done = True
            for start, end in ranges(db, MESSAGE_RANGES_KEY):
                if end < self._clock() - HISTORY_KEEP_S:
                    log.error("bamboo: gave up counting messages sent from %d to %d", start, end)
                elif not await self._count_history(start, end):
                    done = False
                    continue
                drop_range(db, MESSAGE_RANGES_KEY, start, end)
            return done

    async def _count_history(self, start: int, end: int) -> bool:
        """Count the messages sent from `start` to `end`. False if some channel could not
        be read and is worth trying again."""
        guild = self._guild()
        if guild is None:
            return False
        since = start - HISTORY_MARGIN_S
        older = older_version_until(self._bot.db)
        # What an older version counted isn't in bamboo_messages, so it must not be read
        # again, nor anything it could have passed over as too soon after that.
        if older:
            since = max(since, older + MESSAGE_GAP_S)
        after = discord.Object(
            id=discord.utils.time_snowflake(datetime.fromtimestamp(since, timezone.utc))
        )
        before = discord.Object(
            id=discord.utils.time_snowflake(
                datetime.fromtimestamp(end + 1, timezone.utc), high=True
            )
        )
        channels, complete = await self._readable(guild, start)
        found: dict[int, tuple[int, int, str, int]] = {}
        left = HISTORY_LIMIT
        for channel in channels:
            if left <= 0:
                log.warning("bamboo: more than %d missed messages; the rest are not counted",
                            HISTORY_LIMIT)
                break
            try:
                async for message in channel.history(
                    limit=left, after=after, before=before, oldest_first=True
                ):
                    left -= 1
                    if message.author.bot or message.type not in COUNTED_TYPES:
                        continue
                    sent = message.created_at.astimezone(PACIFIC)
                    found[message.id] = (
                        message.id,
                        message.author.id,
                        sent.date().isoformat(),
                        int(sent.timestamp()),
                    )
            except (discord.Forbidden, discord.NotFound):
                log.info("bamboo: can't read %d, so its messages are not counted", channel.id)
            except Exception:
                log.exception("bamboo: could not read %d's history", channel.id)
                complete = False
        counted = self._bot.db.pay_messages(
            [found[i] for i in sorted(found)],
            min_gap_s=MESSAGE_GAP_S,
            pay=message_pay,
            daily=DAILY_BAMBOO,
            now=int(self._clock()),
        )
        if counted:
            log.info("bamboo: counted %d missed message(s)", counted)
        return complete

    async def _readable(self, guild: discord.Guild, start: int) -> tuple[list[Any], bool]:
        """Every channel and thread that may hold messages since `start`, and whether all
        the archived threads could be listed."""
        channels: dict[int, Any] = {}
        for channel in (
            *guild.text_channels, *guild.voice_channels, *guild.stage_channels, *guild.threads
        ):
            channels[channel.id] = channel
        complete = True
        # A quiet thread is archived within the hour, so a long gap can hide some.
        for parent in (*guild.text_channels, *guild.forums):
            try:
                async for thread in parent.archived_threads(limit=None):
                    # Newest archived first.
                    if thread.archive_timestamp.timestamp() < start:
                        break
                    channels[thread.id] = thread
            except (discord.Forbidden, discord.NotFound):
                pass
            except Exception:
                log.exception("bamboo: could not list %d's archived threads", parent.id)
                complete = False
        return list(channels.values()), complete

    async def on_message(self, message: discord.Message) -> None:
        if not self._bot.config.background_jobs:
            return
        guild = message.guild
        if guild is None or guild.id != self._bot.config.guild_id:
            return
        if message.author.bot:
            return
        if getattr(message, "type", discord.MessageType.default) not in COUNTED_TYPES:
            return
        db: Database = self._bot.db
        now = int(self._clock())
        # When it was sent, not now: a resumed connection delivers what it missed at once.
        sent = message.created_at.astimezone(PACIFIC)
        db.pay_messages(
            [(message.id, message.author.id, sent.date().isoformat(), int(sent.timestamp()))],
            min_gap_s=MESSAGE_GAP_S,
            pay=message_pay,
            daily=DAILY_BAMBOO,
            now=now,
        )

    async def on_voice_state_update(
        self, member: discord.Member, before: discord.VoiceState, after: discord.VoiceState
    ) -> None:
        """Joining a voice channel is activity, so it earns the day's bonus."""
        if not self._bot.config.background_jobs or member.bot:
            return
        guild = member.guild
        if guild.id != self._bot.config.guild_id:
            return
        afk = guild.afk_channel
        # Moving between rooms isn't a join; coming back from the AFK channel or a stage is.
        if not self._earns(after.channel, afk) or self._earns(before.channel, afk):
            return
        db: Database = self._bot.db
        db.bamboo_claim_daily(member.id, self._today(), DAILY_BAMBOO, int(self._clock()))

    @staticmethod
    def _earns(channel: Any, afk: Any) -> bool:
        """Whether time in `channel` can earn bamboo: a normal voice channel that isn't AFK."""
        if channel is None or channel.type != discord.ChannelType.voice:
            return False
        return afk is None or channel.id != afk.id

    # What other features use: the decision is made before the first await, so two
    # callers can't both spend the same bamboo.

    def balance(self, user_id: int) -> int:
        return int(self._bot.db.bamboo_balance(user_id))

    async def add(self, user_id: int, amount: int, reason: str) -> int | None:
        """Add `amount` with `reason` in the ledger and return the new balance.

        `amount` must be a plain int (not a bool), else TypeError, and not zero, else
        ValueError. A negative `amount` takes bamboo away (the admin grant does); if it is
        more than they have, nothing changes and the result is None. Ranks don't move
        until 8pm.
        """
        return self._bot.db.bamboo_add(  # type: ignore[no-any-return]
            user_id, amount, reason, int(self._clock())
        )

    async def spend(self, user_id: int, amount: int, reason: str) -> bool:
        """Take `amount` if they have it; False, changing nothing, if they don't.

        `amount` must be a plain int (not a bool), else TypeError, and positive, else
        ValueError.
        """
        return self._bot.db.bamboo_spend(  # type: ignore[no-any-return]
            user_id, amount, reason, int(self._clock())
        )

    # Ranks

    def past_rank_hour(self) -> bool:
        """Whether today's 8pm has gone, so the next rank check is tomorrow's."""
        return datetime.fromtimestamp(self._clock(), PACIFIC).hour >= RANK_HOUR

    def _seed_ranks(self) -> bool:
        """Before the first run ever, store everyone's rank and total without announcing any.

        True if it did that now. The roles already follow the balance at this point, so
        nothing is posted for everyone and nobody loses a role.
        """
        db: Database = self._bot.db
        if db.get_setting(RANK_DAY_KEY) is not None:
            return False
        now = datetime.fromtimestamp(self._clock(), PACIFIC)
        # Before 8pm, today's run is still to come.
        day = now.date() if now.hour >= RANK_HOUR else now.date() - timedelta(days=1)
        valuations = self._bot.stocks.valuations()
        with db.transaction():
            for user_id, value in valuations.items():
                index = tier_index(value)
                db.set_bamboo_rank(
                    user_id, None if index is None else TIERS[index].name, value
                )
            db.set_setting(RANK_DAY_KEY, day.isoformat())
        log.info("bamboo: stored everyone's rank for the first time")
        return True

    async def daily_ranks(self) -> None:
        """Once a day from 8pm Pacific, set every member's rank from their valuation and
        announce each change. An 8pm missed until after midnight is skipped.

        Does nothing until the prices are this hour's and the member list is complete.
        """
        guild = self._guild()
        if guild is None or not gateway_open(self._bot):
            return
        if guild.chunked and self._seed_ranks():
            return
        db: Database = self._bot.db
        now = datetime.fromtimestamp(self._clock(), PACIFIC)
        today = now.date().isoformat()
        if now.hour < RANK_HOUR or (db.get_setting(RANK_DAY_KEY) or "") >= today:
            return
        if self._still_catching_up(now, today):
            return
        if not guild.chunked:
            if self._unchunked_day != today:
                self._unchunked_day = today
                log.warning("bamboo: tonight's ranks wait for the full member list")
            return
        async with self._lock:
            # Only the market's own loop steps it, after checking the clock.
            if self._bot.stocks.current_tick != int(self._clock()) // 3600:
                return
            changes = self._store_ranks(guild, today)
            roles = None
            if self._clock() >= self._blocked_until:
                roles = await self._ensure_roles(guild)
            # Whoever this misses gets the stored rank's role from a later repair.
            if roles is None or not await self._set_stored_tiers(guild, roles):
                self._reconcile_pending = True
        for member, was, index in changes:
            await self._announce(guild, member, was, index)

    def _still_catching_up(self, now: datetime, today: str) -> bool:
        """Whether tonight's ranks should wait for missed voice time and messages, so
        that a rank earned while Panda was away isn't a day late."""
        uptime = getattr(self._bot, "uptime", None)
        db: Database = self._bot.db
        behind = (
            # Not connected yet means a gap may still be on its way.
            (uptime is not None and not uptime.connected)
            or ranges(db, VOICE_RANGES_KEY)
            or ranges(db, MESSAGE_RANGES_KEY)
        )
        if not behind:
            return False
        if self._rank_wait is None or self._rank_wait[0] != today:
            self._rank_wait = (today, int(self._clock()))
        # Past midnight the day's ranks are skipped, so never wait into it.
        late = now.hour == 23 and now.minute >= 50
        return not late and self._clock() - self._rank_wait[1] < RANK_WAIT_S

    def _store_ranks(
        self, guild: discord.Guild, day: str
    ) -> list[tuple[discord.Member, int | None, int | None]]:
        """Store the new ranks, everyone's totals and `day` together, before anything is
        posted, so a crash can lose an announcement but never repeat one. Returns
        (member, was, is) for each change."""
        db: Database = self._bot.db
        valuations = self._bot.stocks.valuations()
        held = db.bamboo_ranks()
        changes: list[tuple[discord.Member, int | None, int | None]] = []
        ranks = dict(held)
        with db.transaction():
            for member in sorted(guild.members, key=lambda m: m.id):
                if member.bot:
                    continue
                was = tier_named(held.get(member.id))
                index = tier_index(valuations.get(member.id, 0))
                if was != index:
                    changes.append((member, was, index))
                ranks[member.id] = None if index is None else TIERS[index].name
            # Someone away keeps their rank, but their total moves on like everyone's.
            for user_id in ranks.keys() | valuations.keys():
                db.set_bamboo_rank(user_id, ranks.get(user_id), valuations.get(user_id, 0))
            db.set_setting(RANK_DAY_KEY, day)
        return changes

    async def _set_stored_tiers(
        self, guild: discord.Guild, roles: dict[str, discord.Role]
    ) -> bool:
        """Give every member the role of their stored rank. Call with the lock held.

        False if anyone's may still be wrong.
        """
        held = self._bot.db.bamboo_ranks()
        done = True
        for member in list(guild.members):
            if member.bot:
                continue
            if self._clock() < self._blocked_until:
                return False
            if not await self._set_tier(member, tier_named(held.get(member.id)), roles):
                done = False
        return done

    async def _announce(
        self, guild: discord.Guild, member: discord.Member, was: int | None, index: int | None
    ) -> None:
        channel_id = stored_id(self._bot.db, COMMANDS_CHANNEL_KEY)
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        if channel is None:
            log.error("bamboo: #panda is not known, so a rank change can't be announced")
            return
        if index is not None and (was is None or was < index):
            text = tier_up_text(member.mention, TIERS[index])
        else:
            text = tier_down_text(member.mention, None if index is None else TIERS[index])
        try:
            await channel.send(text)
        except Exception:
            log.exception("bamboo: could not announce %d's rank change", member.id)

    def _find_roles(self, guild: discord.Guild) -> dict[str, discord.Role]:
        """The rank roles that exist: by stored id, else a role with the rank's name (or an
        old one) that is safe to adopt."""
        found: dict[str, discord.Role] = {}
        for tier in TIERS:
            known = stored_id(self._bot.db, tier.key)
            role = next((r for r in guild.roles if known is not None and r.id == known), None)
            if role is None:
                names = {n.casefold() for n in (tier.name, *tier.old_names)}
                for candidate in guild.roles:
                    if candidate.name.casefold() not in names:
                        continue
                    if self._adoptable(guild, candidate):
                        role = candidate
                        break
                    if candidate.id not in self._warned:
                        self._warned.add(candidate.id)
                        log.warning(
                            "bamboo: not using the existing role %r (%d) as the %s tier: "
                            "it has permissions, is managed, or is not below Panda's role; "
                            "making a new one",
                            candidate.name, candidate.id, tier.name,
                        )
            if role is not None:
                found[tier.name] = role
        return found

    @staticmethod
    def _adoptable(guild: discord.Guild, role: discord.Role) -> bool:
        me = guild.me
        if me is None or role.managed or role.permissions.value != 0:
            return False
        return _rank(role) < _rank(me.top_role)

    async def _ensure_roles(
        self, guild: discord.Guild, *, order: bool = False
    ) -> dict[str, discord.Role] | None:
        """Every tier's role, made if missing. None if they couldn't all be had.

        If it made any, or with `order`, also puts them in tier order where that is
        needed (see `_order_roles`). Call with the lock held.
        """
        db: Database = self._bot.db
        roles = self._find_roles(guild)
        await self._rename_old(guild, roles)
        made = False
        try:
            for tier in TIERS:
                if tier.name in roles:
                    continue
                roles[tier.name] = await guild.create_role(
                    name=tier.name,
                    colour=discord.Colour(tier.colour),
                    hoist=False,
                    mentionable=False,
                    permissions=discord.Permissions.none(),
                    reason=ROLE_REASON,
                )
                made = True
        except discord.HTTPException as exc:
            self._block(f"could not create the tier roles: {_why(exc)}")
            return None
        except Exception:
            log.exception("bamboo: could not create the tier roles")
            return None
        finally:
            # What exists is remembered even if a later one failed.
            for tier in TIERS:
                if tier.name in roles:
                    db.set_setting(tier.key, str(roles[tier.name].id))
        if order or made:
            await self._order_roles(guild, [roles[t.name] for t in TIERS], force=made)
        return roles

    async def _rename_old(self, guild: discord.Guild, roles: dict[str, discord.Role]) -> None:
        """Give a role that still has a rank's old name the new one, in place. Only a role
        that is safe to adopt is touched, and never when the new name is already taken
        (that would make two roles of one name)."""
        for tier in TIERS:
            role = roles.get(tier.name)
            if role is None or role.name.casefold() == tier.name.casefold():
                continue
            if role.name.casefold() not in {n.casefold() for n in tier.old_names}:
                continue
            if not self._adoptable(guild, role):
                self._warn_once(
                    role, "it has permissions, is managed, or is not below Panda's role"
                )
                continue
            if any(r.name.casefold() == tier.name.casefold() for r in guild.roles):
                self._warn_once(role, f"a role named {tier.name!r} already exists")
                continue
            if self._clock() < self._blocked_until:
                continue
            try:
                old_name = role.name
                await role.edit(name=tier.name, reason=ROLE_REASON)
            except discord.HTTPException as exc:
                self._block(f"could not rename the {role.name} role: {_why(exc)}")
            except Exception:
                log.exception("bamboo: could not rename the %s role", role.name)
            else:
                log.info("bamboo: renamed the %s role to %s (%d)", old_name, tier.name, role.id)

    def _warn_once(self, role: discord.Role, reason: str) -> None:
        if role.id in self._warned:
            return
        self._warned.add(role.id)
        log.warning("bamboo: not renaming the role %r (%d): %s", role.name, role.id, reason)

    async def _order_roles(
        self, guild: discord.Guild, tier_roles: list[discord.Role], *, force: bool
    ) -> None:
        """Put the tier roles in order, lowest tier lowest, directly below Panda's role.

        Unless `force`, only if they are out of order among themselves or any ranks
        below Gamer, so a role an admin placed above them stays where it is.

        Every role below Panda's own gets a position in one call (the others first,
        in their current order, then the tiers), so the result doesn't depend on
        how Discord reads ties or gaps. @everyone, Panda's role and anything above
        it are never in the call.
        """
        try:
            me = guild.me
            # The cached positions are stale after a role is made, so read them anew.
            fresh = await guild.fetch_roles()
            top = next((r for r in fresh if me is not None and r.id == me.top_role.id), None)
            if top is None:
                log.error("bamboo: Panda's own role is not known, so the tiers are not ordered")
                return
            ids = {r.id for r in tier_roles}
            by_id = {r.id: r for r in fresh}
            if any(rid not in by_id or _rank(by_id[rid]) > _rank(top) for rid in ids):
                log.error("bamboo: a tier role is not below Panda's role, so it can't be ordered")
                return
            below = sorted(
                (r for r in fresh if r.id != guild.id and _rank(r) < _rank(top)), key=_rank
            )
            if not force:
                ranked = [by_id[r.id] for r in tier_roles]
                gamer = next((r for r in below if r.name.casefold() == "gamer"), None)
                in_order = all(_rank(x) < _rank(y) for x, y in zip(ranked, ranked[1:]))
                hidden = gamer is not None and any(_rank(r) < _rank(gamer) for r in ranked)
                if in_order and not hidden:
                    return
            wanted = [
                *(r for r in below if r.id not in ids),
                *(by_id[r.id] for r in tier_roles),
            ]
            if len(wanted) >= top.position:
                # Discord leaves new roles tied at position 1 and refuses any position
                # at or above Panda's own, so only a renumbering by the Discord app
                # (an admin dragging any role once) makes room.
                log.error(
                    "bamboo: the role positions leave no room to order the tiers; an"
                    " admin moving any role once in Server Settings, Roles makes room,"
                    " and the next restart orders them"
                )
                return
            moves = {discord.Object(id=r.id): n for n, r in enumerate(wanted, start=1)}
            await guild.edit_role_positions(moves, reason=ROLE_REASON)
            log.info("bamboo: ordered the tier roles: %s", ", ".join(r.name for r in wanted))
        except discord.HTTPException as exc:
            self._block(f"could not order the tier roles: {_why(exc)}")
        except Exception:
            log.exception("bamboo: could not order the tier roles")

    def _block(self, why: str) -> None:
        log.error("bamboo: %s; no role changes for %d minutes", why, BLOCKED_FOR_S // 60)
        self._blocked_until = self._clock() + BLOCKED_FOR_S

    async def _set_tier(
        self, member: discord.Member, index: int | None, roles: dict[str, discord.Role]
    ) -> bool:
        """Give `member` the role for tier `index` (None: no tier) and no other tier role.

        Makes no API call when they already hold exactly that. False if Discord refused.
        """
        tier_ids = {role.id for role in roles.values()}
        want = roles[TIERS[index].name] if index is not None else None
        held = [r for r in member.roles if r.id in tier_ids]
        remove = [r for r in held if want is None or r.id != want.id]
        add = want is not None and all(r.id != want.id for r in held)
        try:
            # Added first, so the name never goes without a tier colour in between.
            if add:
                await member.add_roles(want, reason=ROLE_REASON)  # type: ignore[arg-type]
            if remove:
                await member.remove_roles(*remove, reason=ROLE_REASON)
        except discord.HTTPException as exc:
            self._block(f"could not change {member.id}'s tier role: {_why(exc)}")
            return False
        except Exception:
            log.exception("bamboo: could not change %d's tier role", member.id)
            return False
        return True

    async def reconcile(self, guild: discord.Guild) -> bool:
        """Make every member's rank roles match their stored rank, touching only those
        that don't.

        False if a role change failed or they are paused, so that some members may still
        be wrong.
        """
        async with self._lock:
            self._seed_ranks()
            roles = await self._ensure_roles(guild, order=True)
            if roles is None:
                return False
            done = await self._set_stored_tiers(guild, roles)
            return done and self._clock() >= self._blocked_until

    async def on_member_join(self, member: discord.Member) -> None:
        """Someone who comes back gets the role of their stored rank, without a post."""
        # A role would take someone past membership screening, so that waits.
        if not member.pending:
            await self._restore_rank(member)

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if before.pending and not after.pending:
            await self._restore_rank(after)

    async def _restore_rank(self, member: discord.Member) -> None:
        if not self._bot.config.background_jobs or member.bot:
            return
        if member.guild.id != self._bot.config.guild_id:
            return
        async with self._lock:
            index = held_index(self._bot.db, member.id)
            if index is None:
                return
            if self._clock() < self._blocked_until:
                self._reconcile_pending = True
                return
            roles = await self._ensure_roles(member.guild)
            if roles is None or not await self._set_tier(member, index, roles):
                self._reconcile_pending = True
