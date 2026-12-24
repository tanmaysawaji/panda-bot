"""commands/sounds.py: name escaping, the /sounds listing and the command flows."""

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
from panda.db import Database
from tests.interaction_fakes import FakeBot, FakeInteraction, FakeUser, make_sound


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
    active = [make_sound(1, "bonk", emoji="🔨", position=1, duration_ms=900)]
    waiting = [
        make_sound(2, "**hey**", emoji="🐸", duration_ms=4049, added_by=7, added_at=added)
    ]
    embed = sounds_embed(active, waiting)
    assert embed.title == "Sounds"
    on_board, wait = embed.fields
    assert on_board.name == "On the board (1/25)"
    assert on_board.value == "🔨 bonk · 0.9s"
    assert wait.name == "Waiting (1)"
    assert wait.value == (
        f"🐸 \\*\\*hey\\*\\* · 4.0s · added by <@7> <t:{int(added.timestamp())}:R>"
    )


def test_sounds_embed_empty() -> None:
    on_board, wait = sounds_embed([], []).fields
    assert (on_board.name, on_board.value) == ("On the board (0/25)", "Nothing yet.")
    assert (wait.name, wait.value) == ("Waiting (0)", "Nothing waiting.")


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


def _add(db: Database, name: str = "bonk", active: bool = False) -> int:
    sound_id = db.add_sound(name=name, emoji="🔨", duration_ms=1234, added_by=7)
    if active:
        db.activate(sound_id)
    return sound_id


def _only_reply(interaction: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = interaction.response.sent
    return sent.content, sent.ephemeral


async def test_activate(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db)
    interaction = FakeInteraction(bot)
    await cog.activate.callback(cog, interaction, str(sound_id))  # type: ignore[arg-type]
    assert _only_reply(interaction) == ("🔨 **bonk** is on the board (1/25).", True)
    assert bot.board.refreshes == 1


async def test_activate_already_active(cog: Sounds, bot: FakeBot, db: Database) -> None:
    sound_id = _add(db, active=True)
    interaction = FakeInteraction(bot)
    await cog.activate.callback(cog, interaction, str(sound_id))  # type: ignore[arg-type]
    assert _only_reply(interaction) == ("🔨 **bonk** is already on the board.", True)
    assert bot.board.refreshes == 0


async def test_activate_board_full(cog: Sounds, bot: FakeBot, db: Database) -> None:
    for i in range(25):
        _add(db, f"s{i}", active=True)
    sound_id = _add(db, "late")
    interaction = FakeInteraction(bot)
    await cog.activate.callback(cog, interaction, str(sound_id))  # type: ignore[arg-type]
    assert _only_reply(interaction) == (
        "The board is full (25/25). Deactivate a sound to make room.",
        True,
    )


@pytest.mark.parametrize("command", ["activate", "deactivate", "preview", "remove_sound"])
async def test_unknown_sound(cog: Sounds, bot: FakeBot, command: str) -> None:
    for value in ("999", "bonk"):
        interaction = FakeInteraction(bot)
        await getattr(cog, command).callback(cog, interaction, value)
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
    assert sent.kwargs["embed"].fields[0].name == "On the board (1/25)"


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
