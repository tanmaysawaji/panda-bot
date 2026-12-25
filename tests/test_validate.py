"""validate.py: the /soundboard add name and emoji rules."""

from __future__ import annotations

import pytest

from panda.validate import (
    MAX_UPLOAD_BYTES,
    FileTooBig,
    InvalidEmoji,
    InvalidName,
    NameTaken,
    ValidationError,
    check_size,
    clean_emoji,
    clean_name,
    name_key,
)


def test_size_limit() -> None:
    check_size(MAX_UPLOAD_BYTES)
    with pytest.raises(FileTooBig) as exc:
        check_size(MAX_UPLOAD_BYTES + 1)
    assert str(exc.value) == "That file is too big. The limit is 8 MB."


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("a", "a"),
        ("bruh", "bruh"),
        ("abcdefghij", "abcdefghij"),
        ("  bruh  ", "bruh"),
        ("\tbruh\n", "bruh"),
        ("two words", "two words"),
        ("café", "café"),
        ("cafe\u0301", "café"),
        # 10 characters once NFC-composed, 11 code points as typed.
        ("abcdefghe\u0301", "abcdefghé"),
    ],
)
def test_name_accepted(raw: str, expected: str) -> None:
    assert clean_name(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        "   ",
        "abcdefghijk",
        "  abcdefghijk  ",
        "two\nlines",
        "tab\there",
        "bell\x07",
        "nul\x00",
        "zero\u200bwidth",
        "line\u2028sep",
    ],
)
def test_name_rejected(raw: str) -> None:
    with pytest.raises(InvalidName) as exc:
        clean_name(raw)
    assert str(exc.value) == "Names must be 1 to 10 characters."


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("🐸", "🐸"),
        (" 🐸 ", "🐸"),
        ("🐸\ufe0f", "🐸"),
        ("👍🏽", "👍🏽"),
        ("👨\u200d👩\u200d👧", "👨\u200d👩\u200d👧"),
        ("👩🏽\u200d💻", "👩🏽\u200d💻"),
        ("🇬🇧", "🇬🇧"),
        ("🏴\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f",
         "🏴\U000e0067\U000e0062\U000e0073\U000e0063\U000e0074\U000e007f"),
        ("\u2764", "\u2764\ufe0f"),
        ("\u2764\ufe0f", "\u2764\ufe0f"),
        ("\u2764\ufe0e", "\u2764\ufe0f"),
        ("\u00a9", "\u00a9\ufe0f"),
        ("1\ufe0f\u20e3", "1\ufe0f\u20e3"),
        ("1\u20e3", "1\ufe0f\u20e3"),
        ("🏳\u200d🌈", "🏳\ufe0f\u200d🌈"),
    ],
)
def test_emoji_accepted_and_fully_qualified(raw: str, expected: str) -> None:
    assert clean_emoji(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "",
        " ",
        "\ufe0f",
        "🐸🐸",
        "🐸 🐸",
        "a",
        "1",
        "frog",
        "🐸a",
        ":frog:",
        "<:x:123>",
        "<a:x:123>",
        "🏽",
        "🇬",
    ],
)
def test_emoji_rejected(raw: str) -> None:
    with pytest.raises(InvalidEmoji) as exc:
        clean_emoji(raw)
    assert str(exc.value) == "The emoji must be one standard emoji, like 🐸."


def test_name_key() -> None:
    assert name_key("Café") == name_key("CAFÉ") == name_key("cafe\u0301")
    assert name_key("Straße") == name_key("STRASSE")
    assert name_key("bruh") != name_key("bruh2")


def test_name_taken_message() -> None:
    exc = NameTaken("Bruh")
    assert str(exc) == "There's already a sound called Bruh."
    assert exc.existing_name == "Bruh"


def test_all_are_value_errors() -> None:
    for exc in (FileTooBig(), InvalidName(), InvalidEmoji(), NameTaken("x")):
        assert isinstance(exc, ValidationError)
        assert isinstance(exc, ValueError)
        assert exc.message == str(exc)
