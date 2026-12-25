"""/games top, member, optout and optin. top and member answer in the channel."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

import discord
from discord import app_commands
from discord.ext import commands

from ..activity import PACIFIC
from ..quotes import escape_text

if TYPE_CHECKING:
    from ..db import Database

TOP_LIMIT = 10
WINDOW_DAYS = 7
MESSAGE_LIMIT = 2000
# Escaping can double a name, so a full board of 100-character names doesn't fit in
# one message: names are cut to the first of these that makes the whole text fit.
NAME_FITS = (100, 50, 30, 20, 10)
NOTHING = "Nothing yet."
NOTHING_AT_ALL = "No games recorded yet."
OPTED_OUT = "You're opted out. Your game history is deleted."
OPTED_IN = "You're opted in. Panda will record what you play from now on."


def window_start(now: float) -> str:
    """The first Pacific day of the last 7 days, today included."""
    today = datetime.fromtimestamp(now, PACIFIC).date()
    return (today - timedelta(days=WINDOW_DAYS - 1)).isoformat()


def player_count(n: int) -> str:
    return f"{n:,} player" if n == 1 else f"{n:,} players"


def shown(name: str, limit: int) -> str:
    name = " ".join(name.split())  # a newline in a status would break the line
    cut = name if len(name) <= limit else name[: limit - 1] + "\u2026"
    return escape_text(cut)


def hours(seconds: int) -> str:
    return f"{seconds / 3600:,.1f} h"


def top_text(week: list[tuple[str, int, int]], total: list[tuple[str, int, int]]) -> str:
    if not total:
        return NOTHING_AT_ALL
    for limit in NAME_FITS:
        sections = []
        for title, rows in (("Last 7 days", week), ("All time", total)):
            lines = [
                f"**{n}.** {shown(game, limit)}: {hours(seconds)} ({player_count(players)})"
                for n, (game, seconds, players) in enumerate(rows, start=1)
            ]
            sections.append("\n".join([f"**{title}**", *(lines or [NOTHING])]))
        text = "\n\n".join(sections)
        if len(text) <= MESSAGE_LIMIT:
            break
    return text


def member_text(
    name: str, week: list[tuple[str, int]], total: list[tuple[str, int]]
) -> str:
    if not total:
        return f"No games recorded for {escape_text(name)} yet."
    for limit in NAME_FITS:
        sections = []
        for title, rows in (("Last 7 days", week), ("All time", total)):
            lines = [
                f"**{n}.** {shown(game, limit)}: {hours(seconds)}"
                for n, (game, seconds) in enumerate(rows, start=1)
            ]
            sections.append("\n".join([f"**{title}**", *(lines or [NOTHING])]))
        # The reply is public and Discord doesn't show the option, so say whose it is.
        text = "\n\n".join([f"**{escape_text(name)}**", *sections])
        if len(text) <= MESSAGE_LIMIT:
            break
    return text


class Games(commands.Cog):
    """The game tracking commands."""

    games = app_commands.Group(name="games", description="What the server plays")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def db(self) -> Database:
        return self.bot.db  # type: ignore[attr-defined,no-any-return]

    @games.command(name="top", description="The most played games, last 7 days and all time")
    async def top(self, interaction: discord.Interaction) -> None:
        since = window_start(time.time())
        await interaction.response.send_message(
            top_text(self.db.top_games(since, TOP_LIMIT), self.db.top_games(None, TOP_LIMIT))
        )

    @games.command(name="member", description="Someone's most played games")
    @app_commands.describe(member="Whose games (yours if left out)")
    async def member(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        target = member or interaction.user
        name = target.display_name
        if self.db.is_games_opted_out(target.id):
            text = f"{escape_text(name)} has opted out of game tracking."
        else:
            since = window_start(time.time())
            text = member_text(
                name,
                self.db.member_games(target.id, since, TOP_LIMIT),
                self.db.member_games(target.id, None, TOP_LIMIT),
            )
        await interaction.response.send_message(text)

    @games.command(name="optout", description="Stop Panda recording your games and delete them")
    async def optout(self, interaction: discord.Interaction) -> None:
        self.db.games_opt_out(interaction.user.id, int(time.time()))
        await interaction.response.send_message(OPTED_OUT, ephemeral=True)

    @games.command(name="optin", description="Let Panda record your games again")
    async def optin(self, interaction: discord.Interaction) -> None:
        self.db.games_opt_in(interaction.user.id)
        await interaction.response.send_message(OPTED_IN, ephemeral=True)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Games(bot))
