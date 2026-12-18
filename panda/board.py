"""The soundboard: one message of up to 25 buttons in #panda-soundboard.

The message is always rendered whole from the database, never patched, and
every refresh runs under one lock, so concurrent changes converge on the
current state. Its ID lives in `settings`; if the message is deleted, a new
one is posted.

Buttons are a `DynamicItem` whose custom id carries the sound id. discord.py
routes any click matching the template to it, with no view state, so every
board message (including ones posted before a restart) keeps working.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

import discord

from .checks import answer_unexpected_error, commands_channel_id, stored_id
from .db import BOARD_SIZE, Sound
from .setup import BOARD_CHANNEL_KEY
from .voice import VoiceError

if TYPE_CHECKING:
    from .db import Database

log = logging.getLogger(__name__)

BOARD_MESSAGE_KEY = "board_message_id"

BUTTONS_PER_ROW = 5
CLEANUP_HISTORY_LIMIT = 50

TITLE = "**Panda soundboard**"
INSTRUCTIONS = "Click a sound to play it in your voice channel."

NOT_ON_BOARD = "That sound isn't on the board any more."
JOIN_VOICE_FIRST = "Join a voice channel first, then click again."
PLAY_FAILED = "Something went wrong playing that sound."


def render_content(has_sounds: bool, commands_channel: int | None) -> str:
    """The board message's text."""
    if has_sounds:
        return f"{TITLE}\n{INSTRUCTIONS}"
    # Without a known #panda there is nothing to link, so name it in plain text.
    where = f"<#{commands_channel}>" if commands_channel is not None else "#panda"
    return f"{TITLE}\nNo sounds on the board yet. Add one with /add_sound in {where}."


def render_view(
    sounds: Sequence[Sound], *, with_emoji: bool = True
) -> discord.ui.View | None:
    """One button per sound, in the given order, five to a row.

    Returns None for an empty board, which removes every component when the
    message is edited. Sounds beyond `BOARD_SIZE` are dropped and logged; the
    database already refuses a 26th activation. `with_emoji=False` renders
    label-only buttons, the fallback when Discord rejects an emoji.
    """
    if not sounds:
        return None
    if len(sounds) > BOARD_SIZE:
        log.error("%d sounds are active; showing the first %d", len(sounds), BOARD_SIZE)
    view = discord.ui.View(timeout=None)
    for index, sound in enumerate(sounds[:BOARD_SIZE]):
        view.add_item(
            PlayButton.for_sound(
                sound, row=index // BUTTONS_PER_ROW, with_emoji=with_emoji
            )
        )
    return view


class PlayButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"panda:play:(?P<sound_id>[0-9]+)",
):
    """A board button. Clicking it plays its sound in the clicker's voice channel."""

    def __init__(
        self,
        sound_id: int,
        *,
        emoji: str | None = None,
        label: str | None = None,
        row: int | None = None,
    ) -> None:
        super().__init__(
            discord.ui.Button(
                style=discord.ButtonStyle.secondary,
                emoji=emoji,
                label=label,
                custom_id=f"panda:play:{sound_id}",
                row=row,
            )
        )
        self.sound_id = sound_id

    @classmethod
    def for_sound(
        cls, sound: Sound, *, row: int | None = None, with_emoji: bool = True
    ) -> PlayButton:
        # Labels are plain text, so the name goes in as is, unescaped.
        emoji = sound.emoji if with_emoji else None
        return cls(sound.id, emoji=emoji, label=sound.name, row=row)

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button[Any],
        match: Any,
        /,
    ) -> PlayButton:
        return cls(int(match["sound_id"]))

    async def callback(self, interaction: discord.Interaction) -> None:
        # Dynamic items bypass View.on_error; discord.py would only log this.
        try:
            await handle_click(interaction, self.sound_id)
        except Exception as exc:
            await answer_unexpected_error(
                interaction, exc, f"board click on sound {self.sound_id}"
            )


async def handle_click(interaction: discord.Interaction, sound_id: int) -> None:
    """Play `sound_id` for whoever clicked, or tell them privately why not."""
    bot: Any = interaction.client
    sound = bot.db.get_sound(sound_id)
    if sound is None or not sound.active:
        await interaction.response.send_message(NOT_ON_BOARD, ephemeral=True)
        return

    voice_state = getattr(interaction.user, "voice", None)
    channel = voice_state.channel if voice_state is not None else None
    if channel is None:
        await interaction.response.send_message(JOIN_VOICE_FIRST, ephemeral=True)
        return

    # Acknowledge first: joining voice can take longer than Discord's 3 seconds.
    await interaction.response.defer()
    try:
        await bot.voice.play(channel, sound_id)
    except VoiceError as exc:
        await interaction.followup.send(exc.message, ephemeral=True)
    except Exception:
        log.exception("playing sound %d failed", sound_id)
        await interaction.followup.send(PLAY_FAILED, ephemeral=True)


