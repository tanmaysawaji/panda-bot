"""Activity points, the eight tier roles and the tier-up announcements.

A minute in voice and a message (at most one a minute) are a point each. Tiers are
roles Panda makes and keeps in step with a member's points, directly below its own
role so that their colour shows over Gamer's.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from zoneinfo import ZoneInfo

import discord

from .checks import COMMANDS_CHANNEL_KEY, stored_id
from .db import Database

log = logging.getLogger(__name__)

PACIFIC = ZoneInfo("America/Los_Angeles")
TICK_S = 60
MESSAGE_GAP_S = 60
ROLE_REASON = "Panda activity tier"
# After a Forbidden, role changes wait this long: every later one would fail the
# same way, and a tick every minute would log it for every member.
BLOCKED_FOR_S = 600.0
# Only what a person typed: joins, pins and the like have a human author too.
COUNTED_TYPES = (discord.MessageType.default, discord.MessageType.reply)


@dataclass(frozen=True)
class Tier:
    name: str
    points: int
    colour: int

    @property
    def key(self) -> str:
        return f"tier_role_id:{self.name}"


TIERS: tuple[Tier, ...] = (
    Tier("Rookie", 120, 0x95A5A6),
    Tier("Regular", 600, 0x3498DB),
    Tier("Grinder", 1500, 0x1ABC9C),
    Tier("Veteran", 3000, 0x9B59B6),
    Tier("Elite", 6000, 0xE91E63),
    Tier("Legend", 12000, 0xF39C12),
    Tier("Mythic", 21000, 0xE74C3C),
    Tier("Immortal", 30000, 0xFFD700),
)


def tier_index(points: int) -> int | None:
    """The index in `TIERS` of the highest tier `points` reaches, or None below Rookie."""
    reached = None
    for index, tier in enumerate(TIERS):
        if points >= tier.points:
            reached = index
    return reached


def next_tier(points: int) -> Tier | None:
    """The first tier `points` hasn't reached, or None at the top."""
    for tier in TIERS:
        if points < tier.points:
            return tier
    return None


def tier_up_text(mention: str, tier: Tier) -> str:
    article = "an" if tier.name[0] in "AEIOU" else "a"
    return f"{mention} is now {article} **{tier.name}**."


def _rank(role: Any) -> tuple[int, int]:
    """Sorts roles bottom to top the way discord.py compares them: by position, and
    at the same position the higher id is the lower role."""
    return (role.position, -role.id)


def _why(exc: discord.HTTPException) -> str:
    if isinstance(exc, discord.Forbidden):
        return "Panda lacks Manage Roles"
    return f"Discord refused (HTTP {exc.status}, code {exc.code})"



def gateway_open(bot: Any) -> bool:
    """False while Panda is cut off from Discord.

    discord.py keeps the cached voice states and statuses through an outage, so a
    tick then would credit minutes nobody can be seen spending.
    """
    ws = getattr(bot, "ws", None)
    return ws is not None and bool(ws.open)

