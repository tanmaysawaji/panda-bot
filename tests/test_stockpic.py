"""stockpic.py: the pictures of the price list."""

from __future__ import annotations

import io
import unicodedata

import pytest
from PIL import Image, ImageColor, ImageFont

from panda import stocknames, stockpic
from panda.stockpic import (
    BACKGROUND,
    DOWN,
    HEAD_HEIGHT,
    ROW_HEIGHT,
    UP,
    Row,
    description,
    draw,
    percent_text,
    points_text,
)

NAMES = (*stocknames.STABLE, *stocknames.TECH, *stocknames.MEME, *stocknames.MYSTERY)
# The space left between columns, and right of the last one.
GUTTERS = ((376, 391), (647, 650), (744, 750), (852, 854), (974, 1000))


def row(name: str, then: float, now: float) -> Row:
    return Row(name, now, now / then - 1, (then, (then + now) / 2, now))


def picture(rows: list[Row], kind: str = "tech") -> Image.Image:
    return Image.open(io.BytesIO(draw(kind, rows))).convert("RGB")


def colours(image: Image.Image, box: tuple[int, int, int, int]) -> set[tuple[int, int, int]]:
    return {colour for _, colour in image.crop(box).getcolors(1 << 20)}


def band(image: Image.Image, i: int, left: int, right: int) -> set[tuple[int, int, int]]:
    """The colours between two x positions in row `i`, below its rule."""
    top = HEAD_HEIGHT + ROW_HEIGHT * i
    return colours(image, (left, top + 3, right, top + ROW_HEIGHT - 3))


def rgb(colour: str) -> tuple[int, int, int]:
    return ImageColor.getrgb(colour)  # type: ignore[return-value]


def test_a_picture_is_as_tall_as_its_rows() -> None:
    for count in (1, 3, 9):
        image = picture([row("Ubear", 100, 101)] * count)
        assert image.size == (1000, HEAD_HEIGHT + ROW_HEIGHT * count + 10)


@pytest.mark.parametrize(
    "rows",
    [
        [row(max(NAMES, key=len), 100, 101)],
        [row("W" * len(max(NAMES, key=len)), 100, 101)],
        [row("Ubear", 90_000, 1_000_000), row("Ubear", 2, 1_000_000)],
        [row("Ubear", 1_000_000, 999_999), row("Ubear", 1_000_000, 2)],
        [row(n, 100, 120) for n in sorted(NAMES, key=len)[-9:]],
    ],
    ids=["longest name", "wide name", "surges", "crashes", "nine long names"],
)
def test_every_word_stays_in_its_column(rows: list[Row]) -> None:
    image = picture(rows)
    for i in range(len(rows)):
        for left, right in GUTTERS:
            assert band(image, i, left, right) == {rgb(BACKGROUND)}, (i, left)


@pytest.mark.parametrize(
    ("then", "now", "colour", "other"),
    [(100, 110, UP, DOWN), (100, 90, DOWN, UP), (100, 100, UP, DOWN)],
)
def test_the_colour_follows_the_direction(
    then: float, now: float, colour: str, other: str
) -> None:
    image = picture([row("Ubear", then, now)])
    for left, right in ((390, 646), (750, 852), (856, 974)):
        seen = band(image, 0, left, right)
        assert rgb(colour) in seen and rgb(other) not in seen, left


@pytest.mark.parametrize(
    "prices", [(100.0,), (100.0, 100.0, 100.0)], ids=["one point", "flat"]
)
def test_a_price_that_has_not_moved_draws_a_flat_line(prices: tuple[float, ...]) -> None:
    image = picture([Row("Ubear", 100.0, 0.0, prices)])
    top = HEAD_HEIGHT + 3
    line = [
        y for y in range(top, top + ROW_HEIGHT - 6) if image.getpixel((500, y)) == rgb(UP)
    ]
    assert line and max(line) - min(line) <= 3


def test_hardly_any_movement_does_not_fill_the_graph() -> None:
    image = picture([row("Ubear", 1000, 1001)])
    top = HEAD_HEIGHT + 3
    line = [
        y
        for x in range(400, 636)
        for y in range(top, top + ROW_HEIGHT - 6)
        if image.getpixel((x, y)) == rgb(UP)
    ]
    assert max(line) - min(line) < 15


