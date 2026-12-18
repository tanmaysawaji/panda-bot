"""/panda — the help and command reference (UTIL-10).

Generated from the registered command tree, never hand-written. Hand-written
docs drift the moment a command changes; generated ones cannot.

Named /panda rather than /help because other bots on the server already claim
the common names, and typing the bot's name to find out what it does is the
most discoverable thing available.
"""

from __future__ import annotations

import discord
from discord import app_commands
from discord.ext import commands

from .. import __version__
from ..checks import is_panda_admin

COLOUR = discord.Colour.from_str("#2b2d31")


def _signature(command: app_commands.Command) -> str:
    """Render a command as `/name <required> [optional]`."""
    parts = [f"/{command.qualified_name}"]
    for param in command.parameters:
        parts.append(
            f"<{param.display_name}>" if param.required else f"[{param.display_name}]"
        )
    return " ".join(parts)


def _flatten(
    commands_: list[app_commands.Command | app_commands.Group],
) -> list[app_commands.Command]:
    """Flatten groups into their subcommands."""
    found: list[app_commands.Command] = []
    for item in commands_:
        if isinstance(item, app_commands.Group):
            found.extend(_flatten(list(item.commands)))
        else:
            found.append(item)
    return found


def _is_admin_command(command: app_commands.Command) -> bool:
    """Admin-only commands carry `extras={"admin": True}`, on themselves or a parent group."""
    item: app_commands.Command | app_commands.Group | None = command
    while item is not None:
        if item.extras.get("admin"):
            return True
        item = item.parent
    return False


def split_listing(
    commands_: list[app_commands.Command | app_commands.Group],
) -> tuple[list[app_commands.Command], list[app_commands.Command]]:
    """(everyone's commands, admin-only commands), each sorted by name."""
    listing = sorted(_flatten(commands_), key=lambda c: c.qualified_name)
    public = [c for c in listing if not _is_admin_command(c)]
    admin = [c for c in listing if _is_admin_command(c)]
    return public, admin


def _add_commands(embed: discord.Embed, commands_: list[app_commands.Command]) -> None:
    for command in commands_:
        embed.add_field(
            name=_signature(command),
            value=command.description or "\u2014",
            inline=False,
        )


class Meta(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @app_commands.command(description="What Panda can do")
    async def panda(self, interaction: discord.Interaction) -> None:
        registered = list(self.bot.tree.get_commands(guild=interaction.guild))
        if not registered:
            registered = list(self.bot.tree.get_commands())

        public, admin = split_listing(registered)

        embed = discord.Embed(
            title="Panda",
            description="Everything I answer to. Only you can see this.",
            colour=COLOUR,
        )
        _add_commands(embed, public)
        embeds = [embed]

        # Admin commands are listed only to the people who can use them.
        db = self.bot.db  # type: ignore[attr-defined]
        if admin and is_panda_admin(interaction.user, db):
            admin_embed = discord.Embed(title="Admin", colour=COLOUR)
            _add_commands(admin_embed, admin)
            embeds.append(admin_embed)

        embeds[-1].set_footer(text=f"v{__version__}")
        await interaction.response.send_message(embeds=embeds, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Meta(bot))
