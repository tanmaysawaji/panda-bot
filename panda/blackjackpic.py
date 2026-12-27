"""The picture of the blackjack table. Drawing blocks, so call `draw` in a thread.

It is never given the dealer's hidden card: that one arrives as None and is drawn face down.
"""

from __future__ import annotations

import io
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from .cards import Card, total

SCALE = 2
GOLD, FELT, DARK = "#efc05a", "#14593f", "#0b3526"
WIN, LOSS, EVEN = "#1f9d55", "#c4203b", "#e5e7ea"
NAME_SIZE = 31
NAME_ROOM = 212
# A code point no font has, so what it draws is the font's "no glyph" box.
_NO_GLYPH = "\U0010fffe"

SHAPES = {
    "h": "50 88 20 62 8 46 8 30 8 15 19 8 29 8 39 8 47 14 50 24 53 14 61 8 71 8 81 8 92 15 92 30 "
    "92 46 80 62 50 88",
    "s": "50 8 64 28 92 42 92 62 92 76 82 82 73 82 65 82 58 78 54 71 55 82 59 89 65 94 "
    "55 94 45 94 35 94 41 89 45 82 46 71 42 78 35 82 27 82 18 82 8 76 8 62 8 42 36 28 50 8",
}


@dataclass(frozen=True)
class Chair:
    """What one taken chair shows. `won` colours the label: above, below or at zero."""

    name: str
    username: str
    bet: int = 0
    hand: tuple[Card, ...] = ()
    label: str = ""
    won: int = 0


def _curve(text: str) -> list[tuple[float, float]]:
    n = [float(v) for v in text.split()]
    p = list(zip(n[::2], n[1::2], strict=True))
    out = []
    for i in range(0, len(p) - 1, 3):
        a, b, c, d = p[i : i + 4]
        for k in range(13):
            t = k / 12
            w = ((1 - t) ** 3, 3 * t * (1 - t) ** 2, 3 * t * t * (1 - t), t**3)
            out.append(
                (sum(w[j] * q[0] for j, q in enumerate((a, b, c, d))),
                 sum(w[j] * q[1] for j, q in enumerate((a, b, c, d))))
            )
    return out


def name_font(size: int) -> Any:
    """DejaVu Sans if the system has it, since names use more than Pillow's own font holds."""
    try:
        return ImageFont.truetype("DejaVuSans.ttf", size)
    except OSError:
        return ImageFont.load_default(size)


def _glyph(font: Any, char: str) -> tuple[tuple[int, int], bytes]:
    mask = font.getmask(char)
    return mask.size, bytes(mask)


def drawable(name: str, username: str, font: Any) -> str:
    """`name` without the characters `font` can't draw; the username if nothing is left."""
    missing = _glyph(font, _NO_GLYPH)
    for text in (name, username):
        kept = "".join(
            c for c in text
            # Joiners and variation selectors draw nothing, or a box, on their own.
            if unicodedata.category(c) not in ("Cc", "Cf")
            and not "\ufe00" <= c <= "\ufe0f"
            and (c.isspace() or _glyph(font, c) != missing)
        ).strip()
        if kept:
            return " ".join(kept.split())
    return "?"