class Board:
    """Keeps the board message in #panda-soundboard matching the database."""

    def __init__(self, bot: Any) -> None:
        self._bot = bot
        self._lock = asyncio.Lock()

    @property
    def _db(self) -> Database:
        return self._bot.db

    @property
    def message_id(self) -> int | None:
        return stored_id(self._db, BOARD_MESSAGE_KEY)

    def _channel(self) -> discord.TextChannel | None:
        channel_id = stored_id(self._db, BOARD_CHANNEL_KEY)
        if channel_id is None:
            return None
        channel = self._bot.get_channel(channel_id)
        return channel if isinstance(channel, discord.TextChannel) else None

    async def start(self) -> None:
        """Post or update the board, then clear Panda's other messages from its channel.

        Call once at startup, after server setup.
        """
        async with self._lock:
            channel = await self._publish()
            if channel is not None:
                await self._delete_strays(channel)

    async def refresh(self) -> None:
        """Re-render the board from the database. Never raises; failures are logged."""
        async with self._lock:
            try:
                await self._publish()
            except Exception:
                log.exception("board: refresh failed")

    async def on_message(self, message: discord.Message) -> None:
        """Delete anything posted in the board channel except Panda's own messages.

        Channel permissions already stop members typing there, but the owner and
        admins bypass them.
        """
        if message.channel.id != stored_id(self._db, BOARD_CHANNEL_KEY):
            return
        if message.author.id == self._bot.user.id:
            return
        try:
            await message.delete()
        except discord.HTTPException as exc:
            log.error("board: could not delete message %d: %s", message.id, exc)

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        if payload.message_id == self.message_id:
            log.info("the board message was deleted; posting a new one")
            await self.refresh()

    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        # A moderator's purge takes the board with it just as surely.
        if self.message_id in payload.message_ids:
            log.info("the board message was bulk-deleted; posting a new one")
            await self.refresh()

    async def _publish(self) -> discord.TextChannel | None:
        """Edit the stored board message to the current state, or post a new one."""
        channel = self._channel()
        if channel is None:
            log.error("board: #panda-soundboard is unknown, so the board can't be posted")
            return None

        sounds = self._db.list_active()
        content = render_content(bool(sounds), commands_channel_id(self._db))
        try:
            await self._write(channel, content, render_view(sounds))
            return channel
        except discord.HTTPException as exc:
            if exc.status != 400:
                log.error("board: could not update the board message: %s", exc)
                return channel
            # Most likely an emoji newer than Discord supports. Without emoji the
            # board keeps working until that sound is deactivated.
            log.error(
                "board: Discord rejected the board (%s); showing it without emoji."
                " Sounds on the board: %s",
                exc,
                ", ".join(f"{s.emoji} {s.name!r}" for s in sounds) or "none",
            )
        try:
            await self._write(channel, content, render_view(sounds, with_emoji=False))
        except discord.HTTPException as exc:
            log.error("board: the board without emoji was rejected too: %s", exc)
        return channel

    async def _write(
        self, channel: discord.TextChannel, content: str, view: discord.ui.View | None
    ) -> None:
        """Edit the stored message, or post a new one if it is gone. Raises HTTPException."""
        message_id = self.message_id
        if message_id is not None:
            try:
                await channel.get_partial_message(message_id).edit(
                    content=content, view=view
                )
                return
            except discord.NotFound:
                log.info("board message %d is gone; posting a new one", message_id)
        message = await channel.send(content, view=view)
        self._db.set_setting(BOARD_MESSAGE_KEY, str(message.id))
        log.info("board: posted the board message (%d)", message.id)

    async def _delete_strays(self, channel: discord.TextChannel) -> None:
        """Delete everything but the board, so the channel shows only the board."""
        board_id = self.message_id
        try:
            async for message in channel.history(limit=CLEANUP_HISTORY_LIMIT):
                if message.id == board_id:
                    continue
                try:
                    await message.delete()
                except discord.HTTPException as exc:
                    log.error("board: could not delete stray message %d: %s", message.id, exc)
        except discord.HTTPException as exc:
            log.error("board: could not read #panda-soundboard history: %s", exc)
