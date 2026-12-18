"""/entrance set and /entrance clear: the sound Panda plays when you join voice.

Anyone can pick any sound in the library, on the board or not. Playing it is
the voice manager's job; these commands only record the choice.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from .sounds import SOUND_NOT_FOUND, _all_sounds, parse_sound_id, sound_label

if TYPE_CHECKING:
    from ..db import Database


class Entrance(
    commands.GroupCog, group_name="entrance", group_description="Your sound for joining voice"
):
    """The `/entrance` command group."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def db(self) -> Database:
        return self.bot.db  # type: ignore[attr-defined]

    @app_commands.command(name="set", description="Pick the sound Panda plays when you join voice")
    @app_commands.describe(sound="Any sound, on the board or not")
    @app_commands.autocomplete(sound=_all_sounds)
    async def set_(self, interaction: discord.Interaction, sound: str) -> None:
        sound_id = parse_sound_id(sound)
        found = self.db.get_sound(sound_id) if sound_id is not None else None
        if found is None:
            await interaction.response.send_message(SOUND_NOT_FOUND, ephemeral=True)
            return
        self.db.set_entrance(interaction.user.id, found.id)
        await interaction.response.send_message(
            f"Your entrance sound is {sound_label(found)}. Panda plays it when you"
            " join voice.",
            ephemeral=True,
        )

    @app_commands.command(description="Stop Panda playing a sound when you join voice")
    async def clear(self, interaction: discord.Interaction) -> None:
        if self.db.clear_entrance(interaction.user.id):
            reply = "Your entrance sound is cleared."
        else:
            reply = "You don't have an entrance sound."
        await interaction.response.send_message(reply, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Entrance(bot))
