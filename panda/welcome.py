"""Welcome and leave lines in #general, and the Gamer role for everyone who joins."""

from __future__ import annotations

import logging
from typing import Any

import discord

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

    def __init__(self, bot: Any) -> None:
        self._bot = bot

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

    async def _post(self, guild: discord.Guild, text: str) -> None:
        channel = self._channel(guild)
        if channel is None:
            return
        try:
            await channel.send(text, suppress_embeds=True)
        except Exception:
            log.exception("welcome: could not post in #general")

    async def _give_gamer(self, member: discord.Member) -> bool:
        """Give `member` the Gamer role. False if it could not be given."""
        role = self._gamer(member.guild)
        if role is None:
            return False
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
            return False
        return True

    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot or member.guild.id != self._bot.config.guild_id:
            return
        # Independent: neither failing stops the other.
        await self._post(member.guild, self._welcome_text(member))
        # A member still in membership screening gets the role once they pass it.
        if not member.pending:
            await self._give_gamer(member)

    async def on_member_update(self, before: discord.Member, after: discord.Member) -> None:
        if after.bot or after.guild.id != self._bot.config.guild_id:
            return
        if before.pending and not after.pending:
            await self._give_gamer(after)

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
