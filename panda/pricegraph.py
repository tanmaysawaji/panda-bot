"""Draws a stock's price history as a PNG.

One line on a dark background, green if the price ended at or above where it started and
red if below. Prices are hourly and an hour can be missing, so points sit at their true
time. Drawing takes a noticeable part of a second on the Pi: call it off the event loop.
"""

from __future__ import annotations

import io
import math
from collections.abc import Sequence
from datetime import datetime, timedelta

from PIL import Image, ImageDraw, ImageFont

from .activity import PACIFIC

WIDTH, HEIGHT = 1000, 520
# Pillow doesn't smooth lines, so it is drawn larger and shrunk.
SCALE = 2
LEFT, RIGHT, TOP, BOTTOM = 40, 155, 36, 70
FONT_SIZE = 28
MAX_TICKS = 5

BACKGROUND = "#191919"
GRID = "#333333"
TEXT = "#b0b0b0"
UP = "#0aac23"
DOWN = "#eb6263"

HOUR_STEPS = (1, 2, 3, 6, 12)
DAY_STEPS = (1, 2, 3, 7, 14, 30, 60, 90, 180, 365)
# Under two days, how long ago says more than the date.
DATES_FROM_H = 48

Point = tuple[int, float]
"""(hour since 1970, price)"""


def price_ticks(low: float, high: float) -> list[tuple[float, str]]:
    """Round prices covering `low` to `high`, with their labels."""
    if high <= low:
        low, high = low * 0.95, high * 1.05 or 1.0
    rough = (high - low) / 3
    size = 10.0 ** math.floor(math.log10(rough))
    step = next(size * m for m in (1, 2, 2.5, 5, 10) if size * m >= rough * 0.999)
    first, last = math.floor(low / step + 1e-9), math.ceil(high / step - 1e-9)
    decimals = next((d for d in range(6) if abs(round(step, d) - step) < step * 1e-6), 6)
    return [(n * step, f"{n * step:,.{decimals}f}") for n in range(first, last + 1)]


def time_ticks(first: int, last: int) -> list[tuple[float, str]]:
    """(hour, label) along the bottom: hours ago, or Pacific dates for longer spans."""
    span = last - first
    if span < DATES_FROM_H:
        step = next((s for s in HOUR_STEPS if span / s <= MAX_TICKS - 1), HOUR_STEPS[-1])
        return [
            (last - ago, f"{ago}h ago" if ago else "now")
            for ago in range(span // step * step, -1, -step)
        ]
    days = span / 24
    step = next((s for s in DAY_STEPS if days / s <= MAX_TICKS), 0)
    if not step:
        step = 365 * math.ceil(days / 365 / MAX_TICKS)
    midnight = datetime.fromtimestamp(last * 3600, PACIFIC).replace(hour=0)
    ticks: list[tuple[float, str]] = []
    while (hour := midnight.timestamp() / 3600) >= first:
        ticks.append((hour, f"{midnight:%b %Y}" if step >= 180 else f"{midnight:%b} {midnight.day}"))
        midnight -= timedelta(days=step)
    return ticks[::-1]


def draw(points: Sequence[Point]) -> bytes:
    """A PNG of `points`, which are oldest first and at least one."""
    hours, prices = [h for h, _ in points], [p for _, p in points]
    y_ticks = price_ticks(min(prices), max(prices))
    low, high = y_ticks[0][0], y_ticks[-1][0]
    span = hours[-1] - hours[0]
    plot_w, plot_h = WIDTH - LEFT - RIGHT, HEIGHT - TOP - BOTTOM

    def x_of(hour: float) -> float:
        # A lone price is "now", which belongs on the right.
        return SCALE * (LEFT + plot_w * ((hour - hours[0]) / span if span else 1.0))

    def y_of(price: float) -> float:
        return SCALE * (TOP + plot_h * (1 - (price - low) / (high - low)))

    image = Image.new("RGB", (WIDTH * SCALE, HEIGHT * SCALE), BACKGROUND)
    pen = ImageDraw.Draw(image)
    font = ImageFont.load_default(FONT_SIZE * SCALE)
    for price, label in y_ticks:
        y = y_of(price)
        pen.line([(LEFT * SCALE, y), ((WIDTH - RIGHT) * SCALE, y)], GRID, SCALE)
        pen.text(((WIDTH - RIGHT + 20) * SCALE, y), label, TEXT, font, anchor="lm")
    right_edge = (WIDTH - 10) * SCALE
    for hour, label in time_ticks(hours[0], hours[-1]):
        half = pen.textlength(label, font) / 2
        x = min(max(x_of(hour), half + 10 * SCALE), right_edge - half)
        pen.text((x, (HEIGHT - BOTTOM + 34) * SCALE), label, TEXT, font, anchor="mm")

    colour = UP if prices[-1] >= prices[0] else DOWN
    line = [(x_of(h), y_of(p)) for h, p in points]
    if len(line) > 1:
        pen.line(line, colour, 4 * SCALE, joint="curve")
    x, y = line[-1]
    for radius, fill in ((10, BACKGROUND), (7, colour)):
        r = radius * SCALE
        pen.ellipse([x - r, y - r, x + r, y + r], fill)

    out = io.BytesIO()
    image.reduce(SCALE).save(out, "PNG")
    return out.getvalue()
