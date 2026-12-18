"""board.py: rendering, the click handler and the board message lifecycle."""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import board as board_module
from panda.setup import BOARD_CHANNEL_KEY
from panda.board import (
    BOARD_MESSAGE_KEY,
    JOIN_VOICE_FIRST,
    NOT_ON_BOARD,
    PLAY_FAILED,
    Board,
    PlayButton,
    handle_click,
    render_content,
    render_view,
)
from panda.checks import SOMETHING_WENT_WRONG
from panda.db import Database
from panda.voice import VoiceError
from tests.interaction_fakes import (
    FakeBot,
    FakeInteraction,
    FakeUser,
    bad_request,
    forbidden,
    make_sound,
    not_found,
)

HEADER = "**Panda soundboard**"


def _buttons(view: discord.ui.View | None) -> list[discord.ui.Button[Any]]:
    assert view is not None
    items = list(view.children)
    assert all(isinstance(i, PlayButton) for i in items)
    return [i.item for i in items]  # type: ignore[attr-defined]


def test_empty_board_has_no_components() -> None:
    assert render_view([]) is None


def test_empty_board_content_points_at_panda() -> None:
    assert render_content(False, 123) == (
        "**Panda soundboard**\n"
        "No sounds on the board yet. Add one with /add_sound in <#123>."
    )


def test_board_content_with_sounds() -> None:
    assert render_content(True, 123) == (
        "**Panda soundboard**\nClick a sound to play it in your voice channel."
    )


def test_empty_board_content_without_a_known_channel_has_no_dangling_link() -> None:
    content = render_content(False, None)
    assert "<#" not in content
    assert content.startswith(HEADER)


@pytest.mark.parametrize(
    ("count", "rows"),
    [(1, [1]), (5, [5]), (6, [5, 1]), (25, [5, 5, 5, 5, 5])],
)
def test_rows_of_five(count: int, rows: list[int]) -> None:
    sounds = [make_sound(i, position=i) for i in range(1, count + 1)]
    buttons = _buttons(render_view(sounds))
    assert len(buttons) == count
    per_row = [sum(1 for b in buttons if b.row == r) for r in range(len(rows))]
    assert per_row == rows
    # And discord.py's own layout agrees, so the message would be accepted.
    view = render_view(sounds)
    assert view is not None
    assert len(view.to_components()) == len(rows)


def test_buttons_follow_the_given_order_with_labels_emoji_and_ids() -> None:
    sounds = [
        make_sound(7, "bonk", emoji="🔨", position=1),
        make_sound(3, "**bold**", emoji="❤️", position=4),
        make_sound(12, "<#1>", emoji="🏳️‍🌈", position=9),
    ]
    buttons = _buttons(render_view(sounds))
    assert [b.custom_id for b in buttons] == ["panda:play:7", "panda:play:3", "panda:play:12"]
    # Labels are plain text: names go in unescaped.
    assert [b.label for b in buttons] == ["bonk", "**bold**", "<#1>"]
    assert [str(b.emoji) for b in buttons] == ["🔨", "❤️", "🏳️‍🌈"]
    assert all(b.style is discord.ButtonStyle.secondary for b in buttons)


def test_custom_ids_match_the_persistent_template() -> None:
    template = re.compile(r"panda:play:(?P<sound_id>[0-9]+)")
    [button] = _buttons(render_view([make_sound(42, position=1)]))
    match = template.fullmatch(button.custom_id or "")
    assert match is not None and match["sound_id"] == "42"


def test_more_than_25_is_capped() -> None:
    sounds = [make_sound(i, position=i) for i in range(1, 28)]
    assert len(_buttons(render_view(sounds))) == 25


async def test_from_custom_id_recovers_the_sound_id() -> None:
    match = re.fullmatch(r"panda:play:(?P<sound_id>[0-9]+)", "panda:play:99")
    item = await PlayButton.from_custom_id(None, None, match)  # type: ignore[arg-type]
    assert item.sound_id == 99


class FakeVoiceError(Exception):
    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class FakeVoice:
    def __init__(self, error: Exception | None = None) -> None:
        self.played: list[tuple[Any, int]] = []
        self.error = error

    async def play(self, channel: Any, sound_id: int) -> None:
        self.played.append((channel, sound_id))
        if self.error is not None:
            raise self.error


