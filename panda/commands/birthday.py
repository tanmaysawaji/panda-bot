"""/birthday set, remove, show and upcoming. Every reply is private."""

from __future__ import annotations

import calendar
from datetime import datetime
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from ..birthdays import (
    PACIFIC,
    UPCOMING_LIMIT,
    date_text,
    is_real_date,
    next_celebration,
)
from ..quotes import escape_text

if TYPE_CHECKING:
    from ..db import Database

NO_SUCH_DATE = "That date doesn't exist."
NOT_SET = "You haven't set a birthday."
REMOVED = "Your birthday is removed."
NOBODY = "Nobody has set a birthday yet."

MONTHS = [
    app_commands.Choice(name=calendar.month_name[m], value=m) for m in range(1, 13)
]


class Birthday(commands.Cog):
    """The birthday commands."""

    birthday = app_commands.Group(
        name="birthday", description="Set your birthday and see everyone's"
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def db(self) -> Database:
        return self.bot.db  # type: ignore[attr-defined]

    @birthday.command(name="set", description="Set your birthday")
    @app_commands.describe(month="The month", day="The day of the month")
    @app_commands.choices(month=MONTHS)
    async def set_birthday(
        self,
        interaction: discord.Interaction,
        month: app_commands.Choice[int],
        day: app_commands.Range[int, 1, 31],
    ) -> None:
        if not is_real_date(month.value, day):
            await interaction.response.send_message(NO_SUCH_DATE, ephemeral=True)
            return
        self.db.set_birthday(
            interaction.user.id, month.value, day, int(interaction.created_at.timestamp())
        )
        await interaction.response.send_message(
            f"Your birthday is set to {date_text(month.value, day)}.", ephemeral=True
        )

    @birthday.command(name="remove", description="Remove your birthday")
    async def remove_birthday(self, interaction: discord.Interaction) -> None:
        text = REMOVED if self.db.delete_birthday(interaction.user.id) else NOT_SET
        await interaction.response.send_message(text, ephemeral=True)

    @birthday.command(name="show", description="See someone's birthday")
    @app_commands.describe(member="Whose birthday")
    async def show_birthday(
        self, interaction: discord.Interaction, member: discord.Member
    ) -> None:
        name = escape_text(member.display_name)
        found = self.db.get_birthday(member.id)
        if found is None:
            text = f"{name} hasn't set a birthday."
        else:
            text = f"{name}'s birthday is {date_text(*found)}."
        await interaction.response.send_message(text, ephemeral=True)

    @birthday.command(name="upcoming", description="The next birthdays")
    async def upcoming(self, interaction: discord.Interaction) -> None:
        today = datetime.fromtimestamp(interaction.created_at.timestamp(), PACIFIC).date()
        guild = interaction.guild
        coming = []
        for user_id, month, day in self.db.list_birthdays():
            member = guild.get_member(user_id) if guild is not None else None
            if member is None:
                continue
            when = next_celebration(month, day, today)
            coming.append((when, user_id, member.display_name, month, day))
        coming.sort(key=lambda c: (c[0], c[1]))
        if not coming:
            await interaction.response.send_message(NOBODY, ephemeral=True)
            return
        lines = []
        for when, _, name, month, day in coming[:UPCOMING_LIMIT]:
            suffix = " (today)" if when == today else ""
            lines.append(f"**{escape_text(name)}**: {date_text(month, day)}{suffix}")
        await interaction.response.send_message("\n".join(lines), ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Birthday(bot))
