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
from ..checks import NOT_ADMIN, is_panda_admin
from ..music import mention
from ..voice import CONNECT_FAILED, VoiceError, VoiceManager

log = logging.getLogger(__name__)

LEAVE_FAILED = "I couldn't leave voice. Try again in a moment."
OVERVIEW = (
    "Everything I answer to. Only you can see this."
    " Pick a group in `/panda help` to see its commands."
)
GROUP_NOT_FOUND = "I can't find that group."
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

    def _registered(
        self, guild: discord.abc.Snowflake | None
    ) -> list[app_commands.Command | app_commands.Group]:
        registered = list(self.bot.tree.get_commands(guild=guild))
        return registered or list(self.bot.tree.get_commands())

    def _visible_top_level(
        self, interaction: discord.Interaction
    ) -> list[app_commands.Command | app_commands.Group]:
        """Top-level commands this user may see, by name. Admin groups only for panda-admins."""
        db = self.bot.db  # type: ignore[attr-defined]
        admin = is_panda_admin(interaction.user, db)
        items = self._registered(interaction.guild)
        return sorted(
            (i for i in items if admin or not i.extras.get("admin")), key=lambda i: i.name
        )

    async def _group_choices(
        self, interaction: discord.Interaction, current: str
    ) -> list[app_commands.Choice[str]]:
        typed = current.strip().lower()
        return [
            app_commands.Choice(name=item.name, value=item.name)
            for item in self._visible_top_level(interaction)
            if isinstance(item, app_commands.Group) and typed in item.name
        ][:25]

    @panda.command(name="help", description="What Panda can do")
    @app_commands.describe(group="A group, to see its commands")
    @app_commands.autocomplete(group=_group_choices)
    async def panda_help(
        self, interaction: discord.Interaction, group: str | None = None
    ) -> None:
        if group is None:
            await self._send_overview(interaction)
        else:
            await self._send_group(interaction, group)

    async def _send_overview(self, interaction: discord.Interaction) -> None:
        embed = discord.Embed(title="Panda", description=OVERVIEW, colour=COLOUR)
        for item in self._visible_top_level(interaction):
            if isinstance(item, app_commands.Group):
                embed.add_field(
                    name=f"/{item.name}", value=item.description or "\u2014", inline=False
                )
            else:
                _add_commands(embed, [item])
        embed.set_footer(text=f"v{__version__}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

    async def _send_group(self, interaction: discord.Interaction, name: str) -> None:
        wanted = name.strip().lower().removeprefix("/")
        found = next(
            (
                i
                for i in self._registered(interaction.guild)
                if isinstance(i, app_commands.Group) and i.name == wanted
            ),
            None,
        )
        if found is None:
            await interaction.response.send_message(GROUP_NOT_FOUND, ephemeral=True)
            return
        # Hidden groups stay hidden here too: listing them would undo Discord's hiding.
        db = self.bot.db  # type: ignore[attr-defined]
        if found.extras.get("admin") and not is_panda_admin(interaction.user, db):
            await interaction.response.send_message(NOT_ADMIN, ephemeral=True)
            return
        embed = discord.Embed(title=f"/{found.name}", colour=COLOUR)
        _add_commands(embed, sorted(_flatten([found]), key=lambda c: c.qualified_name))
        embed.set_footer(text=f"v{__version__}")
        await interaction.response.send_message(embed=embed, ephemeral=True)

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
