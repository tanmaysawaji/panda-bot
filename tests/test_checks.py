"""checks.py: the #panda channel gate and the panda-admin check."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import discord
import pytest
from discord import app_commands

from panda.checks import (
    ADMIN_ROLE_KEY,
    COMMANDS_CHANNEL_KEY,
    MUSIC_CHANNEL_KEY,
    NOT_ADMIN,
    SOMETHING_WENT_WRONG,
    STILL_SETTING_UP,
    NotAdmin,
    PandaTree,
    PandaView,
    admin_only,
    is_panda_admin,
    require_admin,
    stored_id,
)
from panda.db import Database
from tests.interaction_fakes import FakeBot, FakeInteraction, FakeRole, FakeUser

PANDA = 500
ELSEWHERE = 501
MUSIC = 502
ADMIN_ROLE = 900


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(COMMANDS_CHANNEL_KEY, str(PANDA))
    database.set_setting(MUSIC_CHANNEL_KEY, str(MUSIC))
    database.set_setting(ADMIN_ROLE_KEY, str(ADMIN_ROLE))
    yield database
    database.close()


@pytest.fixture
async def tree() -> PandaTree:
    return PandaTree(discord.Client(intents=discord.Intents.none()))


async def test_gate_passes_in_panda(db: Database, tree: PandaTree) -> None:
    interaction = FakeInteraction(FakeBot(db), channel_id=PANDA)
    assert await tree.interaction_check(interaction) is True  # type: ignore[arg-type]
    assert not interaction.response.is_done()


async def test_gate_refuses_elsewhere_ephemerally(db: Database, tree: PandaTree) -> None:
    interaction = FakeInteraction(FakeBot(db), channel_id=ELSEWHERE)
    assert await tree.interaction_check(interaction) is False  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert sent.content == f"Panda commands only work in <#{PANDA}>."
    assert sent.ephemeral


async def test_gate_autocomplete_elsewhere_gets_no_choices(
    db: Database, tree: PandaTree
) -> None:
    interaction = FakeInteraction(
        FakeBot(db), channel_id=ELSEWHERE, type=discord.InteractionType.autocomplete
    )
    assert await tree.interaction_check(interaction) is False  # type: ignore[arg-type]
    assert interaction.response.choices == []
    assert interaction.response.sent == []


async def test_gate_autocomplete_in_panda_passes(db: Database, tree: PandaTree) -> None:
    interaction = FakeInteraction(
        FakeBot(db), channel_id=PANDA, type=discord.InteractionType.autocomplete
    )
    assert await tree.interaction_check(interaction) is True  # type: ignore[arg-type]


async def test_gate_fails_closed_before_setup_has_found_panda(
    tmp_path: Path, tree: PandaTree
) -> None:
    db = Database(tmp_path / "fresh.db")
    for channel_id in (PANDA, ELSEWHERE):
        interaction = FakeInteraction(FakeBot(db), channel_id=channel_id)
        assert await tree.interaction_check(interaction) is False  # type: ignore[arg-type]
        [sent] = interaction.response.sent
        assert sent.content == STILL_SETTING_UP
        assert STILL_SETTING_UP == "Panda is still setting up. Try again in a moment."
        assert sent.ephemeral

    autocomplete = FakeInteraction(
        FakeBot(db), channel_id=PANDA, type=discord.InteractionType.autocomplete
    )
    assert await tree.interaction_check(autocomplete) is False  # type: ignore[arg-type]
    assert autocomplete.response.choices == []
    db.close()


async def _gate(
    db: Database, tree: PandaTree, root: str, channel: int, *, autocomplete: bool = False
) -> FakeInteraction:
    interaction = FakeInteraction(
        FakeBot(db),
        channel_id=channel,
        root=root,
        type=discord.InteractionType.autocomplete
        if autocomplete
        else discord.InteractionType.application_command,
    )
    interaction.passed = await tree.interaction_check(interaction)  # type: ignore[attr-defined,arg-type]
    return interaction


async def test_music_passes_in_the_music_channel(db: Database, tree: PandaTree) -> None:
    interaction = await _gate(db, tree, "music", MUSIC)
    assert interaction.passed is True  # type: ignore[attr-defined]
    assert not interaction.response.is_done()


@pytest.mark.parametrize("channel", [PANDA, ELSEWHERE])
async def test_music_elsewhere_gets_the_music_reply(
    db: Database, tree: PandaTree, channel: int
) -> None:
    interaction = await _gate(db, tree, "music", channel)
    assert interaction.passed is False  # type: ignore[attr-defined]
    [sent] = interaction.response.sent
    assert sent.content == f"Music commands only work in <#{MUSIC}>."
    assert sent.ephemeral


async def test_other_commands_in_the_music_channel_get_the_panda_reply(
    db: Database, tree: PandaTree
) -> None:
    interaction = await _gate(db, tree, "random", MUSIC)
    assert interaction.passed is False  # type: ignore[attr-defined]
    [sent] = interaction.response.sent
    assert sent.content == f"Panda commands only work in <#{PANDA}>."
    assert sent.ephemeral


async def test_other_commands_still_pass_in_panda(db: Database, tree: PandaTree) -> None:
    interaction = await _gate(db, tree, "random", PANDA)
    assert interaction.passed is True  # type: ignore[attr-defined]


async def test_music_autocomplete_in_the_wrong_channel_gets_no_choices(
    db: Database, tree: PandaTree
) -> None:
    interaction = await _gate(db, tree, "music", PANDA, autocomplete=True)
    assert interaction.passed is False  # type: ignore[attr-defined]
    assert interaction.response.choices == []
    assert interaction.response.sent == []
    ok = await _gate(db, tree, "music", MUSIC, autocomplete=True)
    assert ok.passed is True  # type: ignore[attr-defined]


async def test_music_fails_closed_while_the_music_channel_is_unknown(
    tmp_path: Path, tree: PandaTree
) -> None:
    db = Database(tmp_path / "nomusic.db")
    db.set_setting(COMMANDS_CHANNEL_KEY, str(PANDA))
    for channel in (PANDA, MUSIC, ELSEWHERE):
        interaction = await _gate(db, tree, "music", channel)
        assert interaction.passed is False  # type: ignore[attr-defined]
        [sent] = interaction.response.sent
        assert sent.content == STILL_SETTING_UP
        assert sent.ephemeral
    # Other commands are unaffected by the missing music channel.
    assert (await _gate(db, tree, "random", PANDA)).passed is True  # type: ignore[attr-defined]
    db.close()


def _predicate():  # type: ignore[no-untyped-def]
    @admin_only()
    async def command(interaction: discord.Interaction) -> None: ...

    [check] = command.__discord_app_commands_checks__  # type: ignore[attr-defined]
    assert check is require_admin
    return check


async def test_admin_check_passes_with_role(db: Database) -> None:
    user = FakeUser(roles=[FakeRole(1), FakeRole(ADMIN_ROLE)])
    interaction = FakeInteraction(FakeBot(db), user=user)
    assert await _predicate()(interaction) is True


async def test_admin_check_fails_without_role(db: Database) -> None:
    interaction = FakeInteraction(FakeBot(db), user=FakeUser(roles=[FakeRole(1)]))
    with pytest.raises(NotAdmin):
        await _predicate()(interaction)


def test_nobody_is_admin_while_the_role_is_unknown(tmp_path: Path) -> None:
    db = Database(tmp_path / "fresh.db")
    assert not is_panda_admin(FakeUser(roles=[FakeRole(ADMIN_ROLE)]), db)  # type: ignore[arg-type]
    db.close()


def test_a_user_without_roles_is_not_admin(db: Database) -> None:
    class PlainUser:
        id = 5

    assert not is_panda_admin(PlainUser(), db)  # type: ignore[arg-type]


async def test_not_admin_is_answered_ephemerally(db: Database, tree: PandaTree) -> None:
    interaction = FakeInteraction(FakeBot(db))
    await tree.on_error(interaction, NotAdmin())  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert sent.content == NOT_ADMIN == "Only panda-admins can do that."
    assert sent.ephemeral


async def test_unexpected_errors_are_logged_and_answered(
    db: Database, tree: PandaTree, caplog: pytest.LogCaptureFixture
) -> None:
    interaction = FakeInteraction(FakeBot(db))
    error = app_commands.CommandInvokeError(_command(), RuntimeError("boom"))
    await tree.on_error(interaction, error)  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (SOMETHING_WENT_WRONG, True)
    assert SOMETHING_WENT_WRONG == "Something went wrong. Try again in a moment."
    [record] = [r for r in caplog.records if r.levelname == "ERROR"]
    assert record.exc_info is not None


async def test_unexpected_errors_after_a_defer_become_a_followup(
    db: Database, tree: PandaTree
) -> None:
    interaction = FakeInteraction(FakeBot(db))
    await interaction.response.defer(thinking=True)
    await tree.on_error(interaction, app_commands.AppCommandError("boom"))  # type: ignore[arg-type]
    [sent] = interaction.followup.sent
    assert (sent.content, sent.ephemeral) == (SOMETHING_WENT_WRONG, True)


async def test_views_answer_unexpected_errors(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    view = PandaView()
    button = discord.ui.Button[PandaView](label="x")
    interaction = FakeInteraction(FakeBot(db))
    await view.on_error(interaction, RuntimeError("boom"), button)  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (SOMETHING_WENT_WRONG, True)
    assert any(r.exc_info for r in caplog.records)


def _command() -> app_commands.Command:  # type: ignore[type-arg]
    async def callback(interaction: discord.Interaction) -> None: ...

    return app_commands.Command(name="x", description="x", callback=callback)


def test_stored_id_ignores_garbage(db: Database) -> None:
    db.set_setting("x", "not a number")
    assert stored_id(db, "x") is None
    assert stored_id(db, "missing") is None
    assert stored_id(db, COMMANDS_CHANNEL_KEY) == PANDA
