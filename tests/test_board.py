"""board.py: rendering, the click handler and the board message lifecycle."""

from __future__ import annotations

import asyncio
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
    JOIN_VOICE_FIRST,
    NOT_ON_BOARD,
    PLAY_FAILED,
    Board,
    PlayButton,
    handle_click,
    message_key,
    render_content,
    render_view,
)
from panda.checks import SOMETHING_WENT_WRONG
from panda.db import BOARDS, Database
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

INSTRUCTIONS = "Click a sound to play it in your voice channel."
EMPTY = "No sounds on this board yet."


def _buttons(view: discord.ui.View | None) -> list[discord.ui.Button[Any]]:
    assert view is not None
    items = list(view.children)
    assert all(isinstance(i, PlayButton) for i in items)
    return [i.item for i in items]  # type: ignore[attr-defined]


def test_empty_board_has_no_components() -> None:
    assert render_view([]) is None


@pytest.mark.parametrize(
    ("board", "has_sounds", "expected"),
    [
        ("memes", True, f"**Memes**\n{INSTRUCTIONS}"),
        ("memes", False, f"**Memes**\n{INSTRUCTIONS}\n{EMPTY}"),
        ("movies", True, "**Movies**"),
        ("movies", False, f"**Movies**\n{EMPTY}"),
        ("rap", True, "**Rap**"),
        ("sports", False, f"**Sports**\n{EMPTY}"),
    ],
)
def test_board_content(board: str, has_sounds: bool, expected: str) -> None:
    assert render_content(board, has_sounds) == expected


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


def _active_sound(db: Database, board: str = "memes", name: str = "bonk") -> int:
    sound_id = db.add_sound(name=name, emoji="🔨", duration_ms=900, added_by=1)
    db.activate(sound_id, board)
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

    async def delete(self) -> None:
        if self.id not in self._channel.existing:
            raise not_found()
        self._channel.existing.discard(self.id)
        self._channel.deletes.append(self.id)
        if self._channel.on_delete is not None:
            self._channel.on_delete(self.id)
            await asyncio.sleep(0)


class FakeChannel:
    """Posted messages get increasing ids; edits and deletes of gone ones raise NotFound."""

    def __init__(self, existing: set[int] | None = None) -> None:
        self.existing = existing or set()
        self.edits: list[tuple[int, dict[str, Any]]] = []
        self.deletes: list[int] = []
        self.sends: list[tuple[str, dict[str, Any]]] = []
        self.history_messages: list[FakeMessage] = []
        self.next_id = 1000
        self.send_error: Exception | None = None
        self.reject_emoji = False
        # Called with each deleted id, as Discord's delete event would be, while the delete runs.
        self.on_delete: Any = None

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


def _store(db: Database, channel: FakeChannel, ids: list[int | None]) -> None:
    """Store message ids per board (None leaves it unset), as existing messages."""
    for board, message_id in zip(BOARDS, ids):
        if message_id is not None:
            channel.existing.add(message_id)
            db.set_setting(message_key(board), str(message_id))


def _stored(db: Database) -> list[str | None]:
    return [db.get_setting(message_key(b)) for b in BOARDS]


def _titles(channel: FakeChannel) -> list[str]:
    return [content.split("\n")[0] for content, _ in channel.sends]


INTACT = [101, 102, 103, 104]


async def test_start_posts_all_four_in_order_when_none_is_stored(
    db: Database, channel: FakeChannel
) -> None:
    await Board(FakeBot(db)).start()
    assert _titles(channel) == ["**Memes**", "**Movies**", "**Rap**", "**Sports**"]
    assert _stored(db) == ["1001", "1002", "1003", "1004"]
    contents = [c for c, _ in channel.sends]
    assert contents[0] == f"**Memes**\n{INSTRUCTIONS}\n{EMPTY}"
    assert contents[1] == f"**Movies**\n{EMPTY}"
    assert all(kwargs["view"] is None for _, kwargs in channel.sends)


