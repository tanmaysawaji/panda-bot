"""commands/sounds.py: name escaping, the /soundboard-admin list output and the command flows."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from panda import audio
from panda.commands import sounds as sounds_module
from panda.commands.sounds import (
    FIELD_LIMIT,
    ConfirmRemove,
    Sounds,
    display_name,
    field_value,
    parse_sound_id,
    sounds_embed,
)
from panda.db import BOARDS, Database
from tests.interaction_fakes import (
    FakeBot,
    FakeInteraction,
    FakeRole,
    FakeUser,
    make_sound,
)


def test_display_name_escapes_markdown_and_mentions() -> None:
    assert display_name("plain") == "plain"
    assert display_name("**hi**") == "\\*\\*hi\\*\\*"
    assert display_name("||x||") == "\\|\\|x\\|\\|"
    assert display_name("`x`") == "\\`x\\`"
    assert display_name("<#123>") == "\\<#123>"
    assert display_name("<@1>") == "\\<@1>"
    assert display_name("a_b") == "a\\_b"


def test_field_value_empty() -> None:
    assert field_value([], "Nothing yet.") == "Nothing yet."


def test_field_value_fits() -> None:
    assert field_value(["a", "b"], "x") == "a\nb"


def test_field_value_caps_at_1024_with_a_count_of_the_rest() -> None:
    lines = [f"{i:03d} " + "x" * 46 for i in range(40)]  # 50 characters each
    value = field_value(lines, "x")
    assert len(value) <= FIELD_LIMIT
    shown = value.split("\n")[:-1]
    assert shown == lines[: len(shown)]
    assert value.split("\n")[-1] == f"…and {40 - len(shown)} more."
    # As many as fit: one more line would overflow.
    bigger = "\n".join([*lines[: len(shown) + 1], f"…and {40 - len(shown) - 1} more."])
    assert len(bigger) > FIELD_LIMIT


def test_field_value_exactly_at_the_limit_is_not_truncated() -> None:
    lines = ["x" * 511, "y" * 512]  # 511 + newline + 512 = 1024
    assert field_value(lines, "x") == "\n".join(lines)


def test_sounds_embed() -> None:
    added = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    boards = {
        "memes": [make_sound(1, "bonk", emoji="🔨", position=1, duration_ms=900)],
        "rap": [make_sound(3, "yo", position=2, board="rap")],
    }
    waiting = [
        make_sound(2, "**hey**", emoji="🐸", duration_ms=4049, added_by=7, added_at=added)
    ]
    embed = sounds_embed(boards, waiting)
    assert embed.title == "Sounds"
    memes, movies, rap, sports, wait = embed.fields
    assert (memes.name, memes.value) == ("Memes (1/25)", "🔨 bonk · 0.9s")
    assert (movies.name, movies.value) == ("Movies (0/25)", "Nothing yet.")
    assert (rap.name, rap.value) == ("Rap (1/25)", "🐸 yo · 1.5s")
    assert (sports.name, sports.value) == ("Sports (0/25)", "Nothing yet.")
    assert wait.name == "Waiting (1)"
    assert wait.value == (
        f"🐸 \\*\\*hey\\*\\* · 4.0s · added by <@7> <t:{int(added.timestamp())}:R>"
    )


def test_sounds_embed_empty() -> None:
    *boards, wait = sounds_embed({}, []).fields
    assert [(f.name, f.value) for f in boards] == [
        (f"{n} (0/25)", "Nothing yet.") for n in ("Memes", "Movies", "Rap", "Sports")
    ]
    assert (wait.name, wait.value) == ("Waiting (0)", "Nothing waiting.")


def test_each_board_field_is_capped() -> None:
    sounds = [make_sound(i, f"sound{i}", position=i) for i in range(1, 26)]
    memes = sounds_embed({"memes": sounds}, []).fields[0]
    assert len(memes.value) <= FIELD_LIMIT


@pytest.mark.parametrize(
    ("value", "expected"),
    [("12", 12), (" 7 ", 7), ("bonk", None), ("", None), ("-1", None), ("١٢", None),
     ("9" * 30, None)],
)
def test_parse_sound_id(value: str, expected: int | None) -> None:
    assert parse_sound_id(value) == expected


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


@pytest.fixture
def bot(db: Database, tmp_path: Path) -> FakeBot:
    sounds_dir = tmp_path / "sounds"
    sounds_dir.mkdir()
    return FakeBot(db, sounds_dir)


@pytest.fixture
def cog(bot: FakeBot) -> Sounds:
    return Sounds(bot)  # type: ignore[arg-type]


def _add(
    db: Database, name: str = "bonk", active: bool = False, board: str = "memes"
) -> int:
    sound_id = db.add_sound(name=name, emoji="🔨", duration_ms=1234, added_by=7)
    if active:
        db.activate(sound_id, board)
    return sound_id


def _only_reply(interaction: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = interaction.response.sent
    return sent.content, sent.ephemeral


async def test_activate(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    interaction = FakeInteraction(bot)
    await cog.activate.callback(cog, interaction, str(sound_id), "rap")  # type: ignore[arg-type]
    assert _only_reply(interaction) == ("🔨 **bonk** is on Rap (1/25).", True)
    assert bot.board.refreshes == 1
    sound = db.get_sound(sound_id)
    assert sound is not None and sound.board == "rap"


async def test_activate_already_active(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db, active=True, board="movies")
    interaction = FakeInteraction(bot)
    await cog.activate.callback(cog, interaction, str(sound_id), "rap")  # type: ignore[arg-type]
    assert _only_reply(interaction) == ("🔨 **bonk** is already on Movies.", True)
    assert bot.board.refreshes == 0


async def test_activate_board_full(cog: Sounds, bot: FakeBot, db: Database) -> None:
    for i in range(25):
        _add(db, f"s{i}", active=True, board="sports")
    sound_id = _add(db, "late")
    interaction = FakeInteraction(bot)
    await cog.activate.callback(cog, interaction, str(sound_id), "sports")  # type: ignore[arg-type]
    assert _only_reply(interaction) == (
        "Sports is full (25/25). Deactivate or move a sound to make room.",
        True,
    )
    assert bot.board.refreshes == 0
    # Another board still has room.
    other = FakeInteraction(bot)
    await cog.activate.callback(cog, other, str(sound_id), "memes")  # type: ignore[arg-type]
    assert _only_reply(other) == ("🔨 **late** is on Memes (1/25).", True)


async def test_move_sound(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db, active=True)
    interaction = FakeInteraction(bot)
    await cog.move_sound.callback(cog, interaction, str(sound_id), "movies")  # type: ignore[arg-type]
    assert _only_reply(interaction) == ("🔨 **bonk** moved to Movies (1/25).", True)
    assert bot.board.refreshes == 1
    sound = db.get_sound(sound_id)
    assert sound is not None and sound.board == "movies"


async def test_move_sound_not_on_a_board(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    interaction = FakeInteraction(bot)
    await cog.move_sound.callback(cog, interaction, str(sound_id), "rap")  # type: ignore[arg-type]
    assert _only_reply(interaction) == (
        "🔨 **bonk** isn't on the board. Activate it first.",
        True,
    )
    assert bot.board.refreshes == 0


async def test_move_sound_to_the_same_board(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db, active=True, board="rap")
    interaction = FakeInteraction(bot)
    await cog.move_sound.callback(cog, interaction, str(sound_id), "rap")  # type: ignore[arg-type]
    assert _only_reply(interaction) == ("🔨 **bonk** is already on Rap.", True)
    assert bot.board.refreshes == 0


async def test_move_sound_to_a_full_board(cog: Sounds, bot: FakeBot, db: Database) -> None:
    for i in range(25):
        _add(db, f"s{i}", active=True, board="rap")
    sound_id = _add(db, "late", active=True)
    interaction = FakeInteraction(bot)
    await cog.move_sound.callback(cog, interaction, str(sound_id), "rap")  # type: ignore[arg-type]
    assert _only_reply(interaction) == (
        "Rap is full (25/25). Deactivate or move a sound to make room.",
        True,
    )
    assert bot.board.refreshes == 0


def test_board_choices_are_the_four_names_in_order() -> None:
    assert [(c.name, c.value) for c in sounds_module.BOARD_CHOICES] == [
        ("Memes", "memes"),
        ("Movies", "movies"),
        ("Rap", "rap"),
        ("Sports", "sports"),
    ]
    assert tuple(c.value for c in sounds_module.BOARD_CHOICES) == BOARDS


def test_the_board_option_is_required_on_activate_and_move() -> None:
    for command in (Sounds.activate, Sounds.move_sound):
        board = next(p for p in command.parameters if p.name == "board")
        assert board.required
        assert [c.value for c in board.choices] == list(BOARDS)


ADMIN = FakeUser(id=1, roles=[FakeRole(900)])


@pytest.fixture
def as_admin(db: Database) -> None:
    db.set_setting("admin_role_id", "900")


async def _rename(
    cog: Sounds, bot: FakeBot, sound: str, name: str, user: FakeUser
) -> FakeInteraction:
    interaction = FakeInteraction(bot, user=user)
    await cog.rename_sound.callback(cog, interaction, sound, name)  # type: ignore[arg-type]
    return interaction


async def test_rename_by_the_adder(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)  # added by 7
    interaction = await _rename(cog, bot, str(sound_id), "boink", FakeUser(id=7))
    assert _only_reply(interaction) == ("🔨 **bonk** is now 🔨 **boink**.", True)
    assert bot.board.refreshes == 0
    sound = db.get_sound(sound_id)
    assert sound is not None and sound.name == "boink"


@pytest.mark.usefixtures("as_admin")
async def test_rename_by_an_admin_who_is_not_the_adder(
    cog: Sounds, bot: FakeBot, db: Database
) -> None:
    sound_id = _add(db)
    interaction = await _rename(cog, bot, str(sound_id), "boink", ADMIN)
    assert _only_reply(interaction) == ("🔨 **bonk** is now 🔨 **boink**.", True)


async def test_rename_by_someone_else_is_refused(
    cog: Sounds, bot: FakeBot, db: Database
) -> None:
    sound_id = _add(db)
    interaction = await _rename(cog, bot, str(sound_id), "boink", FakeUser(id=8))
    assert _only_reply(interaction) == ("You can only rename sounds you added.", True)
    sound = db.get_sound(sound_id)
    assert sound is not None and sound.name == "bonk"
    assert bot.board.refreshes == 0


async def test_rename_refreshes_the_board_only_for_active_sounds(
    cog: Sounds, bot: FakeBot, db: Database
) -> None:
    sound_id = _add(db, active=True, board="rap")
    await _rename(cog, bot, str(sound_id), "boink", FakeUser(id=7))
    assert bot.board.refreshes == 1


async def test_rename_not_found(cog: Sounds, bot: FakeBot) -> None:
    for value in ("999", "bonk"):
        interaction = await _rename(cog, bot, value, "x", FakeUser(id=7))
        assert _only_reply(interaction) == ("I can't find that sound.", True)


@pytest.mark.parametrize("name", ["", "elevenchars"])
async def test_rename_invalid_name(
    cog: Sounds, bot: FakeBot, db: Database, name: str
) -> None:
    sound_id = _add(db)
    interaction = await _rename(cog, bot, str(sound_id), name, FakeUser(id=7))
    assert _only_reply(interaction) == ("Names must be 1 to 10 characters.", True)


async def test_rename_to_a_taken_name_is_escaped(
    cog: Sounds, bot: FakeBot, db: Database
) -> None:
    sound_id = _add(db)
    _add(db, "**Hey**")
    interaction = await _rename(cog, bot, str(sound_id), "**HEY**", FakeUser(id=7))
    assert _only_reply(interaction) == (
        "There's already a sound called \\*\\*Hey\\*\\*.",
        True,
    )
    assert bot.board.refreshes == 0


async def test_rename_to_its_own_name_in_another_case(
    cog: Sounds, bot: FakeBot, db: Database
) -> None:
    sound_id = _add(db)
    interaction = await _rename(cog, bot, str(sound_id), "BONK", FakeUser(id=7))
    assert _only_reply(interaction) == ("🔨 **bonk** is now 🔨 **BONK**.", True)


async def test_rename_autocomplete_for_an_admin_lists_everything(
    bot: FakeBot, db: Database, as_admin: None
) -> None:
    mine = _add(db, "mine")
    other = db.add_sound(name="theirs", emoji="🔨", duration_ms=1, added_by=99)
    interaction = FakeInteraction(bot, user=ADMIN)
    choices = await sounds_module._renamable_sounds(interaction, "")  # type: ignore[arg-type]
    assert {c.value for c in choices} == {str(mine), str(other)}


async def test_rename_autocomplete_for_others_lists_only_their_own(
    bot: FakeBot, db: Database
) -> None:
    mine = db.add_sound(name="mine", emoji="🔨", duration_ms=1, added_by=8)
    db.add_sound(name="theirs", emoji="🔨", duration_ms=1, added_by=99)
    db.add_sound(name="mineral", emoji="🔨", duration_ms=1, added_by=99)
    interaction = FakeInteraction(bot, user=FakeUser(id=8))
    choices = await sounds_module._renamable_sounds(interaction, "min")  # type: ignore[arg-type]
    assert [(c.name, c.value) for c in choices] == [("🔨 mine", str(mine))]


async def test_move_autocomplete_shows_the_board(bot: FakeBot, db: Database) -> None:
    on = _add(db, "Bonk", active=True, board="sports")
    _add(db, "bonkers")
    choices = await sounds_module._sounds_on_board(FakeInteraction(bot), "bon")  # type: ignore[arg-type]
    assert [(c.name, c.value) for c in choices] == [("🔨 Bonk · Sports", str(on))]


@pytest.mark.parametrize(
    "command", ["activate", "move_sound", "deactivate", "preview", "remove_sound"]
)
async def test_unknown_sound(cog: Sounds, bot: FakeBot, command: str) -> None:
    extra = ("rap",) if command in ("activate", "move_sound") else ()
    for value in ("999", "bonk"):
        interaction = FakeInteraction(bot)
        await getattr(cog, command).callback(cog, interaction, value, *extra)
        assert _only_reply(interaction) == ("I can't find that sound.", True)


async def test_deactivate(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db, active=True)
    interaction = FakeInteraction(bot)
    await cog.deactivate.callback(cog, interaction, str(sound_id))  # type: ignore[arg-type]
    assert _only_reply(interaction) == (
        "🔨 **bonk** is off the board. It's kept, and can be activated again.",
        True,
    )
    assert bot.board.refreshes == 1
    assert db.count_active() == 0
    sound = db.get_sound(sound_id)
    assert sound is not None and sound.board is None


async def test_deactivate_not_active(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db, "*x*")
    interaction = FakeInteraction(bot)
    await cog.deactivate.callback(cog, interaction, str(sound_id))  # type: ignore[arg-type]
    assert _only_reply(interaction) == ("🔨 **\\*x\\*** isn't on the board.", True)


async def test_preview_attaches_the_clip(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    audio.sound_path(bot.config.sounds_dir, sound_id).write_bytes(b"OggS")
    interaction = FakeInteraction(bot)
    await cog.preview.callback(cog, interaction, str(sound_id))  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert sent.content == "🔨 **bonk** · 1.2s · added by <@7>"
    assert sent.ephemeral
    assert sent.kwargs["file"].filename == "bonk.ogg"


async def test_preview_attaches_the_board_copy(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    sounds_dir = bot.config.sounds_dir
    audio.sound_path(sounds_dir, sound_id).write_bytes(b"master")
    audio.variant_path(sounds_dir, sound_id, "board").write_bytes(b"board copy")
    audio.variant_path(sounds_dir, sound_id, "entrance").write_bytes(b"entrance copy")
    interaction = FakeInteraction(bot)
    await cog.preview.callback(cog, interaction, str(sound_id))  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    clip = sent.kwargs["file"]
    assert clip.filename == "bonk.ogg"
    assert clip.fp.read() == b"board copy"


async def test_preview_with_missing_clip(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    interaction = FakeInteraction(bot)
    await cog.preview.callback(cog, interaction, str(sound_id))  # type: ignore[arg-type]
    assert _only_reply(interaction) == ("I can't find that sound.", True)


async def test_sounds_lists_ephemerally(cog: Sounds, bot: FakeBot, db: Database) -> None:
    _add(db, active=True)
    interaction = FakeInteraction(bot)
    await cog.sounds.callback(cog, interaction)  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert sent.ephemeral
    names = [f.name for f in sent.kwargs["embed"].fields]
    assert names == ["Memes (1/25)", "Movies (0/25)", "Rap (0/25)", "Sports (0/25)", "Waiting (0)"]


async def test_remove_asks_for_confirmation(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    interaction = FakeInteraction(bot)
    await cog.remove_sound.callback(cog, interaction, str(sound_id))  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert sent.content == "Remove 🔨 **bonk** permanently? This deletes the clip."
    assert sent.ephemeral
    view = sent.kwargs["view"]
    assert isinstance(view, ConfirmRemove)
    assert view.timeout == 60
    remove, cancel = view.children
    assert (remove.label, remove.style.name) == ("Remove", "danger")  # type: ignore[attr-defined]
    assert (cancel.label, cancel.style.name) == ("Cancel", "secondary")  # type: ignore[attr-defined]


async def _confirm_view(cog: Sounds, bot: FakeBot, sound_id: int) -> tuple[ConfirmRemove, FakeInteraction]:
    invoker = FakeInteraction(bot)
    await cog.remove_sound.callback(cog, invoker, str(sound_id))  # type: ignore[arg-type]
    return invoker.response.sent[0].kwargs["view"], invoker


async def test_remove_confirmed(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db, active=True)
    clip = audio.sound_path(bot.config.sounds_dir, sound_id)
    clip.write_bytes(b"OggS")
    view, invoker = await _confirm_view(cog, bot, sound_id)
    press = FakeInteraction(bot, user=invoker.user)
    await view.children[0].callback(press)  # type: ignore[attr-defined]
    assert press.response.edited == [{"content": "Removed 🔨 **bonk**.", "view": None}]
    assert db.get_sound(sound_id) is None
    assert not clip.exists()
    assert bot.packets.evicted == [sound_id]
    assert bot.board.refreshes == 1
    assert view.is_finished()


async def test_remove_deletes_the_master_and_both_copies(
    cog: Sounds, bot: FakeBot, db: Database
) -> None:
    sound_id = _add(db)
    sounds_dir = bot.config.sounds_dir
    files = [
        audio.sound_path(sounds_dir, sound_id),
        audio.variant_path(sounds_dir, sound_id, "board"),
        audio.variant_path(sounds_dir, sound_id, "entrance"),
    ]
    for f in files:
        f.write_bytes(b"OggS")
    other = sounds_dir / "999.ogg"
    other.write_bytes(b"keep")
    await cog.remove(sound_id)
    assert not any(f.exists() for f in files)
    assert other.exists()


async def test_remove_of_inactive_sound_leaves_the_board_alone(
    cog: Sounds, bot: FakeBot, db: Database
) -> None:
    sound_id = _add(db)
    view, invoker = await _confirm_view(cog, bot, sound_id)
    await view.children[0].callback(FakeInteraction(bot, user=invoker.user))  # type: ignore[attr-defined]
    assert bot.board.refreshes == 0


async def test_remove_when_already_gone(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    view, invoker = await _confirm_view(cog, bot, sound_id)
    db.delete_sound(sound_id)
    press = FakeInteraction(bot, user=invoker.user)
    await view.children[0].callback(press)  # type: ignore[attr-defined]
    assert press.response.edited == [{"content": "I can't find that sound.", "view": None}]


async def test_remove_cancelled(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    view, invoker = await _confirm_view(cog, bot, sound_id)
    press = FakeInteraction(bot, user=invoker.user)
    await view.children[1].callback(press)  # type: ignore[attr-defined]
    assert press.response.edited == [{"content": "Kept 🔨 **bonk**.", "view": None}]
    assert db.get_sound(sound_id) is not None


async def test_remove_timeout_keeps_it(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    view, invoker = await _confirm_view(cog, bot, sound_id)
    await view.on_timeout()
    assert invoker.original_edits == [{"content": "Kept 🔨 **bonk**.", "view": None}]


async def test_only_the_invoker_can_press(cog: Sounds, bot: FakeBot, db: Database) -> None:
    view, invoker = await _confirm_view(cog, bot, _add(db))
    assert await view.interaction_check(FakeInteraction(bot, user=invoker.user))  # type: ignore[arg-type]
    assert not await view.interaction_check(FakeInteraction(bot, user=FakeUser(id=2)))  # type: ignore[arg-type]


async def test_autocomplete(bot: FakeBot, db: Database) -> None:
    on = _add(db, "Bonk", active=True)
    off = _add(db, "bonkers")
    _add(db, "zap")
    interaction = FakeInteraction(bot)
    everything = await sounds_module._all_sounds(interaction, "BON")  # type: ignore[arg-type]
    assert [(c.name, c.value) for c in everything] == [
        ("🔨 Bonk", str(on)),
        ("🔨 bonkers", str(off)),
    ]
    assert [c.value for c in await sounds_module._sounds_on_board(interaction, "bon")] == [str(on)]  # type: ignore[arg-type]
    assert [c.value for c in await sounds_module._sounds_off_board(interaction, "bon")] == [str(off)]  # type: ignore[arg-type]


class FakeAttachment:
    def __init__(self, size: int = 1000, data: bytes = b"audio") -> None:
        self.size = size
        self._data = data

    async def read(self) -> bytes:
        return self._data


async def _add_sound(
    cog: Sounds, bot: FakeBot, *, size: int = 1000, name: str = "bonk", emoji: str = "🔨"
) -> FakeInteraction:
    interaction = FakeInteraction(bot, user=FakeUser(id=7))
    await cog.add_sound.callback(cog, interaction, FakeAttachment(size), name, emoji)  # type: ignore[arg-type]
    return interaction


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"size": 8 * 1024 * 1024 + 1, "name": "", "emoji": "x"}, "That file is too big. The limit is 8 MB."),
        ({"name": "", "emoji": "x"}, "Names must be 1 to 10 characters."),
        ({"name": "elevenchars", "emoji": "x"}, "Names must be 1 to 10 characters."),
        ({"emoji": "<:x:123>"}, "The emoji must be one standard emoji, like 🐸."),
        ({"emoji": "🔨🔨"}, "The emoji must be one standard emoji, like 🐸."),
    ],
)
async def test_add_sound_validates_before_downloading(
    cog: Sounds, bot: FakeBot, monkeypatch: pytest.MonkeyPatch, kwargs: dict[str, Any], message: str
) -> None:
    async def never(*a: Any, **k: Any) -> None:
        raise AssertionError("must not import")

    monkeypatch.setattr(audio, "import_sound", never)
    interaction = await _add_sound(cog, bot, **kwargs)
    assert _only_reply(interaction) == (message, True)


async def test_add_sound_name_taken_is_escaped(
    cog: Sounds, bot: FakeBot, db: Database
) -> None:
    _add(db, "**Hey**")
    interaction = await _add_sound(cog, bot, name="**HEY**")
    assert _only_reply(interaction) == (
        "There's already a sound called \\*\\*Hey\\*\\*.",
        True,
    )


async def test_add_sound_success_is_public(
    cog: Sounds, bot: FakeBot, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def fake_import(data: bytes, **kw: Any) -> Any:
        sound_id = db.add_sound(
            name=kw["name"], emoji=kw["emoji"], duration_ms=2049, added_by=kw["added_by"]
        )
        return db.get_sound(sound_id)

    monkeypatch.setattr(audio, "import_sound", fake_import)
    interaction = await _add_sound(cog, bot, name="  bonk ", emoji="❤")
    assert interaction.response.deferred == {"thinking": True}
    assert interaction.original_edits == [
        {
            "content": "❤️ **bonk** was added by <@7> (2.0s). A panda-admin needs to"
            " activate it before it's on the board."
        }
    ]
    assert interaction.followup.sent == []


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (audio.UnreadableAudio(), "I couldn't read that as audio. Try an mp3, wav, ogg or m4a."),
        (audio.TooLong(6.04), "That clip is 6.0 seconds. Sounds can be at most 5 seconds."),
        (audio.SilentClip(), "That clip is silent, so there's nothing to play."),
        (FileNotFoundError("ffmpeg"), "Something went wrong adding that sound. Try again in a moment."),
        (audio.TranscodeError("x"), "Something went wrong adding that sound. Try again in a moment."),
        (OSError("disk"), "Something went wrong adding that sound. Try again in a moment."),
    ],
)
async def test_add_sound_failures_are_private(
    cog: Sounds, bot: FakeBot, monkeypatch: pytest.MonkeyPatch, error: Exception, message: str
) -> None:
    async def failing_import(*a: Any, **k: Any) -> None:
        raise error

    monkeypatch.setattr(audio, "import_sound", failing_import)
    interaction = await _add_sound(cog, bot)
    assert interaction.response.deferred == {"thinking": True}
    # The public placeholder goes before the followup, or the followup would replace it publicly.
    assert interaction.calls == ["delete_original", "followup"]
    [sent] = interaction.followup.sent
    assert (sent.content, sent.ephemeral) == (message, True)


async def test_add_sound_lost_race_on_the_name(
    cog: Sounds, bot: FakeBot, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def racing_import(data: bytes, **kw: Any) -> Any:
        db.add_sound(name="<Bonk>", emoji="🔨", duration_ms=1, added_by=1)
        db.add_sound(name=kw["name"], emoji="🔨", duration_ms=1, added_by=1)

    monkeypatch.setattr(audio, "import_sound", racing_import)
    interaction = await _add_sound(cog, bot, name="<bonk>")
    [sent] = interaction.followup.sent
    assert (sent.content, sent.ephemeral) == ("There's already a sound called \\<Bonk>.", True)
