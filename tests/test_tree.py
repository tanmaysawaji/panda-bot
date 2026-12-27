"""The real command tree: qualified names, cog binding, autocomplete wiring and gates.

Every other command test calls `cog.command.callback(cog, ...)` directly. These
load every extension into a real bot (never connected), copy the global tree to
the guild and drive `tree._call` with interaction payloads, the way Discord does.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import main
from panda.checks import ADMIN_ROLE_KEY, COMMANDS_CHANNEL_KEY, MODMAIL_CHANNEL_KEY, MUSIC_CHANNEL_KEY, NOT_ADMIN
from panda.config import Config
from panda.main import EXTENSIONS, Panda

from .interaction_fakes import FakeInteraction, FakeRole, FakeUser

GUILD = 1234
CHANNEL = 500
MUSIC_CHANNEL = 600
MODMAIL_CHANNEL = 700
ADMIN_ROLE = 77
ADMIN = FakeUser(id=9, roles=[FakeRole(ADMIN_ROLE)])
MEMBER = FakeUser(id=5)


@pytest.fixture
async def bot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Panda]:
    async def idle(*_: Any) -> None:
        return None

    monkeypatch.setattr(main, "backfill_loop", idle)
    (tmp_path / "sounds").mkdir()
    panda = Panda(Config(token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path))
    panda._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    for ext in EXTENSIONS:
        await panda.load_extension(ext)
    panda.tree.copy_global_to(guild=discord.Object(GUILD))
    panda.db.set_setting(COMMANDS_CHANNEL_KEY, str(CHANNEL))
    panda.db.set_setting(MUSIC_CHANNEL_KEY, str(MUSIC_CHANNEL))
    panda.db.set_setting(ADMIN_ROLE_KEY, str(ADMIN_ROLE))
    yield panda
    await panda.quotes.close()
    await panda.birthdays.close()
    await panda.reminders.close()
    await panda.bamboo.close()
    await panda.games.close()
    await panda.events.close()
    panda.db.close()


def _option(
    value: Any, name: str, focused: str | None, user_options: frozenset[str] = frozenset()
) -> dict[str, Any]:
    kind = 6 if name in user_options else 3 if isinstance(value, str) else 4
    option: dict[str, Any] = {"name": name, "type": kind, "value": value}
    if name == focused:
        option["focused"] = True
    return option


async def drive(
    bot: Panda,
    qualified: str,
    options: dict[str, Any] | None = None,
    *,
    user: FakeUser = MEMBER,
    channel: int = CHANNEL,
    focused: str | None = None,
    guild: Any = None,
    user_options: frozenset[str] = frozenset(),
    resolved: dict[str, Any] | None = None,
) -> FakeInteraction:
    """Run `/group sub key:value ...` through the tree; `focused` makes it an autocomplete."""
    group, sub = qualified.split(" ")
    interaction = FakeInteraction(
        bot,
        user=user,
        channel_id=channel,
        type=discord.InteractionType.autocomplete
        if focused
        else discord.InteractionType.application_command,
    )
    interaction.data = {  # type: ignore[attr-defined]
        "name": group,
        "type": 1,
        "guild_id": str(GUILD),
        "options": [
            {
                "name": sub,
                "type": 1,
                "options": [
                    _option(v, k, focused, user_options) for k, v in (options or {}).items()
                ],
            }
        ],
    }
    if resolved is not None:
        interaction.data["resolved"] = resolved  # type: ignore[index]
    interaction.guild_id = GUILD  # type: ignore[attr-defined]
    interaction.guild = guild  # type: ignore[attr-defined]
    interaction.command_failed = False  # type: ignore[attr-defined]
    interaction._state = bot._connection  # type: ignore[attr-defined]
    await asyncio.wait_for(bot.tree._call(interaction), 5)  # type: ignore[arg-type]
    return interaction


def _choices(interaction: FakeInteraction) -> list[tuple[str, str]]:
    assert interaction.response.choices is not None
    return [(c.name, c.value) for c in interaction.response.choices]


def _sound(bot: Panda, name: str, added_by: int, *, board: str | None = None) -> int:
    sound_id = bot.db.add_sound(name=name, emoji="🐸", duration_ms=1000, added_by=added_by)
    if board:
        bot.db.activate(sound_id, board)
    return sound_id


async def test_every_subcommand_is_bound_to_its_cog(bot: Panda) -> None:
    seen = 0
    for group in bot.tree.get_commands(guild=discord.Object(GUILD)):
        assert isinstance(group, discord.app_commands.Group)
        for command in group.walk_commands():
            assert isinstance(command, discord.app_commands.Command)
            assert isinstance(command.binding, discord.ext.commands.Cog), command.qualified_name
            seen += 1
    assert seen == 47


async def test_an_admin_subcommand_runs_for_an_admin(bot: Panda) -> None:
    _sound(bot, "frog", 5)
    interaction = await drive(bot, "soundboard-admin list", user=ADMIN)
    [sent] = interaction.response.sent
    assert sent.ephemeral
    assert "frog" in str(sent.kwargs["embed"].to_dict())


async def test_an_admin_subcommand_refuses_a_non_admin(bot: Panda) -> None:
    _sound(bot, "frog", 5)
    interaction = await drive(bot, "soundboard-admin list")
    assert [(s.content, s.ephemeral) for s in interaction.response.sent] == [(NOT_ADMIN, True)]
    assert NOT_ADMIN == "Only panda-admins can do that."


async def test_rename_autocomplete_shows_a_member_only_their_own_sounds(bot: Panda) -> None:
    mine = _sound(bot, "frog", MEMBER.id)
    _sound(bot, "froggy", 99)
    interaction = await drive(bot, "soundboard rename", {"sound": "fr"}, focused="sound")
    assert _choices(interaction) == [("🐸 frog", str(mine))]


async def test_rename_autocomplete_shows_an_admin_every_sound(bot: Panda) -> None:
    mine = _sound(bot, "frog", MEMBER.id)
    theirs = _sound(bot, "froggy", 99)
    interaction = await drive(
        bot, "soundboard rename", {"sound": "fr"}, user=ADMIN, focused="sound"
    )
    assert {value for _, value in _choices(interaction)} == {str(mine), str(theirs)}


async def test_deactivate_autocomplete_lists_only_sounds_on_the_board(bot: Panda) -> None:
    on = _sound(bot, "frog", 5, board="memes")
    _sound(bot, "froggy", 5)
    interaction = await drive(
        bot, "soundboard-admin deactivate", {"sound": "fr"}, user=ADMIN, focused="sound"
    )
    assert [value for _, value in _choices(interaction)] == [str(on)]


async def test_activate_autocomplete_lists_only_sounds_off_the_board(bot: Panda) -> None:
    _sound(bot, "frog", 5, board="memes")
    off = _sound(bot, "froggy", 5)
    interaction = await drive(
        bot, "soundboard-admin activate", {"sound": "fr"}, user=ADMIN, focused="sound"
    )
    assert [value for _, value in _choices(interaction)] == [str(off)]


async def test_autocomplete_in_the_wrong_channel_offers_nothing(bot: Panda) -> None:
    _sound(bot, "frog", MEMBER.id)
    interaction = await drive(
        bot, "soundboard rename", {"sound": "fr"}, channel=1, focused="sound"
    )
    assert not interaction.response.choices


async def test_the_panda_channel_gate_refuses_other_channels(bot: Panda) -> None:
    interaction = await drive(bot, "random flip", channel=1)
    [sent] = interaction.response.sent
    assert sent.ephemeral
    assert f"<#{CHANNEL}>" in (sent.content or "")


async def test_music_queue_runs_in_the_music_channel(bot: Panda) -> None:
    interaction = await drive(bot, "music queue", channel=MUSIC_CHANNEL)
    [sent] = interaction.response.sent
    assert sent.content == "Nothing is playing."


async def test_music_elsewhere_points_to_the_music_channel(bot: Panda) -> None:
    for channel in (CHANNEL, 1):
        interaction = await drive(bot, "music queue", channel=channel)
        [sent] = interaction.response.sent
        assert (sent.content, sent.ephemeral) == (
            f"Music commands only work in <#{MUSIC_CHANNEL}>.",
            True,
        )


async def test_other_commands_in_the_music_channel_point_to_panda(bot: Panda) -> None:
    interaction = await drive(bot, "random flip", channel=MUSIC_CHANNEL)
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (f"Panda commands only work in <#{CHANNEL}>.", True)


async def test_the_new_music_commands_run_through_the_tree(bot: Panda) -> None:
    from panda.music import Track

    for name, options, text in [
        ("music pause", None, "Nothing is playing."),
        ("music resume", None, "The music isn't paused."),
        ("music remove", {"number": 2}, "Nothing is playing."),
    ]:
        interaction = await drive(bot, name, options, channel=MUSIC_CHANNEL)
        [sent] = interaction.response.sent
        assert (sent.content, sent.ephemeral) == (text, True)
        elsewhere = await drive(bot, name, options, channel=CHANNEL)
        assert elsewhere.response.sent[0].content.startswith("Music commands only work in")

    class Offline:
        async def stream(self, video_id: str) -> Any:
            await asyncio.Event().wait()

    bot.voice.resolver = Offline()  # type: ignore[assignment]
    bot.voice._queue.add([Track("a", "One", 60, 1), Track("b", "Two *x*", 60, 1)])
    try:
        interaction = await drive(bot, "music pause", channel=MUSIC_CHANNEL)
        assert [(m.content, m.ephemeral) for m in interaction.response.sent] == [
            ("<@5> paused the music.", False)
        ]
        interaction = await drive(bot, "music remove", {"number": 1}, channel=MUSIC_CHANNEL)
        assert [(m.content, m.ephemeral) for m in interaction.response.sent] == [
            ("<@5> removed Two \\*x\\* from the queue.", False)
        ]
        interaction = await drive(bot, "music remove", {"number": 1}, channel=MUSIC_CHANNEL)
        assert [(m.content, m.ephemeral) for m in interaction.response.sent] == [
            ("There's no song 1 in the queue.", True)
        ]
        interaction = await drive(bot, "music queue", channel=MUSIC_CHANNEL)
        assert interaction.response.sent[0].content.startswith("Paused: One (1:00 left)")
        interaction = await drive(bot, "music resume", channel=MUSIC_CHANNEL)
        assert interaction.response.sent[0].content == "<@5> resumed the music."
    finally:
        bot.voice._music_reset()


async def test_music_autocomplete_elsewhere_offers_nothing(bot: Panda) -> None:
    interaction = await drive(bot, "music play", {"query": "x"}, channel=CHANNEL, focused="query")
    assert interaction.response.choices == []


async def test_music_fails_closed_without_a_music_channel(bot: Panda) -> None:
    bot.db._conn.execute("DELETE FROM settings WHERE key = ?", (MUSIC_CHANNEL_KEY,))
    interaction = await drive(bot, "music queue", channel=MUSIC_CHANNEL)
    [sent] = interaction.response.sent
    assert sent.content == "Panda is still setting up. Try again in a moment."


async def test_random_flip_runs(bot: Panda) -> None:
    interaction = await drive(bot, "random flip")
    [sent] = interaction.response.sent
    assert sent.content


async def test_random_roll_runs(bot: Panda) -> None:
    interaction = await drive(bot, "random roll", {"dice": "2d6"})
    [sent] = interaction.response.sent
    assert sent.content and "2d6" in sent.content


async def test_pick_one_chooses_from_the_options(bot: Panda) -> None:
    interaction = await drive(bot, "pick one", {"options": "red, blue"})
    [sent] = interaction.response.sent
    assert sent.content and ("red" in sent.content or "blue" in sent.content)


async def test_quote_random_with_no_quotes(bot: Panda) -> None:
    from panda.commands.quotes import NO_QUOTES

    interaction = await drive(bot, "quote random")
    assert [(s.content, s.ephemeral) for s in interaction.response.sent] == [(NO_QUOTES, True)]


async def test_panda_help_lists_the_groups(bot: Panda) -> None:
    def names(interaction: FakeInteraction) -> list[str]:
        [sent] = interaction.response.sent
        return [f.name for f in sent.kwargs["embed"].fields]

    groups = ["/bamboo", "/birthday", "/entrance", "/games", "/music", "/panda", "/pick", "/quote", "/random", "/remind", "/soundboard"]
    assert names(await drive(bot, "panda help")) == [*groups, "/valorant"]
    assert names(await drive(bot, "panda help", user=ADMIN)) == [
        "/bamboo", "/bamboo-admin", "/birthday", "/entrance", "/games", "/modmail", *groups[4:],
        "/soundboard-admin", "/valorant",
    ]


async def test_panda_help_shows_one_group(bot: Panda) -> None:
    interaction = await drive(bot, "panda help", {"group": "pick"})
    [sent] = interaction.response.sent
    embed = sent.kwargs["embed"]
    assert embed.title == "/pick"
    assert [f.name for f in embed.fields] == ["/pick one <options>", "/pick teams [count]"]


async def test_panda_help_group_autocomplete(bot: Panda) -> None:
    member = await drive(bot, "panda help", {"group": "sound"}, focused="group")
    assert _choices(member) == [("soundboard", "soundboard")]
    admin = await drive(bot, "panda help", {"group": "sound"}, focused="group", user=ADMIN)
    assert _choices(admin) == [
        ("soundboard", "soundboard"), ("soundboard-admin", "soundboard-admin"),
    ]


async def test_panda_leave_answers_through_the_tree(bot: Panda) -> None:
    interaction = await drive(bot, "panda leave")
    assert interaction.response.is_done()


async def test_the_modmail_group_serializes_with_administrator_default_permissions(
    bot: Panda,
) -> None:
    group = next(c for c in bot.tree.get_commands() if c.name == "modmail")
    payload = group.to_dict(bot.tree)
    assert payload["default_member_permissions"] == discord.Permissions(administrator=True).value
    assert [o["name"] for o in payload["options"]] == ["reply"]
    assert group.extras == {"admin": True}


async def test_modmail_in_the_wrong_channel_points_to_modmail(bot: Panda) -> None:
    bot.db.set_setting(MODMAIL_CHANNEL_KEY, str(MODMAIL_CHANNEL))
    for channel in (CHANNEL, MUSIC_CHANNEL, 1):
        interaction = await drive(
            bot, "modmail reply", {"member": "5", "message": "hi"}, user=ADMIN, channel=channel
        )
        [sent] = interaction.response.sent
        assert (sent.content, sent.ephemeral) == (
            f"Modmail commands only work in <#{MODMAIL_CHANNEL}>.",
            True,
        )


async def test_modmail_refuses_a_non_admin_in_the_modmail_channel(bot: Panda) -> None:
    bot.db.set_setting(MODMAIL_CHANNEL_KEY, str(MODMAIL_CHANNEL))
    interaction = await drive(
        bot, "modmail reply", {"member": "5", "message": "hi"}, channel=MODMAIL_CHANNEL
    )
    assert [(s.content, s.ephemeral) for s in interaction.response.sent] == [(NOT_ADMIN, True)]


async def test_other_commands_in_the_modmail_channel_point_to_panda(bot: Panda) -> None:
    bot.db.set_setting(MODMAIL_CHANNEL_KEY, str(MODMAIL_CHANNEL))
    interaction = await drive(bot, "random flip", channel=MODMAIL_CHANNEL)
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (f"Panda commands only work in <#{CHANNEL}>.", True)


async def test_modmail_autocomplete_elsewhere_offers_nothing(bot: Panda) -> None:
    bot.db.set_setting(MODMAIL_CHANNEL_KEY, str(MODMAIL_CHANNEL))
    interaction = await drive(
        bot, "modmail reply", {"message": "x"}, user=ADMIN, channel=CHANNEL, focused="message"
    )
    assert interaction.response.choices == []


async def test_modmail_fails_closed_without_a_modmail_channel(bot: Panda) -> None:
    interaction = await drive(
        bot, "modmail reply", {"member": "5", "message": "hi"}, user=ADMIN, channel=CHANNEL
    )
    [sent] = interaction.response.sent
    assert sent.content == "Panda is still setting up. Try again in a moment."


class _Guild:
    def __init__(self, names: dict[int, str]) -> None:
        self.names = names

    def get_member(self, user_id: int) -> Any:
        name = self.names.get(user_id)
        return SimpleNamespace(id=user_id, display_name=name) if name else None


async def test_birthday_set_through_the_tree_with_integer_payloads(bot: Panda) -> None:
    sent = lambda i: [(s.content, s.ephemeral) for s in i.response.sent]  # noqa: E731
    assert sent(await drive(bot, "birthday set", {"month": 3, "day": 9})) == [
        ("Your birthday is set to March 9.", True)
    ]
    assert bot.db.get_birthday(5) == (3, 9)
    assert sent(await drive(bot, "birthday set", {"month": 4, "day": 31})) == [
        ("That date doesn't exist.", True)
    ]
    assert bot.db.get_birthday(5) == (3, 9)
    assert sent(await drive(bot, "birthday set", {"month": 2, "day": 29})) == [
        ("Your birthday is set to February 29.", True)
    ]
    assert bot.db.get_birthday(5) == (2, 29)


async def test_birthday_upcoming_through_the_tree(bot: Panda) -> None:
    bot.db.set_birthday(5, 12, 24, 0)
    bot.db.set_birthday(6, 12, 30, 0)
    interaction = await drive(bot, "birthday upcoming", guild=_Guild({5: "Ann", 6: "Bob"}))
    assert [(s.content, s.ephemeral) for s in interaction.response.sent] == [
        ("**Ann**: December 24 (today)\n**Bob**: December 30", True)
    ]


async def test_remind_me_and_cancel_through_the_tree(bot: Panda) -> None:
    sent = lambda i: [(s.content, s.ephemeral) for s in i.response.sent]  # noqa: E731
    woken: list[bool] = []
    bot.reminders.wake = lambda: woken.append(True)  # type: ignore[method-assign]
    # The fake interaction is created at 2026-12-24 20:00 UTC.
    created = int(datetime(2026, 12, 24, 20, tzinfo=timezone.utc).timestamp())
    due = created + 7200
    assert sent(await drive(bot, "remind me", {"when": "in 2h", "what": "stretch"})) == [
        (f"Got it. I'll remind you <t:{due}:F> (<t:{due}:R>).", True)
    ]
    assert [(r.due_at, r.text) for r in bot.db.list_reminders(5)] == [(due, "stretch")]
    assert sent(await drive(bot, "remind me", {"when": "soonish", "what": "x"})) == [
        ('I couldn\'t read that time. Try "in 2h", "7pm", "tomorrow 7pm" or "dec 31 9pm".', True)
    ]
    assert len(bot.db.list_reminders(5)) == 1
    listed = sent(await drive(bot, "remind list"))
    assert listed == [(f"**1.** <t:{due}:F>: stretch", True)]
    assert sent(await drive(bot, "remind cancel", {"number": 2})) == [
        ("You don't have a reminder 2.", True)
    ]
    assert sent(await drive(bot, "remind cancel", {"number": 1})) == [
        ("Cancelled reminder 1: stretch", True)
    ]
    assert bot.db.list_reminders(5) == []
    assert sent(await drive(bot, "remind list")) == [("You have no reminders.", True)]
    assert woken == [True, True]


class _Member:
    def __init__(self, user_id: int, name: str) -> None:
        self.id = user_id
        self.display_name = name


class _LevelGuild:
    def __init__(self, names: dict[int, str]) -> None:
        self.id = GUILD
        self.names = names
        self._members = {i: _Member(i, n) for i, n in names.items()}

    def get_member(self, user_id: int) -> Any:
        return self._members.get(user_id)

    def get_role(self, role_id: int) -> None:
        return None


def _resolved_user(user_id: int, name: str) -> dict[str, Any]:
    return {
        "users": {str(user_id): {"id": str(user_id), "username": name, "discriminator": "0",
                                  "global_name": name, "avatar": None}},
        "members": {str(user_id): {"roles": [], "joined_at": "2026-01-01T00:00:00+00:00",
                                    "deaf": False, "mute": False, "flags": 0}},
    }


async def test_bamboo_balance_without_a_member_is_about_the_caller(bot: Panda) -> None:
    bot.db.bamboo_add(5, 12_345, "test", 0)
    # Live numbers, whatever the last rank run stored.
    bot.db.set_bamboo_rank(5, "Regular", 99)
    caller = FakeUser(id=5)
    caller.display_name = "Ann"  # type: ignore[attr-defined]
    interaction = await drive(bot, "bamboo balance", user=caller)
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (
        "**Ann**\nBamboo: 12,345 \N{TANABATA TREE}\nStocks: 0 \N{TANABATA TREE}\n"
        "Together: 12,345 \N{TANABATA TREE}\n"
        "Rank: Regular. Next: **Hustler** at 35,000 \N{TANABATA TREE}.",
        True,
    )


async def test_bamboo_balance_with_nothing_has_no_rank(bot: Panda) -> None:
    caller = FakeUser(id=5)
    caller.display_name = "Ann"  # type: ignore[attr-defined]
    interaction = await drive(bot, "bamboo balance", user=caller)
    [sent] = interaction.response.sent
    assert sent.content == (
        "**Ann**\nBamboo: 0 \N{TANABATA TREE}\nStocks: 0 \N{TANABATA TREE}\n"
        "Together: 0 \N{TANABATA TREE}\n"
        "Rank: no rank yet. Next: **Rookie** at 1,500 \N{TANABATA TREE}."
    )


async def test_bamboo_balance_with_a_resolved_member(bot: Panda) -> None:
    bot.db.bamboo_add(6, 600_000, "test", 0)
    bot.db.set_bamboo_rank(6, "Immortal", 590_000)
    interaction = await drive(
        bot,
        "bamboo balance",
        {"member": "6"},
        user_options=frozenset({"member"}),
        resolved=_resolved_user(6, "Bob"),
        guild=_LevelGuild({5: "Ann", 6: "Bob"}),
    )
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (
        "**Bob**: 590,000 \N{TANABATA TREE} \u00b7 Immortal, as of 8pm.",
        False,
    )


async def test_bamboo_top_through_the_tree(bot: Panda) -> None:
    bot.db.bamboo_add(5, 2_000, "test", 0)
    bot.db.bamboo_add(6, 70_000, "test", 0)
    bot.db.set_bamboo_rank(5, "Rookie", 2_000)
    bot.db.set_bamboo_rank(6, "Veteran", 70_000)
    interaction = await drive(bot, "bamboo top", guild=_LevelGuild({5: "Ann", 6: "Bob"}))
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (
        "**1.** Bob: 70,000 \N{TANABATA TREE} (Veteran)\n**2.** Ann: 2,000 \N{TANABATA TREE} (Rookie)\n-# As of 8pm.",
        False,
    )


async def test_bamboo_commands_use_the_default_panda_channel(bot: Panda) -> None:
    interaction = await drive(bot, "bamboo top", channel=MUSIC_CHANNEL)
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (f"Panda commands only work in <#{CHANNEL}>.", True)


async def test_level_is_gone(bot: Panda) -> None:
    assert all(c.name != "level" for c in bot.tree.get_commands())
    assert all(c.name != "level" for c in bot.tree.get_commands(guild=discord.Object(GUILD)))


async def _grant(bot: Panda, amount: int, *, user: FakeUser = ADMIN) -> FakeInteraction:
    return await drive(
        bot,
        "bamboo-admin grant",
        {"member": "6", "amount": amount},
        user=user,
        user_options=frozenset({"member"}),
        resolved=_resolved_user(6, "Bob"),
        guild=_LevelGuild({5: "Ann", 6: "Bob"}),
    )


async def test_bamboo_grant_gives_takes_and_never_goes_below_zero(bot: Panda) -> None:
    [sent] = (await _grant(bot, 1_000)).response.sent
    assert (sent.content, sent.ephemeral) == (
        "Gave Bob 1,000 \N{TANABATA TREE}. They have 1,000 \N{TANABATA TREE} now.", True
    )
    [sent] = (await _grant(bot, -400)).response.sent
    assert (sent.content, sent.ephemeral) == (
        "Took 400 \N{TANABATA TREE} from Bob. They have 600 \N{TANABATA TREE} now.", True
    )
    [sent] = (await _grant(bot, -601)).response.sent
    assert (sent.content, sent.ephemeral) == ("Bob doesn't have that much bamboo to take.", True)
    assert bot.db.bamboo_balance(6) == 600
    rows = bot.db._conn.execute("SELECT delta, reason FROM bamboo_ledger ORDER BY id").fetchall()
    assert [(r["delta"], r["reason"]) for r in rows] == [
        (1_000, "admin grant by 9"), (-400, "admin grant by 9"),
    ]


async def test_bamboo_grant_is_refused_to_a_non_admin_and_changes_nothing(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    logged = _watch_admin_log(bot, monkeypatch)
    [sent] = (await _grant(bot, 1_000, user=MEMBER)).response.sent
    assert (sent.content, sent.ephemeral) == (NOT_ADMIN, True)
    assert bot.db.bamboo_balance(6) == 0
    assert logged == []


def _watch_admin_log(bot: Panda, monkeypatch: pytest.MonkeyPatch, fail: bool = False) -> list[Any]:
    logged: list[Any] = []

    async def record(admin: Any, member: Any, delta: int, balance: int) -> None:
        logged.append((admin.id, member.id, delta, balance))
        if fail:
            raise RuntimeError("log down")

    monkeypatch.setattr(bot.adminlog, "bamboo_granted", record)
    return logged


async def test_every_successful_grant_is_logged_and_a_refusal_is_not(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    logged = _watch_admin_log(bot, monkeypatch)
    await _grant(bot, 1_000)
    await _grant(bot, -400)
    await _grant(bot, -601)
    await _grant(bot, 0)
    assert logged == [(9, 6, 1_000, 1_000), (9, 6, -400, 600)]


async def test_a_failing_log_does_not_break_the_grant_or_its_reply(
    bot: Panda, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    logged = _watch_admin_log(bot, monkeypatch, fail=True)
    [sent] = (await _grant(bot, 1_000)).response.sent
    assert sent.content == "Gave Bob 1,000 \N{TANABATA TREE}. They have 1,000 \N{TANABATA TREE} now."
    assert bot.db.bamboo_balance(6) == 1_000
    assert logged == [(9, 6, 1_000, 1_000)]
    assert "could not log a bamboo grant" in caplog.text


async def test_bamboo_grant_to_a_bot_is_refused(bot: Panda) -> None:
    resolved = _resolved_user(6, "Robo")
    resolved["users"]["6"]["bot"] = True
    interaction = await drive(
        bot,
        "bamboo-admin grant",
        {"member": "6", "amount": 100},
        user=ADMIN,
        user_options=frozenset({"member"}),
        resolved=resolved,
        guild=_LevelGuild({5: "Ann", 6: "Robo"}),
    )
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == ("Bots don't hold bamboo.", True)
    assert bot.db.bamboo_balance(6) == 0


async def test_bamboo_grant_of_zero_is_refused(bot: Panda) -> None:
    [sent] = (await _grant(bot, 0)).response.sent
    assert (sent.content, sent.ephemeral) == ("Pick an amount other than zero.", True)
    assert bot.db.bamboo_balance(6) == 0


async def test_the_bamboo_admin_group_is_hidden_like_soundboard_admin(bot: Panda) -> None:
    payloads = {c.name: c.to_dict(bot.tree) for c in bot.tree.get_commands()}
    assert payloads["bamboo-admin"]["default_member_permissions"] == 8
    assert payloads["bamboo"]["default_member_permissions"] is None
    group = next(c for c in bot.tree.get_commands() if c.name == "bamboo-admin")
    assert group.extras == {"admin": True}


# /games


async def test_games_top_through_the_tree(bot: Panda) -> None:
    bot.db.add_game_seconds([(5, "Doom")], "2026-12-24", 3600)
    i = await drive(bot, "games top")
    [s] = i.response.sent
    assert s.ephemeral is False and "Doom" in s.content


async def test_games_member_through_the_tree_with_a_resolved_member(bot: Panda) -> None:
    bot.db.add_game_seconds([(6, "Doom")], "2099-01-01", 3600)
    i = await drive(bot, "games member", {"member": "6"}, user_options=frozenset({"member"}),
                    resolved=_resolved_user(6, "Bob"), guild=_LevelGuild({5: "Ann", 6: "Bob"}))
    [s] = i.response.sent
    assert s.content.startswith("**Bob**") and "Doom" in s.content and s.ephemeral is False


async def test_games_optout_and_optin_through_the_tree_and_the_gate(bot: Panda) -> None:
    i = await drive(bot, "games optout")
    [s] = i.response.sent
    assert s.ephemeral is True and bot.db.is_games_opted_out(5)
    i = await drive(bot, "games optin")
    [s] = i.response.sent
    assert s.ephemeral is True and not bot.db.is_games_opted_out(5)
    i = await drive(bot, "games optout", channel=CHANNEL + 1)
    [s] = i.response.sent
    assert s.content.startswith("Panda commands only work in")
    assert not bot.db.is_games_opted_out(5)


async def test_real_presence_payloads_count_only_playing_and_never_reach_member_update(bot: Panda) -> None:
    state = bot._connection
    state.user = SimpleNamespace(id=2)  # type: ignore
    gdata = {"id": "1234", "name": "g", "member_count": 2, "large": False, "channels": [], "roles": [],
             "members": [{"user": {"id": "5", "username": "a", "discriminator": "0", "avatar": None},
                          "roles": [], "joined_at": "2026-01-01T00:00:00+00:00", "deaf": False, "mute": False, "flags": 0}],
             "presences": []}
    from discord.guild import Guild
    guild = Guild(data=gdata, state=state)
    state._guilds[1234] = guild
    events = []
    state.dispatch = lambda name, *a, **k: events.append(name)  # type: ignore
    acts = [
        {"type": 0, "name": "VALORANT", "application_id": "700136079562375258", "session_id": "x",
         "timestamps": {"start": 1}},
        {"type": 0, "name": "Minecraft"},
        {"type": 2, "name": "Spotify", "id": "spotify:1", "sync_id": "a", "session_id": "s",
         "party": {"id": "spotify:5"}, "assets": {}, "details": "song", "state": "artist",
         "timestamps": {"start": 1, "end": 2}},
        {"type": 1, "name": "Twitch", "url": "https://twitch.tv/x", "details": "Playing VALORANT",
         "assets": {"large_image": "twitch:x"}},
        {"type": 4, "name": "Custom Status", "state": "Playing games lol"},
        {"type": 5, "name": "Tournament"},
        {"type": 0, "name": "VALORANT"},
    ]
    state.parse_presence_update({"user": {"id": "5"}, "guild_id": "1234", "status": "online",
                                 "activities": acts, "client_status": {"desktop": "online"}})
    m = guild.get_member(5)
    from panda.games import playing_names

    assert playing_names(m) == {"VALORANT", "Minecraft"}
    assert "member_update" not in events and "presence_update" in events