@pytest.fixture
def fake_voice_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # Keeps these tests about the board's handling, not the voice module's errors.
    monkeypatch.setattr(board_module, "VoiceError", FakeVoiceError)


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


def _active_sound(db: Database) -> int:
    sound_id = db.add_sound(name="bonk", emoji="🔨", duration_ms=900, added_by=1)
    db.activate(sound_id)
    return sound_id


def _in_voice(channel: Any = "vc") -> FakeUser:
    return FakeUser(voice=SimpleNamespace(channel=channel))


async def test_click_plays_after_deferring(db: Database) -> None:
    bot = FakeBot(db)
    bot.voice = FakeVoice()
    sound_id = _active_sound(db)
    interaction = FakeInteraction(bot, user=_in_voice("general"))
    await handle_click(interaction, sound_id)  # type: ignore[arg-type]
    assert interaction.response.deferred == {}
    assert interaction.response.sent == []
    assert bot.voice.played == [("general", sound_id)]
    assert interaction.followup.sent == []


async def test_click_on_inactive_sound(db: Database) -> None:
    bot = FakeBot(db)
    bot.voice = FakeVoice()
    sound_id = db.add_sound(name="bonk", emoji="🔨", duration_ms=900, added_by=1)
    interaction = FakeInteraction(bot, user=_in_voice())
    await handle_click(interaction, sound_id)  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (NOT_ON_BOARD, True)
    assert NOT_ON_BOARD == "That sound isn't on the board any more."
    assert bot.voice.played == []


async def test_click_on_removed_sound(db: Database) -> None:
    bot = FakeBot(db)
    bot.voice = FakeVoice()
    interaction = FakeInteraction(bot, user=_in_voice())
    await handle_click(interaction, 12345)  # type: ignore[arg-type]
    assert interaction.response.sent[0].content == NOT_ON_BOARD


@pytest.mark.parametrize("voice", [None, SimpleNamespace(channel=None)])
async def test_click_outside_voice(db: Database, voice: Any) -> None:
    bot = FakeBot(db)
    bot.voice = FakeVoice()
    interaction = FakeInteraction(bot, user=FakeUser(voice=voice))
    await handle_click(interaction, _active_sound(db))  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (JOIN_VOICE_FIRST, True)
    assert JOIN_VOICE_FIRST == "Join a voice channel first, then click again."
    assert bot.voice.played == []


@pytest.mark.usefixtures("fake_voice_error")
async def test_voice_error_becomes_ephemeral_followup(db: Database) -> None:
    bot = FakeBot(db)
    bot.voice = FakeVoice(FakeVoiceError("I can't join #general."))
    interaction = FakeInteraction(bot, user=_in_voice())
    await handle_click(interaction, _active_sound(db))  # type: ignore[arg-type]
    assert interaction.response.deferred is not None
    [sent] = interaction.followup.sent
    assert (sent.content, sent.ephemeral) == ("I can't join #general.", True)


async def test_real_voice_error_becomes_ephemeral_followup(db: Database) -> None:
    bot = FakeBot(db)
    bot.voice = FakeVoice(VoiceError("I can only play in regular voice channels."))
    interaction = FakeInteraction(bot, user=_in_voice())
    await handle_click(interaction, _active_sound(db))  # type: ignore[arg-type]
    [sent] = interaction.followup.sent
    assert (sent.content, sent.ephemeral) == (
        "I can only play in regular voice channels.",
        True,
    )