async def test_start_with_only_memes_stored_reposts_everything(
    db: Database, channel: FakeChannel
) -> None:
    # The first start after the upgrade: today's message is Memes', the rest are missing.
    _store(db, channel, [77, None, None, None])
    sound_id = _active_sound(db, "rap")
    await Board(FakeBot(db)).start()
    assert channel.deletes == [77]
    assert channel.edits == []
    assert _titles(channel) == ["**Memes**", "**Movies**", "**Rap**", "**Sports**"]
    assert _stored(db) == ["1001", "1002", "1003", "1004"]
    rap_view = channel.sends[2][1]["view"]
    assert [b.custom_id for b in _buttons(rap_view)] == [f"panda:play:{sound_id}"]
    assert 77 not in channel.existing


async def test_start_with_an_intact_layout_edits_each_board_once(
    db: Database, channel: FakeChannel
) -> None:
    _store(db, channel, INTACT)
    await Board(FakeBot(db)).start()
    assert channel.sends == [] and channel.deletes == []
    assert [mid for mid, _ in channel.edits] == INTACT
    assert _stored(db) == [str(i) for i in INTACT]


async def test_refresh_edits_only_the_board_that_changed(
    db: Database, channel: FakeChannel
) -> None:
    _store(db, channel, INTACT)
    board = Board(FakeBot(db))
    await board.start()
    channel.edits.clear()
    await board.refresh()
    assert channel.edits == []
    sound_id = _active_sound(db, "rap")
    await board.refresh()
    [(message_id, kwargs)] = channel.edits
    assert message_id == 103
    assert [b.custom_id for b in _buttons(kwargs["view"])] == [f"panda:play:{sound_id}"]
    assert kwargs["content"] == "**Rap**"
    assert channel.sends == []


async def test_a_rename_is_an_edit(db: Database, channel: FakeChannel) -> None:
    _store(db, channel, INTACT)
    sound_id = _active_sound(db, "memes")
    board = Board(FakeBot(db))
    await board.start()
    channel.edits.clear()
    db.rename_sound(sound_id, "boink")
    await board.refresh()
    [(message_id, kwargs)] = channel.edits
    assert message_id == 101
    assert [b.label for b in _buttons(kwargs["view"])] == ["boink"]


async def test_ids_out_of_order_trigger_a_repost(
    db: Database, channel: FakeChannel
) -> None:
    _store(db, channel, [101, 104, 103, 105])
    await Board(FakeBot(db)).refresh()
    assert sorted(channel.deletes) == [101, 103, 104, 105]
    assert channel.edits == []
    assert _titles(channel) == ["**Memes**", "**Movies**", "**Rap**", "**Sports**"]
    ids = [int(i) for i in _stored(db)]  # type: ignore[arg-type]
    assert ids == sorted(ids) and len(set(ids)) == 4


async def test_equal_ids_are_not_an_intact_layout(
    db: Database, channel: FakeChannel
) -> None:
    _store(db, channel, [101, 102, 102, 104])
    await Board(FakeBot(db)).refresh()
    assert len(channel.sends) == 4


async def test_not_found_on_an_edit_reposts_all_four(
    db: Database, channel: FakeChannel
) -> None:
    _store(db, channel, INTACT)
    channel.existing.discard(102)
    await Board(FakeBot(db)).refresh()
    assert sorted(channel.deletes) == [101, 103, 104]
    assert _titles(channel) == ["**Memes**", "**Movies**", "**Rap**", "**Sports**"]
    assert _stored(db) == ["1001", "1002", "1003", "1004"]


async def test_after_a_repost_the_next_refresh_edits_nothing(
    db: Database, channel: FakeChannel
) -> None:
    board = Board(FakeBot(db))
    await board.start()
    await board.refresh()
    assert channel.edits == []


async def test_refresh_swallows_api_errors(db: Database, channel: FakeChannel) -> None:
    channel.send_error = forbidden()
    await Board(FakeBot(db)).refresh()
    assert _stored(db) == [None] * 4


