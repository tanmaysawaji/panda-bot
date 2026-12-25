"""/quote add, /quote random and /quote remove.

Anyone can save a quote and anyone can summon a random one. Only the adder,
the quoted member or a panda-admin can remove one.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from ..checks import is_panda_admin
from ..quotes import (
    MAX_QUOTE_LENGTH,
    clean_quote_text,
    format_quote,
    pick_random_quote,
    resolve_name,
)

if TYPE_CHECKING:
    from ..db import Database

TOO_LONG = f"Quotes can be up to {MAX_QUOTE_LENGTH} characters."
EMPTY = "That quote is empty."
NO_QUOTES = "No quotes yet. Add one with /quote add."
NOT_ALLOWED = "You can only remove quotes you added or that are about you."


class Quotes(commands.Cog):
    """The quote commands."""

    quote = app_commands.Group(name="quote", description="Save and replay funny quotes")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def db(self) -> Database:
        return self.bot.db  # type: ignore[attr-defined]

    @quote.command(name="add", description="Save something funny someone said")
    @app_commands.describe(member="Who said it", text="What they said")
    async def add_quote(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        text: app_commands.Range[str, 1, MAX_QUOTE_LENGTH],
    ) -> None:
        # Discord enforces the length client-side; this covers anything that slips past.
        if len(text) > MAX_QUOTE_LENGTH:
            await interaction.response.send_message(TOO_LONG, ephemeral=True)
            return
        cleaned = clean_quote_text(text)
        if not cleaned:
            await interaction.response.send_message(EMPTY, ephemeral=True)
            return
        quote_id = self.db.add_quote(
            text=cleaned,
            quoted_id=member.id,
            quoted_name=member.display_name,
            added_by=interaction.user.id,
            added_at=int(interaction.created_at.timestamp()),
        )
        quote = self.db.get_quote(quote_id)
        assert quote is not None
        shown = format_quote(quote, member.display_name)
        await interaction.response.send_message(
            f"Quote #{quote_id} saved by {interaction.user.mention}: {shown}"
        )

    @quote.command(name="random", description="Post a random saved quote")
    async def random_quote(self, interaction: discord.Interaction) -> None:
        quote = pick_random_quote(self.db)
        if quote is None:
            await interaction.response.send_message(NO_QUOTES, ephemeral=True)
            return
        name = resolve_name(self.db, quote, interaction.guild)
        await interaction.response.send_message(format_quote(quote, name))

    @quote.command(name="remove", description="Remove a quote by its number")
    @app_commands.describe(number="The quote's number")
    async def remove_quote(self, interaction: discord.Interaction, number: int) -> None:
        quote = self.db.get_quote(number)
        if quote is None:
            await interaction.response.send_message(f"There's no quote #{number}.", ephemeral=True)
            return
        user = interaction.user
        allowed = user.id in (quote.added_by, quote.quoted_id) or is_panda_admin(user, self.db)
        if not allowed:
            await interaction.response.send_message(NOT_ALLOWED, ephemeral=True)
            return
        self.db.delete_quote(number)
        await interaction.response.send_message(f"Quote #{number} removed.", ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Quotes(bot))
