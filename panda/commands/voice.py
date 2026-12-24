"""/summon and /leave: bring Panda into a voice channel, or send it away.

Either one can end music that is playing, and says so publicly.

Both defer before touching voice. Connecting can take seconds, and either
command may queue behind a click that is still connecting, while Discord
allows 3 seconds to acknowledge an interaction.
"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from ..music import mention
from ..voice import CONNECT_FAILED, VoiceError, VoiceManager

log = logging.getLogger(__name__)

LEAVE_FAILED = "I couldn't leave voice. Try again in a moment."


class Voice(commands.Cog):
    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def voice(self) -> VoiceManager:
        return self.bot.voice  # type: ignore[attr-defined]

    @app_commands.command(description="Bring Panda into your voice channel")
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
            log.exception("/summon failed")
            await interaction.followup.send(CONNECT_FAILED, ephemeral=True)
            return
        await interaction.followup.send(f"Joined {channel.mention}.", ephemeral=True)
        if stopped:
            await interaction.followup.send(f"{mention(interaction.user.id)} stopped the music.")

    @app_commands.command(description="Send Panda out of voice")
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
            log.exception("/leave failed")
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
    await bot.add_cog(Voice(bot))
