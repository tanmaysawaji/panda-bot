"""/panda: the help and command reference, and bringing Panda into or out of voice.

/panda help is generated from the registered command tree, never hand-written.
Hand-written docs drift the moment a command changes; generated ones cannot.

Named /panda rather than /help because other bots on the server already claim
the common names, and typing the bot's name to find out what it does is the
most discoverable thing available.

/panda summon and /panda leave bring Panda into a voice channel or send it away.
Either one can end music that is playing, and says so publicly. Both defer before
touching voice: connecting can take seconds, and either command may queue behind a
click that is still connecting, while Discord allows 3 seconds to acknowledge an
interaction.
"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from .. import __version__
from ..checks import is_panda_admin
from ..music import mention
from ..voice import CONNECT_FAILED, VoiceError, VoiceManager

log = logging.getLogger(__name__)

LEAVE_FAILED = "I couldn't leave voice. Try again in a moment."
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
    panda = app_commands.Group(
        name="panda", description="Panda itself: help, and bringing it into voice"
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def voice(self) -> VoiceManager:
        return self.bot.voice  # type: ignore[attr-defined]

    @panda.command(name="help", description="What Panda can do")
    async def panda_help(self, interaction: discord.Interaction) -> None:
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

    @panda.command(description="Bring Panda into your voice channel")
    async def summon(self, interaction: discord.Interaction) -> None:
        state = getattr(interaction.user, "voice", None)
        if state is None or state.channel is None:
            await interaction.response.send_message(
                "Join a voice channel first.", ephemeral=True
            )
            return

        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            channel, stopped = await self.voice.summon_and_stop_music(state.channel)
        except VoiceError as exc:
            await interaction.followup.send(exc.message, ephemeral=True)
            if exc.music_stopped:
                await interaction.followup.send(
                    f"{mention(interaction.user.id)} stopped the music."
                )
            return
        except Exception:
            # Answered anyway, so the "thinking" message never hangs.
            log.exception("/panda summon failed")
            await interaction.followup.send(CONNECT_FAILED, ephemeral=True)
            return
        await interaction.followup.send(f"Joined {channel.mention}.", ephemeral=True)
        if stopped:
            await interaction.followup.send(f"{mention(interaction.user.id)} stopped the music.")

    @panda.command(description="Send Panda out of voice")
    async def leave(self, interaction: discord.Interaction) -> None:
        await interaction.response.defer(ephemeral=True, thinking=True)
        state = getattr(interaction.user, "voice", None)
        caller_channel = state.channel if state is not None else None
        try:
            channel, stopped = await self.voice.leave_from(caller_channel)
        except VoiceError as exc:
            await interaction.followup.send(exc.message, ephemeral=True)
            return
        except Exception:
            log.exception("/panda leave failed")
            await interaction.followup.send(LEAVE_FAILED, ephemeral=True)
            return
        if channel is None:
            await interaction.followup.send(
                "I'm not in a voice channel.", ephemeral=True
            )
            return
        await interaction.followup.send(f"Left {channel.mention}.", ephemeral=True)
        if stopped:
            await interaction.followup.send(f"{mention(interaction.user.id)} stopped the music.")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Meta(bot))
