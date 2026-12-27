"""Register the slash commands with Discord, only when they differ from what it has."""

from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

log = logging.getLogger(__name__)

HASH_KEY = "command_hash"


async def _fingerprint(bot: Any) -> str:
    """A hash of the tree's commands and of the ids and versions Discord holds.

    Discord's side is included because a dev session, or anything else using the
    token, can replace the commands without this database knowing.
    """
    guild = bot.config.guild_id
    local = sorted(
        (command.to_dict(bot.tree) for command in bot.tree.get_commands(guild=bot.guild)),
        key=lambda c: (c.get("type", 1), c["name"]),
    )
    remote = sorted(
        f"{c['id']}:{c['version']}"
        for c in await bot.http.get_guild_commands(bot.application_id, guild)
    )
    text = json.dumps([bot.application_id, guild, local, remote], sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


async def sync_commands(bot: Any, *, force: bool = False) -> None:
    """Sync the guild's commands unless nothing has changed since the last sync.

    `force` syncs regardless, for when Panda has just been added to the server.
    """
    stored = None if force else bot.db.get_setting(HASH_KEY)
    if stored is not None:
        try:
            if await _fingerprint(bot) == stored:
                log.info("commands unchanged; not syncing")
                return
        except Exception as exc:
            log.warning("could not check the registered commands, syncing: %s", exc)
    # Forgotten first, so a sync that fails half way is tried again next time.
    bot.db.delete_setting(HASH_KEY)
    synced = await bot.tree.sync(guild=bot.guild)
    log.info(
        "synced %d command(s) to guild %d: %s",
        len(synced),
        bot.config.guild_id,
        ", ".join(sorted(c.name for c in synced)) or "none",
    )
    try:
        bot.db.set_setting(HASH_KEY, await _fingerprint(bot))
    except Exception as exc:
        log.warning("could not remember the synced commands: %s", exc)
