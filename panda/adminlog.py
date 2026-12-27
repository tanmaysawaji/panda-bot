"""The admins-only #panda-admin-log: joins, leaves, deleted and edited messages."""

from __future__ import annotations

import logging
from collections import OrderedDict
from datetime import timedelta
from typing import Any

import discord

from .bamboo import format_bamboo
from .checks import admin_role_id, stored_id
from .quotes import escape_text
from .setup import (
    ADMIN_LOG_CHANNEL_KEY,
    BLACKJACK_CHANNEL_KEY,
    BOARD_CHANNEL_KEY,
    STOCK_CHANNEL_KEY,
    VALORANT_CHANNEL_KEY,
    opened_to_others,
)

log = logging.getLogger(__name__)

DESCRIPTION_LIMIT = 4096
FIELD_LIMIT = 1024
NO_TEXT = "(no text)"
UNKNOWN_BEFORE = "(unknown: from before Panda's last restart)"
# An uncached update counts as a fresh edit only this soon after its edit stamp.
FRESH_EDIT = timedelta(seconds=30)
# How many already-logged (message, edit stamp) pairs to remember.
LOGGED_EDITS_KEPT = 1000


def safe_text(text: str, limit: int) -> str:
    """`text` escaped so it shows as typed and pings no one, cut to `limit` characters.

    The cut is made after escaping, so it ends in "…" within the limit and never
    leaves half of an escape behind.
    """
    escaped = escape_text(text)
    if len(escaped) <= limit:
        return escaped
    cut = escaped[: limit - 1]
    # Every backslash starts a two-character escape, so an odd run at the end is
    # an escape whose second half was cut off.
    trailing = len(cut) - len(cut.rstrip("\\"))
    if trailing % 2:
        cut = cut[:-1]
    return cut + "…"


def person(user: discord.abc.User) -> str:
    return f"{user.mention} ({escape_text(user.name)})"


def _stamp(when: Any) -> str:
    seconds = int(when.timestamp())
    return f"<t:{seconds}:F> (<t:{seconds}:R>)"


def _embed(title: str | None = None, description: str | None = None) -> discord.Embed:
    return discord.Embed(
        title=title, description=description, timestamp=discord.utils.utcnow()
    )


def joined_embed(member: discord.Member) -> discord.Embed:
    embed = _embed("📥 Joined", person(member))
    embed.add_field(name="Account created", value=_stamp(member.created_at), inline=False)
    return embed


def left_embed(user: discord.abc.User) -> discord.Embed:
    return _embed("📤 Left", person(user))


def deleted_embed(message: discord.Message) -> discord.Embed:
    embed = _embed(
        "🗑️ Message deleted", safe_text(message.content, DESCRIPTION_LIMIT) or NO_TEXT
    )
    embed.add_field(name="Author", value=person(message.author))
    embed.add_field(name="Channel", value=f"<#{message.channel.id}>")
    if message.attachments:
        names = "\n".join(a.filename for a in message.attachments)
        embed.add_field(
            name="Attachments", value=safe_text(names, FIELD_LIMIT), inline=False
        )
    return embed


def unseen_delete_embed(channel_id: int, count: int = 1) -> discord.Embed:
    subject = "A message" if count == 1 else f"{count} messages"
    verb = "was" if count == 1 else "were"
    return _embed(
        description=(
            f"🗑️ {subject} from before Panda's last restart {verb} deleted in "
            f"<#{channel_id}> (text unknown)."
        )
    )


def edited_embed(
    author: discord.abc.User, channel_id: int, url: str, before: str | None, after: str
) -> discord.Embed:
    embed = _embed("✏️ Message edited")
    embed.add_field(name="Author", value=person(author))
    embed.add_field(name="Channel", value=f"<#{channel_id}>")
    embed.add_field(name="Message", value=f"[Jump to message]({url})", inline=False)
    before_text = UNKNOWN_BEFORE if before is None else safe_text(before, FIELD_LIMIT) or NO_TEXT
    embed.add_field(name="Before", value=before_text, inline=False)
    embed.add_field(name="After", value=safe_text(after, FIELD_LIMIT) or NO_TEXT, inline=False)
    return embed


