"""The price list in #stock-market as pictures, one per type of stock.

A row per stock: its name, its last 24 hours as a small graph with a dashed line at the
price they started from, the price, and what it moved in points and percent. One picture
per type because Discord shrinks a tall one until a phone can't read it. Drawing takes a
noticeable time on the Pi: call `draw` off the event loop.
"""

from __future__ import annotations

import io
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

from PIL import Image, ImageDraw, ImageFont

from . import market

KINDS: dict[str, tuple[str, str]] = {
    "stable": ("Stable", "#4a9bf0"),
    "tech": ("Tech", "#a68bf5"),
    "meme": ("Meme", "#f2a33a"),
    "mystery": ("Mystery", "#3fc1b8"),
}
"""Each type's title and colour, in the order they are listed."""

WIDTH = 1000
# Pillow doesn't smooth lines, so everything is drawn larger and shrunk.
SCALE = 2
HEAD_HEIGHT, ROW_HEIGHT = 66, 76

BACKGROUND, LINE, BASELINE = "#101418", "#2b333b", "#59636d"
TEXT, DIM = "#f1f4f6", "#96a1ab"
UP, DOWN = "#22b573", "#f05d5e"
TINT = {UP: "#143327", DOWN: "#3a2023"}

# Columns: where each one starts or ends, and how wide its words may be.
NAME_X, NAME_ROOM = 28, 345
GRAPH_X, GRAPH_WIDTH = 395, 245
PRICE_RIGHT, PRICE_ROOM = 742, 90
POINTS_RIGHT, POINTS_ROOM = 850, 98
BOX_RIGHT, BOX_ROOM = 972, 116

DESCRIPTION_LIMIT = 1024


@dataclass(frozen=True)
class Row:
    """One stock as its picture shows it."""

    name: str
    price: float
    change: float
    """As a fraction, over the last 24 hours or since listing."""
    history: tuple[float, ...]
    """The prices over that time, oldest first."""

    @property
    def moved(self) -> float:
        return self.price - self.price / (1 + self.change)

    @property
    def up(self) -> bool:
        """Up or level; a fall too small to show in either number is level."""
        shown = round(abs(self.moved), 1) or round(abs(self.change) * 100, 1)
        return self.change >= 0 or not shown


def points_text(row: Row) -> str:
    """The points moved, worked out from the percent so the two always agree."""
    return ("+" if row.up else "-") + _short(abs(row.moved))


def percent_text(change: float) -> str:
    """How far a price moved, without its direction."""
    return _short(abs(change) * 100) + "%"


def _short(value: float) -> str:
    return f"{value:,.1f}" if value < 1000 else f"{value:,.0f}"


def description(kind: str, rows: Sequence[Row]) -> str:
    """A picture's alt text: what it shows, for those who can't see it."""
    lines = [f"{KINDS[kind][0]} stocks over 24 hours."]
    for row in rows:
        moved = "up" if row.up else "down"
        lines.append(
            f"{row.name}: {market.price_text(row.price)}, "
            f"{moved} {percent_text(row.change)}."
        )
    return "\n".join(lines)[:DESCRIPTION_LIMIT]


