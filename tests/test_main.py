"""main.py: setup waits for an available guild, and the admin commands are wired."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import main
from panda.checks import require_admin
from panda.config import Config
from panda.blackjack import BlackjackButton
from panda.main import EXTENSIONS, Panda
from panda.stockboard import StockButton, StockMenu

GUILD = 1234
ADMIN_COMMANDS = {
    f"soundboard-admin {name}"
    for name in ("list", "preview", "activate", "move", "deactivate", "remove")
} | {"modmail reply", "bamboo-admin grant"}
ADMIN_GROUPS = {"soundboard-admin", "modmail", "bamboo-admin"}

# Every registered command, by qualified name, once every extension is loaded.
EXPECTED_TREE = {
    "bamboo": {"balance", "top"},
    "bamboo-admin": {"grant"},
    "birthday": {"set", "remove", "show", "upcoming"},
    "entrance": {"set", "clear"},
    "modmail": {"reply"},
    "music": {"play", "skip", "stop", "queue", "shuffle", "pause", "resume", "remove"},
    "panda": {"help", "summon", "leave"},
    "pick": {"one", "teams"},
    "quote": {"add", "random", "remove"},
    "random": {"flip", "roll", "8ball"},
    "games": {"top", "member", "optout", "optin"},
    "remind": {"me", "list", "cancel"},
    "soundboard": {"add", "rename"},
    "soundboard-admin": {"list", "preview", "activate", "move", "deactivate", "remove"},
    "valorant": {"link", "unlink", "stats"},
}


@pytest.fixture(autouse=True)
def no_backfill(monkeypatch: pytest.MonkeyPatch) -> None:
    """Tests that run `setup_hook` aren't about the backfill; the ones that are patch it again."""

    async def idle(*_: Any) -> None:
        return None

    monkeypatch.setattr(main, "backfill_loop", idle)


@pytest.fixture
async def bot(tmp_path: Path) -> AsyncIterator[Panda]:
    (tmp_path / "sounds").mkdir()
    panda = Panda(Config(token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path))
    panda._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]

    async def our_time() -> float:
        return time.time()

    # Gaps are delivered only once Discord confirms the clock.
    panda.uptime._discord_time = our_time
    yield panda
    if panda._backfill is not None:
        panda._backfill.cancel()
        await asyncio.gather(panda._backfill, return_exceptions=True)
    await panda.quotes.close()
    await panda.birthdays.close()
    await panda.reminders.close()
    await panda.bamboo.close()
    await panda.stocks.close()
    await panda.games.close()
    await panda.recap.close()
    await panda.events.close()
    await panda.stats.close()
    await panda.event_sign.close()
    await panda.blackjack.close()
    panda.failures.close()
    await panda.uptime.close()
    panda.db.close()


