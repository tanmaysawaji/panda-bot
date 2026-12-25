"""#counting: people count up from 1, one number per message."""

from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

import discord

from .checks import stored_id
from .db import Database
from .setup import COUNTING_CHANNEL_KEY

log = logging.getLogger(__name__)

COUNT_KEY = "counting_count"
LAST_USER_KEY = "counting_last_user_id"
RECORD_KEY = "counting_record"
LAST_MESSAGE_KEY = "counting_last_message_id"

# Only what a person typed: a thread made in #counting, a rename or a pin puts text
# in `content` too, with a person as its author.
JUDGED_TYPES = (discord.MessageType.default, discord.MessageType.reply)

# [0-9], not `\d`, which would also take Arabic-Indic and other scripts' digits.
_NUMBER = re.compile(r"\s*([0-9]{1,12})\s*")

OK = "✅"
WRONG = "❌"


def broke_the_count_text(mention: str, reached: int, record: int) -> str:
    return f"{mention} broke the count at **{reached}**. Next number is **1**. Record: **{record}**."


def _int_setting(db: Database, key: str) -> int | None:
    raw = db.get_setting(key)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        log.error("setting %s holds %r, which is not a number", key, raw)
        return None


class Counting:
    """Owned by the bot; `on_message` is called from `Panda.on_message`."""

    def __init__(self, bot: Any) -> None:
        self._bot = bot
        # Open unless a catch-up is under way; live messages wait on it.
        self._open = asyncio.Event()
        self._open.set()

    def hold(self) -> None:
        """Make live messages wait until `catch_up` has finished."""
        self._open.clear()

    def release(self) -> None:
        self._open.set()

    async def on_message(self, message: discord.Message) -> None:
        if not self._wanted(message):
            return
        # Messages that arrived during a catch-up are judged after it, and the
        # event wakes its waiters in the order they began waiting.
        if not self._open.is_set():
            await self._open.wait()
        await self._judge(message)

    def _wanted(self, message: discord.Message) -> bool:
        # A dev session runs against a snapshot, so it would judge real
        # messages with stale state.
        if not self._bot.config.background_jobs:
            return False
        if message.guild is None:
            return False
        channel_id = stored_id(self._bot.db, COUNTING_CHANNEL_KEY)
        return channel_id is not None and message.channel.id == channel_id

    async def catch_up(self, guild: discord.Guild) -> None:
        """Judge what was posted in #counting while Panda was away, then let live messages in.

        Always releases the hold, even on failure: live counting carries on.
        """
        try:
            db: Database = self._bot.db
            if not self._bot.config.background_jobs:
                return
            channel_id = stored_id(db, COUNTING_CHANNEL_KEY)
            last = _int_setting(db, LAST_MESSAGE_KEY)
            channel = guild.get_channel(channel_id) if channel_id is not None else None
            if channel is None or last is None:
                return
            async for message in channel.history(
                after=discord.Object(id=last), oldest_first=True, limit=None
            ):
                await self._judge(message)
        except Exception:
            log.exception("counting: could not catch up on missed messages")
        finally:
            self.release()

    async def _judge(self, message: discord.Message) -> None:
        db: Database = self._bot.db
        # Snowflakes are time-ordered: anything at or below the last one seen was
        # already judged, by the catch-up or live.
        last_seen = _int_setting(db, LAST_MESSAGE_KEY)
        if last_seen is not None and message.id <= last_seen:
            return
        # Every message in the channel, judged or not, so a long chat backlog is
        # not read again at the next start.
        db.set_setting(LAST_MESSAGE_KEY, str(message.id))
        if message.author.bot:
            return
        if getattr(message, "type", discord.MessageType.default) not in JUDGED_TYPES:
            return
        match = _NUMBER.fullmatch(message.content or "")
        if match is None:
            return
        number = int(match.group(1))

        # Everything up to the reactions is synchronous: each message is handled
        # in its own task, so state decided after an await could be judged out
        # of order against the next message.
        count = _int_setting(db, COUNT_KEY) or 0
        record = _int_setting(db, RECORD_KEY) or 0
        last_user = _int_setting(db, LAST_USER_KEY)
        author_id = message.author.id
        if number == count + 1 and author_id != last_user:
            db.set_setting(COUNT_KEY, str(number))
            db.set_setting(LAST_USER_KEY, str(author_id))
            if number > record:
                db.set_setting(RECORD_KEY, str(number))
            await self._react(message, OK)
            return

        # Nothing counted yet: a wrong number breaks nothing.
        announce = count > 0
        if announce:
            db.set_setting(COUNT_KEY, "0")
            db.delete_setting(LAST_USER_KEY)
        await self._react(message, WRONG)
        if announce:
            try:
                await message.channel.send(
                    broke_the_count_text(message.author.mention, count, record)
                )
            except Exception:
                log.exception("counting: could not post in #counting")

    @staticmethod
    async def _react(message: discord.Message, emoji: str) -> None:
        try:
            await message.add_reaction(emoji)
        except Exception:
            log.exception("counting: could not react to message %d", message.id)
