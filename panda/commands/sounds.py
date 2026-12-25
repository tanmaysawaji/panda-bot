"""The soundboard commands: /soundboard add and rename, and the panda-admin board
management under /soundboard-admin.

Anyone can add a sound; it waits off the board until a panda-admin activates
it onto one of the boards. Adding is public news. Everything else replies
privately, since the boards themselves show the result.

Sound arguments autocomplete to the sound's id, so a command acts on exactly
the sound that was picked even if another has a similar name.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Coroutine, Sequence
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from .. import audio
from ..checks import PandaView, admin_only, is_panda_admin
from ..db import (
    BOARD_NAMES,
    BOARD_SIZE,
    BOARDS,
    AlreadyActive,
    AlreadyOnBoard,
    BoardFull,
    NotActive,
    Sound,
    SoundNotFound,
)
from ..validate import NameTaken, ValidationError, check_size, clean_emoji, clean_name

if TYPE_CHECKING:
    from ..db import Database

log = logging.getLogger(__name__)

FIELD_LIMIT = 1024

SOUND_NOT_FOUND = "I can't find that sound."
ADD_FAILED = "Something went wrong adding that sound. Try again in a moment."
CONFIRM_TIMEOUT_S = 60.0


def display_name(name: str) -> str:
    """A sound name made safe to show inside a message.

    Names are free-form, so they can hold Markdown or mention syntax. Escaping
    the Markdown and every `<` makes them render literally. Button labels are
    plain text and take the name as is.
    """
    return discord.utils.escape_markdown(name).replace("<", "\\<")


def sound_label(sound: Sound) -> str:
    """`{emoji} **{name}**`, the way messages refer to a sound."""
    return f"{sound.emoji} **{display_name(sound.name)}**"


def _mention(user_id: int) -> str:
    # Renders as a name and pings nobody: AllowedMentions.none() is the client default.
    return f"<@{user_id}>"


def board_line(sound: Sound) -> str:
    return f"{sound.emoji} {display_name(sound.name)} · {sound.duration_s:.1f}s"


def waiting_line(sound: Sound) -> str:
    unix = int(sound.added_at.timestamp())
    return f"{board_line(sound)} · added by {_mention(sound.added_by)} <t:{unix}:R>"


def field_value(lines: Sequence[str], empty: str, limit: int = FIELD_LIMIT) -> str:
    """Join `lines` for an embed field, keeping within Discord's `limit`.

    When they don't all fit, as many as fit are kept, followed by a final
    "…and {k} more." line counting the rest.
    """
    if not lines:
        return empty
    whole = "\n".join(lines)
    if len(whole) <= limit:
        return whole
    for shown in range(len(lines) - 1, -1, -1):
        value = "\n".join([*lines[:shown], f"…and {len(lines) - shown} more."])
        if len(value) <= limit:
            return value
    # Unreachable for any real limit: the summary line alone is a few characters.
    return f"…and {len(lines)} more."


def sounds_embed(
    boards: dict[str, Sequence[Sound]], waiting: Sequence[Sound]
) -> discord.Embed:
    """The /soundboard-admin list listing. `boards` maps each board key to its sounds in order,
    `waiting` is newest first."""
    embed = discord.Embed(title="Sounds", colour=discord.Colour.from_str("#2b2d31"))
    for board in BOARDS:
        sounds = boards.get(board, ())
        embed.add_field(
            name=f"{BOARD_NAMES[board]} ({len(sounds)}/{BOARD_SIZE})",
            value=field_value([board_line(s) for s in sounds], "Nothing yet."),
            inline=False,
        )
    embed.add_field(
        name=f"Waiting ({len(waiting)})",
        value=field_value([waiting_line(s) for s in waiting], "Nothing waiting."),
        inline=False,
    )
    return embed


def parse_sound_id(value: str) -> int | None:
    """The sound id an autocompleted argument carries, or None for anything else.

    A user who types a name and submits without picking a suggestion sends
    that text instead of an id.
    """
    value = value.strip()
    if not value.isascii() or not value.isdigit():
        return None
    sound_id = int(value)
    # SQLite integers are 64-bit; a bigger number would raise, not miss.
    return sound_id if sound_id < 2**63 else None


def _db(interaction: discord.Interaction) -> Database:
    return interaction.client.db  # type: ignore[attr-defined]


def _choices(
    sounds: Sequence[Sound], *, with_board: bool = False
) -> list[app_commands.Choice[str]]:
    def label(s: Sound) -> str:
        text = f"{s.emoji} {s.name}"
        if with_board and s.board is not None:
            text += f" · {BOARD_NAMES[s.board]}"
        return text

    return [app_commands.Choice(name=label(s), value=str(s.id)) for s in sounds]


def _autocomplete(
    active: bool | None, *, with_board: bool = False
) -> Callable[
    [discord.Interaction, str], Coroutine[Any, Any, list[app_commands.Choice[str]]]
]:
    """An autocomplete callback over all sounds, or only those on or off a board."""

    async def complete(
        interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        found = _db(interaction).search(current, active=active, limit=25)
        return _choices(found, with_board=with_board)

    return complete


_all_sounds = _autocomplete(None)
_sounds_on_board = _autocomplete(True, with_board=True)
_sounds_off_board = _autocomplete(False)

BOARD_CHOICES = [app_commands.Choice(name=BOARD_NAMES[b], value=b) for b in BOARDS]


async def _renamable_sounds(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    """Autocomplete for /soundboard rename: every sound for a panda-admin, else their own."""
    db = _db(interaction)
    if is_panda_admin(interaction.user, db):
        return _choices(db.search(current, limit=25))
    return _choices(db.search(current, added_by=interaction.user.id, limit=25))


class ConfirmRemove(PandaView):
    """Remove / Cancel buttons for /soundboard-admin remove, usable only by whoever ran it."""

    def __init__(self, cog: Sounds, invoker: discord.Interaction, sound: Sound) -> None:
        super().__init__(timeout=CONFIRM_TIMEOUT_S)
        self._cog = cog
        self._invoker = invoker
        self._sound = sound

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        return interaction.user.id == self._invoker.user.id

    @discord.ui.button(label="Remove", style=discord.ButtonStyle.danger)
    async def remove(
        self, interaction: discord.Interaction, button: discord.ui.Button[Any]
    ) -> None:
        self.stop()
        try:
            removed = await self._cog.remove(self._sound.id)
        except SoundNotFound:
            await interaction.response.edit_message(content=SOUND_NOT_FOUND, view=None)
            return
        await interaction.response.edit_message(
            content=f"Removed {sound_label(removed)}.", view=None
        )
        if removed.active:
            await self._cog.bot.board.refresh()

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(
        self, interaction: discord.Interaction, button: discord.ui.Button[Any]
    ) -> None:
        self.stop()
        await interaction.response.edit_message(
            content=f"Kept {sound_label(self._sound)}.", view=None
        )

    async def on_timeout(self) -> None:
        try:
            await self._invoker.edit_original_response(
                content=f"Kept {sound_label(self._sound)}.", view=None
            )
        except discord.HTTPException as exc:
            log.warning("could not expire a /soundboard-admin remove confirmation: %s", exc)


class Sounds(commands.Cog):
    soundboard = app_commands.Group(
        name="soundboard", description="Add sounds to Panda and rename them"
    )
    # Discord hides only top-level commands, hence a separate group; admin_only still runs.
    soundboard_admin = app_commands.Group(
        name="soundboard-admin",
        description="Choose what's on the boards (panda-admins)",
        default_permissions=discord.Permissions(administrator=True),
        extras={"admin": True},
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot: Any = bot

    @property
    def db(self) -> Database:
        return self.bot.db

    def _find(self, value: str) -> Sound | None:
        sound_id = parse_sound_id(value)
        return self.db.get_sound(sound_id) if sound_id is not None else None

    async def remove(self, sound_id: int) -> Sound:
        """Delete the sound's row, clips and cached packets; return it as it was.

        Raises `SoundNotFound` if it is already gone. A clip that can't be
        deleted is logged and left behind: the row is what matters, and ids are
        never reused, so the orphan can never play.
        """
        sound = self.db.delete_sound(sound_id)
        self.bot.packets.evict(sound_id)
        sounds_dir = self.bot.config.sounds_dir
        for path in (
            audio.sound_path(sounds_dir, sound_id),
            *(audio.variant_path(sounds_dir, sound_id, kind) for kind in audio.KINDS),
        ):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                log.exception("could not delete %s for removed sound %d", path.name, sound_id)
        log.info("removed sound %d (%r)", sound_id, sound.name)
        return sound

    @soundboard.command(
        name="add", description="Add a sound of 5 seconds or less for the board"
    )
    @app_commands.describe(
        file="An audio file: mp3, wav, ogg or m4a",
        name="A short name, up to 10 characters",
        emoji="One emoji for its button",
    )
    async def add_sound(
        self,
        interaction: discord.Interaction,
        file: discord.Attachment,
        name: str,
        emoji: str,
    ) -> None:
        # Everything checkable without the file is checked before downloading it.
        try:
            check_size(file.size)
            clean = clean_name(name)
            existing = self.db.find_by_name(clean)
            if existing is not None:
                raise NameTaken(existing.name)
            standard_emoji = clean_emoji(emoji)
        except ValidationError as exc:
            await interaction.response.send_message(_user_message(exc), ephemeral=True)
            return

        await interaction.response.defer(thinking=True)
        try:
            data = await file.read()
            sound = await audio.import_sound(
                data,
                db=self.db,
                sounds_dir=self.bot.config.sounds_dir,
                name=clean,
                emoji=standard_emoji,
                added_by=interaction.user.id,
            )
        except (audio.AudioError, ValidationError) as exc:
            await _fail_deferred(interaction, _user_message(exc))
            return
        except Exception:
            log.exception("adding sound %r failed", clean)
            await _fail_deferred(interaction, ADD_FAILED)
            return

        log.info("sound %d (%r) added by %d", sound.id, sound.name, sound.added_by)
        await interaction.edit_original_response(
            content=(
                f"{sound_label(sound)} was added by {interaction.user.mention}"
                f" ({sound.duration_s:.1f}s). A panda-admin needs to activate it"
                " before it's on the board."
            )
        )

    @soundboard_admin.command(
        name="list", description="List every sound", extras={"admin": True}
    )
    @admin_only()
    async def sounds(self, interaction: discord.Interaction) -> None:
        boards = {b: self.db.list_board(b) for b in BOARDS}
        embed = sounds_embed(boards, self.db.list_inactive())
        await interaction.response.send_message(embed=embed, ephemeral=True)

    @soundboard_admin.command(
        name="preview", description="Listen to a sound privately", extras={"admin": True}
    )
    @app_commands.describe(sound="The sound to hear")
    @app_commands.autocomplete(sound=_all_sounds)
    @admin_only()
    async def preview(self, interaction: discord.Interaction, sound: str) -> None:
        found = self._find(sound)
        if found is None:
            await interaction.response.send_message(SOUND_NOT_FOUND, ephemeral=True)
            return
        sounds_dir = self.bot.config.sounds_dir
        path = audio.variant_path(sounds_dir, found.id, "board")
        if not path.exists():
            path = audio.sound_path(sounds_dir, found.id)
        try:
            clip = discord.File(path, filename=f"{found.name}.ogg")
        except OSError:
            log.exception("the clip for sound %d is missing or unreadable", found.id)
            await interaction.response.send_message(SOUND_NOT_FOUND, ephemeral=True)
            return
        await interaction.response.send_message(
            f"{sound_label(found)} · {found.duration_s:.1f}s"
            f" · added by {_mention(found.added_by)}",
            file=clip,
            ephemeral=True,
        )

    @soundboard_admin.command(
        name="activate", description="Put a sound on a board", extras={"admin": True}
    )
    @app_commands.describe(sound="A sound that isn't on a board", board="The board to put it on")
    @app_commands.autocomplete(sound=_sounds_off_board)
    @app_commands.choices(board=BOARD_CHOICES)
    @admin_only()
    async def activate(
        self, interaction: discord.Interaction, sound: str, board: str
    ) -> None:
        found = self._find(sound)
        if found is None:
            await interaction.response.send_message(SOUND_NOT_FOUND, ephemeral=True)
            return
        try:
            count = self.db.activate(found.id, board)
        except SoundNotFound:
            reply = SOUND_NOT_FOUND
        except AlreadyActive as exc:
            reply = f"{sound_label(found)} is already on {_board_name(exc.sound.board)}."
        except BoardFull:
            reply = _board_full(board)
        else:
            # Reply before refreshing: the board edit is a round trip to
            # Discord, and the reply must land within 3 seconds.
            await interaction.response.send_message(
                f"{sound_label(found)} is on {BOARD_NAMES[board]} ({count}/{BOARD_SIZE}).",
                ephemeral=True,
            )
            await self.bot.board.refresh()
            return
        await interaction.response.send_message(reply, ephemeral=True)

    @soundboard_admin.command(
        name="move",
        description="Move a sound to another board",
        extras={"admin": True},
    )
    @app_commands.describe(sound="A sound on a board", board="The board to move it to")
    @app_commands.autocomplete(sound=_sounds_on_board)
    @app_commands.choices(board=BOARD_CHOICES)
    @admin_only()
    async def move_sound(
        self, interaction: discord.Interaction, sound: str, board: str
    ) -> None:
        found = self._find(sound)
        if found is None:
            await interaction.response.send_message(SOUND_NOT_FOUND, ephemeral=True)
            return
        try:
            count = self.db.move_sound(found.id, board)
        except SoundNotFound:
            reply = SOUND_NOT_FOUND
        except NotActive:
            reply = f"{sound_label(found)} isn't on the board. Activate it first."
        except AlreadyOnBoard:
            reply = f"{sound_label(found)} is already on {BOARD_NAMES[board]}."
        except BoardFull:
            reply = _board_full(board)
        else:
            await interaction.response.send_message(
                f"{sound_label(found)} moved to {BOARD_NAMES[board]} ({count}/{BOARD_SIZE}).",
                ephemeral=True,
            )
            await self.bot.board.refresh()
            return
        await interaction.response.send_message(reply, ephemeral=True)

    @soundboard.command(
        name="rename", description="Change the name of a sound"
    )
    @app_commands.describe(sound="The sound to rename", name="The new name, up to 10 characters")
    @app_commands.autocomplete(sound=_renamable_sounds)
    async def rename_sound(
        self, interaction: discord.Interaction, sound: str, name: str
    ) -> None:
        found = self._find(sound)
        if found is None:
            await interaction.response.send_message(SOUND_NOT_FOUND, ephemeral=True)
            return
        if found.added_by != interaction.user.id and not is_panda_admin(
            interaction.user, self.db
        ):
            await interaction.response.send_message(
                "You can only rename sounds you added.", ephemeral=True
            )
            return
        try:
            renamed = self.db.rename_sound(found.id, clean_name(name))
        except SoundNotFound:
            reply = SOUND_NOT_FOUND
        except ValidationError as exc:
            reply = _user_message(exc)
        else:
            await interaction.response.send_message(
                f"{sound_label(found)} is now {sound_label(renamed)}.", ephemeral=True
            )
            if renamed.active:
                await self.bot.board.refresh()
            return
        await interaction.response.send_message(reply, ephemeral=True)

    @soundboard_admin.command(
        name="deactivate",
        description="Take a sound off the board, keeping it",
        extras={"admin": True},
    )
    @app_commands.describe(sound="A sound on the board")
    @app_commands.autocomplete(sound=_sounds_on_board)
    @admin_only()
    async def deactivate(self, interaction: discord.Interaction, sound: str) -> None:
        found = self._find(sound)
        if found is None:
            await interaction.response.send_message(SOUND_NOT_FOUND, ephemeral=True)
            return
        try:
            self.db.deactivate(found.id)
        except SoundNotFound:
            reply = SOUND_NOT_FOUND
        except NotActive:
            reply = f"{sound_label(found)} isn't on the board."
        else:
            await interaction.response.send_message(
                f"{sound_label(found)} is off the board."
                " It's kept, and can be activated again.",
                ephemeral=True,
            )
            await self.bot.board.refresh()
            return
        await interaction.response.send_message(reply, ephemeral=True)

    @soundboard_admin.command(
        name="remove", description="Delete a sound for good", extras={"admin": True}
    )
    @app_commands.describe(sound="The sound to delete")
    @app_commands.autocomplete(sound=_all_sounds)
    @admin_only()
    async def remove_sound(self, interaction: discord.Interaction, sound: str) -> None:
        found = self._find(sound)
        if found is None:
            await interaction.response.send_message(SOUND_NOT_FOUND, ephemeral=True)
            return
        await interaction.response.send_message(
            f"Remove {sound_label(found)} permanently? This deletes the clip.",
            view=ConfirmRemove(self, interaction, found),
            ephemeral=True,
        )


def _board_name(board: str | None) -> str:
    return BOARD_NAMES.get(board or "", "a board")


def _board_full(board: str) -> str:
    return (
        f"{BOARD_NAMES[board]} is full ({BOARD_SIZE}/{BOARD_SIZE})."
        " Deactivate or move a sound to make room."
    )


def _user_message(exc: audio.AudioError | ValidationError) -> str:
    """The reply for a user-correctable failure, with any sound name escaped."""
    if isinstance(exc, NameTaken):
        return NameTaken(display_name(exc.existing_name)).message
    return exc.message


async def _fail_deferred(interaction: discord.Interaction, message: str) -> None:
    """Replace the public "thinking" placeholder with a private error.

    The placeholder must go first: the first followup after a defer edits the
    placeholder in place, and it would stay public.
    """
    try:
        await interaction.delete_original_response()
    except discord.HTTPException as exc:
        log.warning("could not delete the /soundboard add placeholder: %s", exc)
    await interaction.followup.send(message, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Sounds(bot))
