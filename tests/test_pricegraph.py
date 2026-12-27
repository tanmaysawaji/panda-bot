"""pricegraph.py: the picture of a stock's price history."""

from __future__ import annotations

import io
from datetime import datetime

import pytest
from PIL import Image

from panda.activity import PACIFIC
from panda.pricegraph import DOWN, HEIGHT, UP, WIDTH, draw, price_ticks, time_ticks

NOW = int(datetime(2026, 12, 27, 20, tzinfo=PACIFIC).timestamp()) // 3600


def colours(png: bytes) -> set[tuple[int, ...]]:
    image = Image.open(io.BytesIO(png)).convert("RGB")
    assert image.size == (WIDTH, HEIGHT)
    return {colour for _, colour in image.getcolors(1 << 20) or []}


def rgb(text: str) -> tuple[int, ...]:
    return tuple(bytes.fromhex(text[1:]))


@pytest.mark.parametrize(
    ("prices", "colour"), [([100, 90, 101], UP), ([100, 120, 99], DOWN), ([100, 100], UP)]
)
def test_the_line_is_green_or_red_by_where_it_ended(prices: list[float], colour: str) -> None:
    drawn = colours(draw([(NOW - len(prices) + 1 + i, p) for i, p in enumerate(prices)]))
    assert rgb(colour) in drawn
    assert rgb(DOWN if colour == UP else UP) not in drawn


@pytest.mark.parametrize("prices", [[100.0], [0.2, 0.2], [0.01, 0.02], [1e6, 3e6], [0.0, 0.0]])
def test_odd_histories_still_draw(prices: list[float]) -> None:
    draw([(NOW - len(prices) + 1 + i, p) for i, p in enumerate(prices)])


@pytest.mark.parametrize(
    ("low", "high", "labels"),
    [
        (95, 119, ["90", "100", "110", "120"]),
        (99.2, 100, ["99.0", "99.5", "100.0"]),
        (31_000, 52_000, ["30,000", "40,000", "50,000", "60,000"]),
        (100, 100, ["95", "100", "105"]),
    ],
)
def test_prices_beside_the_graph_are_round_and_cover_it(
    low: float, high: float, labels: list[str]
) -> None:
    ticks = price_ticks(low, high)
    assert [label for _, label in ticks] == labels
    assert ticks[0][0] <= low and ticks[-1][0] >= high


@pytest.mark.parametrize(
    ("hours", "labels"),
    [
        (0, ["now"]),
        (3, ["3h ago", "2h ago", "1h ago", "now"]),
        (24, ["24h ago", "18h ago", "12h ago", "6h ago", "now"]),
        (72, ["Dec 25", "Dec 26", "Dec 27"]),
        (24 * 20, ["Dec 13", "Dec 20", "Dec 27"]),
        (24 * 700, ["Jul 2025", "Jan 2026", "Jun 2026", "Dec 2026"]),
    ],
)
def test_times_under_the_graph(hours: int, labels: list[str]) -> None:
    assert [label for _, label in time_ticks(NOW - hours, NOW)] == labels


@pytest.mark.parametrize("days", [2, 5, 11, 40, 100, 364, 1000, 5000])
def test_there_are_never_too_many_times(days: int) -> None:
    ticks = time_ticks(NOW - days * 24, NOW)
    assert 1 < len(ticks) <= 6
    assert all(NOW - days * 24 <= hour <= NOW for hour, _ in ticks)