def bamboo_embed(
    admin: discord.abc.User, member: discord.abc.User, delta: int, balance: int
) -> discord.Embed:
    """A grant (`delta` positive) or a take (negative) by `admin`, and what `member` has now."""
    if delta > 0:
        return _embed(
            "\N{TANABATA TREE} Bamboo given",
            f"{admin.mention} gave {format_bamboo(delta)} to {member.mention}. "
            f"They have {format_bamboo(balance)} now.",
        )
    return _embed(
        "\N{TANABATA TREE} Bamboo taken",
        f"{admin.mention} took {format_bamboo(-delta)} from {member.mention}. "
        f"They have {format_bamboo(balance)} now.",
    )


class AdminLog:
    """Owned by the bot; its listeners are registered in `setup_hook`.

    Each event is handled by exactly one listener. discord.py fires the raw
    event for everything and the cached event only when the message was in its
    cache, so the raw listeners act only on what the cached ones cannot see. A
    bulk delete fires no per-message event, so its cached messages are handled
    in the raw bulk listener.
    """

    def __init__(self, bot: Any) -> None:
        self._bot = bot
        self._logged_edits: OrderedDict[tuple[int, Any], None] = OrderedDict()
        self._refused_public = False

    def _channel(self, guild: discord.Guild) -> Any:
        channel_id = stored_id(self._bot.db, ADMIN_LOG_CHANNEL_KEY)
        return guild.get_channel(channel_id) if channel_id is not None else None

    def _guild(self) -> discord.Guild | None:
        return self._bot.get_guild(self._bot.config.guild_id)  # type: ignore[no-any-return]

    def _log_channel_id(self) -> int | None:
        return stored_id(self._bot.db, ADMIN_LOG_CHANNEL_KEY)

    def _watched(self, guild_id: int | None, channel_id: int) -> bool:
        """True for a channel of Panda's server other than the log itself."""
        return guild_id == self._bot.config.guild_id and channel_id != self._log_channel_id()

    def _message_watched(self, message: discord.Message) -> bool:
        return (
            message.guild is not None
            and not message.author.bot
            and self._watched(message.guild.id, message.channel.id)
        )

    def _admins_can_see(self, channel_id: int) -> bool:
        """False when the panda-admin role is known and cannot view the channel.

        The log must not show text from channels its readers cannot see. With
        the role unknown there is nothing to check against, so it logs.
        """
        guild = self._guild()
        role_id = admin_role_id(self._bot.db)
        if guild is None or role_id is None:
            return True
        role = guild.get_role(role_id)
        if role is None:
            return True
        channel = guild.get_channel_or_thread(channel_id)
        if channel is None:
            return True
        return bool(channel.permissions_for(role).view_channel)

    def _is_pandas_own(self, channel_id: int) -> bool:
        """True for the board, stock, blackjack and leaderboard channels, where Panda does
        the deleting."""
        return channel_id in (
            stored_id(self._bot.db, BOARD_CHANNEL_KEY),
            stored_id(self._bot.db, STOCK_CHANNEL_KEY),
            stored_id(self._bot.db, BLACKJACK_CHANNEL_KEY),
            stored_id(self._bot.db, VALORANT_CHANNEL_KEY),
        )

    def _remember_edit(self, message_id: int, edited_at: Any) -> bool:
        """True the first time this edit is seen, False for a repeat."""
        key = (message_id, edited_at)
        if key in self._logged_edits:
            return False
        self._logged_edits[key] = None
        while len(self._logged_edits) > LOGGED_EDITS_KEPT:
            self._logged_edits.popitem(last=False)
        return True

    async def _post(self, embed: discord.Embed) -> bool:
        """Send to the log channel. False if it did not go out."""
        guild = self._guild()
        channel = self._channel(guild) if guild is not None else None
        if channel is None or guild is None:
            log.error("adminlog: #panda-admin-log is not known; not posting")
            return False
        role_id = admin_role_id(self._bot.db)
        role = guild.get_role(role_id) if role_id is not None else None
        if opened_to_others(channel, guild, role):
            if not self._refused_public:
                self._refused_public = True
                log.error(
                    "adminlog: #panda-admin-log is visible beyond panda-admin; not posting"
                )
            return False
        try:
            await channel.send(embed=embed)
        except Exception:
            log.exception("adminlog: could not post in #panda-admin-log")
            return False
        return True

    async def note(self, text: str) -> None:
        """Log a line about Panda itself; never raises."""
        await self.try_note(text)

    async def try_note(self, text: str) -> bool:
        """`note`, saying whether the line was sent."""
        try:
            return await self._post(_embed(description=text))
        except Exception:
            log.exception("adminlog: could not log a note")
            return False

    async def bamboo_granted(
        self, admin: discord.abc.User, member: discord.abc.User, delta: int, balance: int
    ) -> None:
        """Log an admin's bamboo grant (`delta` negative for a take); never raises."""
        try:
            await self._post(bamboo_embed(admin, member, delta, balance))
        except Exception:
            log.exception("adminlog: could not log a bamboo grant")

    async def on_member_join(self, member: discord.Member) -> None:
        if member.guild.id != self._bot.config.guild_id:
            return
        await self._post(joined_embed(member))

    async def on_raw_member_remove(self, payload: discord.RawMemberRemoveEvent) -> None:
        if payload.guild_id != self._bot.config.guild_id:
            return
        await self._post(left_embed(payload.user))

    async def on_message_delete(self, message: discord.Message) -> None:
        if self._message_watched(message) and self._admins_can_see(message.channel.id):
            await self._post(deleted_embed(message))

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.cached_message is not None:
            return
        if (
            self._watched(payload.guild_id, payload.channel_id)
            and not self._is_pandas_own(payload.channel_id)
            and self._admins_can_see(payload.channel_id)
        ):
            await self._post(unseen_delete_embed(payload.channel_id))

    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        if not self._watched(payload.guild_id, payload.channel_id):
            return
        if not self._admins_can_see(payload.channel_id):
            return
        for message in payload.cached_messages:
            if self._message_watched(message):
                await self._post(deleted_embed(message))
        unseen = len(payload.message_ids) - len(payload.cached_messages)
        if unseen > 0 and not self._is_pandas_own(payload.channel_id):
            await self._post(unseen_delete_embed(payload.channel_id, unseen))

    async def on_message_edit(self, before: discord.Message, after: discord.Message) -> None:
        if not self._message_watched(after) or before.content == after.content:
            return
        if not self._admins_can_see(after.channel.id):
            return
        await self._post(
            edited_embed(after.author, after.channel.id, after.jump_url, before.content, after.content)
        )

    async def on_raw_message_edit(self, payload: discord.RawMessageUpdateEvent) -> None:
        if payload.cached_message is not None or "content" not in payload.data:
            return
        message = payload.message
        if message.author.bot or not self._watched(payload.guild_id, payload.channel_id):
            return
        # Every update arrives as a full message, and a message that was edited
        # once keeps its stamp through later updates (a link preview, a pin). So
        # only a recent stamp is an edit, and each stamp is logged once.
        edited_at = message.edited_at
        if edited_at is None or discord.utils.utcnow() - edited_at > FRESH_EDIT:
            return
        if not self._remember_edit(message.id, edited_at):
            return
        if not self._admins_can_see(payload.channel_id):
            return
        await self._post(
            edited_embed(message.author, payload.channel_id, message.jump_url, None, message.content)
        )