class _Pen:
    """Draws in the picture's own units on a canvas `SCALE` times their size."""

    def __init__(self, height: int) -> None:
        self.image = Image.new("RGB", (WIDTH * SCALE, height * SCALE), BACKGROUND)
        self.draw = ImageDraw.Draw(self.image)

    def font(self, size: int) -> Any:
        return ImageFont.load_default(size * SCALE)

    def width(self, text: str, size: int) -> float:
        return self.draw.textlength(text, self.font(size)) / SCALE

    def fit(self, size: int, room: float, width: Callable[[int], float]) -> int:
        """The largest size up to `size` at which `width` is within `room`."""
        while width(size) > room and size > 1:
            size -= 1
        return size

    def text(
        self, x: float, y: float, text: str, size: int, fill: str = TEXT,
        anchor: str = "lm", *, bold: bool = False, room: float = 0,
    ) -> None:
        if room:
            size = self.fit(size, room, lambda s: self.width(text, s))
        # The built-in font has no bold, so an outline in the same colour thickens it.
        self.draw.text(
            (x * SCALE, y * SCALE), text, fill, self.font(size), anchor=anchor,
            stroke_width=1 if bold else 0, stroke_fill=fill,
        )

    def box(self, x: float, y: float, w: float, h: float, radius: float, fill: str) -> None:
        self.draw.rounded_rectangle(
            [x * SCALE, y * SCALE, (x + w) * SCALE, (y + h) * SCALE], radius * SCALE, fill
        )

    def rule(self, y: float) -> None:
        self.draw.line(
            [(NAME_X * SCALE, y * SCALE), (BOX_RIGHT * SCALE, y * SCALE)], LINE, SCALE
        )

    def graph(
        self, x: float, y: float, w: float, h: float, prices: Sequence[float], colour: str
    ) -> None:
        # A lone price still draws as a flat line.
        values = list(prices) if len(prices) > 1 else [prices[0]] * 2
        low, high = min(values), max(values)
        middle = (low + high) / 2
        # A floor on the range, so that hardly any movement doesn't look like a lot.
        span = max(high - low, middle * 0.012)
        low = middle - span / 2
        line = [
            (
                (x + w * i / (len(values) - 1)) * SCALE,
                (y + h * (1 - (price - low) / span)) * SCALE,
            )
            for i, price in enumerate(values)
        ]
        floor = (y + h) * SCALE
        self.draw.polygon([*line, (line[-1][0], floor), (line[0][0], floor)], TINT[colour])
        start = line[0][1]
        for dash in range(int(x), int(x + w), 9):
            self.draw.line(
                [(dash * SCALE, start), ((dash + 4) * SCALE, start)], BASELINE, SCALE
            )
        self.draw.line(line, colour, 3 * SCALE, joint="curve")
        end_x, end_y = line[-1]
        r = 5 * SCALE
        self.draw.ellipse([end_x - r, end_y - r, end_x + r, end_y + r], colour)

    def change_box(self, y: float, change: float, up: bool) -> None:
        """The percent in a tinted box with an arrow, ending at `BOX_RIGHT`."""
        colour = UP if up else DOWN
        text = percent_text(change)

        def width(size: int) -> float:
            return self.width(text, size) + size * 0.8 + 26

        size = self.fit(25, BOX_ROOM, width)
        left = BOX_RIGHT - width(size)
        self.box(left, y - 21, width(size), 42, 7, TINT[colour])
        half = size * 0.3
        x, tip = left + 12 + half, -half * 0.8 if up else half * 0.8
        self.draw.polygon(
            [
                ((x - half) * SCALE, (y - tip) * SCALE),
                ((x + half) * SCALE, (y - tip) * SCALE),
                (x * SCALE, (y + tip) * SCALE),
            ],
            colour,
        )
        self.text(BOX_RIGHT - 10, y, text, size, colour, "rm", bold=True)


def draw(kind: str, rows: Sequence[Row]) -> bytes:
    """A PNG listing `rows`, which are all of type `kind`."""
    title, accent = KINDS[kind]
    pen = _Pen(HEAD_HEIGHT + ROW_HEIGHT * len(rows) + 10)
    pen.box(NAME_X, 20, 8, 34, 4, accent)
    pen.text(50, 38, title, 32, bold=True)
    for right, head in ((PRICE_RIGHT, "Price"), (POINTS_RIGHT, "Points"), (BOX_RIGHT, "24 hours")):
        pen.text(right, 40, head, 21, DIM, "rm")
    for i, row in enumerate(rows):
        top = HEAD_HEIGHT + ROW_HEIGHT * i
        middle = top + ROW_HEIGHT / 2
        colour = UP if row.up else DOWN
        pen.rule(top)
        pen.text(NAME_X, middle, row.name, 30, room=NAME_ROOM)
        pen.graph(GRAPH_X, top + 13, GRAPH_WIDTH, ROW_HEIGHT - 26, row.history, colour)
        pen.text(
            PRICE_RIGHT, middle, market.price_text(row.price), 32, anchor="rm",
            bold=True, room=PRICE_ROOM,
        )
        pen.text(
            POINTS_RIGHT, middle, points_text(row), 26, colour, "rm", room=POINTS_ROOM
        )
        pen.change_box(middle, row.change, row.up)
    out = io.BytesIO()
    pen.image.reduce(SCALE).save(out, "PNG")
    return out.getvalue()
