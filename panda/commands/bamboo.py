"""/bamboo balance and top, and the admin-only /bamboo-admin grant.

Holdings are private, so anything others can see shows totals as of the last 8pm and no
split. Live numbers only go to the member they belong to (and, for a grant, to admins).
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from ..bamboo import TIERS, format_bamboo, held_index, next_tier, tier_index
from ..checks import admin_only
from ..quotes import escape_text

if TYPE_CHECKING:
    from ..db import Database

log = logging.getLogger(__name__)

TOP_LIMIT = 10
NO_RANK = "no rank yet"
NOBODY = "Nobody has any bamboo yet."
ZERO_GRANT = "Pick an amount other than zero."
NOT_FOR_BOTS = "Bots don't hold bamboo."
MAX_GRANT = 1_000_000_000


def rank_label(index: int | None) -> str:
    return TIERS[index].name if index is not None else NO_RANK


def balance_text(name: str, cash: int, stocks: int, held: int | None, tomorrow: bool) -> str:
    """A member's own balance as it is now, only ever to be shown to them.

    `held` is the rank they have until the next 8pm, which is `tomorrow`'s once today's
    has gone.
    """
    value = cash + stocks
    text = (
        f"**{escape_text(name)}**\n"
        f"Bamboo: {format_bamboo(cash)}\n"
        f"Stocks: {format_bamboo(stocks)}\n"
        f"Together: {format_bamboo(value)}\n"
        f"Rank: {rank_label(held)}."
    )
    due = tier_index(value)
    when = "at 8pm tomorrow" if tomorrow else "at 8pm"
    if due != held:
        if due is None:
            text += f" Drops out of the ranks {when}."
        else:
            text += f" Moves to **{TIERS[due].name}** {when}."
    lower = held is not None and (due is None or due < held)
    upcoming = next_tier(value)
    # "Next" would read oddly straight after news of a fall.
    if upcoming is not None and not lower:
        text += f" Next: **{upcoming.name}** at {format_bamboo(upcoming.bamboo)}."
    return text


def public_balance_text(name: str, total: int, held: int | None) -> str:
    """What others see of a member: their total and rank as of the last 8pm."""
    return f"**{escape_text(name)}**: {format_bamboo(total)} \u00b7 {rank_label(held)}, as of 8pm."


class Bamboo(commands.Cog):
    """The bamboo commands."""

    bamboo = app_commands.Group(name="bamboo", description="Your bamboo and the leaderboard")
    # Discord hides only top-level commands, hence a separate group; admin_only still runs.
    bamboo_admin = app_commands.Group(
        name="bamboo-admin",
        description="Give and take bamboo (panda-admins)",
        default_permissions=discord.Permissions(administrator=True),
        extras={"admin": True},
    )

    def __init__(self, bot: commands.Bot) -> None:
        self.bot: Any = bot

    @property
    def db(self) -> Database:
        return self.bot.db  # type: ignore[no-any-return]

    @bamboo.command(name="balance", description="See your bamboo, or someone else's")
    @app_commands.describe(member="Whose bamboo (yours if left out)")
    async def balance(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        if member is None or member.id == interaction.user.id:
            user_id = interaction.user.id
            text = balance_text(
                interaction.user.display_name,
                self.db.bamboo_balance(user_id),
                self.bot.stocks.holdings_value(user_id),
                held_index(self.db, user_id),
                self.bot.bamboo.past_rank_hour(),
            )
            await interaction.response.send_message(text, ephemeral=True)
            return
        total = self.db.bamboo_totals().get(member.id, 0)
        await interaction.response.send_message(
            public_balance_text(member.display_name, total, held_index(self.db, member.id))
        )

    @bamboo.command(name="top", description="The 10 highest balances")
    async def top(self, interaction: discord.Interaction) -> None:
        guild = interaction.guild
        lines: list[str] = []
        ranked = sorted(self.db.bamboo_totals().items(), key=lambda v: (-v[1], v[0]))
        for user_id, value in ranked:
            if value <= 0:
                break
            member = guild.get_member(user_id) if guild is not None else None
            # Someone who left is skipped, so the list is still the top 10 of the server.
            if member is None:
                continue
            lines.append(
                f"**{len(lines) + 1}.** {escape_text(member.display_name)}: "
                f"{format_bamboo(value)} ({rank_label(held_index(self.db, user_id))})"
            )
            if len(lines) == TOP_LIMIT:
                break
        text = "\n".join([*lines, "-# As of 8pm."]) if lines else NOBODY
        await interaction.response.send_message(text)

    @bamboo_admin.command(
        name="grant",
        description="Give bamboo, or take it away with a negative amount",
        extras={"admin": True},
    )
    @app_commands.describe(member="Who", amount="How much; negative takes away")
    @admin_only()
    async def grant(
        self,
        interaction: discord.Interaction,
        member: discord.Member,
        amount: app_commands.Range[int, -MAX_GRANT, MAX_GRANT],
    ) -> None:
        if amount == 0:
            await interaction.response.send_message(ZERO_GRANT, ephemeral=True)
            return
        if member.bot:
            await interaction.response.send_message(NOT_FOR_BOTS, ephemeral=True)
            return
        name = escape_text(member.display_name)
        reason = f"admin grant by {interaction.user.id}"
        new = await self.bot.bamboo.add(member.id, amount, reason)
        # The valuation, never the cash: the difference would show who holds stocks.
        value = self.bot.stocks.valuation(member.id)
        if new is None:
            text = f"{name} doesn't have that much bamboo to take."
        elif amount > 0:
            text = f"Gave {name} {format_bamboo(amount)}. They have {format_bamboo(value)} now."
        else:
            text = f"Took {format_bamboo(-amount)} from {name}. They have {format_bamboo(value)} now."
        try:
            await interaction.response.send_message(text, ephemeral=True)
        finally:
            if new is not None:
                try:
                    await self.bot.adminlog.bamboo_granted(interaction.user, member, amount, value)
                except Exception:
                    log.exception("could not log a bamboo grant")


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Bamboo(bot))
