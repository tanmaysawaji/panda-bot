"""blackjackpic.py: the picture, names it can't draw, and the hidden card."""

from __future__ import annotations

import io
from typing import Any

import pytest
from PIL import Image, ImageFont

from panda import blackjackpic
from panda.blackjackpic import Chair, draw, drawable, name_font

FULL = [
    Chair("Ann", "ann", 1000, (("K", "s"), ("9", "h")), "Stand"),
    Chair("Bob", "bob", 500, (("2", "c"),) * 7, "Bust", -500),
    Chair("A very long name that can never fit", "cat", 100, (("A", "d"), ("K", "d")),
          "Blackjack!", 150),
    None,
]


def picture(png: bytes) -> Image.Image:
    return Image.open(io.BytesIO(png)).convert("RGB")


@pytest.mark.parametrize("turn", [-1, 0, 3])
def test_every_kind_of_table_is_drawn(turn: int) -> None:
    for chairs, dealer in (([None] * 4, []), (FULL, [("K", "h"), None])):
        assert picture(draw(chairs, dealer, turn, "Ready")).size == (1000, 640)


def test_the_turn_is_marked_and_the_hidden_card_is_drawn_face_down() -> None:
    plain = draw(FULL, [("K", "h"), None], -1, "Ready")
    assert draw(FULL, [("K", "h"), None], 0, "Ready") != plain
    face_down = picture(plain)
    face_up = picture(draw(FULL, [("K", "h"), ("A", "s")], -1, "Ready"))
    assert face_down.tobytes() != face_up.tobytes()
    # The red back of the second dealer card.
    assert (0xA3, 0x22, 0x3D) in {c for _, c in face_down.crop((470, 62, 600, 215)).getcolors(9999)}


@pytest.mark.parametrize("font", [None, "default"])
def test_characters_the_font_lacks_are_left_out(font: str | None) -> None:
    used: Any = name_font(30) if font is None else ImageFont.load_default(30)
    assert drawable("Ann \U0010fffd", "ann", used) == "Ann"
    assert drawable("A\u200dn\ufe0fn", "ann", used) == "Ann"
    assert drawable("\U0001f43c\U0001f43c", "panda_fan", used) == "panda_fan"
    assert drawable("  ", "ann", used) == "ann"


def test_pillows_own_font_stands_in_without_dejavu(monkeypatch: pytest.MonkeyPatch) -> None:
    real = ImageFont.truetype

    def only_bundled(font: Any, *args: Any, **kwargs: Any) -> Any:
        if isinstance(font, str):
            raise OSError("no such font")
        return real(font, *args, **kwargs)

    monkeypatch.setattr(blackjackpic.ImageFont, "truetype", only_bundled)
    assert name_font(30).getname()[0] != "DejaVu Sans"
    assert picture(draw(FULL, [], -1, "Ready")).size == (1000, 640)
