"""Blackjack's rules: the deck, what a hand is worth and what it is paid. No I/O."""

from __future__ import annotations

import random

Card = tuple[str, str]
"""(rank, suit), with the suit one of s, h, d, c."""

RANKS = ("A", "2", "3", "4", "5", "6", "7", "8", "9", "10", "J", "Q", "K")
SUITS = "shdc"
DEALER_STANDS = 17


def new_deck(rng: random.Random) -> list[Card]:
    """52 different cards, shuffled. Cards are dealt by popping from it."""
    deck = [(rank, suit) for suit in SUITS for rank in RANKS]
    rng.shuffle(deck)
    return deck


def total(hand: list[Card]) -> int:
    """The hand's value, counting each ace as 11 unless that would go over 21."""
    value = sum(11 if r == "A" else 10 if r in ("J", "Q", "K") else int(r) for r, _ in hand)
    for _ in range(sum(r == "A" for r, _ in hand)):
        if value > 21:
            value -= 10
    return value


def natural(hand: list[Card]) -> bool:
    """A blackjack: 21 with the first two cards."""
    return len(hand) == 2 and total(hand) == 21


def dealer_draws(hand: list[Card]) -> bool:
    """The dealer takes cards up to 16 and stops at any 17."""
    return total(hand) < DEALER_STANDS


def payout(hand: list[Card], dealer: list[Card], stake: int, first_bet: int) -> int:
    """What goes back to the player at the end, their own stake included.

    `stake` is everything they have on the hand and `first_bet` what it was before any
    double: a dealer's blackjack takes only that, bust or not.
    """
    if natural(dealer):
        return stake if natural(hand) else stake - first_bet
    value, against = total(hand), total(dealer)
    if value > 21:
        return 0
    if natural(hand):
        return stake + stake * 3 // 2
    if against > 21 or value > against:
        return stake * 2
    return stake if value == against else 0
