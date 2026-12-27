"""Server setup: the Panda category, its channels and the panda-admin role.

The channels are #panda, #panda-soundboard, #panda-valorant, #panda-music, #stock-market,
#blackjack, #panda-news, #counting and the admins-only #panda-admin-log and
#panda-modmail, plus two locked voice channels at the top of the server, outside the
category: "Members: N" and the event sign.

Runs once at startup and is idempotent. Each object is looked up by the ID
stored in `settings`, then by name, and created only if neither finds it, so
renaming or moving one never makes Panda create a duplicate, and deleting one
makes Panda recreate it on the next start. Whatever was found is written back.

Every step is independent and failure-tolerant: a missing permission or an API
error is logged with the action that failed, and setup carries on. Commands
and the board degrade; the rest of the bot keeps running.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

import discord

from .checks import (
    ADMIN_ROLE_KEY,
    COMMANDS_CHANNEL_KEY,
    GAMER_ROLE_KEY,
    MODMAIL_CHANNEL_KEY,
    MUSIC_CHANNEL_KEY,
    stored_id,
)
from .db import Database
from .eventsign import EVENT_SIGN_CHANNEL_KEY, SIGN_PREFIX, public_events, sign_text

log = logging.getLogger(__name__)

CATEGORY_KEY = "category_id"
BOARD_CHANNEL_KEY = "board_channel_id"
VALORANT_CHANNEL_KEY = "valorant_channel_id"
GENERAL_CHANNEL_KEY = "general_channel_id"
ADMIN_LOG_CHANNEL_KEY = "admin_log_channel_id"
STATS_CHANNEL_KEY = "stats_channel_id"
COUNTING_CHANNEL_KEY = "counting_channel_id"
NEWS_CHANNEL_KEY = "news_channel_id"
STOCK_CHANNEL_KEY = "stock_channel_id"
BLACKJACK_CHANNEL_KEY = "blackjack_channel_id"

CATEGORY_NAME = "Panda"
COMMANDS_CHANNEL_NAME = "panda"
BOARD_CHANNEL_NAME = "panda-soundboard"
VALORANT_CHANNEL_NAME = "panda-valorant"
MUSIC_CHANNEL_NAME = "panda-music"
ADMIN_LOG_CHANNEL_NAME = "panda-admin-log"
MODMAIL_CHANNEL_NAME = "panda-modmail"
COUNTING_CHANNEL_NAME = "counting"
NEWS_CHANNEL_NAME = "panda-news"
STOCK_CHANNEL_NAME = "stock-market"
BLACKJACK_CHANNEL_NAME = "blackjack"
ADMIN_ROLE_NAME = "panda-admin"
# The channel's name carries the count, so it changes; only the prefix is fixed.
STATS_NAME_PREFIX = "Members:"
GENERAL_CHANNEL_NAME = "general"
GAMER_ROLE_NAME = "Gamer"

_REASON = "Panda server setup"


class _Named(Protocol):
    @property
    def id(self) -> int: ...

    @property
    def name(self) -> str: ...


N = TypeVar("N", bound=_Named)


def find_existing(candidates: Iterable[N], known_id: int | None, name: str) -> N | None:
    """The candidate with `known_id`, else the first one named `name`, else None.

    Names compare case-insensitively: Discord lowercases text channel names,
    and a category renamed "PANDA" is still the one Panda made. Callers pass
    only candidates of the right kind, so a stored ID that now names some
    other kind of object simply doesn't match.
    """
    candidates = list(candidates)
    if known_id is not None:
        for candidate in candidates:
            if candidate.id == known_id:
                return candidate
    wanted = name.casefold()
    for candidate in candidates:
        if candidate.name.casefold() == wanted:
            return candidate
    return None


def _in_category_first(
    channels: Iterable[discord.TextChannel], category: discord.CategoryChannel | None
) -> list[discord.TextChannel]:
    # A same-named channel inside the category is the likelier one to be Panda's.
    return sorted(
        channels,
        key=lambda c: 0 if category is not None and c.category_id == category.id else 1,
    )


def board_overwrites(
    guild: discord.Guild,
) -> dict[discord.Role | discord.Member, discord.PermissionOverwrite]:
    """Read-only for everyone; Panda alone can post. Shared by every Panda-only channel."""
    return {
        guild.default_role: discord.PermissionOverwrite(
            send_messages=False,
            add_reactions=False,
            create_public_threads=False,
            create_private_threads=False,
            send_messages_in_threads=False,
            view_channel=True,
            read_message_history=True,
        ),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            read_message_history=True,
        ),
    }


def admin_log_overwrites(
    guild: discord.Guild, admin_role: discord.Role | None
) -> dict[discord.Role | discord.Member, discord.PermissionOverwrite]:
    """Hidden from everyone; panda-admins can read it, and only Panda can post."""
    overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            read_message_history=True,
        ),
    }
    if admin_role is not None:
        overwrites[admin_role] = discord.PermissionOverwrite(
            view_channel=True, read_message_history=True, send_messages=False
        )
    return overwrites


def modmail_overwrites(
    guild: discord.Guild, admin_role: discord.Role | None
) -> dict[discord.Role | discord.Member, discord.PermissionOverwrite]:
    """Hidden from everyone; panda-admins can read, write and run commands in it."""
    overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {
        guild.default_role: discord.PermissionOverwrite(view_channel=False),
        guild.me: discord.PermissionOverwrite(
            view_channel=True,
            send_messages=True,
            embed_links=True,
            read_message_history=True,
        ),
    }
    if admin_role is not None:
        overwrites[admin_role] = discord.PermissionOverwrite(
            view_channel=True,
            read_message_history=True,
            send_messages=True,
            use_application_commands=True,
        )
    return overwrites


def opened_to_others(
    channel: Any, guild: Any, admin_role: discord.Role | None = None
) -> bool:
    """Whether people beyond panda-admin (and Panda) may see a private channel.

    @everyone's own view is not enough to check: a view overwrite on any other role
    (Gamer, which every member gets) or on a member opens it just as well.
    """
    if channel.permissions_for(guild.default_role).view_channel:
        return True
    me = getattr(guild, "me", None)
    allowed_ids = {guild.default_role.id}
    if me is not None:
        allowed_ids.add(me.id)
    if admin_role is not None:
        allowed_ids.add(admin_role.id)
    for target, overwrite in getattr(channel, "overwrites", {}).items():
        if target.id in allowed_ids:
            continue
        if overwrite.view_channel:
            return True
    return False


async def _private_channel(
    guild: discord.Guild,
    db: Database,
    category: discord.CategoryChannel | None,
    admin_role: discord.Role | None,
    *,
    key: str,
    name: str,
    overwrites_for: Callable[
        [discord.Guild, discord.Role | None],
        dict[discord.Role | discord.Member, discord.PermissionOverwrite],
    ],
) -> discord.TextChannel | None:
    """Find or create a panda-admins-only channel, and make sure a found one is private.

    A found channel is adopted by ID or name, so it could be one someone made
    public; its overwrites are re-applied when @everyone can see it or the
    panda-admin role has no overwrite on it.
    """
    found = find_existing(
        _in_category_first(guild.text_channels, category), stored_id(db, key), name
    )
    if found is None:
        if admin_role is None:
            log.warning(
                "setup: the %s role is not known; #%s is created hidden from @everyone"
                " only, with no role given access",
                ADMIN_ROLE_NAME,
                name,
            )
        return await _text_channel(
            guild,
            db,
            key=key,
            name=name,
            category=category,
            overwrites=overwrites_for(guild, admin_role),
        )
    public = opened_to_others(found, guild, admin_role)
    no_role = admin_role is not None and admin_role not in found.overwrites
    if public or no_role:
        if admin_role is None:
            log.warning(
                "setup: the %s role is not known; #%s is repaired as hidden from"
                " @everyone only, with no role given access",
                ADMIN_ROLE_NAME,
                name,
            )
        try:
            await found.edit(
                overwrites=overwrites_for(guild, admin_role), reason=_REASON
            )
        except discord.HTTPException as exc:
            log.error("setup: could not fix the permissions of #%s: %s", found.name, exc)
        else:
            log.warning(
                "setup: fixed #%s permissions (%s)",
                found.name,
                "was visible beyond panda-admin" if public else "panda-admin had no overwrite",
            )
    return found


@dataclass
class Server:
    """What setup found or made. A field is None when that step failed."""

    category: discord.CategoryChannel | None = None
    commands_channel: discord.TextChannel | None = None
    board_channel: discord.TextChannel | None = None
    valorant_channel: discord.TextChannel | None = None
    music_channel: discord.TextChannel | None = None
    admin_role: discord.Role | None = None
    admin_log_channel: discord.TextChannel | None = None
    modmail_channel: discord.TextChannel | None = None
    counting_channel: discord.TextChannel | None = None
    news_channel: discord.TextChannel | None = None
    stock_channel: discord.TextChannel | None = None
    stats_channel: discord.VoiceChannel | None = None
    event_sign_channel: discord.VoiceChannel | None = None
    # Never created: they are the server's own, found so welcomes can be posted
    # and the role given.
    general_channel: discord.TextChannel | None = None
    gamer_role: discord.Role | None = None


async def _category(guild: discord.Guild, db: Database) -> discord.CategoryChannel | None:
    found = find_existing(guild.categories, stored_id(db, CATEGORY_KEY), CATEGORY_NAME)
    if found is not None:
        return found
    try:
        created = await guild.create_category(CATEGORY_NAME, reason=_REASON)
    except discord.HTTPException as exc:
        log.error("setup: could not create the %s category: %s", CATEGORY_NAME, exc)
        return None
    log.info("setup: created the %s category (%d)", CATEGORY_NAME, created.id)
    return created


async def _can_post_in(guild: discord.Guild, channel: discord.TextChannel | None) -> None:
    """Give Panda back its own right to post in a read-only channel it found.

    Discord drops a member's channel overwrites when they leave, so a Panda that
    was removed and invited back finds its channels denying it Send Messages.
    """
    if channel is None or guild.me is None:
        return
    if channel.permissions_for(guild.me).send_messages:
        return
    try:
        await channel.set_permissions(
            guild.me, overwrite=board_overwrites(guild)[guild.me], reason=_REASON
        )
    except discord.HTTPException as exc:
        log.error("setup: Panda can't post in #%s and couldn't fix it: %s", channel.name, exc)
    else:
        log.warning("setup: gave Panda back its right to post in #%s", channel.name)


async def _text_channel(
    guild: discord.Guild,
    db: Database,
    *,
    key: str,
    name: str,
    category: discord.CategoryChannel | None,
    overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite]
    | None,
) -> discord.TextChannel | None:
    # A found channel is left wherever it is: if it sits outside the category,
    # someone moved it on purpose.
    found = find_existing(
        _in_category_first(guild.text_channels, category), stored_id(db, key), name
    )
    if found is not None:
        return found
    try:
        if overwrites is None:
            # No overwrites given makes Discord sync the channel to its category.
            created = await guild.create_text_channel(
                name, category=category, reason=_REASON
            )
        else:
            created = await guild.create_text_channel(
                name, category=category, overwrites=overwrites, reason=_REASON
            )
    except discord.HTTPException as exc:
        log.error("setup: could not create #%s: %s", name, exc)
        return None
    log.info("setup: created #%s (%d)", name, created.id)
    return created


async def _admin_role(guild: discord.Guild, db: Database) -> discord.Role | None:
    # Never edited once it exists: it sits above Panda's own role on purpose,
    # so only Admin and the owner can assign it.
    found = find_existing(guild.roles, stored_id(db, ADMIN_ROLE_KEY), ADMIN_ROLE_NAME)
    if found is not None:
        return found
    try:
        created = await guild.create_role(
            name=ADMIN_ROLE_NAME,
            permissions=discord.Permissions.none(),
            mentionable=False,
            hoist=False,
            reason=_REASON,
        )
    except discord.HTTPException as exc:
        log.error("setup: could not create the %s role: %s", ADMIN_ROLE_NAME, exc)
        return None
    log.info("setup: created the %s role (%d)", ADMIN_ROLE_NAME, created.id)
    return created


def human_count(guild: discord.Guild) -> int:
    """How many people are in `guild`; bots don't count."""
    return sum(1 for member in guild.members if not member.bot)


