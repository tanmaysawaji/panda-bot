"""/level show and top. Both answer in the channel."""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from ..activity import TIERS, next_tier, tier_index
from ..quotes import escape_text

if TYPE_CHECKING:
    from ..db import Database

TOP_LIMIT = 10
NO_TIER = "no tier yet"
NOBODY = "Nobody has any points yet."


def tier_label(points: int) -> str:
    index = tier_index(points)
    return TIERS[index].name if index is not None else NO_TIER


def count(n: int, noun: str) -> str:
    return f"{n:,} {noun}" if n == 1 else f"{n:,} {noun}s"


def show_text(name: str, voice_seconds: int, messages: int) -> str:
    points = voice_seconds // 60 + messages
    text = (
        f"**{escape_text(name)}**: {tier_label(points)} \u00b7 {count(points, 'point')} "
        f"({voice_seconds / 3600:.1f} h in voice, {count(messages, 'message')})."
    )
    upcoming = next_tier(points)
    if upcoming is not None:
        text += f" Next: **{upcoming.name}** at {upcoming.points:,}."
    return text


class Level(commands.Cog):
    """The activity level commands."""

    level = app_commands.Group(name="level", description="Activity levels and the leaderboard")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def db(self) -> Database:
        return self.bot.db  # type: ignore[attr-defined,no-any-return]

    @level.command(name="show", description="See your level, or someone else's")
    @app_commands.describe(member="Whose level (yours if left out)")
    async def show(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        target = member or interaction.user
        voice_seconds, messages = self.db.activity_totals(target.id)
        await interaction.response.send_message(
            show_text(target.display_name, voice_seconds, messages)
        )

    @level.command(name="top", description="The top 10 by points, all time")
    async def top(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        lines: list[str] = []
        for user_id, points in self.db.all_activity_points():
            member = guild.get_member(user_id) if guild is not None else None
            # Someone who left is skipped, so the list is still the top 10 of the server.
            if member is None:
                continue
            lines.append(
                f"**{len(lines) + 1}.** {escape_text(member.display_name)}: "
                f"{points:,} ({tier_label(points)})"
            )
            if len(lines) == TOP_LIMIT:
                break
        await interaction.response.send_message("\n".join(lines) if lines else NOBODY)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Level(bot))
