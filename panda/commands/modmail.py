"""/modmail reply: answer a member who DMed Panda, from #panda-modmail."""

from __future__ import annotations

import logging
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from ..checks import admin_only
from ..modmail import (
    DMS_CLOSED_CODE,
    REPLY_SENT,
    Modmail,
    dms_closed_text,
    reply_copy_embed,
    reply_dm_text,
)

log = logging.getLogger(__name__)

# Leaves room under Discord's 2000-character message limit for "**name** (admins): ".
MAX_REPLY = 1900


class ModmailCommands(commands.Cog):
    modmail = app_commands.Group(
        name="modmail",
        description="Answer DMs sent to Panda (panda-admins)",
        default_permissions=discord.Permissions(administrator=True),
        extras={"admin": True},
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot: Any = bot

    @modmail.command(
        name="reply", description="Reply to a member's DM to Panda", extras={"admin": True}
    )
    @app_commands.describe(member="Who to reply to", message="What to tell them")
    @admin_only()
    async def reply(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        message: app_commands.Range[str, 1, MAX_REPLY],
    ) -> None:
        service: Modmail = self.bot.modmail
        admin_name = interaction.user.display_name  # type: ignore[union-attr]
        await interaction.response.defer(ephemeral=True)
        try:
            await member.send(reply_dm_text(admin_name, message))
        except discord.HTTPException as exc:
            if exc.code != DMS_CLOSED_CODE:
                raise
            await interaction.followup.send(dms_closed_text(member.display_name), ephemeral=True)
            return
        await service.post_copy(reply_copy_embed(member, admin_name, message))
        await interaction.followup.send(REPLY_SENT, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(ModmailCommands(bot))
