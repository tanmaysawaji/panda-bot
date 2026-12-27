"""Welcome and leave lines in #general, and the Gamer role for everyone who joins."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from typing import Any

import discord

from .catchup import (
    Gap,
    Retry,
    add_range,
    drop_range,
    older_version_until,
    ranges,
    surely_unsent,
)
from .checks import COMMANDS_CHANNEL_KEY, MUSIC_CHANNEL_KEY, stored_id
from .quotes import escape_text
from .setup import (
    BOARD_CHANNEL_KEY,
    GAMER_ROLE_KEY,
    GENERAL_CHANNEL_KEY,
    VALORANT_CHANNEL_KEY,
)

log = logging.getLogger(__name__)

AUTO_ROLE_REASON = "Panda auto-role"
# Set once the startup backfill has run to the end. After that only joiners get
# Gamer, so a Gamer an admin takes off someone stays off across restarts.
BACKFILL_DONE_KEY = "gamer_backfill_done"
# Stretches whose joiners may still be owed a welcome.
JOIN_RANGES_KEY = "welcome_join_ranges"
# A dead connection takes up to a minute to notice.
JOIN_MARGIN_S = 120
JOIN_KEEP_S = 7 * 86400


def welcome_text(
    mention: str, server_name: str, *, soundboard: str, music: str, valorant: str, commands: str
) -> str:
    """The welcome line. The keyword arguments are how each channel is shown."""
    return (
        f"Welcome {mention} to **{escape_text(server_name)}**! There aren't many rules, "
        "just don't be a dick to anyone in the server. That means nothing racist, no "
        "hate, no harassing people, and nothing NSFW or otherwise inappropriate. Joking "
        "around is fine, just don't be weird about it.\n"
        "\n"
        "Here's what we've got:\n"
        f"🔊 **Soundboard:** hop in a voice channel and click a sound in {soundboard}\n"
        "👋 **Entrance sound:** pick one with `/entrance set` and it plays when you join "
        "voice\n"
        f"🎵 **Music:** `/music play` in {music}\n"
        f"🎯 **Valorant:** `/valorant link` and your matches show up in {valorant}\n"
        "💬 **Quotes:** someone said something dumb? Save it with `/quote add`\n"
        "🎂 **Birthdays:** `/birthday set` and you'll get a shoutout on the day\n"
        "🎋 **Bamboo:** hang out in voice and chat to earn it and rank up\n"
        "\n"
        f"Commands go in {commands}, except music. `/panda help` has the rest.\n"
        "Want something added, or need the admins? Just DM Panda Bot. Have fun!"
    )


def leave_text(name: str) -> str:
    return f"**{escape_text(name)}** left. Gone but never forgotten..."


class Welcome:
    """Owned by the bot; its listeners are registered in `setup_hook`."""

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._lock = asyncio.Lock()
        self._retry = Retry("welcomes", self._welcome_owed, sleep)

    def start(self) -> None:
        """Catch up after gaps. Call once at startup, with background jobs on."""
        uptime = getattr(self._bot, "uptime", None)
        if uptime is not None:
            uptime.subscribe(self.catch_up)

    async def close(self) -> None:
        """Stop any retry that is waiting."""
        await self._retry.close()

    def _guild(self) -> discord.Guild | None:
        return self._bot.get_guild(self._bot.config.guild_id)  # type: ignore[no-any-return]

    def _channel(self, guild: discord.Guild) -> Any:
        channel_id = stored_id(self._bot.db, GENERAL_CHANNEL_KEY)
        channel = guild.get_channel(channel_id) if channel_id is not None else None
        if channel is None:
            log.error("welcome: #general is not known; not posting")
        return channel

    def _link(self, key: str, name: str) -> str:
        """A clickable channel, or its plain name if Panda doesn't know its id."""
        channel_id = stored_id(self._bot.db, key)
        return f"<#{channel_id}>" if channel_id is not None else f"#{name}"

    def _welcome_text(self, member: discord.Member) -> str:
        return welcome_text(
            member.mention,
            member.guild.name,
            soundboard=self._link(BOARD_CHANNEL_KEY, "panda-soundboard"),
            music=self._link(MUSIC_CHANNEL_KEY, "panda-music"),
            valorant=self._link(VALORANT_CHANNEL_KEY, "panda-valorant"),
            commands=self._link(COMMANDS_CHANNEL_KEY, "panda"),
        )

    def _gamer(self, guild: discord.Guild) -> discord.Role | None:
        role_id = stored_id(self._bot.db, GAMER_ROLE_KEY)
        role = guild.get_role(role_id) if role_id is not None else None
        if role is None:
            log.error("welcome: the Gamer role is not known; not giving it")
        return role

    async def _post(self, guild: discord.Guild, text: str) -> bool:
        """Post in #general. False only if the message surely did not get there."""
        channel = self._channel(guild)
        if channel is None:
            return False
        try:
            await channel.send(text, suppress_embeds=True)
        except Exception as exc:
            log.exception("welcome: could not post in #general")
            return not surely_unsent(exc)
        return True

    async def _welcome(self, member: discord.Member, joined_at: int | None) -> bool:
        """The welcome line and Gamer, each only if not done for this join. False if
        either is still owed."""
        db = self._bot.db
        sent = True
        # Claimed before posting: a crash between the two loses a welcome, which
        # beats posting it twice.
        if joined_at is None or db.claim_welcome(member.id, joined_at, "post"):
            sent = await self._post(member.guild, self._welcome_text(member))
            if not sent and joined_at is not None:
                db.unclaim_welcome(member.id, joined_at, "post")
        if joined_at is not None and db.has_welcome(member.id, joined_at, "gamer"):
            return sent
        # A member still in membership screening gets the role once they pass it,
        # which may be while Panda is away, so they are remembered.
        if member.pending:
            if joined_at is not None:
                db.claim_welcome(member.id, joined_at, "screening")
            return sent
        given = await self._give_gamer(member)
        # Recorded so that a later run never returns a role an admin took away.
        if given and joined_at is not None:
            db.claim_welcome(member.id, joined_at, "gamer")
        return sent and given is not None

    @staticmethod
    def _joined_at(member: discord.Member) -> int | None:
        joined = getattr(member, "joined_at", None)
        return None if joined is None else int(joined.timestamp())

    async def catch_up(self, gap: Gap) -> None:
        """Welcome those who joined during a gap and are still here."""
        if not self._bot.config.background_jobs:
            return
        add_range(self._bot.db, JOIN_RANGES_KEY, gap.start - JOIN_MARGIN_S, gap.end)
        if not await self._welcome_owed():
            self._retry.schedule()

    async def _welcome_owed(self) -> bool:
        """Welcome the joiners of every range still owed. False if any is still owed."""
        async with self._lock:
            db = self._bot.db
            guild = self._guild()
            done = await self._gamer_after_screening(guild)
            # An older version welcomed those who joined while it ran, which on a quiet
            # server can be an hour longer than it left any sign of.
            older = older_version_until(db)
            covered = older + 3600 if older else 0
            for start, end in ranges(db, JOIN_RANGES_KEY):
                if end < self._clock() - JOIN_KEEP_S:
                    log.error("welcome: gave up welcoming who joined from %d to %d", start, end)
                else:
                    if guild is None or guild.unavailable or not guild.chunked:
                        return False
                    joiners = sorted(
                        (at, m.id, m)
                        for m in guild.members
                        if not m.bot
                        and (at := self._joined_at(m)) is not None
                        and start <= at <= end
                        and at > covered
                    )
                    sent = [await self._welcome(m, at) for at, _, m in joiners]
                    if not all(sent):
                        done = False
                        continue
                drop_range(db, JOIN_RANGES_KEY, start, end)
            return done

    async def _gamer_after_screening(self, guild: discord.Guild | None) -> bool:
        """Give Gamer to those who passed membership screening unseen. False if it is
        still owed to anyone who has passed."""
        db = self._bot.db
        waiting = db.screening_joiners()
        if not waiting:
            return True
        if guild is None or guild.unavailable or not guild.chunked:
            return False
        done = True
        for user_id, joined_at in waiting:
            member = guild.get_member(user_id)
            # Gone, or left and joined again.
            if member is not None and self._joined_at(member) == joined_at:
                if member.pending:
                    continue
                if not db.has_welcome(user_id, joined_at, "gamer"):
                    given = await self._give_gamer(member)
                    if given is None:
                        done = False
                        continue
                    if given:
                        db.claim_welcome(user_id, joined_at, "gamer")
            db.unclaim_welcome(user_id, joined_at, "screening")
        return done

    async def _give_gamer(self, member: discord.Member) -> bool | None:
        """Give `member` the Gamer role. False if Discord forbids it, None if it failed
        in a way worth trying again."""
        role = self._gamer(member.guild)
        if role is None:
            return None
        try:
            await member.add_roles(role, reason=AUTO_ROLE_REASON)
        except discord.Forbidden:
            log.error(
                "welcome: could not give Gamer to %d: Panda lacks Manage Roles or its "
                "role is below Gamer",
                member.id,
            )
            return False
        except Exception:
            log.exception("welcome: could not give Gamer to %d", member.id)
            return None
        return True

    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot or member.guild.id != self._bot.config.guild_id:
            return
        # A dev session keeps quiet: prod welcomes whoever joined when it is back.
        if not self._bot.config.background_jobs:
            return
        joined_at = self._joined_at(member)
        if not await self._welcome(member, joined_at) and joined_at is not None:
            add_range(self._bot.db, JOIN_RANGES_KEY, joined_at, joined_at)
            self._retry.schedule()

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.bot or after.guild.id != self._bot.config.guild_id:
            return
        if before.pending and not after.pending:
            given = await self._give_gamer(after)
            joined_at = self._joined_at(after)
            if joined_at is None:
                return
            db = self._bot.db
            if given is None:
                db.claim_welcome(after.id, joined_at, "screening")
                self._retry.schedule()
                return
            if given:
                db.claim_welcome(after.id, joined_at, "gamer")
            db.unclaim_welcome(after.id, joined_at, "screening")

    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        if payload.guild_id != self._bot.config.guild_id or payload.user.bot:
            return
        guild = self._guild()
        if guild is None:
            return
        # A cached member carries the nickname; an uncached user falls back to
        # the global name, then the username.
        await self._post(guild, leave_text(payload.user.display_name))

    async def give_gamer_to_everyone(self, guild: discord.Guild) -> int:
        """Give Gamer to every human who lacks it, once. Returns how many were given.

        Runs until it completes once, then never again (a stored flag). Stops at
        the first Forbidden: it means every later add would fail too, and the
        flag stays unset so the next start tries again.
        """
        if self._bot.db.get_setting(BACKFILL_DONE_KEY) is not None:
            return 0
        role = self._gamer(guild)
        if role is None:
            return 0
        given = 0
        for member in list(guild.members):
            if member.bot or member.pending or any(r.id == role.id for r in member.roles):
                continue
            try:
                await member.add_roles(role, reason=AUTO_ROLE_REASON)
            except discord.Forbidden:
                log.error(
                    "welcome: startup Gamer backfill stopped: Panda lacks Manage Roles "
                    "or its role is below Gamer"
                )
                return given
            except Exception:
                log.exception("welcome: could not give Gamer to %d", member.id)
                continue
            given += 1
        self._bot.db.set_setting(BACKFILL_DONE_KEY, "1")
        log.info("welcome: gave Gamer to %d member(s) at startup", given)
        return given
