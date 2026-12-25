"""The /soundboard add argument rules, as pure functions.

Kept free of Discord and the database so the rules can be tested on their own
and reused by anything else that accepts a name or an emoji. Each failure is a
`ValidationError` whose `str()` is the exact sentence the user sees, so the
command layer can reply with `str(exc)` and never restate the wording.
"""

from __future__ import annotations

import unicodedata

import emoji as emoji_lib

MAX_UPLOAD_BYTES = 8 * 1024 * 1024
MAX_NAME_LENGTH = 10

# Control, format, surrogate, private-use and unassigned characters plus line and
# paragraph separators: newlines, and invisible characters that fake a duplicate name.
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cf", "Cs", "Co", "Cn", "Zl", "Zp"})


class ValidationError(ValueError):
    """A user-correctable problem. `str(exc)` is the user-facing message."""

    def __init__(self, message: str) -> None:
        super().__init__(message)
        self.message = message


class FileTooBig(ValidationError):
    def __init__(self) -> None:
        super().__init__("That file is too big. The limit is 8 MB.")


class InvalidName(ValidationError):
    def __init__(self) -> None:
        super().__init__("Names must be 1 to 10 characters.")


class NameTaken(ValidationError):
    """The name collides, case-insensitively, with an existing sound.

    Raised by the command layer's pre-check and by `db.Database.add_sound`
    when the UNIQUE constraint catches a race, so both paths read the same.
    """

    def __init__(self, existing_name: str) -> None:
        super().__init__(f"There's already a sound called {existing_name}.")
        self.existing_name = existing_name


class InvalidEmoji(ValidationError):
    def __init__(self) -> None:
        super().__init__("The emoji must be one standard emoji, like 🐸.")


def check_size(size: int) -> None:
    """Refuse uploads over 8 MiB, judged from the attachment's declared size."""
    if size > MAX_UPLOAD_BYTES:
        raise FileTooBig()


def clean_name(raw: str) -> str:
    """Return the stripped, NFC-normalized name, or raise `InvalidName`.

    Length is counted in code points after normalization, so a name typed with
    combining accents counts the same as its precomposed form.
    """
    name = unicodedata.normalize("NFC", raw.strip())
    if not 1 <= len(name) <= MAX_NAME_LENGTH:
        raise InvalidName()
    if any(unicodedata.category(ch) in _FORBIDDEN_CATEGORIES for ch in name):
        raise InvalidName()
    return name


def name_key(name: str) -> str:
    """The form names are compared and stored by for uniqueness.

    `casefold()` of the NFC form: unlike SQLite's NOCASE it folds non-ASCII
    letters too, so "Café" and "CAFÉ" (in any encoding) share one key.
    """
    return unicodedata.normalize("NFC", name).casefold()


_VARIATION_SELECTORS = str.maketrans("", "", "\ufe0e\ufe0f")


def _strip_variation_selectors(text: str) -> str:
    return text.translate(_VARIATION_SELECTORS)


# Keyed by the selector-free form, not "bare or bare + FE0F", so keycaps and ZWJ
# sequences with an inner FE0F (the rainbow flag) resolve too.
_FULLY_QUALIFIED: dict[str, str] = {
    _strip_variation_selectors(e): e
    for e, data in emoji_lib.EMOJI_DATA.items()
    if data["status"] == emoji_lib.STATUS["fully_qualified"]
}


def clean_emoji(raw: str) -> str:
    """Return the emoji in its fully-qualified form, or raise `InvalidEmoji`.

    Whatever variation selectors the user's keyboard added or left out, the
    result is the one form Discord renders as an emoji (U+2764 becomes
    U+2764 U+FE0F). Multi-codepoint emoji (skin tones, ZWJ sequences, flags,
    keycaps) pass; two emoji, text, custom `<:name:id>` emoji and lone
    components such as a skin-tone modifier do not.
    """
    fully_qualified = _FULLY_QUALIFIED.get(_strip_variation_selectors(raw.strip()))
    if fully_qualified is None:
        raise InvalidEmoji()
    return fully_qualified