async def test_a_failed_post_stops_before_later_boards(
    db: Database, channel: FakeChannel
) -> None:
    real_send = channel.send
    calls = 0

    async def flaky(content: str, **kwargs: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise forbidden()
        return await real_send(content, **kwargs)

    channel.send = flaky  # type: ignore[method-assign]
    board = Board(FakeBot(db))
    await board.refresh()
    assert calls == 2
    assert _stored(db) == ["1001", None, None, None]
    # The next refresh sees a broken layout and starts over, in order.
    channel.send = real_send  # type: ignore[method-assign]
    await board.refresh()
    assert _titles(channel)[-4:] == ["**Memes**", "**Movies**", "**Rap**", "**Sports**"]
    ids = [int(i) for i in _stored(db)]  # type: ignore[arg-type]
    assert ids == sorted(ids)


async def test_rejected_edit_falls_back_to_label_only_buttons(
    db: Database, channel: FakeChannel, caplog: pytest.LogCaptureFixture
) -> None:
    _store(db, channel, INTACT)
    channel.reject_emoji = True
    sound_id = _active_sound(db, "rap")
    await Board(FakeBot(db)).refresh()
    [(message_id, kwargs)] = [e for e in channel.edits if e[1]["view"] is not None]
    assert message_id == 103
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
    _active_sound(db, "movies")
    await Board(FakeBot(db)).start()
    assert len(channel.sends) == 4
    movies_view = channel.sends[1][1]["view"]
    assert [b.emoji for b in _buttons(movies_view)] == [None]
    assert _stored(db) == ["1001", "1002", "1003", "1004"]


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


@pytest.mark.parametrize("index", range(4))
async def test_deleting_any_board_message_reposts_all_four_in_order(
    db: Database, channel: FakeChannel, index: int
) -> None:
    _store(db, channel, INTACT)
    board = Board(FakeBot(db))
    await board.on_raw_message_delete(SimpleNamespace(message_id=5))  # type: ignore[arg-type]
    assert channel.sends == []
    channel.existing.discard(INTACT[index])
    await board.on_raw_message_delete(SimpleNamespace(message_id=INTACT[index]))  # type: ignore[arg-type]
    assert _titles(channel) == ["**Memes**", "**Movies**", "**Rap**", "**Sports**"]
    assert sorted(channel.deletes) == sorted(set(INTACT) - {INTACT[index]})
    assert _stored(db) == ["1001", "1002", "1003", "1004"]


async def test_bulk_delete_including_a_board_reposts_all_four(
    db: Database, channel: FakeChannel
) -> None:
    _store(db, channel, INTACT)
    board = Board(FakeBot(db))
    await board.on_raw_bulk_message_delete(SimpleNamespace(message_ids={1, 103}))  # type: ignore[arg-type]
    assert len(channel.sends) == 4
    assert _stored(db) == ["1001", "1002", "1003", "1004"]


async def test_the_delete_events_of_a_repost_do_not_cause_another(
    db: Database, channel: FakeChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(db, channel, [101, 105, 103, 104])
    board = Board(FakeBot(db))
    events: list[asyncio.Task[None]] = []

    def deliver(message_id: int) -> None:
        payload = SimpleNamespace(message_id=message_id)
        events.append(asyncio.ensure_future(board.on_raw_message_delete(payload)))  # type: ignore[arg-type]

    channel.on_delete = deliver
    real_refresh = board.refresh
    refreshes = 0

    async def counting_refresh() -> None:
        nonlocal refreshes
        refreshes += 1
        await real_refresh()

    monkeypatch.setattr(board, "refresh", counting_refresh)
    await board.refresh()
    await asyncio.gather(*events)
    assert len(events) == 4
    assert refreshes == 1
    assert len(channel.sends) == 4
    assert _stored(db) == ["1001", "1002", "1003", "1004"]


async def test_a_failed_repost_is_retried_once_later(
    db: Database, channel: FakeChannel
) -> None:
    board = Board(FakeBot(db), retry_delay=0)
    channel.send_error = forbidden()
    await board.refresh()
    assert _stored(db) == [None] * 4
    channel.send_error = None
    assert board._retry is not None
    await board._retry
    assert _titles(channel) == ["**Memes**", "**Movies**", "**Rap**", "**Sports**"]
    assert board._retry is None


async def test_only_one_retry_is_pending_and_close_cancels_it(
    db: Database, channel: FakeChannel
) -> None:
    board = Board(FakeBot(db), retry_delay=3600)
    channel.send_error = forbidden()
    await board.refresh()
    first = board._retry
    await board.refresh()
    assert first is not None and board._retry is first
    await board.close()
    assert first.cancelled()
    assert board._retry is None


async def test_a_successful_repost_schedules_no_retry(
    db: Database, channel: FakeChannel
) -> None:
    board = Board(FakeBot(db), retry_delay=0)
    await board.refresh()
    assert board._retry is None


async def test_recheck_edits_all_four_even_when_nothing_changed(
    db: Database, channel: FakeChannel
) -> None:
    board = Board(FakeBot(db))
    await board.start()
    await board.refresh()
    assert channel.edits == []
    await board.recheck()
    assert sorted(i for i, _ in channel.edits) == [1001, 1002, 1003, 1004]


async def test_recheck_reposts_when_a_message_went_missing(
    db: Database, channel: FakeChannel
) -> None:
    board = Board(FakeBot(db))
    await board.start()
    channel.existing.discard(1003)
    await board.recheck()
    assert len(channel.sends) == 8
    assert _stored(db) == ["1005", "1006", "1007", "1008"]


async def test_a_key_cleared_mid_publish_does_not_edit_message_zero(
    db: Database, channel: FakeChannel, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(db, channel, INTACT)
    board = Board(FakeBot(db))
    real_edit = FakePartial.edit

    async def edit_and_lose_a_key(self: FakePartial, **kwargs: Any) -> None:
        await real_edit(self, **kwargs)
        db.delete_setting(message_key("sports"))

    monkeypatch.setattr(FakePartial, "edit", edit_and_lose_a_key)
    await board.refresh()
    assert [i for i, _ in channel.edits] == INTACT
    assert channel.sends == []


async def test_start_deletes_everything_but_the_four_boards(
    db: Database, channel: FakeChannel
) -> None:
    _store(db, channel, INTACT)
    boards = [FakeMessage(i) for i in INTACT]
    stray = FakeMessage(60)
    someone_else = FakeMessage(61, author_id=999)
    channel.history_messages = [*boards, stray, someone_else]
    await Board(FakeBot(db)).start()
    assert stray.deleted and someone_else.deleted
    assert not any(m.deleted for m in boards)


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



def _clicks(db: Database, sound_id: int) -> int:
    row = db._conn.execute(
        "SELECT COALESCE(SUM(clicks), 0) AS n FROM sound_clicks WHERE sound_id = ?", (sound_id,)
    ).fetchone()
    return row["n"]


async def test_a_successful_click_is_counted_on_the_pacific_day(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from datetime import datetime, timezone

    import panda.board as board_module

    # 7pm Pacific on the 24th is already the 25th in UTC, the Pi's own clock.
    instant = datetime(2026, 12, 25, 3, 0, tzinfo=timezone.utc)

    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):  # type: ignore[no-untyped-def,override]
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(board_module, "datetime", Frozen)
    bot = FakeBot(db)
    bot.voice = FakeVoice()
    sound_id = _active_sound(db)
    for _ in range(2):
        await handle_click(FakeInteraction(bot, user=_in_voice()), sound_id)  # type: ignore[arg-type]
    [row] = db._conn.execute("SELECT day, clicks FROM sound_clicks").fetchall()
    assert (row["day"], row["clicks"]) == ("2026-12-24", 2)


@pytest.mark.usefixtures("fake_voice_error")
async def test_a_click_that_does_not_play_is_not_counted(db: Database) -> None:
    bot = FakeBot(db)
    sound_id = _active_sound(db)
    bot.voice = FakeVoice(FakeVoiceError("I can't join #general."))
    await handle_click(FakeInteraction(bot, user=_in_voice()), sound_id)  # type: ignore[arg-type]
    bot.voice = FakeVoice(RuntimeError("boom"))
    await handle_click(FakeInteraction(bot, user=_in_voice()), sound_id)  # type: ignore[arg-type]
    bot.voice = FakeVoice()
    await handle_click(FakeInteraction(bot, user=FakeUser(voice=None)), sound_id)  # type: ignore[arg-type]
    await handle_click(FakeInteraction(bot, user=_in_voice()), 12345)  # type: ignore[arg-type]
    assert _clicks(db, sound_id) == 0


async def test_a_counting_failure_does_not_spoil_the_click(db: Database) -> None:
    bot = FakeBot(db)
    bot.voice = FakeVoice()
    sound_id = _active_sound(db)

    def boom(*_: Any) -> None:
        raise RuntimeError("db is locked")

    db.add_sound_click = boom  # type: ignore[method-assign]
    interaction = FakeInteraction(bot, user=_in_voice())
    await handle_click(interaction, sound_id)  # type: ignore[arg-type]
    assert bot.voice.played == [("vc", sound_id)]
    assert interaction.followup.sent == []