def test_tiny_prices_can_be_drawn() -> None:
    image = picture([row("Ubear", 0.0004, 0.0002), Row("Ubear", 2.0, 0.0, (2.0,))])
    assert rgb(DOWN) in band(image, 0, 390, 646)


@pytest.mark.parametrize(
    ("then", "now", "points", "percent"),
    [
        (100, 102.8, "+2.8", "2.8%"),
        (100, 99.7, "-0.3", "0.3%"),
        (100, 100, "+0.0", "0.0%"),
        (6.4, 5.1, "-1.3", "20.3%"),
        (100, 99.99, "+0.0", "0.0%"),
        (1000, 999.6, "-0.4", "0.0%"),
        (2, 1_000_000, "+999,998", "49,999,900%"),
    ],
)
def test_points_and_percent_say_the_same(
    then: float, now: float, points: str, percent: str
) -> None:
    moved = row("Ubear", then, now)
    assert (points_text(moved), percent_text(moved.change)) == (points, percent)


def test_the_description_says_name_price_and_change() -> None:
    text = description("meme", [row("GameStomp", 100, 95.8), row("BlackBeary", 4, 5.1)])
    assert text == (
        "Meme stocks over 24 hours.\nGameStomp: 96, down 4.2%.\nBlackBeary: 5.1, up 27.5%."
    )


def test_a_description_never_passes_discords_limit() -> None:
    rows = [row(max(NAMES, key=len), 2, 1_000_000)] * 40
    assert len(description("tech", rows)) == 1024


def test_every_name_can_be_drawn() -> None:
    """Pillow's own font has basic Latin only, and draws a box for anything else."""
    font = ImageFont.load_default(60)

    def glyph(char: str) -> tuple[tuple[int, int], bytes]:
        mask = font.getmask(char)
        return mask.size, bytes(mask)

    missing = glyph("\uffff")
    assert glyph("\u25b2") == missing
    wanted = set("".join(NAMES) + "".join(title for title, _ in stockpic.KINDS.values()))
    bad = sorted(
        c for c in wanted if unicodedata.category(c) != "Zs" and glyph(c) == missing
    )
    assert bad == []


def where(image: Image.Image, colour: str, left: int, right: int) -> dict[int, list[int]]:
    """For each x in the first row, the heights at which `colour` is drawn."""
    ys = range(HEAD_HEIGHT + 3, HEAD_HEIGHT + ROW_HEIGHT - 3)
    found = {
        x: [y for y in ys if image.getpixel((x, y)) == rgb(colour)] for x in range(left, right)
    }
    return {x: seen for x, seen in found.items() if seen}


@pytest.mark.parametrize(("then", "now"), [(100, 110), (110, 100)])
def test_the_graph_and_the_arrow_point_the_way_the_price_went(then: float, now: float) -> None:
    image = picture([row("Ubear", then, now)])
    colour = UP if now > then else DOWN
    line = where(image, colour, 400, 630)
    start, end = min(line[405]), min(line[625])
    assert (end < start) == (now > then) and abs(end - start) > 30
    # The arrow is the first thing in the box: widest at its foot.
    arrow = [y for ys in where(image, colour, 872, 892).values() for y in ys]
    wide = max(sorted(set(arrow)), key=arrow.count)
    middle = (min(arrow) + max(arrow)) / 2
    assert (wide > middle) == (now > then)


def test_the_dashed_line_is_at_the_price_a_day_ago() -> None:
    image = picture([Row("Ubear", 120.0, 0.2, (100.0, 90.0, 120.0))])
    dashes = {y for ys in where(image, stockpic.BASELINE, 395, 640).values() for y in ys}
    top, height = HEAD_HEIGHT + 13, ROW_HEIGHT - 26
    assert dashes and all(abs(y - (top + height * 2 / 3)) <= 2 for y in dashes)


def test_name_price_points_and_percent_are_all_written() -> None:
    image = picture([row("Ubear", 100, 110)])
    for colour, left, right in (
        (stockpic.TEXT, 28, 120),
        (stockpic.TEXT, 680, 743),
        (UP, 780, 851),
        (UP, 900, 963),
    ):
        # A blank column has none; words have ink in most of theirs.
        assert len(where(image, colour, left, right)) > 15, (left, right)