def stats_channel_name(count: int) -> str:
    return f"{STATS_NAME_PREFIX} {count}"


def stats_overwrites(
    guild: discord.Guild,
) -> dict[discord.Role | discord.Member, discord.PermissionOverwrite]:
    """Visible to everyone, joinable and chattable by nobody; Panda can rename it.

    Panda needs Connect for that: Discord refuses to edit a voice channel (Missing
    Access) without it. `VoiceManager` keeps Panda from joining these channels.
    """
    return {
        guild.default_role: discord.PermissionOverwrite(
            view_channel=True, connect=False, send_messages=False
        ),
        guild.me: discord.PermissionOverwrite(
            view_channel=True, manage_channels=True, connect=True
        ),
    }


async def _let_panda_rename(guild: discord.Guild, channel: discord.VoiceChannel) -> None:
    """Give Panda Connect on a channel made before `stats_overwrites` included it."""
    mine = channel.overwrites_for(guild.me)
    if mine.connect:
        return
    mine.update(connect=True)
    try:
        await channel.set_permissions(guild.me, overwrite=mine, reason=_REASON)
    except discord.HTTPException as exc:
        log.error(
            "setup: Panda can't rename %r until an admin gives it Connect there: %s",
            channel.name, exc,
        )
    else:
        log.info("setup: gave Panda Connect on %r, so that it can rename it", channel.name)


