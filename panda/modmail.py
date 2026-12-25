"""Modmail: DMs to Panda are relayed to the admins-only #panda-modmail."""

from __future__ import annotations

import logging
from typing import Any

import discord

from .adminlog import DESCRIPTION_LIMIT, FIELD_LIMIT, safe_text
from .checks import admin_role_id, stored_id
from .quotes import escape_text
from .setup import MODMAIL_CHANNEL_KEY, opened_to_others

log = logging.getLogger(__name__)

# Discord's error code for a user whose privacy settings block DMs from Panda.
DMS_CLOSED_CODE = 50007

SENT_TO_ADMINS = "Sent to the admins. They'll reply here."
COULD_NOT_REACH = "I couldn't reach the admins just now. Try again in a moment."
REPLY_SENT = "Sent."
NO_TEXT = "(no text)"


def dms_closed_text(name: str) -> str:
    return f"I couldn't DM {escape_text(name)}: their DMs are closed."


def reply_dm_text(admin_name: str, text: str) -> str:
    return f"**{escape_text(admin_name)}** (admins): {text}"


def _with_header(header: str, text: str) -> str:
    return f"{header}\n{safe_text(text, DESCRIPTION_LIMIT - len(header) - 1)}"


RELAYED_TYPES = (discord.MessageType.default, discord.MessageType.reply)


def relayed_text(message: Any) -> str:
    """What the person sent: their text, else a forwarded message's text, plus sticker names.

    A forward carries its text in a snapshot, not in `content`, and a sticker-only
    message has no text at all; without this both would reach the admins as "(no text)".
    """
    parts = [message.content] if message.content else []
    if not parts:
        for snapshot in getattr(message, "message_snapshots", None) or []:
            if getattr(snapshot, "content", ""):
                parts.append(f"(forwarded) {snapshot.content}")
    for sticker in getattr(message, "stickers", None) or []:
        parts.append(f"(sticker: {sticker.name})")
    return "\n".join(parts)


def incoming_embed(author: discord.abc.User, text: str, urls: list[str]) -> discord.Embed:
    header = f"📨 From {author.mention} ({escape_text(author.name)})"
    if text:
        description = _with_header(header, text)
    else:
        description = header if urls else f"{header}\n{NO_TEXT}"
    embed = discord.Embed(description=description, timestamp=discord.utils.utcnow())
    if urls:
        shown: list[str] = []
        used = 0
        for url in urls:
            if used + len(url) + 1 > FIELD_LIMIT - 20:
                break
            shown.append(url)
            used += len(url) + 1
        if len(shown) < len(urls):
            shown.append(f"(and {len(urls) - len(shown)} more)")
        embed.add_field(name="Attachments", value="\n".join(shown), inline=False)
    return embed


def reply_copy_embed(member: discord.abc.User, admin_name: str, text: str) -> discord.Embed:
    header = f"📤 Reply to {member.mention} from {escape_text(admin_name)}"
    return discord.Embed(
        description=_with_header(header, text), timestamp=discord.utils.utcnow()
    )


class Modmail:
    """Owned by the bot; `on_message` is called from `Panda.on_message`."""

    def __init__(self, bot: Any) -> None:
        self._bot = bot
        self._refused_public = False

    def channel(self) -> Any:
        """#panda-modmail, or None when it is unknown or visible to @everyone.

        Modmail is private conversation: it must never be posted where everyone
        can read it, so a public channel is treated as missing.
        """
        guild = self._bot.get_guild(self._bot.config.guild_id)
        channel_id = stored_id(self._bot.db, MODMAIL_CHANNEL_KEY)
        channel = guild.get_channel(channel_id) if guild and channel_id is not None else None
        if channel is None:
            log.error("modmail: #panda-modmail is not known; not posting")
            return None
        role_id = admin_role_id(self._bot.db)
        role = guild.get_role(role_id) if role_id is not None else None
        if opened_to_others(channel, guild, role):
            if not self._refused_public:
                self._refused_public = True
                log.error("modmail: #panda-modmail is visible beyond panda-admin; not posting")
            return None
        return channel

    async def post_copy(self, embed: discord.Embed) -> bool:
        """Post `embed` in #panda-modmail. False if it could not be posted."""
        channel = self.channel()
        if channel is None:
            return False
        try:
            await channel.send(embed=embed)
        except Exception:
            log.exception("modmail: could not post in #panda-modmail")
            return False
        return True

    async def on_message(self, message: discord.Message) -> None:
        if not isinstance(message.channel, discord.DMChannel):
            return
        author = message.author
        if author.bot or author.id == self._bot.user.id:
            return
        # Pins and other system messages in the DM are not something the person wrote.
        if getattr(message, "type", discord.MessageType.default) not in RELAYED_TYPES:
            return
        urls = [a.url for a in message.attachments]
        posted = await self.post_copy(incoming_embed(author, relayed_text(message), urls))
        try:
            await message.channel.send(SENT_TO_ADMINS if posted else COULD_NOT_REACH)
        except Exception:
            log.exception("modmail: could not answer %d in their DM", author.id)