async def test_failure_before_deferring_gets_the_catch_all(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(sound_id: int) -> None:
        raise RuntimeError("database is locked")

    monkeypatch.setattr(db, "get_sound", broken)
    interaction = FakeInteraction(FakeBot(db), user=_in_voice())
    await PlayButton(1).callback(interaction)  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert (sent.content, sent.ephemeral) == (SOMETHING_WENT_WRONG, True)


async def test_unexpected_error_is_answered_generically(db: Database) -> None:
    bot = FakeBot(db)
    bot.voice = FakeVoice(RuntimeError("boom"))
    interaction = FakeInteraction(bot, user=_in_voice())
    await handle_click(interaction, _active_sound(db))  # type: ignore[arg-type]
    [sent] = interaction.followup.sent
    assert (sent.content, sent.ephemeral) == (PLAY_FAILED, True)
    assert PLAY_FAILED == "Something went wrong playing that sound."


class FakeMessage:
    def __init__(self, message_id: int, author_id: int = 1) -> None:
        self.id = message_id
        self.author = SimpleNamespace(id=author_id)
        self.deleted = False

    async def delete(self) -> None:
        self.deleted = True


class FakePartial:
    def __init__(self, channel: FakeChannel, message_id: int) -> None:
        self._channel = channel
        self.id = message_id

    async def edit(self, **kwargs: Any) -> None:
        if self.id not in self._channel.existing:
            raise not_found()
        self._channel.check(kwargs.get("view"))
        self._channel.edits.append((self.id, kwargs))


class FakeChannel:
    def __init__(self, existing: set[int] | None = None) -> None:
        self.existing = existing or set()
        self.edits: list[tuple[int, dict[str, Any]]] = []
        self.sends: list[tuple[str, dict[str, Any]]] = []
        self.history_messages: list[FakeMessage] = []
        self.next_id = 1000
        self.send_error: Exception | None = None
        self.reject_emoji = False

    def check(self, view: Any) -> None:
        if self.reject_emoji and view is not None:
            if any(b.emoji is not None for b in _buttons(view)):
                raise bad_request()

    def get_partial_message(self, message_id: int) -> FakePartial:
        return FakePartial(self, message_id)

    async def send(self, content: str, **kwargs: Any) -> FakeMessage:
        if self.send_error is not None:
            raise self.send_error
        self.check(kwargs.get("view"))
        self.next_id += 1
        self.existing.add(self.next_id)
        self.sends.append((content, kwargs))
        return FakeMessage(self.next_id)

    async def history(self, limit: int) -> Any:
        for message in self.history_messages[:limit]:
            yield message


@pytest.fixture
def channel(monkeypatch: pytest.MonkeyPatch) -> FakeChannel:
    fake = FakeChannel()
    monkeypatch.setattr(Board, "_channel", lambda self: fake)
    return fake


async def test_start_posts_a_new_board_when_none_is_stored(
    db: Database, channel: FakeChannel
) -> None:
    board = Board(FakeBot(db))
    await board.start()
    [(content, kwargs)] = channel.sends
    assert content.startswith(HEADER) and "No sounds on the board yet." in content
    assert kwargs["view"] is None
    assert db.get_setting(BOARD_MESSAGE_KEY) == "1001"


async def test_refresh_edits_the_stored_message_in_place(
    db: Database, channel: FakeChannel
) -> None:
    channel.existing.add(77)
    db.set_setting(BOARD_MESSAGE_KEY, "77")
    sound_id = _active_sound(db)
    await Board(FakeBot(db)).refresh()
    assert channel.sends == []
    [(message_id, kwargs)] = channel.edits
    assert message_id == 77
    assert [b.custom_id for b in _buttons(kwargs["view"])] == [f"panda:play:{sound_id}"]


async def test_refresh_reposts_a_deleted_board(db: Database, channel: FakeChannel) -> None:
    db.set_setting(BOARD_MESSAGE_KEY, "77")
    await Board(FakeBot(db)).refresh()
    assert len(channel.sends) == 1
    assert db.get_setting(BOARD_MESSAGE_KEY) == "1001"


async def test_refresh_swallows_api_errors(db: Database, channel: FakeChannel) -> None:
    channel.send_error = forbidden()
    await Board(FakeBot(db)).refresh()
    assert db.get_setting(BOARD_MESSAGE_KEY) is None


async def test_rejected_edit_falls_back_to_label_only_buttons(
    db: Database, channel: FakeChannel, caplog: pytest.LogCaptureFixture
) -> None:
    channel.existing.add(77)
    channel.reject_emoji = True
    db.set_setting(BOARD_MESSAGE_KEY, "77")
    sound_id = _active_sound(db)
    await Board(FakeBot(db)).refresh()
    [(message_id, kwargs)] = channel.edits
    assert message_id == 77
    [button] = _buttons(kwargs["view"])
    assert (button.custom_id, button.label, button.emoji) == (
        f"panda:play:{sound_id}",
        "bonk",
        None,
    )
    errors = [r.getMessage() for r in caplog.records if r.levelname == "ERROR"]
    assert any("🔨 'bonk'" in e for e in errors)


async def test_rejected_post_falls_back_to_label_only_buttons(
    db: Database, channel: FakeChannel
) -> None:
    channel.reject_emoji = True
    _active_sound(db)
    await Board(FakeBot(db)).start()
    [(_, kwargs)] = channel.sends
    assert [b.emoji for b in _buttons(kwargs["view"])] == [None]
    assert db.get_setting(BOARD_MESSAGE_KEY) == "1001"


async def test_other_errors_are_not_retried(db: Database, channel: FakeChannel) -> None:
    channel.send_error = forbidden()
    _active_sound(db)
    calls = 0
    real_send = channel.send

    async def counting_send(content: str, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        return await real_send(content, **kwargs)

    channel.send = counting_send  # type: ignore[method-assign]
    await Board(FakeBot(db)).refresh()
    assert calls == 1


def test_label_only_rendering() -> None:
    sounds = [make_sound(1, "a", position=1), make_sound(2, "b", position=2)]
    buttons = _buttons(render_view(sounds, with_emoji=False))
    assert [(b.label, b.emoji, b.custom_id) for b in buttons] == [
        ("a", None, "panda:play:1"),
        ("b", None, "panda:play:2"),
    ]


async def test_deleting_the_board_message_reposts_it(
    db: Database, channel: FakeChannel
) -> None:
    db.set_setting(BOARD_MESSAGE_KEY, "77")
    board = Board(FakeBot(db))
    await board.on_raw_message_delete(SimpleNamespace(message_id=5))  # type: ignore[arg-type]
    assert channel.sends == []
    await board.on_raw_message_delete(SimpleNamespace(message_id=77))  # type: ignore[arg-type]
    assert len(channel.sends) == 1


async def test_bulk_delete_including_the_board_reposts_it(
    db: Database, channel: FakeChannel
) -> None:
    db.set_setting(BOARD_MESSAGE_KEY, "77")
    board = Board(FakeBot(db))
    await board.on_raw_bulk_message_delete(SimpleNamespace(message_ids={1, 77}))  # type: ignore[arg-type]
    assert len(channel.sends) == 1


async def test_start_deletes_everything_but_the_board(
    db: Database, channel: FakeChannel
) -> None:
    channel.existing.add(77)
    db.set_setting(BOARD_MESSAGE_KEY, "77")
    board_msg = FakeMessage(77)
    old_board = FakeMessage(60)
    someone_else = FakeMessage(61, author_id=999)
    channel.history_messages = [board_msg, old_board, someone_else]
    await Board(FakeBot(db)).start()
    assert old_board.deleted
    assert someone_else.deleted
    assert not board_msg.deleted


class PostedMessage(FakeMessage):
    def __init__(self, message_id: int, channel_id: int, author_id: int) -> None:
        super().__init__(message_id, author_id)
        self.channel = SimpleNamespace(id=channel_id)


@pytest.mark.parametrize(
    ("channel_id", "author_id", "deleted"),
    [
        (500, 999, True),  # a member, or an admin bypassing the channel's permissions
        (500, 1, False),  # Panda posting a new board
        (501, 999, False),  # any other channel
    ],
)
async def test_messages_in_the_board_channel_are_deleted(
    db: Database, channel_id: int, author_id: int, deleted: bool
) -> None:
    db.set_setting(BOARD_CHANNEL_KEY, "500")
    message = PostedMessage(90, channel_id, author_id)
    await Board(FakeBot(db)).on_message(message)  # type: ignore[arg-type]
    assert message.deleted is deleted


async def test_no_board_channel_is_logged_not_raised(db: Database) -> None:
    bot = FakeBot(db)
    bot.get_channel = lambda channel_id: None  # type: ignore[attr-defined]
    await Board(bot).start()
    await Board(bot).refresh()