async def _stats_channel(guild: discord.Guild, db: Database) -> discord.VoiceChannel | None:
    known_id = stored_id(db, STATS_CHANNEL_KEY)
    channels = list(guild.voice_channels)
    # Not find_existing's name fallback: the name holds the current count, so
    # the fallback is any channel that starts with the fixed prefix.
    prefix = STATS_NAME_PREFIX.casefold()
    found = next((c for c in channels if known_id is not None and c.id == known_id), None)
    if found is None:
        found = next((c for c in channels if c.name.casefold().startswith(prefix)), None)
    if found is not None:
        await _let_panda_rename(guild, found)
        return found
    try:
        # No category and position 0: the very top of the channel list.
        created = await guild.create_voice_channel(
            stats_channel_name(human_count(guild)),
            position=0,
            overwrites=stats_overwrites(guild),
            reason=_REASON,
        )
    except discord.HTTPException as exc:
        log.error("setup: could not create the %s channel: %s", STATS_NAME_PREFIX, exc)
        return None
    log.info("setup: created the %s channel (%d)", STATS_NAME_PREFIX, created.id)
    return created


async def _event_sign_channel(
    guild: discord.Guild, db: Database, stats: discord.VoiceChannel | None
) -> discord.VoiceChannel | None:
    known_id = stored_id(db, EVENT_SIGN_CHANNEL_KEY)
    channels = list(guild.voice_channels)
    found = next((c for c in channels if known_id is not None and c.id == known_id), None)
    if found is None:
        # Only outside a category: someone's own "\U0001f4c5 game night" room is not the sign.
        found = next(
            (c for c in channels if c.category_id is None and c.name.startswith(SIGN_PREFIX)),
            None,
        )
    if found is not None:
        await _let_panda_rename(guild, found)
        return found
    # Channels sharing a position sort by ID, so the stats channel's own position
    # puts this newer one after it.
    under = stats if stats is not None and stats.category_id is None else None
    position = under.position if under is not None else 0
    # Unless another channel on that position is newer than the stats channel
    # too; then only a move gets the sign directly under it.
    crowded = under is not None and any(
        c.category_id is None and c.position == position and c.id > under.id
        for c in [*channels, *guild.stage_channels]
    )
    try:
        created = await guild.create_voice_channel(
            sign_text(public_events(guild, db), time.time()),
            position=position,
            overwrites=stats_overwrites(guild),
            reason=_REASON,
        )
    except discord.HTTPException as exc:
        log.error("setup: could not create the event sign channel: %s", exc)
        return None
    log.info("setup: created the event sign channel (%d)", created.id)
    if crowded:
        try:
            await created.move(after=under, reason=_REASON)
        # ValueError: discord.py no longer finds the stats channel in its cache.
        except (discord.HTTPException, ValueError) as exc:
            log.error("setup: could not place the event sign under the member count: %s", exc)
    return created


