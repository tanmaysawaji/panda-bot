"""cards.py: the deck, what hands are worth and what each is paid."""

from __future__ import annotations

import random

import pytest

from panda.cards import Card, dealer_draws, natural, new_deck, payout, total


def hand(text: str) -> list[Card]:
    """Cards from ranks, e.g. "A K 5"."""
    return [(rank, "s") for rank in text.split()]


@pytest.mark.parametrize(
    ("cards", "value"),
    [
        ("A K", 21), ("A A", 12), ("A A A", 13), ("A A 9", 21), ("A 6", 17),
        ("A 6 K", 17), ("A A K K", 22), ("K Q J", 30), ("10 5 A", 16), ("2 3", 5),
    ],
)
def test_aces_count_eleven_unless_that_goes_over(cards: str, value: int) -> None:
    assert total(hand(cards)) == value


def test_only_two_cards_make_a_blackjack() -> None:
    assert natural(hand("A K")) and natural(hand("10 A"))
    assert not natural(hand("7 7 7")) and not natural(hand("K Q"))


@pytest.mark.parametrize(("cards", "draws"), [("K 6", True), ("K 7", False), ("A 6", False)])
def test_the_dealer_takes_up_to_16_and_stops_at_any_17(cards: str, draws: bool) -> None:
    assert dealer_draws(hand(cards)) is draws


def test_a_deck_is_52_different_cards_and_each_one_is_newly_shuffled() -> None:
    rng = random.Random(1)
    first, second = new_deck(rng), new_deck(rng)
    assert len(first) == len(set(first)) == 52
    assert len({r for r, _ in first}) == 13 and {s for _, s in first} == set("shdc")
    assert first != second and set(first) == set(second)


@pytest.mark.parametrize(
    ("mine", "dealer", "doubled", "paid"),
    [
        ("K 9", "K 8", False, 2000),  # win
        ("K 8", "K 9", False, 0),  # lose
        ("K 8", "K 8", False, 1000),  # tie
        ("K 8", "K 6 9", False, 2000),  # dealer goes over
        ("K 6 9", "K 6 9", False, 0),  # both over: the player's counts first
        ("A K", "K 9", False, 2500),  # blackjack, 3 to 2
        ("A K", "7 7 7", False, 2500),  # blackjack beats a three card 21
        ("7 7 7", "K A", False, 0),
        ("A K", "A K", False, 1000),
        ("K Q", "A K", False, 0),
        ("K 9", "K 8", True, 4000),
        ("K 8", "K 8", True, 2000),
        ("K 7", "K 8", True, 0),
        ("K 9", "A K", True, 1000),  # a dealer's blackjack takes only the first bet
        ("K 6 9", "A K", True, 1000),  # even if the double went bust
        ("K 6 9", "A K", False, 0),
        ("K 6 9", "K 8", True, 0),
    ],
)
def test_what_each_hand_is_paid(mine: str, dealer: str, doubled: bool, paid: int) -> None:
    stake = 2000 if doubled else 1000
    assert payout(hand(mine), hand(dealer), stake, 1000) == paid


def test_a_blackjack_pays_three_to_two_rounded_down() -> None:
    assert payout(hand("A K"), hand("K 9"), 101, 101) == 101 + 151
