"""The rules every command obeys: the channel gate, the admin check, and one error reply.

The gate sends /music to #panda-music, /modmail to #panda-modmail and every other
command to #panda.

The gate lives in one `CommandTree` subclass so no command can forget it, and
it covers commands added by any extension. The admin check is a reusable
`app_commands.check`; its failure is answered by the tree's error handler so
the wording exists in exactly one place.

Both read their IDs from the `settings` table on every use. The lookup is a
sub-millisecond SQLite read, and it means a channel or role that server setup
finds or recreates is honoured immediately, with no cached copy to go stale.

Anything a command or view doesn't handle itself is logged and answered with
one private "Something went wrong" reply, from the tree's `on_error` and from
`PandaView.on_error`.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar

import discord
from discord import app_commands

if TYPE_CHECKING:
    from .db import Database

log = logging.getLogger(__name__)

COMMANDS_CHANNEL_KEY = "commands_channel_id"
MUSIC_CHANNEL_KEY = "music_channel_id"
MODMAIL_CHANNEL_KEY = "modmail_channel_id"
ADMIN_ROLE_KEY = "admin_role_id"
GAMER_ROLE_KEY = "gamer_role_id"

NOT_ADMIN = "Only panda-admins can do that."
STILL_SETTING_UP = "Panda is still setting up. Try again in a moment."
SOMETHING_WENT_WRONG = "Something went wrong. Try again in a moment."

# Root command name -> (settings key of its channel, reply for use elsewhere).
# The reply names the channel through "{channel}"; roots not listed use #panda.
ROOT_CHANNELS = {
    "music": (MUSIC_CHANNEL_KEY, "Music commands only work in <#{channel}>."),
    "modmail": (MODMAIL_CHANNEL_KEY, "Modmail commands only work in <#{channel}>."),
}
DEFAULT_ROOT_REPLY = "Panda commands only work in <#{channel}>."

T = TypeVar("T")


def _db(interaction: discord.Interaction) -> Database:
    # Every interaction's client is the Panda bot, which owns the database.
    return interaction.client.db  # type: ignore[attr-defined]


def stored_id(db: Database, key: str) -> int | None:
    """The Discord ID stored under `key` in settings, or None if unset or malformed."""
    raw = db.get_setting(key)
    if raw is None:
        return None
    try:
        return int(raw)
    except ValueError:
        log.error("setting %s holds %r, which is not an ID", key, raw)
        return None


def commands_channel_id(db: Database) -> int | None:
    """The ID of #panda, or None if server setup has never found or made it."""
    return stored_id(db, COMMANDS_CHANNEL_KEY)


def music_channel_id(db: Database) -> int | None:
    """The ID of #panda-music, or None if server setup has never found or made it."""
    return stored_id(db, MUSIC_CHANNEL_KEY)


def admin_role_id(db: Database) -> int | None:
    """The ID of the panda-admin role, or None if setup has never found or made it."""
    return stored_id(db, ADMIN_ROLE_KEY)


def is_panda_admin(user: discord.abc.User, db: Database) -> bool:
    """Whether `user` holds the panda-admin role.

    A plain `User` (no guild membership, so no roles) is never an admin, and
    nobody is while the role is unknown: admin power fails closed.
    """
    role_id = admin_role_id(db)
    if role_id is None:
        return False
    roles = getattr(user, "roles", None) or ()
    return any(role.id == role_id for role in roles)


class NotAdmin(app_commands.CheckFailure):
    """Raised by `admin_only` checks; the tree replies with `NOT_ADMIN`."""

    def __init__(self) -> None:
        super().__init__(NOT_ADMIN)


async def require_admin(interaction: discord.Interaction) -> bool:
    """The `admin_only` predicate. Raises `NotAdmin` for anyone else."""
    if not is_panda_admin(interaction.user, _db(interaction)):
        raise NotAdmin()
    return True


def admin_only() -> Callable[[T], T]:
    """Restrict a command to panda-admins.

    Pair it with `extras={"admin": True}` on the command, which is what /panda help
    uses to list the command under its admin heading.
    """
    return app_commands.check(require_admin)


async def _reply_ephemeral(interaction: discord.Interaction, text: str) -> None:
    if interaction.response.is_done():
        await interaction.followup.send(text, ephemeral=True)
    else:
        await interaction.response.send_message(text, ephemeral=True)


async def answer_unexpected_error(
    interaction: discord.Interaction, error: BaseException, where: str
) -> None:
    """Log an unhandled failure with its traceback and tell the user, privately.

    Without an answer Discord shows "The application did not respond", or
    leaves a deferred "thinking" message hanging.
    """
    log.error("unexpected error in %s", where, exc_info=error)
    try:
        await _reply_ephemeral(interaction, SOMETHING_WENT_WRONG)
    except discord.HTTPException as exc:
        log.warning("could not report the error to the user: %s", exc)


class PandaView(discord.ui.View):
    """A `View` whose unhandled callback errors get the standard private reply."""

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item[Any],
        /,
    ) -> None:
        await answer_unexpected_error(interaction, error, f"{type(self).__name__} {item!r}")


class PandaTree(app_commands.CommandTree):
    """The bot's command tree, with the channel gate in front of every command."""

    async def interaction_check(self, interaction: discord.Interaction, /) -> bool:
        # Button clicks are components and never reach the tree, so the board
        # keeps working from its own channel.
        # The check runs before discord.py resolves the command, but the payload's
        # top-level "name" is always the root command's name, for commands and
        # autocompletes alike (subcommands are nested inside "options").
        data = interaction.data or {}
        db = _db(interaction)
        key, reply = ROOT_CHANNELS.get(
            data.get("name"), (COMMANDS_CHANNEL_KEY, DEFAULT_ROOT_REPLY)
        )
        channel_id = stored_id(db, key)
        if channel_id is not None and interaction.channel_id == channel_id:
            return True

        if interaction.type is discord.InteractionType.autocomplete:
            await interaction.response.autocomplete([])
        elif channel_id is None:
            # Fails closed: without a known channel, "only in there" can't be honoured.
            await interaction.response.send_message(STILL_SETTING_UP, ephemeral=True)
        else:
            await interaction.response.send_message(
                reply.format(channel=channel_id), ephemeral=True
            )
        return False

    async def on_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError, /
    ) -> None:
        if isinstance(error, NotAdmin):
            await _reply_ephemeral(interaction, NOT_ADMIN)
            return
        command = interaction.command
        where = f"/{command.qualified_name}" if command is not None else "a command"
        await answer_unexpected_error(interaction, error, where)