def _remember(db: Database, key: str, obj: _Named | None) -> None:
    if obj is not None:
        db.set_setting(key, str(obj.id))


async def ensure_blackjack_channel(
    guild: discord.Guild, db: Database
) -> discord.TextChannel | None:
    """Find or create #blackjack in the Panda category, and store its ID.

    Apart from `ensure_server` because a dev session must never create or touch it.
    None without the category, or if Discord refuses.
    """
    if guild.unavailable:
        return None
    category = find_existing(guild.categories, stored_id(db, CATEGORY_KEY), CATEGORY_NAME)
    if category is None:
        log.error("setup: no %s category, so #%s is left out", CATEGORY_NAME, BLACKJACK_CHANNEL_NAME)
        return None
    channel = await _text_channel(
        guild,
        db,
        key=BLACKJACK_CHANNEL_KEY,
        name=BLACKJACK_CHANNEL_NAME,
        category=category,
        overwrites=board_overwrites(guild),
    )
    _remember(db, BLACKJACK_CHANNEL_KEY, channel)
    await _can_post_in(guild, channel)
    return channel


async def ensure_server(guild: discord.Guild, db: Database) -> Server:
    """Find or create every object Panda needs in `guild`, and store their IDs.

    Does nothing for an unavailable guild: during a Discord outage that is an
    empty placeholder, and setup would create duplicates of everything.
    """
    server = Server()
    if guild.unavailable:
        log.error("setup: guild %d is unavailable; skipping setup", guild.id)
        return server

    server.category = await _category(guild, db)
    _remember(db, CATEGORY_KEY, server.category)

    server.commands_channel = await _text_channel(
        guild,
        db,
        key=COMMANDS_CHANNEL_KEY,
        name=COMMANDS_CHANNEL_NAME,
        category=server.category,
        overwrites=None,
    )
    _remember(db, COMMANDS_CHANNEL_KEY, server.commands_channel)

    server.board_channel = await _text_channel(
        guild,
        db,
        key=BOARD_CHANNEL_KEY,
        name=BOARD_CHANNEL_NAME,
        category=server.category,
        overwrites=board_overwrites(guild),
    )
    _remember(db, BOARD_CHANNEL_KEY, server.board_channel)
    await _can_post_in(guild, server.board_channel)

    # Created even without an API key, so the channel is there when the key arrives.
    server.valorant_channel = await _text_channel(
        guild,
        db,
        key=VALORANT_CHANNEL_KEY,
        name=VALORANT_CHANNEL_NAME,
        category=server.category,
        overwrites=board_overwrites(guild),
    )
    _remember(db, VALORANT_CHANNEL_KEY, server.valorant_channel)
    await _can_post_in(guild, server.valorant_channel)

    # No overwrites, so it syncs to the category and people can chat there like in #panda.
    server.music_channel = await _text_channel(
        guild,
        db,
        key=MUSIC_CHANNEL_KEY,
        name=MUSIC_CHANNEL_NAME,
        category=server.category,
        overwrites=None,
    )
    _remember(db, MUSIC_CHANNEL_KEY, server.music_channel)

    server.stock_channel = await _text_channel(
        guild,
        db,
        key=STOCK_CHANNEL_KEY,
        name=STOCK_CHANNEL_NAME,
        category=server.category,
        overwrites=board_overwrites(guild),
    )
    _remember(db, STOCK_CHANNEL_KEY, server.stock_channel)
    await _can_post_in(guild, server.stock_channel)

    server.admin_role = await _admin_role(guild, db)
    _remember(db, ADMIN_ROLE_KEY, server.admin_role)

    # After the role: its overwrites name it.
    server.admin_log_channel = await _private_channel(
        guild,
        db,
        server.category,
        server.admin_role,
        key=ADMIN_LOG_CHANNEL_KEY,
        name=ADMIN_LOG_CHANNEL_NAME,
        overwrites_for=admin_log_overwrites,
    )
    _remember(db, ADMIN_LOG_CHANNEL_KEY, server.admin_log_channel)

    server.modmail_channel = await _private_channel(
        guild,
        db,
        server.category,
        server.admin_role,
        key=MODMAIL_CHANNEL_KEY,
        name=MODMAIL_CHANNEL_NAME,
        overwrites_for=modmail_overwrites,
    )
    _remember(db, MODMAIL_CHANNEL_KEY, server.modmail_channel)

    server.stats_channel = await _stats_channel(guild, db)
    _remember(db, STATS_CHANNEL_KEY, server.stats_channel)

    # After the stats channel: it goes directly under it.
    server.event_sign_channel = await _event_sign_channel(guild, db, server.stats_channel)
    _remember(db, EVENT_SIGN_CHANNEL_KEY, server.event_sign_channel)

    # No overwrites, so it syncs to the category: everyone can count there.
    server.counting_channel = await _text_channel(
        guild,
        db,
        key=COUNTING_CHANNEL_KEY,
        name=COUNTING_CHANNEL_NAME,
        category=server.category,
        overwrites=None,
    )
    _remember(db, COUNTING_CHANNEL_KEY, server.counting_channel)

    # No overwrites: it syncs to the category, so everyone can read and chat.
    server.news_channel = await _text_channel(
        guild,
        db,
        key=NEWS_CHANNEL_KEY,
        name=NEWS_CHANNEL_NAME,
        category=server.category,
        overwrites=None,
    )
    _remember(db, NEWS_CHANNEL_KEY, server.news_channel)

    server.general_channel = find_existing(
        guild.text_channels, stored_id(db, GENERAL_CHANNEL_KEY), GENERAL_CHANNEL_NAME
    )
    if server.general_channel is None:
        log.error("setup: no #%s channel found; welcome and leave lines are off", GENERAL_CHANNEL_NAME)
    _remember(db, GENERAL_CHANNEL_KEY, server.general_channel)

    server.gamer_role = find_existing(
        guild.roles, stored_id(db, GAMER_ROLE_KEY), GAMER_ROLE_NAME
    )
    if server.gamer_role is None:
        log.error("setup: no %s role found; new members will not get it", GAMER_ROLE_NAME)
    _remember(db, GAMER_ROLE_KEY, server.gamer_role)

    return server
