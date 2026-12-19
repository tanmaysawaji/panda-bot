"""/valorant link, unlink and stats.

Linking is opt-in: nobody appears on the leaderboard, in a recap or in a lookup
unless they linked their own Riot ID. Everything here is inert without a
HENRIKDEV_API_KEY.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from ..checks import stored_id
from ..db import RiotIdTaken
from ..setup import VALORANT_CHANNEL_KEY, VALORANT_CHANNEL_NAME
from ..valorant.api import RiotIdNotFound, ValorantUnavailable
from ..valorant.render import riot_id as escaped_riot_id
from ..valorant.render import stats_embed
from .sounds import _fail_deferred

if TYPE_CHECKING:
    from ..db import Database
    from ..valorant.service import ValorantService

log = logging.getLogger(__name__)

NOT_SET_UP = "Valorant stats aren't set up yet."
UNAVAILABLE = "Valorant stats are unavailable right now. Try again in a bit."
BAD_FORMAT = "Use your full Riot ID, like `Name#TAG`."
NOT_LINKED_SELF = "You haven't linked a Riot ID. Use `/valorant link`."
UNLINK_NONE = "You haven't linked a Riot ID."

MAX_NAME_LEN = 32
MAX_TAG_LEN = 16


def parse_riot_id(text: str) -> tuple[str, str] | None:
    """Split `Name#TAG` at the last `#`. None if either half is missing or absurd."""
    name, sep, tag = text.strip().rpartition("#")
    name, tag = name.strip(), tag.strip()
    if not sep or not name or not tag:
        return None
    if len(name) > MAX_NAME_LEN or len(tag) > MAX_TAG_LEN or any(c.isspace() for c in tag):
        return None
    return name, tag


class Valorant(
    commands.GroupCog,
    group_name="valorant",
    group_description="Link your Riot ID and see Valorant stats",
):
    """The `/valorant` command group."""

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def db(self) -> Database:
        return self.bot.db  # type: ignore[attr-defined]

    @property
    def service(self) -> ValorantService | None:
        return self.bot.valorant  # type: ignore[attr-defined]

    def _channel_mention(self) -> str:
        channel_id = stored_id(self.db, VALORANT_CHANNEL_KEY)
        return f"<#{channel_id}>" if channel_id is not None else f"#{VALORANT_CHANNEL_NAME}"

    @app_commands.command(description="Link your Riot ID to join the leaderboard and recaps")
    @app_commands.describe(riot_id="Your full Riot ID, like Name#TAG")
    async def link(self, interaction: discord.Interaction, riot_id: str) -> None:
        service = self.service
        if service is None:
            await interaction.response.send_message(NOT_SET_UP, ephemeral=True)
            return
        parsed = parse_riot_id(riot_id)
        if parsed is None:
            await interaction.response.send_message(BAD_FORMAT, ephemeral=True)
            return
        name, tag = parsed
        # The API can take a few seconds; Discord wants an answer in three.
        await interaction.response.defer(ephemeral=True)
        try:
            link = await service.link(interaction.user.id, name, tag)
        except RiotIdNotFound:
            reply = f"I couldn't find the Riot ID **{escaped_riot_id(name, tag)}**."
        except RiotIdTaken:
            reply = f"**{escaped_riot_id(name, tag)}** is already linked to someone else."
        except ValorantUnavailable as exc:
            log.warning("/valorant link failed: %s", exc)
            reply = UNAVAILABLE
        else:
            reply = (
                f"Linked **{escaped_riot_id(link.name, link.tag)}**. You're on the leaderboard in"
                f" {self._channel_mention()}, and your competitive games get recaps there."
            )
        await interaction.followup.send(reply, ephemeral=True)

    @app_commands.command(description="Unlink your Riot ID")
    async def unlink(self, interaction: discord.Interaction) -> None:
        service = self.service
        if service is None:
            await interaction.response.send_message(NOT_SET_UP, ephemeral=True)
            return
        link = service.unlink(interaction.user.id)
        if link is None:
            reply = UNLINK_NONE
        else:
            reply = (
                f"Unlinked **{escaped_riot_id(link.name, link.tag)}**. You're off the"
                " leaderboard and out of future recaps."
            )
        await interaction.response.send_message(reply, ephemeral=True)

    @app_commands.command(description="Rank, peak and last games of a linked member")
    @app_commands.describe(member="Whose stats to show. Defaults to you")
    async def stats(
        self, interaction: discord.Interaction, member: discord.Member | None = None
    ) -> None:
        service = self.service
        if service is None:
            await interaction.response.send_message(NOT_SET_UP, ephemeral=True)
            return
        target: Any = member or interaction.user
        link = self.db.get_valorant_link(target.id)
        if link is None:
            if target.id == interaction.user.id:
                reply = NOT_LINKED_SELF
            else:
                reply = f"{target.mention} hasn't linked a Riot ID."
            await interaction.response.send_message(reply, ephemeral=True)
            return
        # Public reply, so the placeholder is public too; a failure swaps it for a private error.
        await interaction.response.defer()
        try:
            result = await service.stats(link)
            await interaction.followup.send(
                embed=stats_embed(result.link, result.rank, result.games)
            )
        except ValorantUnavailable as exc:
            log.warning("/valorant stats failed: %s", exc)
            await _fail_deferred(interaction, UNAVAILABLE)
        except Exception:
            log.exception("/valorant stats crashed")
            await _fail_deferred(interaction, UNAVAILABLE)


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Valorant(bot))
