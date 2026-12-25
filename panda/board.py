"""The soundboard: four messages of up to 25 buttons each in #panda-soundboard.

Each board is rendered whole from the database, never patched, and every
refresh runs under one lock, so concurrent changes converge on the current
state. Message IDs live in `settings`. Discord shows messages oldest first and
a bot cannot reorder them, so whenever the four are not stored in board order
(or one is gone), all four are deleted and posted again in order.

Buttons are a `DynamicItem` whose custom id carries the sound id. discord.py
routes any click matching the template to it, with no view state, so every
board message (including ones posted before a restart) keeps working.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING, Any

import discord

from .activity import PACIFIC
from .checks import answer_unexpected_error, stored_id
from .db import BOARD_NAMES, BOARD_SIZE, BOARDS, Sound
from .setup import BOARD_CHANNEL_KEY
from .voice import VoiceError

if TYPE_CHECKING:
    from .db import Database

log = logging.getLogger(__name__)

BOARD_MESSAGE_KEY_PREFIX = "board_message_id:"

BUTTONS_PER_ROW = 5
CLEANUP_HISTORY_LIMIT = 50
RETRY_DELAY = 60.0

INSTRUCTIONS = "Click a sound to play it in your voice channel."
EMPTY_BOARD = "No sounds on this board yet."

NOT_ON_BOARD = "That sound isn't on the board any more."
JOIN_VOICE_FIRST = "Join a voice channel first, then click again."
PLAY_FAILED = "Something went wrong playing that sound."


def message_key(board: str) -> str:
    """The `settings` key holding the message id of `board`."""
    return f"{BOARD_MESSAGE_KEY_PREFIX}{board}"


def render_content(board: str, has_sounds: bool) -> str:
    """A board message's text: its bold name, then any notes.

    Only the top board carries the instructions; an empty board says so.
    """
    lines = [f"**{BOARD_NAMES[board]}**"]
    if board == BOARDS[0]:
        lines.append(INSTRUCTIONS)
    if not has_sounds:
        lines.append(EMPTY_BOARD)
    return "\n".join(lines)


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
    else:
        # Counted only once the sound is really playing, and only here: entrance
        # sounds go through another path and are not clicks.
        try:
            day = datetime.now(PACIFIC).date().isoformat()
            bot.db.add_sound_click(sound_id, day)
        except Exception:
            log.exception("counting a click on sound %d failed", sound_id)


def _signature(content: str, sounds: Sequence[Sound]) -> tuple[Any, ...]:
    """What a board message shows, for telling whether an edit would change it."""
    buttons = tuple((x.id, x.emoji, x.name) for x in sounds[:BOARD_SIZE])
    return (content, buttons)


class Board:
    """Keeps the four board messages in #panda-soundboard matching the database."""

    def __init__(self, bot: Any, *, retry_delay: float = RETRY_DELAY) -> None:
        self._bot = bot
        self._retry_delay = retry_delay
        self._retry: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        # Per board, what was last written. Empty at startup, so the first
        # publish edits every board once.
        self._written: dict[str, tuple[Any, ...]] = {}

    @property
    def _db(self) -> Database:
        return self._bot.db

    def message_ids(self) -> dict[str, int | None]:
        """The stored message id of each board, None where unset."""
        return {b: stored_id(self._db, message_key(b)) for b in BOARDS}

    def _channel(self) -> discord.TextChannel | None:
        channel_id = stored_id(self._db, BOARD_CHANNEL_KEY)
        if channel_id is None:
            return None
        channel = self._bot.get_channel(channel_id)
        return channel if isinstance(channel, discord.TextChannel) else None

    async def start(self) -> None:
        """Post or update the boards, then clear Panda's other messages from its channel.

        Call once at startup, after server setup.
        """
        async with self._lock:
            channel = await self._publish()
            if channel is not None:
                await self._delete_strays(channel)

    async def refresh(self) -> None:
        """Re-render the boards from the database. Never raises; failures are logged."""
        async with self._lock:
            try:
                await self._publish()
            except Exception:
                log.exception("board: refresh failed")

    async def recheck(self) -> None:
        """Verify every board message still exists, after a gateway reconnect.

        Delete events are lost while the gateway re-identifies, so forget what was
        written: the refresh then edits all four and reposts if one is gone.
        """
        self._written.clear()
        await self.refresh()

    async def close(self) -> None:
        """Cancel a pending retry."""
        task, self._retry = self._retry, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _schedule_retry(self) -> None:
        if self._retry is not None and not self._retry.done():
            return
        self._retry = asyncio.ensure_future(self._retry_later())

    async def _retry_later(self) -> None:
        await asyncio.sleep(self._retry_delay)
        # Clear first: refresh may schedule the next retry, and close() must see that one.
        self._retry = None
        await self.refresh()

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
        """Repost the boards when one of their messages is deleted."""
        await self._handle_deleted({payload.message_id})

    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        """A moderator's purge takes the boards with it just as surely."""
        await self._handle_deleted(set(payload.message_ids))

    async def _handle_deleted(self, deleted: set[int]) -> None:
        lost = [b for b, mid in self.message_ids().items() if mid in deleted]
        if not lost:
            return
        for board in lost:
            self._db.delete_setting(message_key(board))
        log.info("board message(s) deleted (%s); posting the boards again", ", ".join(lost))
        await self.refresh()

    def _layout_intact(self) -> bool:
        """Whether all four ids are stored and grow in board order."""
        ids = list(self.message_ids().values())
        if any(mid is None for mid in ids):
            return False
        return all(a < b for a, b in zip(ids, ids[1:]))  # type: ignore[operator]

    async def _publish(self) -> discord.TextChannel | None:
        """Bring the channel to the current state: edit in place, or repost all four."""
        channel = self._channel()
        if channel is None:
            log.error("board: #panda-soundboard is unknown, so the board can't be posted")
            return None

        sounds = {b: self._db.list_board(b) for b in BOARDS}
        ids = self.message_ids()
        if self._layout_intact():
            try:
                for board in BOARDS:
                    await self._edit(channel, board, sounds[board], ids[board] or 0)
                return channel
            except discord.NotFound:
                log.info("a board message is gone; posting the boards again")
        await self._repost(channel, sounds)
        return channel

    async def _edit(
        self,
        channel: discord.TextChannel,
        board: str,
        sounds: Sequence[Sound],
        message_id: int,
    ) -> None:
        """Edit one board's message if what it shows changed. Raises `NotFound`."""
        content = render_content(board, bool(sounds))
        signature = _signature(content, sounds)
        if self._written.get(board) == signature:
            return
        message = channel.get_partial_message(message_id)
        await self._write(
            board,
            sounds,
            content,
            lambda view: message.edit(content=content, view=view),
            signature,
        )

    async def _repost(
        self, channel: discord.TextChannel, sounds: dict[str, list[Sound]]
    ) -> None:
        """Delete every board message that still exists, then post all four in order."""
        self._written.clear()
        for board, message_id in self.message_ids().items():
            if message_id is None:
                continue
            # Forget the id first, so the delete event it causes isn't taken for a loss.
            self._db.delete_setting(message_key(board))
            try:
                await channel.get_partial_message(message_id).delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                log.error("board: could not delete the %s message: %s", board, exc)

        for board in BOARDS:
            content = render_content(board, bool(sounds[board]))
            sent: list[discord.Message] = []

            async def send(view: discord.ui.View | None, content: str = content) -> None:
                sent.append(await channel.send(content, view=view))

            await self._write(
                board, sounds[board], content, send, _signature(content, sounds[board])
            )
            if not sent:
                # Posting later boards now would break the order, so try again shortly.
                self._schedule_retry()
                return
            self._db.set_setting(message_key(board), str(sent[-1].id))
            log.info("board: posted the %s board (%d)", board, sent[-1].id)

    async def _write(
        self,
        board: str,
        sounds: Sequence[Sound],
        content: str,
        action: Any,
        signature: tuple[Any, ...],
    ) -> None:
        """Run `action(view)`, falling back to label-only buttons if Discord rejects an emoji.

        Records `signature` on success. Raises `NotFound`; other failures are logged.
        """
        try:
            await action(render_view(sounds))
        except discord.NotFound:
            raise
        except discord.HTTPException as exc:
            if exc.status != 400:
                log.error("board: could not update the %s board: %s", board, exc)
                return
            # Most likely an emoji newer than Discord supports. Without emoji the
            # board keeps working until that sound is deactivated.
            log.error(
                "board: Discord rejected the %s board (%s); showing it without emoji."
                " Sounds on it: %s",
                board,
                exc,
                ", ".join(f"{s.emoji} {s.name!r}" for s in sounds) or "none",
            )
            try:
                await action(render_view(sounds, with_emoji=False))
            except discord.NotFound:
                raise
            except discord.HTTPException as exc2:
                log.error("board: the %s board without emoji was rejected too: %s", board, exc2)
                return
        self._written[board] = signature

    async def _delete_strays(self, channel: discord.TextChannel) -> None:
        """Delete everything but the boards, so the channel shows only them."""
        keep = {mid for mid in self.message_ids().values() if mid is not None}
        try:
            async for message in channel.history(limit=CLEANUP_HISTORY_LIMIT):
                if message.id in keep:
                    continue
                try:
                    await message.delete()
                except discord.HTTPException as exc:
                    log.error("board: could not delete stray message %d: %s", message.id, exc)
        except discord.HTTPException as exc:
            log.error("board: could not read #panda-soundboard history: %s", exc)
