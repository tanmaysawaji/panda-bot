"""/remind me, list and cancel. Every reply is private."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord
from discord import app_commands
from discord.ext import commands

from ..quotes import escape_text
from ..reminders import (
    MAX_PENDING,
    MAX_TEXT,
    MAX_WHEN,
    OutOfRange,
    UnreadableTime,
    clean_reminder_text,
    discord_relative,
    discord_time,
    parse_when,
)

if TYPE_CHECKING:
    from ..db import Database

UNREADABLE = (
    "I couldn't read that time. "
    'Try "in 2h", "7pm", "tomorrow 7pm" or "dec 31 9pm".'
)
OUT_OF_RANGE = "Pick a time within the next year."
TOO_MANY = f"You already have {MAX_PENDING} reminders. Cancel one first."
NO_REMINDERS = "You have no reminders."
NO_TEXT = "Say what to remind you about."

MESSAGE_LIMIT = 2000
# Tried in turn until the list fits in one message.
LIST_TEXT_LIMITS = (100, 50, 25, 10)


def saved_text(due_at: int) -> str:
    return f"Got it. I'll remind you {discord_time(due_at)} ({discord_relative(due_at)})."


def not_found_text(number: int) -> str:
    return f"You don't have a reminder {number}."


def _shortened(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[: limit - 1].rstrip() + "\u2026"


def list_text(reminders: list[Any]) -> str:
    """The numbered list, with long reminders shortened so it fits in one message."""
    text = ""
    for limit in LIST_TEXT_LIMITS:
        text = "\n".join(
            f"**{n}.** {discord_time(r.due_at)}: {escape_text(_shortened(r.text, limit))}"
            for n, r in enumerate(reminders, start=1)
        )
        if len(text) <= MESSAGE_LIMIT:
            break
    return text


class Remind(commands.Cog):
    """The reminder commands."""

    remind = app_commands.Group(name="remind", description="Have Panda remind you of something")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot: Any = bot

    @property
    def db(self) -> Database:
        return self.bot.db  # type: ignore[no-any-return]

    @remind.command(name="me", description="Get a DM from Panda at a time you choose")
    @app_commands.describe(
        when='When, Pacific time: "in 2h", "7pm", "tomorrow 7pm", "dec 31 9pm"',
        what="What to remind you of",
    )
    async def remind_me(
        self,
        interaction: discord.Interaction,
        when: app_commands.Range[str, 1, MAX_WHEN],
        what: app_commands.Range[str, 1, MAX_TEXT],
    ) -> None:
        created = int(interaction.created_at.timestamp())
        try:
            due_at = parse_when(when, created)
        except UnreadableTime:
            await interaction.response.send_message(UNREADABLE, ephemeral=True)
            return
        except OutOfRange:
            await interaction.response.send_message(OUT_OF_RANGE, ephemeral=True)
            return
        text = clean_reminder_text(what)
        if not text:
            await interaction.response.send_message(NO_TEXT, ephemeral=True)
            return
        if not self.db.add_reminder(interaction.user.id, due_at, text, created, MAX_PENDING):
            await interaction.response.send_message(TOO_MANY, ephemeral=True)
            return
        self.bot.reminders.wake()
        await interaction.response.send_message(saved_text(due_at), ephemeral=True)

    @remind.command(name="list", description="See your reminders")
    async def remind_list(self, interaction: discord.Interaction) -> None:
        reminders = self.db.list_reminders(interaction.user.id)
        text = list_text(reminders) if reminders else NO_REMINDERS
        await interaction.response.send_message(text, ephemeral=True)

    @remind.command(name="cancel", description="Cancel a reminder")
    @app_commands.describe(number="Its number in /remind list")
    async def remind_cancel(
        self, interaction: discord.Interaction, number: app_commands.Range[int, 1]
    ) -> None:
        reminders = self.db.list_reminders(interaction.user.id)
        if number > len(reminders):
            await interaction.response.send_message(not_found_text(number), ephemeral=True)
            return
        chosen = reminders[number - 1]
        if not self.db.cancel_reminder(interaction.user.id, chosen.id):
            await interaction.response.send_message(not_found_text(number), ephemeral=True)
            return
        self.bot.reminders.wake()
        await interaction.response.send_message(
            f"Cancelled reminder {number}: {escape_text(chosen.text)}", ephemeral=True
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Remind(bot))
