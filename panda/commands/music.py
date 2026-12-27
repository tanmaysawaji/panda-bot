"""/music: play songs from YouTube in the voice channel, and steer the queue.

The replies to play, skip, stop, shuffle, pause, resume and remove are public lines in #panda-music; refusals
and the queue listing are private. Everything about the connection and the queue
lives in `VoiceManager`, and everything about YouTube in `music.py`.
"""

from __future__ import annotations

import logging

import discord
from discord import app_commands
from discord.ext import commands

from ..music import (
    LIST_TITLE_LIMIT,
    YOUTUBE_DOWN,
    MusicError,
    display_title,
    format_length,
    mention,
)
from ..voice import MUSIC_ELSEWHERE, VoiceError, VoiceManager
from .sounds import _fail_deferred

log = logging.getLogger(__name__)

JOIN_VOICE_FIRST = "Join a voice channel first."
NOTHING_PLAYING = "Nothing is playing."
NOTHING_TO_SHUFFLE = "There's nothing to shuffle."
ALREADY_PAUSED = "The music is already paused."
NOT_PAUSED = "The music isn't paused."
NO_SUCH_SONG = "There's no song {number} in the queue."
MUSIC_RETURNING = "The music is coming back. Try again in a few seconds."
LIST_LIMIT = 10


def _song(count: int) -> str:
    return "1 song" if count == 1 else f"{count} songs"


def added_line(
    member_id: int,
    *,
    title: str,
    length_s: int,
    place: int | None,
    playlist_title: str | None,
    count: int,
    skipped: int,
) -> str:
    """The public line for a successful `/music play`."""
    who = mention(member_id)
    if playlist_title is None:
        line = f"{who} added {display_title(title)} ({format_length(length_s)})."
        if place is not None:
            line += f" #{place} in the queue."
        return line
    line = f"{who} added {_song(count)} from {display_title(playlist_title)}"
    if skipped:
        line += f" ({skipped} skipped: unavailable or over 1 hour)"
    return line + "."


def queue_text(
    current_title: str,
    current_requester: int,
    left_s: float,
    waiting: list[tuple[str, int, int]],
    *,
    paused: bool = False,
) -> str:
    """The `/music queue` listing. `waiting` holds (title, seconds, requester id)."""
    heading = "Paused" if paused else "Now playing"
    lines = [
        f"{heading}: {display_title(current_title, LIST_TITLE_LIMIT)}"
        f" ({format_length(left_s)} left), requested by {mention(current_requester)}"
    ]
    for number, (title, length_s, requester) in enumerate(waiting[:LIST_LIMIT], start=1):
        lines.append(
            f"{number}. {display_title(title, LIST_TITLE_LIMIT)} ({format_length(length_s)})"
            f" · {mention(requester)}"
        )
    if len(waiting) > LIST_LIMIT:
        total = format_length(sum(length for _, length, _ in waiting))
        lines.append(f"...and {len(waiting) - LIST_LIMIT} more. {total} waiting in all.")
    return "\n".join(lines)