@pytest.fixture
def startup_calls(bot: Panda, monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def fake_setup(guild: discord.Guild, db: Any) -> None:
        calls.append(("setup", guild.id))

    async def fake_board_start() -> None:
        calls.append("board")

    monkeypatch.setattr(main, "ensure_server", fake_setup)
    monkeypatch.setattr(bot.board, "start", fake_board_start)
    return calls


def _placeholder(bot: Panda, guild_id: int = GUILD) -> discord.Guild:
    # What discord.py hands out when GUILD_CREATE misses the ready timeout.
    return bot._connection._add_guild_from_data({"id": guild_id, "unavailable": True})  # type: ignore[arg-type]


@pytest.mark.parametrize("jobs", [True, False])
async def test_the_stored_music_is_only_restored_with_background_jobs(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch, jobs: bool
) -> None:
    calls: list[str] = []

    async def nothing(*_: Any, **__: Any) -> list[Any]:
        return []

    object.__setattr__(bot.config, "background_jobs", jobs)
    monkeypatch.setattr(bot.tree, "sync", nothing)
    monkeypatch.setattr(bot.voice, "load_stored", lambda: calls.append("load"))
    monkeypatch.setattr(bot.voice, "start_restore", lambda: calls.append("restore"))
    for service in (bot.events, bot.quotes, bot.birthdays, bot.reminders, bot.bamboo,
                    bot.games, bot.recap):
        monkeypatch.setattr(service, "start", nothing)
    _placeholder(bot).unavailable = False
    await bot.setup_hook()
    await bot.on_ready()
    assert calls == (["load", "restore"] if jobs else [])


async def test_a_second_ready_checks_for_a_new_session(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    checks: list[bool] = []

    async def nothing(*_: Any) -> None:
        pass

    monkeypatch.setattr(bot, "_prepare_server", nothing)
    monkeypatch.setattr(bot.counting, "catch_up", nothing)
    monkeypatch.setattr(bot.voice, "check_session", lambda: checks.append(True))
    monkeypatch.setattr(
        type(bot), "user", property(lambda _: SimpleNamespace(id=1)), raising=False
    )
    _placeholder(bot).unavailable = False
    await bot.on_ready()
    assert checks == []
    await bot.on_ready()
    assert checks == [True]


async def test_close_holds_the_stored_queue_before_anything_stops(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []

    async def stop_counting() -> None:
        calls.append("counting")

    monkeypatch.setattr(bot.voice, "hold_queue", lambda: calls.append("hold"))
    task = asyncio.create_task(asyncio.sleep(60))
    task.add_done_callback(lambda _: calls.append("counting"))
    bot._counting_catch_up = task
    await bot.close()
    assert calls[:2] == ["hold", "counting"]


async def test_closing_stops_the_news(bot: Panda, monkeypatch: pytest.MonkeyPatch) -> None:
    closed: list[bool] = []

    async def close() -> None:
        closed.append(True)

    monkeypatch.setattr(bot.news, "close", close)
    await bot.close()
    assert closed


async def test_ready_with_an_unavailable_guild_does_not_run_setup(
    bot: Panda, startup_calls: list[Any]
) -> None:
    guild = _placeholder(bot)
    assert bot.get_guild(GUILD) is guild and guild.unavailable
    await bot.on_ready()
    assert startup_calls == []


async def test_setup_runs_once_the_guild_becomes_available(
    bot: Panda, startup_calls: list[Any]
) -> None:
    guild = _placeholder(bot)
    await bot.on_ready()
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert startup_calls == [("setup", GUILD), "board"]


async def test_setup_runs_once_per_process(bot: Panda, startup_calls: list[Any]) -> None:
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    await bot.on_ready()
    # An outage and recovery later in the run makes the guild available again.
    await bot.on_guild_available(guild)
    assert startup_calls == [("setup", GUILD), "board"]


async def test_ready_runs_setup_if_the_guild_is_already_available(
    bot: Panda, startup_calls: list[Any]
) -> None:
    _placeholder(bot).unavailable = False
    await bot.on_ready()
    assert startup_calls == [("setup", GUILD), "board"]


async def test_only_a_later_ready_rechecks_the_board(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def recheck() -> None:
        startup_calls.append("recheck")

    monkeypatch.setattr(bot.board, "recheck", recheck)
    _placeholder(bot).unavailable = False
    await bot.on_ready()
    assert "recheck" not in startup_calls
    await bot.on_ready()
    await bot.on_ready()
    assert startup_calls.count("recheck") == 2
    assert startup_calls.count("board") == 1


async def test_other_guilds_are_ignored(bot: Panda, startup_calls: list[Any]) -> None:
    other = _placeholder(bot, guild_id=999)
    other.unavailable = False
    await bot.on_guild_available(other)
    assert startup_calls == []


async def test_exactly_the_admin_commands_carry_the_admin_check(bot: Panda) -> None:
    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    commands = {
        c.qualified_name: c
        for c in bot.tree.walk_commands()
        if isinstance(c, discord.app_commands.Command)
    }
    assert ADMIN_COMMANDS <= commands.keys()
    assert {"entrance set", "entrance clear"} <= commands.keys()
    assert {"valorant link", "valorant unlink", "valorant stats"} <= commands.keys()
    assert {"quote add", "quote random", "quote remove"} <= commands.keys()
    for name, command in commands.items():
        admin = name in ADMIN_COMMANDS
        assert (require_admin in command.checks) is admin, name
        assert bool(command.extras.get("admin")) is admin, name
    for group in bot.tree.get_commands():
        assert isinstance(group, discord.app_commands.Group), group.name
        assert bool(group.extras.get("admin")) is (group.name in ADMIN_GROUPS), group.name


async def test_every_admin_subcommand_refuses_a_non_admin(bot: Panda) -> None:
    from panda.checks import NOT_ADMIN, NotAdmin

    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    interaction = SimpleNamespace(user=SimpleNamespace(roles=[], id=5), client=bot)
    admin = [
        c
        for c in bot.tree.walk_commands()
        if isinstance(c, discord.app_commands.Command) and c.qualified_name in ADMIN_COMMANDS
    ]
    assert len(admin) == 8
    for command in admin:
        with pytest.raises(NotAdmin):
            await command._check_can_run(interaction)  # type: ignore[arg-type]
    assert NOT_ADMIN == "Only panda-admins can do that."


async def test_the_tree_holds_exactly_the_grouped_commands(bot: Panda) -> None:
    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    tree = {
        c.name: {sub.name for sub in c.commands}
        for c in bot.tree.get_commands()
        if isinstance(c, discord.app_commands.Group)
    }
    # No ungrouped command is left over, and no old name survives.
    assert len(tree) == len(bot.tree.get_commands())
    assert tree == EXPECTED_TREE


async def test_only_the_admin_group_carries_default_permissions(bot: Panda) -> None:
    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    payloads = {c["name"]: c for c in (c.to_dict(bot.tree) for c in bot.tree.get_commands())}
    for admin_group in ADMIN_GROUPS:
        assert payloads[admin_group]["default_member_permissions"] == (
            discord.Permissions(administrator=True).value
        )
        assert payloads[admin_group]["default_member_permissions"] == 8
    for name, payload in payloads.items():
        if name not in ADMIN_GROUPS:
            assert payload["default_member_permissions"] is None, name
        # Discord reads visibility from the top-level command only.
        for option in payload["options"]:
            assert "default_member_permissions" not in option, name


async def test_help_lists_39_public_commands_and_the_eight_admin_ones(bot: Panda) -> None:
    from panda.commands.meta import split_listing

    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    public, admin = split_listing(list(bot.tree.get_commands()))
    everything = {f"{g} {sub}" for g, subs in EXPECTED_TREE.items() for sub in subs}
    assert {c.qualified_name for c in admin} == ADMIN_COMMANDS
    assert {c.qualified_name for c in public} == everything - ADMIN_COMMANDS
    assert len(public) == 39


def test_the_presence_points_at_panda_help(bot: Panda) -> None:
    assert bot.activity is not None
    assert bot.activity.name == "/panda help"


async def test_group_descriptions_are_as_agreed(bot: Panda) -> None:
    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    descriptions = {c.name: c.description for c in bot.tree.get_commands()}
    assert descriptions["soundboard"] == "Add sounds to Panda and rename them"
    assert descriptions["soundboard-admin"] == "Choose what's on the boards (panda-admins)"
    assert descriptions["random"] == "Coin flips, dice and the magic 8-ball"
    assert descriptions["pick"] == "Let Panda choose for you"
    assert descriptions["quote"] == "Save and replay funny quotes"
    assert descriptions["birthday"] == "Set your birthday and see everyone's"
    assert descriptions["remind"] == "Have Panda remind you of something"
    assert descriptions["panda"] == "Panda itself: help, and bringing it into voice"


async def test_valorant_is_off_without_an_api_key(bot: Panda, startup_calls: list[Any]) -> None:
    assert bot.config.henrikdev_api_key is None
    assert bot.valorant is None
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    # Messages are handled with no service to hand them to.
    await bot.on_message(SimpleNamespace(channel=SimpleNamespace(id=1), author=SimpleNamespace(id=5)))  # type: ignore[arg-type]
    assert startup_calls == [("setup", GUILD), "board"]


@pytest.fixture
async def keyed_bot(tmp_path: Path) -> AsyncIterator[Panda]:
    (tmp_path / "sounds").mkdir()
    config = Config(
        token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path, henrikdev_api_key="k"
    )
    panda = Panda(config)
    panda._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    yield panda
    await panda.quotes.close()
    panda.db.close()


async def test_valorant_starts_after_the_board_and_gets_messages(
    keyed_bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = keyed_bot
    assert bot.valorant is not None
    calls: list[Any] = []

    async def fake_setup(guild: discord.Guild, db: Any) -> None:
        calls.append("setup")

    async def fake_board_start() -> None:
        calls.append("board")

    async def fake_valorant_start() -> None:
        calls.append("valorant")

    async def fake_on_message(message: Any) -> None:
        calls.append(("message", message))

    monkeypatch.setattr(main, "ensure_server", fake_setup)
    monkeypatch.setattr(bot.board, "start", fake_board_start)
    monkeypatch.setattr(bot.valorant, "start", fake_valorant_start)
    monkeypatch.setattr(bot.valorant, "on_message", fake_on_message)
    monkeypatch.setattr(bot.board, "on_message", lambda m: _noop())
    monkeypatch.setattr(bot.modmail, "on_message", lambda m: _noop())
    monkeypatch.setattr(bot.stockboard, "on_message", lambda m: _noop())
    monkeypatch.setattr(bot.blackjack, "on_message", lambda m: _noop())
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert calls == ["setup", "board", "valorant"]
    await bot.on_message("hello")  # type: ignore[arg-type]
    assert calls[-1] == ("message", "hello")


async def test_a_valorant_startup_failure_does_not_stop_the_bot(
    keyed_bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = keyed_bot
    assert bot.valorant is not None

    async def noop(*_: Any) -> None:
        return None

    async def boom() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", noop)
    monkeypatch.setattr(bot.valorant, "start", boom)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)


async def _noop() -> None:
    return None


async def test_panda_lists_the_valorant_commands_for_everyone(bot: Panda) -> None:
    from panda.commands.meta import split_listing

    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    public, admin = split_listing(list(bot.tree.get_commands()))
    assert {"valorant link", "valorant unlink", "valorant stats"} <= {c.qualified_name for c in public}
    assert not any(c.qualified_name.startswith("valorant") for c in admin)


async def test_panda_lists_the_quote_commands_for_everyone(bot: Panda) -> None:
    from panda.commands.meta import split_listing

    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    public, admin = split_listing(list(bot.tree.get_commands()))
    quote_commands = {"quote add", "quote random", "quote remove"}
    assert quote_commands <= {c.qualified_name for c in public}
    assert not quote_commands & {c.qualified_name for c in admin}


async def test_panda_lists_the_music_commands_for_everyone(bot: Panda) -> None:
    from panda.commands.meta import split_listing

    for ext in EXTENSIONS:
        await bot.load_extension(ext)
    public, admin = split_listing(list(bot.tree.get_commands()))
    music = {"music play", "music skip", "music stop", "music queue", "music shuffle"}
    assert music <= {c.qualified_name for c in public}
    assert not music & {c.qualified_name for c in admin}


async def test_quotes_start_after_setup_and_stop_on_close(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_start() -> None:
        startup_calls.append("quotes")

    async def fake_close() -> None:
        startup_calls.append("quotes closed")

    monkeypatch.setattr(bot.quotes, "start", fake_start)
    monkeypatch.setattr(bot.quotes, "close", fake_close)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert startup_calls == [("setup", GUILD), "board", "quotes"]
    await bot.close()
    assert startup_calls[-1] == "quotes closed"


async def test_with_background_jobs_off_nothing_runs_in_the_background(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    (tmp_path / "sounds").mkdir()
    config = Config(
        token="x",
        guild_id=GUILD,
        log_level="INFO",
        data_dir=tmp_path,
        henrikdev_api_key="k",
        background_jobs=False,
    )
    bot = Panda(config)
    bot._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    assert bot.valorant is not None
    calls: list[str] = []

    async def noop(*_: Any) -> None:
        return None

    async def board() -> None:
        calls.append("board")

    async def valorant() -> None:
        calls.append("valorant")

    async def quotes() -> None:
        calls.append("quotes")

    async def events() -> None:
        calls.append("events")

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", board)
    monkeypatch.setattr(bot.valorant, "start", valorant)
    monkeypatch.setattr(bot.quotes, "start", quotes)
    monkeypatch.setattr(bot.events, "start", events)
    guild = _placeholder(bot)
    guild.unavailable = False
    with caplog.at_level(logging.WARNING):
        await bot.on_guild_available(guild)
        # A second call is the once-per-process guard: the notice is logged once.
        await bot.on_guild_available(guild)
    assert calls == ["board"]
    assert len([r for r in caplog.records if "background jobs are off" in r.message]) == 1
    await bot.quotes.close()
    await bot.events.close()
    bot.db.close()


def test_the_intents_are_exactly_the_ones_panda_uses() -> None:
    intents = main._intents()
    expected = discord.Intents.none()
    expected.guilds = True
    expected.voice_states = True
    expected.members = True
    expected.guild_messages = True
    expected.dm_messages = True
    expected.guild_scheduled_events = True
    expected.message_content = True
    expected.presences = True
    assert intents.value == expected.value


def test_the_message_cache_holds_ten_thousand(bot: Panda) -> None:
    assert bot._connection.max_messages == 10000


async def test_event_reminders_start_after_the_board_and_stop_on_close(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_start() -> None:
        startup_calls.append("events")

    async def fake_close() -> None:
        startup_calls.append("events closed")

    monkeypatch.setattr(bot.events, "start", fake_start)
    monkeypatch.setattr(bot.events, "close", fake_close)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert startup_calls == [("setup", GUILD), "board", "events"]
    await bot.close()
    assert "events closed" in startup_calls


async def test_event_reminders_start_before_valorant_and_quotes(
    keyed_bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = keyed_bot
    assert bot.valorant is not None
    calls: list[str] = []

    def recorder(name: str) -> Any:
        async def start(*_: Any) -> None:
            calls.append(name)

        return start

    monkeypatch.setattr(main, "ensure_server", recorder("setup"))
    monkeypatch.setattr(bot.board, "start", recorder("board"))
    monkeypatch.setattr(bot.valorant, "start", recorder("valorant"))
    monkeypatch.setattr(bot.quotes, "start", recorder("quotes"))
    monkeypatch.setattr(bot.events, "start", recorder("events"))
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert calls == ["setup", "board", "events", "valorant", "quotes"]
    await bot.events.close()


@pytest.mark.parametrize("hook", ["on_guild_available", "on_ready"])
async def test_every_fresh_cache_resyncs_the_event_reminders(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch, hook: str
) -> None:
    resyncs: list[int] = []
    monkeypatch.setattr(bot.events, "resync", lambda: resyncs.append(1))
    guild = _placeholder(bot)
    guild.unavailable = False
    args = (guild,) if hook == "on_guild_available" else ()
    await getattr(bot, hook)(*args)
    await getattr(bot, hook)(*args)
    assert resyncs == [1, 1]


async def test_scheduled_event_gateway_events_reach_the_reminders(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    names = ("on_scheduled_event_create", "on_scheduled_event_update", "on_scheduled_event_delete")

    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(bot.tree, "sync", no_sync)
    await bot.setup_hook()
    for name in names:
        owners = [getattr(f, "__self__", None) for f in bot.extra_events.get(name, [])]
        assert bot.events in owners


async def test_setup_hook_starts_the_backfill_even_with_background_jobs_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sounds").mkdir()
    panda = Panda(
        Config(
            token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path,
            background_jobs=False,
        )  # fmt: skip
    )
    ran = asyncio.Event()

    async def fake_backfill(db: Any, sounds_dir: Path, packets: Any) -> None:
        assert (db, sounds_dir, packets) == (panda.db, panda.config.sounds_dir, panda.packets)
        ran.set()

    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(main, "backfill_loop", fake_backfill)
    monkeypatch.setattr(panda.tree, "sync", no_sync)
    await panda.setup_hook()
    await asyncio.wait_for(ran.wait(), 5)
    await panda.close()


async def test_close_cancels_a_running_backfill(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()
    cancelled: list[bool] = []

    async def slow_backfill(*_: Any) -> None:
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.append(True)
            raise

    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(main, "backfill_loop", slow_backfill)
    monkeypatch.setattr(bot.tree, "sync", no_sync)
    await bot.setup_hook()
    await asyncio.wait_for(started.wait(), 5)
    await bot.close()
    assert cancelled == [True]
    assert bot._backfill is None


def test_voice_manager_gets_the_configured_deno_path(bot: Panda) -> None:
    assert bot.voice.resolver._deno_path == bot.config.deno_path


async def test_the_welcome_listeners_are_registered_and_the_backfill_runs_at_startup(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def backfill(guild: discord.Guild) -> int:
        startup_calls.append(("gamer", guild.id))
        return 0

    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(bot.welcome, "give_gamer_to_everyone", backfill)
    monkeypatch.setattr(bot.tree, "sync", no_sync)
    await bot.setup_hook()
    for event, handler in (
        ("on_member_join", bot.welcome.on_member_join),
        ("on_member_update", bot.welcome.on_member_update),
        ("on_raw_member_remove", bot.welcome.on_raw_member_remove),
    ):
        assert handler in bot.extra_events[event]

    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert startup_calls == [("setup", GUILD), ("gamer", GUILD), "board"]


async def test_the_gamer_backfill_runs_even_with_background_jobs_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sounds").mkdir()
    config = Config(
        token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path, background_jobs=False
    )
    bot = Panda(config)
    bot._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    calls: list[str] = []

    async def noop(*_: Any) -> None:
        return None

    async def backfill(guild: discord.Guild) -> int:
        calls.append("gamer")
        return 0

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", noop)
    monkeypatch.setattr(bot.welcome, "give_gamer_to_everyone", backfill)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert calls == ["gamer"]
    await bot.close()


async def test_a_failing_gamer_backfill_does_not_stop_startup(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def backfill(guild: discord.Guild) -> int:
        raise RuntimeError("boom")

    monkeypatch.setattr(bot.welcome, "give_gamer_to_everyone", backfill)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert "board" in startup_calls


async def test_the_admin_log_listeners_are_registered_alongside_the_board_and_welcome(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(bot.tree, "sync", no_sync)
    await bot.setup_hook()
    for event in (
        "on_member_join",
        "on_raw_member_remove",
        "on_message_delete",
        "on_raw_message_delete",
        "on_raw_bulk_message_delete",
        "on_message_edit",
        "on_raw_message_edit",
    ):
        assert getattr(bot.adminlog, event) in bot.extra_events[event]
    assert bot.board.on_raw_message_delete in bot.extra_events["on_raw_message_delete"]
    assert bot.welcome.on_member_join in bot.extra_events["on_member_join"]


async def test_every_message_is_handed_to_modmail(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    async def fake(message: Any) -> None:
        seen.append(message)

    monkeypatch.setattr(bot.modmail, "on_message", fake)
    monkeypatch.setattr(bot.board, "on_message", lambda m: _noop())
    message = SimpleNamespace(channel=SimpleNamespace(id=1), author=SimpleNamespace(id=5))
    await bot.on_message(message)  # type: ignore[arg-type]
    assert seen == [message]


async def test_the_stats_listeners_are_registered_and_start_runs_even_with_background_jobs_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sounds").mkdir()
    config = Config(
        token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path, background_jobs=False
    )
    bot = Panda(config)
    bot._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    calls: list[str] = []

    async def noop(*_: Any) -> None:
        return None

    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", noop)
    monkeypatch.setattr(bot.welcome, "give_gamer_to_everyone", noop)
    monkeypatch.setattr(bot.stats, "start", lambda: calls.append("stats"))
    monkeypatch.setattr(bot.tree, "sync", no_sync)
    await bot.setup_hook()
    assert bot.stats.on_member_join in bot.extra_events["on_member_join"]
    assert bot.stats.on_raw_member_remove in bot.extra_events["on_raw_member_remove"]
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert calls and set(calls) == {"stats"}
    # A reconnect makes the guild available again: the count is checked again,
    # though setup itself runs once.
    before = len(calls)
    await bot.on_guild_available(guild)
    assert len(calls) == before + 1
    await bot.close()


async def test_a_failing_stats_start_does_not_stop_startup(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom() -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(bot.stats, "start", boom)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert "board" in startup_calls


async def test_close_cancels_the_stats_task(bot: Panda) -> None:
    bot.stats.start()
    task = bot.stats._task
    assert task is not None
    await asyncio.sleep(0)
    await bot.close()
    assert task.cancelled()


async def test_counting_sees_every_message_first_and_its_failure_stops_nothing(
    bot: Panda, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    order: list[str] = []

    async def counting(message: Any) -> None:
        order.append("counting")
        raise RuntimeError("boom")

    async def board(message: Any) -> None:
        order.append("board")

    async def modmail(message: Any) -> None:
        order.append("modmail")

    monkeypatch.setattr(bot.counting, "on_message", counting)
    monkeypatch.setattr(bot.board, "on_message", board)
    monkeypatch.setattr(bot.modmail, "on_message", modmail)
    message = SimpleNamespace(channel=SimpleNamespace(id=1), author=SimpleNamespace(id=5))
    await bot.on_message(message)  # type: ignore[arg-type]
    assert order == ["counting", "board", "modmail"]
    assert any("counting" in r.getMessage() for r in caplog.records)


async def test_live_counting_is_held_until_the_guild_is_available_and_caught_up(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    async def catch_up(guild: Any) -> None:
        seen.append(guild)
        await asyncio.sleep(0)
        bot.counting.release()

    monkeypatch.setattr(bot.counting, "catch_up", catch_up)
    assert not bot.counting._open.is_set()
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    await bot._counting_catch_up  # type: ignore[misc]
    assert seen == [guild] and bot.counting._open.is_set()
    await bot.on_guild_available(guild)  # a reconnect catches up again
    assert not bot.counting._open.is_set()  # and holds live messages meanwhile
    await bot._counting_catch_up  # type: ignore[misc]
    assert seen == [guild, guild]


async def test_catch_up_still_starts_when_setup_fails(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    async def boom(guild: Any) -> None:
        raise RuntimeError("boom")

    async def catch_up(guild: Any) -> None:
        seen.append(guild)

    monkeypatch.setattr(bot, "_prepare_server", boom)
    monkeypatch.setattr(bot.counting, "catch_up", catch_up)
    guild = _placeholder(bot)
    with pytest.raises(RuntimeError):
        await bot.on_guild_available(guild)
    await bot._counting_catch_up  # type: ignore[misc]
    assert seen == [guild]


async def test_close_cancels_a_running_catch_up_and_releases_counting(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    started = asyncio.Event()

    async def history(**kwargs: Any) -> Any:
        started.set()
        await asyncio.sleep(3600)
        yield  # pragma: no cover

    from panda.setup import COUNTING_CHANNEL_KEY

    bot.db.set_setting(COUNTING_CHANNEL_KEY, "90")
    bot.db.set_setting("counting_last_message_id", "5")
    guild = SimpleNamespace(get_channel=lambda i: SimpleNamespace(history=history))
    bot._start_counting_catch_up(guild)  # type: ignore[arg-type]
    await started.wait()
    task = bot._counting_catch_up
    await bot.close()
    assert task is not None and task.cancelled()
    assert bot.counting._open.is_set()


async def test_ready_lets_counting_go_if_guild_available_never_came(
    bot: Panda, startup_calls: list[Any]
) -> None:
    _placeholder(bot).unavailable = False
    assert not bot.counting._open.is_set()
    await bot.on_ready()
    assert bot._counting_catch_up is not None
    await bot._counting_catch_up
    assert bot.counting._open.is_set()
    # A later ready doesn't start another one.
    first = bot._counting_catch_up
    await bot.on_ready()
    assert bot._counting_catch_up is first


async def test_birthdays_start_after_quotes_and_stop_on_close(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_start() -> None:
        startup_calls.append("birthdays")

    async def fake_close() -> None:
        startup_calls.append("birthdays closed")

    monkeypatch.setattr(bot.birthdays, "start", fake_start)
    monkeypatch.setattr(bot.birthdays, "close", fake_close)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert startup_calls[-1] == "birthdays"
    await bot.close()
    assert startup_calls[-1] == "birthdays closed"


async def test_birthdays_stay_off_when_background_jobs_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sounds").mkdir()
    bot = Panda(
        Config(token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path, background_jobs=False)
    )
    bot._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    started: list[str] = []

    async def noop(*_: Any) -> None:
        return None

    async def birthdays() -> None:
        started.append("birthdays")

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", noop)
    monkeypatch.setattr(bot.birthdays, "start", birthdays)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert started == []
    bot.db.close()


async def test_reminders_start_with_the_background_jobs_and_stop_on_close(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_start() -> None:
        startup_calls.append("reminders")

    async def fake_close() -> None:
        startup_calls.append("reminders closed")

    monkeypatch.setattr(bot.reminders, "start", fake_start)
    monkeypatch.setattr(bot.reminders, "close", fake_close)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert "reminders" in startup_calls
    await bot.close()
    assert "reminders closed" in startup_calls


async def test_reminders_stay_off_when_background_jobs_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sounds").mkdir()
    bot = Panda(
        Config(token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path, background_jobs=False)
    )
    bot._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    started: list[str] = []

    async def noop(*_: Any) -> None:
        return None

    async def reminders() -> None:
        started.append("reminders")

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", noop)
    monkeypatch.setattr(bot.reminders, "start", reminders)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert started == []
    bot.db.close()


async def test_bamboo_start_with_the_background_jobs_and_stop_on_close(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_start() -> None:
        startup_calls.append("bamboo")

    async def fake_close() -> None:
        startup_calls.append("bamboo closed")

    monkeypatch.setattr(bot.bamboo, "start", fake_start)
    monkeypatch.setattr(bot.bamboo, "close", fake_close)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert "bamboo" in startup_calls
    await bot.close()
    assert "bamboo closed" in startup_calls


async def test_bamboo_stay_off_when_background_jobs_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sounds").mkdir()
    bot = Panda(
        Config(token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path, background_jobs=False)
    )
    bot._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    started: list[str] = []

    async def noop(*_: Any) -> None:
        return None

    async def bamboo() -> None:
        started.append("bamboo")

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", noop)
    monkeypatch.setattr(bot.bamboo, "start", bamboo)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert started == []
    message = SimpleNamespace(
        guild=SimpleNamespace(id=GUILD),
        author=SimpleNamespace(id=5, bot=False),
        channel=SimpleNamespace(id=1),
        type=discord.MessageType.default,
    )
    monkeypatch.setattr(bot.board, "on_message", lambda m: _noop())
    monkeypatch.setattr(bot.modmail, "on_message", lambda m: _noop())
    await bot.on_message(message)  # type: ignore[arg-type]
    assert bot.db.activity_totals(5) == (0, 0)
    bot.db.close()


async def test_messages_reach_bamboo_last_and_a_failure_stops_nothing(
    bot: Panda, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    order: list[str] = []

    async def counting(message: Any) -> None:
        order.append("counting")

    async def bamboo(message: Any) -> None:
        order.append("bamboo")
        raise RuntimeError("boom")

    async def board(message: Any) -> None:
        order.append("board")

    monkeypatch.setattr(bot.counting, "on_message", counting)
    monkeypatch.setattr(bot.bamboo, "on_message", bamboo)
    monkeypatch.setattr(bot.board, "on_message", board)
    monkeypatch.setattr(bot.modmail, "on_message", lambda m: _noop())
    monkeypatch.setattr(bot.stockboard, "on_message", lambda m: _noop())
    monkeypatch.setattr(bot.blackjack, "on_message", lambda m: _noop())

    async def valorant(message: Any) -> None:
        order.append("valorant")

    monkeypatch.setattr(bot, "valorant", SimpleNamespace(on_message=valorant))
    with caplog.at_level(logging.ERROR):
        await bot.on_message("hello")  # type: ignore[arg-type]
    assert order == ["counting", "board", "valorant", "bamboo"]
    assert "bamboo: failed to handle a message" in caplog.text


async def test_recap_starts_with_the_background_jobs_and_stops_on_close(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_start() -> None:
        startup_calls.append("recap")

    async def fake_close() -> None:
        startup_calls.append("recap closed")

    monkeypatch.setattr(bot.recap, "start", fake_start)
    monkeypatch.setattr(bot.recap, "close", fake_close)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert startup_calls[-1] == "recap"
    await bot.close()
    assert startup_calls[-1] == "recap closed"


async def test_recap_stays_off_when_background_jobs_are_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sounds").mkdir()
    bot = Panda(
        Config(token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path, background_jobs=False)
    )
    bot._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    started: list[str] = []

    async def noop(*_: Any) -> None:
        return None

    async def recap() -> None:
        started.append("recap")

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", noop)
    monkeypatch.setattr(bot.recap, "start", recap)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert started == []
    bot.db.close()


async def test_the_event_sign_listeners_are_registered_and_start_runs_with_background_jobs_off(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "sounds").mkdir()
    config = Config(
        token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path, background_jobs=False
    )
    bot = Panda(config)
    bot._connection.user = SimpleNamespace(id=2)  # type: ignore[assignment]
    calls: list[str] = []

    async def noop(*_: Any) -> None:
        return None

    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(main, "ensure_server", noop)
    monkeypatch.setattr(bot.board, "start", noop)
    monkeypatch.setattr(bot.welcome, "give_gamer_to_everyone", noop)
    monkeypatch.setattr(bot.stats, "start", lambda: None)
    monkeypatch.setattr(bot.event_sign, "start", lambda: calls.append("sign"))
    monkeypatch.setattr(bot.tree, "sync", no_sync)
    await bot.setup_hook()
    for name in ("create", "update", "delete"):
        event = f"on_scheduled_event_{name}"
        assert getattr(bot.event_sign, event) in bot.extra_events[event]
    assert bot.event_sign.on_guild_channel_update in bot.extra_events["on_guild_channel_update"]
    guild = _placeholder(bot)
    guild.unavailable = False
    # on_ready's path starts it too, when guild_available never comes.
    await bot.on_ready()
    assert calls == ["sign"]
    # A reconnect makes the guild available again, and the sign is checked again.
    await bot.on_guild_available(guild)
    assert calls == ["sign", "sign"]
    await bot.close()


async def test_a_failing_event_sign_start_does_not_stop_startup(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom() -> None:
        raise RuntimeError("boom")

    async def events() -> None:
        startup_calls.append("events")

    async def catch_up(_: Any) -> None:
        startup_calls.append("counting")

    monkeypatch.setattr(bot.event_sign, "start", boom)
    monkeypatch.setattr(bot.events, "start", events)
    monkeypatch.setattr(bot.counting, "catch_up", catch_up)
    guild = _placeholder(bot)
    guild.unavailable = False
    with caplog.at_level(logging.ERROR, logger="panda.main"):
        await bot.on_guild_available(guild)
    await asyncio.sleep(0)
    assert "events" in startup_calls and "counting" in startup_calls
    # Both places that start it have their own guard.
    assert [r.message for r in caplog.records].count("event sign: startup failed") == 2


async def test_close_stops_the_event_sign(bot: Panda) -> None:
    bot.event_sign.start()
    task = bot.event_sign._task
    assert task is not None
    await bot.close()
    assert task.done()


async def test_a_failing_event_sign_close_does_not_stop_shutdown(
    bot: Panda, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    closed: list[str] = []

    async def boom() -> None:
        raise RuntimeError("boom")

    async def events_close() -> None:
        closed.append("events")

    monkeypatch.setattr(bot.event_sign, "close", boom)
    monkeypatch.setattr(bot.events, "close", events_close)
    with caplog.at_level(logging.ERROR, logger="panda.main"):
        await bot.close()
    assert closed == ["events"]
    assert "event sign: shutdown failed" in caplog.text
    monkeypatch.undo()


@pytest.mark.parametrize("jobs", [True, False])
async def test_startup_opens_the_stock_market_and_ticks_only_with_jobs_on(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch, jobs: bool
) -> None:
    started: list[bool] = []

    async def fake_start() -> None:
        started.append(True)

    monkeypatch.setattr(bot.stocks, "start", fake_start)
    object.__setattr__(bot.config, "background_jobs", jobs)
    for name in ("events", "quotes", "birthdays", "reminders", "bamboo", "games", "recap"):
        async def nothing() -> None:
            return None

        monkeypatch.setattr(getattr(bot, name), "start", nothing)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert started == [True]


async def test_the_stock_buttons_are_registered_and_the_price_list_posted(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def stocks_start() -> None:
        order.append("market")

    async def list_start() -> None:
        order.append("list")

    async def nothing() -> None:
        return None

    monkeypatch.setattr(bot.stocks, "start", stocks_start)
    monkeypatch.setattr(bot.stockboard, "start", list_start)
    for name in ("events", "quotes", "birthdays", "reminders", "bamboo", "games", "recap"):
        monkeypatch.setattr(getattr(bot, name), "start", nothing)
    registered: list[Any] = []
    monkeypatch.setattr(bot, "add_dynamic_items", lambda *items: registered.extend(items))
    monkeypatch.setattr(bot.tree, "sync", lambda **_: _noop_list())
    await bot.setup_hook()
    assert StockButton in registered and StockMenu in registered
    object.__setattr__(bot.config, "background_jobs", False)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert order == ["market", "list"]


async def _noop_list() -> list[Any]:
    return []


async def test_the_stock_board_and_rank_listeners_are_registered(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(bot.tree, "sync", no_sync)
    await bot.setup_hook()
    for event, handler in (
        ("on_raw_message_delete", bot.stockboard.on_raw_message_delete),
        ("on_raw_bulk_message_delete", bot.stockboard.on_raw_bulk_message_delete),
        ("on_member_join", bot.bamboo.on_member_join),
        ("on_member_update", bot.bamboo.on_member_update),
    ):
        assert handler in bot.extra_events[event]


async def test_messages_reconnects_and_close_reach_the_stock_board(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    async def on_message(message: Any) -> None:
        seen.append(message)

    async def recheck() -> None:
        seen.append("recheck")

    async def close() -> None:
        seen.append("close")

    async def board_recheck() -> None:
        return None

    monkeypatch.setattr(bot.stockboard, "on_message", on_message)
    monkeypatch.setattr(bot.stockboard, "recheck", recheck)
    monkeypatch.setattr(bot.stockboard, "close", close)
    monkeypatch.setattr(bot.board, "recheck", board_recheck)
    monkeypatch.setattr(bot.board, "on_message", lambda m: _noop())
    message = SimpleNamespace(channel=SimpleNamespace(id=1), author=SimpleNamespace(id=5, bot=True))
    message.guild = None
    await bot.on_message(message)  # type: ignore[arg-type]
    _placeholder(bot).unavailable = False
    await bot.on_ready()
    await bot.on_ready()
    await bot.close()
    assert seen == [message, "recheck", "close"]


async def test_panda_joining_again_forces_a_command_sync(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[bool] = []

    async def fake(_: Any, *, force: bool = False) -> None:
        calls.append(force)

    monkeypatch.setattr(main, "sync_commands", fake)
    await bot.on_guild_join(SimpleNamespace(id=999))  # type: ignore[arg-type]
    assert calls == []
    await bot.on_guild_join(SimpleNamespace(id=GUILD))  # type: ignore[arg-type]
    assert calls == [True]


async def test_uptime_hears_the_gateway_and_learns_when_the_server_is_ready(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    async def no_sync(**_: Any) -> list[Any]:
        return []

    object.__setattr__(bot.config, "background_jobs", False)
    monkeypatch.setattr(bot.tree, "sync", no_sync)
    await bot.setup_hook()
    for event in ("on_connect", "on_disconnect", "on_resumed"):
        assert getattr(bot.uptime, event) in bot.extra_events[event]
    bot.uptime.begin()
    guild = _placeholder(bot)
    guild.unavailable = False
    assert not bot.uptime._prepared.is_set()
    await bot.on_guild_available(guild)
    assert bot.uptime._prepared.is_set()
    await bot.on_ready()
    for _ in range(5):
        await asyncio.sleep(0)
    assert bot.uptime.connected
    await bot.close()


async def test_start_begins_uptime_and_the_failure_monitor_before_login(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[Any] = []

    async def login(token: str) -> None:
        seen.append((bot.uptime._previous is not None, bot.failures in logging.getLogger().handlers))
        raise RuntimeError("stop here")

    monkeypatch.setattr(bot, "login", login)
    with pytest.raises(RuntimeError):
        await bot.start("x")
    assert seen == [(True, True)]
    await bot.close()
    assert bot.failures not in logging.getLogger().handlers


@pytest.mark.parametrize("error, clean", [(None, "1"), (RuntimeError("boom"), "0")])
async def test_leaving_the_bot_records_whether_the_stop_was_clean(
    bot: Panda, tmp_path: Path, error: Exception | None, clean: str
) -> None:
    bot.uptime.begin()
    bot.uptime.server_prepared()
    await bot.uptime.on_ready()
    for _ in range(5):
        await asyncio.sleep(0)
    stored: list[str | None] = []
    real = bot.db.close

    def close() -> None:
        stored.append(bot.db.get_setting("uptime_clean"))
        real()

    bot.db.close = close  # type: ignore[method-assign]
    try:
        async with bot:
            if error:
                raise error
    except RuntimeError:
        pass
    assert stored == [clean]
    bot.db.close = lambda: None  # type: ignore[method-assign]


@pytest.mark.parametrize("gave_up", [False, True])
def test_giving_up_on_discord_exits_with_an_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, gave_up: bool
) -> None:
    def fake_run(self: Panda, *_: Any, **__: Any) -> None:
        self.uptime.gave_up = gave_up
        self.db.close()

    monkeypatch.setattr(Panda, "run", fake_run)
    monkeypatch.setattr(main, "_setup_logging", lambda level: None)
    monkeypatch.setattr(main.faulthandler, "enable", lambda: None)
    config = Config(token="x", guild_id=GUILD, log_level="INFO", data_dir=tmp_path)
    if gave_up:
        with pytest.raises(SystemExit) as raised:
            main.run(config)
        assert raised.value.code == 1
    else:
        main.run(config)


async def test_a_dead_backfill_is_started_again(
    bot: Panda, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def dies(*_: Any) -> None:
        raise RuntimeError("dead")

    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(main, "backfill_loop", dies)
    monkeypatch.setattr(bot.tree, "sync", no_sync)
    await bot.setup_hook()
    for _ in range(5):
        await asyncio.sleep(0)
    assert "volume-backfill: the loop died" in caplog.text
    await bot.close()


async def test_a_prod_start_watches_the_gateway_and_prepares_after_every_service(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    async def no_sync(**_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(bot.tree, "sync", no_sync)
    names = ("events", "quotes", "birthdays", "reminders", "bamboo", "games", "recap")
    for name in (*names, "stocks", "news", "stockboard"):

        async def start(name: str = name) -> None:
            order.append(name)

        monkeypatch.setattr(getattr(bot, name), "start", start)
    monkeypatch.setattr(bot.uptime, "server_prepared", lambda: order.append("prepared"))
    bot.uptime.begin()
    await bot.setup_hook()
    assert bot.uptime._watching
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert order[-1] == "prepared" and set(names) <= set(order)
    await bot.close()


async def test_closing_cancels_catch_ups_before_the_services(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    real = bot.voice.close

    async def stop_listeners() -> None:
        order.append("listeners")

    async def close_voice() -> None:
        order.append("voice")
        await real()

    monkeypatch.setattr(bot.uptime, "stop_listeners", stop_listeners)
    monkeypatch.setattr(bot.voice, "close", close_voice)
    await bot.close()
    assert order == ["listeners", "voice"]


@pytest.mark.parametrize("name, part", [("stats", "stats"), ("event_sign", "event sign")])
async def test_a_dead_channel_name_loop_is_started_again(
    bot: Panda,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    name: str,
    part: str,
) -> None:
    async def dies() -> None:
        raise RuntimeError("dead")

    service = getattr(bot, name)
    monkeypatch.setattr(service, "_run", dies)
    service.start()
    for _ in range(5):
        await asyncio.sleep(0)
    assert f"{part}: the loop died" in caplog.text
    await service.close()


async def test_a_service_that_fails_to_start_is_tried_again_until_it_does(
    bot: Panda, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    pauses: list[float] = []
    tries = 0

    async def start() -> None:
        nonlocal tries
        tries += 1
        if tries < 7:
            raise RuntimeError("not yet")

    real_sleep = asyncio.sleep

    async def sleep(seconds: float) -> None:
        if seconds:
            pauses.append(seconds)
        await real_sleep(0)

    monkeypatch.setattr("panda.main.asyncio.sleep", sleep)
    await bot._start_service("reminders", start)
    assert tries == 1 and len(bot._starting) == 1
    for _ in range(20):
        await real_sleep(0)
    assert tries == 7 and not bot._starting
    assert pauses == [60, 300, 900, 3600, 3600, 3600]
    assert caplog.text.count("reminders: startup failed") == 6


async def test_closing_stops_the_tries(bot: Panda) -> None:
    async def start() -> None:
        raise RuntimeError("never")

    await bot._start_service("reminders", start)
    (task,) = bot._starting
    await bot.close()
    assert task.cancelled()


async def test_a_service_is_not_started_once_a_stop_has_begun(bot: Panda) -> None:
    started: list[str] = []
    await bot.close()
    await bot._start_service("reminders", lambda: started.append("reminders"))
    assert started == []


async def test_a_start_that_fails_during_a_stop_is_not_retried(bot: Panda) -> None:
    async def start() -> None:
        await bot.close()
        raise RuntimeError("closed")

    await bot._start_service("reminders", start)
    assert not bot._starting


async def test_closing_ends_a_startup_still_running(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def stuck(*_: Any) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr("panda.main.ensure_server", stuck)
    task = asyncio.create_task(bot._prepare_server(SimpleNamespace(unavailable=False)))  # type: ignore[arg-type]
    await asyncio.sleep(0)
    await bot.close()
    assert task.cancelled() and bot._preparing is None


@pytest.mark.parametrize("jobs", [True, False])
async def test_blackjack_starts_either_way_and_closes_before_the_database(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch, jobs: bool
) -> None:
    object.__setattr__(bot.config, "background_jobs", jobs)

    async def fake_start() -> None:
        startup_calls.append("blackjack")

    async def fake_close() -> None:
        # The fixture closes it once more, after the database.
        if "blackjack closed" not in startup_calls:
            # Refunds are written here.
            bot.db.get_setting("x")
            startup_calls.append("blackjack closed")

    monkeypatch.setattr(bot.blackjack, "start", fake_start)
    monkeypatch.setattr(bot.blackjack, "close", fake_close)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_guild_available(guild)
    assert "blackjack" in startup_calls
    await bot.close()
    assert "blackjack closed" in startup_calls


async def test_blackjack_buttons_and_listeners_are_registered(
    bot: Panda, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def noop(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(main, "sync_commands", noop)
    monkeypatch.setattr(bot.uptime, "watch_gateway", lambda: None)
    await bot.setup_hook()
    assert BlackjackButton in bot._connection._view_store._dynamic_items.values()
    assert bot.blackjack.on_raw_message_delete in bot.extra_events["on_raw_message_delete"]
    assert (
        bot.blackjack.on_raw_bulk_message_delete
        in bot.extra_events["on_raw_bulk_message_delete"]
    )


async def test_messages_and_reconnects_reach_the_blackjack_table(
    bot: Panda, startup_calls: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[Any] = []

    async def message(m: Any) -> None:
        calls.append(m)

    async def recheck() -> None:
        calls.append("recheck")

    for part in (bot.board, bot.stockboard, bot.modmail, bot.counting, bot.bamboo):
        monkeypatch.setattr(part, "on_message", lambda m: _noop())
    monkeypatch.setattr(bot.blackjack, "on_message", message)
    await bot.on_message("hello")  # type: ignore[arg-type]
    assert calls == ["hello"]
    monkeypatch.setattr(bot.blackjack, "recheck", recheck)
    for part in (bot.board, bot.stockboard):
        monkeypatch.setattr(part, "recheck", _noop)
    monkeypatch.setattr(bot.uptime, "on_ready", _noop)
    monkeypatch.setattr(bot.voice, "check_session", lambda: None)
    guild = _placeholder(bot)
    guild.unavailable = False
    await bot.on_ready()
    assert calls == ["hello"]
    await bot.on_ready()
    assert calls == ["hello", "recheck"]
