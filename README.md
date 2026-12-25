# Panda

A Discord bot for one private server of friends, built around a soundboard. It runs
as a single process on a Raspberry Pi. It isn't a public bot: it manages one server
and assumes it is the only bot doing so.

## What it does

- **Soundboard.** Anyone can upload a short clip with `/soundboard add`. Panda-admins
  choose which clips go on the boards (Memes, Movies, Rap and Sports, up to 25 buttons
  each) in #panda-soundboard, with `/soundboard-admin`, a group Discord shows only to
  them. Clicking a button plays the clip in your voice channel. Clips
  are converted to Opus and normalized to -23 LUFS when they're uploaded, so playing
  one costs no decoding.
- **Entrance sounds.** Members can pick a sound with `/entrance`. It plays when they
  join or switch into the voice channel Panda is in.
- **Valorant.** Members link a Riot ID with `/valorant link`. Panda keeps a
  leaderboard by rank in #panda-valorant and posts a recap of each competitive match
  a linked member plays, with the opponents' ranks, agents and parties. Data comes
  from the unofficial [HenrikDev API](https://docs.henrikdev.xyz/).
- **Quotes.** `/quote add` saves something a member said, and `/quote random` brings
  one back. On the last day of each month Panda posts a random quote in #panda.
- **Event reminders.** For Discord's own scheduled events, Panda DMs everyone marked
  Interested 10 minutes before the start.
- **Music.** `/music play` takes a YouTube link, playlist or search words and plays it
  in voice, logged out. While music is on, it takes priority over the soundboard.
  Music lives in #panda-music: `/music` commands only work there, and Panda's music
  lines are posted there.
- **Small stuff.** `/random flip`, `/random roll`, `/random 8ball`, `/pick one`,
  `/pick teams`, and `/panda help` for everything else.

## Design

- **It never pings anyone.** `AllowedMentions.none()` is the client-wide default,
  and user text is escaped before Panda posts it.
- **It sets itself up.** On startup Panda creates whatever is missing: the Panda
  category, its channels and the panda-admin role. It finds them again by stored ID
  or by name, so renaming or moving them is safe.
- **SQLite in WAL mode,** with append-only migrations tracked in `PRAGMA
  user_version`. The data directory lives outside the code, so a deploy can't
  touch it.
- **One voice connection.** Discord allows a bot one voice channel per server.
  Panda goes where it's summoned, and leaves when the last person does.
- **Recorded before it's sent.** Background jobs (the monthly quote, match recaps,
  event reminders) record what they're about to post first, so a restart never
  repeats a post.

## Running it

Requirements: Python 3.12+, ffmpeg (with libopus), and a Discord application with
the **Server Members** privileged intent turned on.

```sh
python -m venv .venv
.venv/bin/pip install -r requirements.txt
cp .env.example .env      # fill in DISCORD_TOKEN and GUILD_ID
.venv/bin/python -m panda
```

The bot needs these permissions: Manage Channels, Manage Roles, Manage Messages,
View Channels, Send Messages, Embed Links, Connect and Speak. `.env.example`
documents every setting. The optional ones are a HenrikDev key, which switches on
the Valorant features, and a switch that turns off background jobs for debug runs.

## Tests

```sh
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
```

The suite runs offline against fakes of Discord and the HenrikDev API. It uses
recorded API responses from `tests/fixtures`.