class Music(commands.Cog):
    music = app_commands.Group(name="music", description="Play music from YouTube")

    def __init__(self, bot: commands.Bot) -> None:
        self.bot = bot

    @property
    def voice(self) -> VoiceManager:
        return self.bot.voice  # type: ignore[attr-defined]

    @music.command(
        name="play", description="Play a YouTube song or playlist, or search for one"
    )
    @app_commands.describe(query="A YouTube link, a playlist link, or search words")
    async def play(self, interaction: discord.Interaction, query: str) -> None:
        state = getattr(interaction.user, "voice", None)
        channel = state.channel if state is not None else None
        if channel is None:
            returning = self.voice.returning_to
            text = (
                JOIN_VOICE_FIRST
                if returning is None
                else MUSIC_ELSEWHERE.format(channel=f"<#{returning}>")
            )
            await interaction.response.send_message(text, ephemeral=True)
            return
        # Refused before any YouTube call; play_music checks again afterwards.
        playing_in = self.voice.music_channel
        if playing_in is not None and playing_in.id != channel.id:
            await interaction.response.send_message(
                MUSIC_ELSEWHERE.format(channel=playing_in.mention), ephemeral=True
            )
            return

        await interaction.response.defer(thinking=True)
        try:
            found = await self.voice.resolver.lookup(query, interaction.user.id)
            place = await self.voice.play_music(channel, found.tracks, found.stream)
        except (MusicError, VoiceError) as exc:
            await _fail_deferred(interaction, exc.message)
            return
        except Exception:
            log.exception("/music play failed")
            await _fail_deferred(interaction, YOUTUBE_DOWN)
            return
        first = found.tracks[0]
        await interaction.followup.send(
            added_line(
                interaction.user.id,
                title=first.title,
                length_s=first.duration_s,
                place=place,
                playlist_title=found.playlist_title,
                count=len(found.tracks),
                skipped=found.skipped,
            ),
            suppress_embeds=True,
        )

    async def _still_returning(self, interaction: discord.Interaction) -> bool:
        """Say so, privately, if the queue hasn't been restored yet."""
        if self.voice.returning_to is None:
            return False
        await interaction.response.send_message(MUSIC_RETURNING, ephemeral=True)
        return True

    @music.command(name="skip", description="Skip the current song")
    async def skip(self, interaction: discord.Interaction) -> None:
        if await self._still_returning(interaction):
            return
        track = self.voice.skip_music()
        if track is None:
            await interaction.response.send_message(NOTHING_PLAYING, ephemeral=True)
            return
        await interaction.response.send_message(
            f"{mention(interaction.user.id)} skipped {display_title(track.title)}.",
            suppress_embeds=True,
        )

    @music.command(name="stop", description="Stop the music and clear the queue")
    async def stop(self, interaction: discord.Interaction) -> None:
        if not self.voice.stop_music():
            await interaction.response.send_message(NOTHING_PLAYING, ephemeral=True)
            return
        await interaction.response.send_message(
            f"{mention(interaction.user.id)} stopped the music."
        )

    @music.command(name="pause", description="Pause the music")
    async def pause(self, interaction: discord.Interaction) -> None:
        if await self._still_returning(interaction):
            return
        result = self.voice.pause_music()
        if result != "paused":
            text = ALREADY_PAUSED if result == "already" else NOTHING_PLAYING
            await interaction.response.send_message(text, ephemeral=True)
            return
        await interaction.response.send_message(
            f"{mention(interaction.user.id)} paused the music."
        )

    @music.command(name="resume", description="Carry on with the paused music")
    async def resume(self, interaction: discord.Interaction) -> None:
        if await self._still_returning(interaction):
            return
        if not self.voice.resume_music():
            await interaction.response.send_message(NOT_PAUSED, ephemeral=True)
            return
        await interaction.response.send_message(
            f"{mention(interaction.user.id)} resumed the music."
        )

    @music.command(name="remove", description="Remove a song from the queue")
    @app_commands.describe(number="The song's number in /music queue")
    async def remove(self, interaction: discord.Interaction, number: app_commands.Range[int, 1, None]) -> None:
        if await self._still_returning(interaction):
            return
        if self.voice.music_snapshot() is None:
            await interaction.response.send_message(NOTHING_PLAYING, ephemeral=True)
            return
        track = self.voice.remove_music(number)
        if track is None:
            await interaction.response.send_message(
                NO_SUCH_SONG.format(number=number), ephemeral=True
            )
            return
        await interaction.response.send_message(
            f"{mention(interaction.user.id)} removed {display_title(track.title)}"
            " from the queue.",
            suppress_embeds=True,
        )

    @music.command(name="queue", description="Show what's playing and what's next")
    async def queue(self, interaction: discord.Interaction) -> None:
        snapshot = self.voice.music_snapshot()
        if snapshot is None:
            await interaction.response.send_message(NOTHING_PLAYING, ephemeral=True)
            return
        track, left, waiting = snapshot
        text = queue_text(
            track.title,
            track.requester_id,
            left,
            [(t.title, t.duration_s, t.requester_id) for t in waiting],
            paused=self.voice.music_paused,
        )
        await interaction.response.send_message(text, ephemeral=True)

    @music.command(
        name="shuffle", description="Shuffle the songs waiting in the queue"
    )
    async def shuffle(self, interaction: discord.Interaction) -> None:
        if await self._still_returning(interaction):
            return
        if not self.voice.shuffle_music():
            await interaction.response.send_message(NOTHING_TO_SHUFFLE, ephemeral=True)
            return
        await interaction.response.send_message(
            f"{mention(interaction.user.id)} shuffled the queue."
        )


async def setup(bot: commands.Bot) -> None:
    await bot.add_cog(Music(bot))