class ActivityService:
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

    async def start(self) -> None:
        """Start the tick loop. Call once at startup, after server setup."""
        self._task = asyncio.create_task(self._run(), name="activity")
        self._task.add_done_callback(self._on_loop_done)

    @staticmethod
    def _on_loop_done(task: asyncio.Task[None]) -> None:
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("activity: the tick loop died and will not count voice again", exc_info=exc)

    async def close(self) -> None:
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
        guild = self._guild()
        if guild is not None:
            try:
                await self.reconcile(guild)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("activity: the startup role check failed")
        while True:
            await self._sleep(TICK_S)
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("activity: a tick failed")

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
        """Give every member who has earned it a minute of voice."""
        guild = self._guild()
        if guild is None or not gateway_open(self._bot):
            return
        counted = self.voice_members_to_count(guild)
        if not counted:
            return
        db: Database = self._bot.db
        before = db.activity_points(counted)
        db.add_voice_seconds(counted, self._today(), TICK_S)
        after = db.activity_points(counted)
        await self._points_changed(guild, before, after)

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
        user_id = message.author.id
        if not db.count_message(user_id, self._today(), int(self._clock()), MESSAGE_GAP_S):
            return
        after = db.activity_points([user_id])
        await self._points_changed(guild, {user_id: after[user_id] - 1}, after)

    # Tiers

    async def _points_changed(
        self, guild: discord.Guild, before: dict[int, int], after: dict[int, int]
    ) -> None:
        crossed: list[tuple[discord.Member, Tier]] = []
        async with self._lock:
            roles: dict[str, discord.Role] | None = None
            asked = False
            for user_id, points in after.items():
                member = guild.get_member(user_id)
                if member is None:
                    continue
                now = tier_index(points)
                was = tier_index(before.get(user_id, 0))
                if now is not None and (was is None or was < now):
                    crossed.append((member, TIERS[now]))
                if self._clock() < self._blocked_until:
                    continue
                if not asked:
                    asked = True
                    roles = await self._ensure_roles(guild)
                    if self._clock() < self._blocked_until:
                        continue
                if roles is not None:
                    await self._set_tier(member, now, roles)
        for member, tier in crossed:
            await self._announce(guild, member, tier)

    async def _announce(self, guild: discord.Guild, member: discord.Member, tier: Tier) -> None:
        channel_id = stored_id(self._bot.db, COMMANDS_CHANNEL_KEY)
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        if channel is None:
            log.error("activity: #panda is not known, so the tier-up can't be announced")
            return
        try:
            await channel.send(tier_up_text(member.mention, tier))
        except Exception:
            log.exception("activity: could not announce %d's tier-up", member.id)

    def _find_roles(self, guild: discord.Guild) -> dict[str, discord.Role]:
        """The tier roles that exist: by stored id, else a same-named role that is safe."""
        found: dict[str, discord.Role] = {}
        for tier in TIERS:
            known = stored_id(self._bot.db, tier.key)
            role = next((r for r in guild.roles if known is not None and r.id == known), None)
            if role is None:
                for candidate in guild.roles:
                    if candidate.name.casefold() != tier.name.casefold():
                        continue
                    if self._adoptable(guild, candidate):
                        role = candidate
                        break
                    if candidate.id not in self._warned:
                        self._warned.add(candidate.id)
                        log.warning(
                            "activity: not using the existing role %r (%d) as the %s tier: "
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
            log.exception("activity: could not create the tier roles")
            return None
        finally:
            # What exists is remembered even if a later one failed.
            for tier in TIERS:
                if tier.name in roles:
                    db.set_setting(tier.key, str(roles[tier.name].id))
        if order or made:
            await self._order_roles(guild, [roles[t.name] for t in TIERS], force=made)
        return roles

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
                log.error("activity: Panda's own role is not known, so the tiers are not ordered")
                return
            ids = {r.id for r in tier_roles}
            by_id = {r.id: r for r in fresh}
            if any(rid not in by_id or _rank(by_id[rid]) > _rank(top) for rid in ids):
                log.error("activity: a tier role is not below Panda's role, so it can't be ordered")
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
                    "activity: the role positions leave no room to order the tiers; an"
                    " admin moving any role once in Server Settings, Roles makes room,"
                    " and the next restart orders them"
                )
                return
            moves = {discord.Object(id=r.id): n for n, r in enumerate(wanted, start=1)}
            await guild.edit_role_positions(moves, reason=ROLE_REASON)
        except discord.HTTPException as exc:
            self._block(f"could not order the tier roles: {_why(exc)}")
        except Exception:
            log.exception("activity: could not order the tier roles")

    def _block(self, why: str) -> None:
        log.error("activity: %s; no role changes for %d minutes", why, BLOCKED_FOR_S // 60)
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
            log.exception("activity: could not change %d's tier role", member.id)
            return False
        return True

    async def reconcile(self, guild: discord.Guild) -> None:
        """Make every member's tier roles match their points, touching only those that don't."""
        async with self._lock:
            roles = await self._ensure_roles(guild, order=True)
            if roles is None:
                return
            points = dict(self._bot.db.all_activity_points())
            for member in list(guild.members):
                if member.bot:
                    continue
                if self._clock() < self._blocked_until:
                    break
                await self._set_tier(member, tier_index(points.get(member.id, 0)), roles)