class _Pen:
    def __init__(self) -> None:
        self.image = Image.new("RGB", (1000 * SCALE, 640 * SCALE), "#4a2617")
        self.d = ImageDraw.Draw(self.image)

    def box(self, x: float, y: float, w: float, h: float, r: float, fill: str | None,
            line: str | None = None, width: int = 0) -> None:
        self.d.rounded_rectangle(
            [x * SCALE, y * SCALE, (x + w) * SCALE, (y + h) * SCALE], r * SCALE, fill, line,
            width * SCALE,
        )

    def text(self, x: float, y: float, text: str, size: int, fill: str, anchor: str = "mm",
             bold: bool = True, room: float = 0, font: Any = None) -> None:
        font = font or ImageFont.load_default(size * SCALE)
        if room and self.d.textlength(text, font) > room * SCALE:
            dots = "\u2026" if _glyph(font, "\u2026") != _glyph(font, _NO_GLYPH) else "..."
            while text and self.d.textlength(text + dots, font) > room * SCALE:
                text = text[:-1]
            text += dots
        self.d.text((x * SCALE, y * SCALE), text, fill, font, anchor,
                    stroke_width=SCALE // 2 if bold else 0, stroke_fill=fill)

    def suit(self, x: float, y: float, size: float, s: str, fill: str) -> None:
        def at(points: Any) -> list[tuple[float, float]]:
            return [((x + px * size / 100) * SCALE, (y + py * size / 100) * SCALE)
                    for px, py in points]

        if s == "d":
            self.d.polygon(at([(50, 6), (86, 50), (50, 94), (14, 50)]), fill)
        elif s == "c":
            for cx, cy in ((50, 28), (28, 57), (72, 57)):
                self.d.ellipse([*at([(cx - 21, cy - 21)])[0], *at([(cx + 21, cy + 21)])[0]], fill)
            self.d.polygon(at([(46, 40), (54, 40), (56, 80), (66, 94), (34, 94), (44, 80)]), fill)
        else:
            self.d.polygon(at(_curve(SHAPES[s])), fill)

    def card(self, card: Card | None, x: float, y: float, w: float) -> None:
        h = w * 1.42
        self.box(x + 3, y + 5, w, h, 10, "#0a3021")
        self.box(x, y, w, h, 10, "#ffffff", "#bdbdbd", 1)
        if card is None:
            self.box(x + 7, y + 7, w - 14, h - 14, 6, "#a3223d")
            return
        ink = LOSS if card[1] in "hd" else "#17181c"
        self.text(x + 8, y + 6, card[0], int(w * 0.44), ink, "la")
        self.suit(x + w * 0.36, y + h * 0.48, w * 0.56, card[1], ink)

    def fan(self, hand: Sequence[Card | None], cx: float, y: float, w: float,
            room: float) -> None:
        step = min(w * 0.56, (room - w) / (len(hand) - 1)) if len(hand) > 1 else 0
        left = cx - (w + step * (len(hand) - 1)) / 2
        for i, card in enumerate(hand):
            self.card(card, left + i * step, y, w)

    def pill(self, x: float, y: float, text: str, bg: str, ink: str, size: int = 28) -> None:
        w = self.d.textlength(text, ImageFont.load_default(size * SCALE)) / SCALE + 30
        self.box(x - w / 2, y - size * 0.72, w, size * 1.44, size * 0.72, bg)
        self.text(x, y, text, size, ink)


def draw(
    chairs: Sequence[Chair | None], dealer: Sequence[Card | None], turn: int, no_bet: str
) -> bytes:
    """The table as a PNG. `turn` is the chair to highlight, -1 for none, and `no_bet` is
    written under a member who has nothing on the hand."""
    pen = _Pen()
    pen.box(16, 16, 968, 608, 70, "#6d3b22")
    pen.box(34, 34, 932, 572, 56, FELT)
    if dealer:
        pen.fan(dealer, 500, 62, 104, 420)
        seen = [c for c in dealer if c is not None]
        pen.pill(500, 236, f"Dealer {total(seen)}", DARK, "#ffffff", 30)
    else:
        pen.text(500, 130, "Blackjack pays 3 to 2", 42, GOLD)
        pen.text(500, 184, "Dealer stops at 17", 30, "#cfe5da", bold=False)
    font = name_font(NAME_SIZE * SCALE)
    for i, chair in enumerate(chairs):
        x, y = 145 + 237 * i, 336
        if chair is None:
            pen.box(x - 52, y + 4, 104, 140, 12, None, "#6fae93", 3)
            pen.text(x, y + 182, "Free chair", 28, "#a9d0be", bold=False)
            continue
        if i == turn:
            pen.box(x - 114, y - 22, 228, 258, 20, DARK, GOLD, 6)
        if chair.hand:
            pen.fan(chair.hand, x, y, 96, 204)
            pen.pill(x + 74, y + 2, str(total(list(chair.hand))), DARK, "#ffffff")
            if chair.label:
                bg = WIN if chair.won > 0 else LOSS if chair.won < 0 else EVEN
                pen.pill(x, y + 112, chair.label, bg, "#ffffff" if chair.won else "#17181c")
        else:
            pen.box(x - 48, y, 96, 136, 10, "#0f4a34")
        name = drawable(chair.name, chair.username, font)
        pen.text(x, y + 168, name, NAME_SIZE, "#ffffff", room=NAME_ROOM, font=font)
        pen.text(x, y + 206, f"Bet {chair.bet:,}" if chair.bet else no_bet, 28, GOLD, bold=False)
    out = io.BytesIO()
    pen.image.reduce(SCALE).save(out, "PNG")
    return out.getvalue()
