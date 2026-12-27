"""blackjack.py: the table's hands, its bamboo, its clicks and its message."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import random
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import discord
import pytest
from discord.components import _component_factory
from discord.ui.view import ViewStore

from panda import blackjack
from panda.blackjack import (
    FAILED,
    INTERRUPTED_KEY,
    MESSAGE_KEY,
    NOBODY_BET,
    RESTARTED,
    RULES,
    RULES_KEY,
    BlackjackButton,
)
from panda.db import Database
from panda.setup import BLACKJACK_CHANNEL_KEY
from panda.stocks import StockService
from tests.blackjack_fakes import (
    ANN,
    BOB,
    CAT,
    CHANNEL,
    DAN,
    EVE,
    NAMES,
    START_BAMBOO,
    Channel,
    Member,
    Posted,
    Rig,
    cards,
)
from tests.interaction_fakes import forbidden, not_found, server_error

STAR = "\U0001f38b"


@pytest.fixture(autouse=True)
def no_channel_setup(monkeypatch: pytest.MonkeyPatch) -> list[Any]:
    calls: list[Any] = []

    async def ensure(guild: Any, db: Any) -> None:
        calls.append(guild)

    monkeypatch.setattr(blackjack, "ensure_blackjack_channel", ensure)
    return calls


@pytest.fixture
async def rig(tmp_path: Path) -> AsyncIterator[Rig]:
    db = Database(tmp_path / "panda.db")
    made = Rig(db)
    await made.table.start()
    yield made
    await made.table.close()
    db.close()


def stack(rig: Rig, order: str) -> None:
    rig.deck.order = cards(order)


async def one_player(rig: Rig, order: str, bet: int = 1000) -> None:
    """Ann alone, dealt `order`: dealer, Ann, dealer, Ann, then whatever is drawn."""
    stack(rig, order)
    await rig.betting(ANN)
    assert await rig.bet(ANN, bet) is None
    await rig.until_move()


# A hand


async def test_cards_come_one_at_a_time_in_the_agreed_order(rig: Rig) -> None:
    stack(rig, "2s 3s 4s 5s 6s 7s")
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 100)
    seen: list[tuple[int, ...]] = []
    await rig.bet(BOB, 100)
    await rig.until_move()
    for chairs, dealer, _, _ in rig.pictures:
        counts = (len(dealer), *(len(c.hand) for c in chairs if c))
        if len(counts) == 3 and (not seen or seen[-1] != counts):
            seen.append(counts)
    assert seen == [(0, 0, 0), (1, 0, 0), (1, 1, 0), (1, 1, 1), (2, 1, 1), (2, 2, 1), (2, 2, 2)]
    assert rig.lines()[-6:] == [
        "The dealer gets a card, face up.", "Ann gets a card.", "Bob gets a card.",
        "The dealer gets a hidden card.", "Ann gets a second card.", "Bob gets a second card.",
    ]
    ann, bob = [s for s in rig.table.seats if s]
    assert rig.table.dealer == cards("2s 5s")
    assert ann.hand == cards("3s 6s") and bob.hand == cards("4s 7s")


async def test_there_is_a_second_between_cards(rig: Rig) -> None:
    await rig.betting(ANN)
    await rig.bet(ANN, 100)
    for dealt in (1, 2, 3):
        assert len(rig.table.dealer) + len(rig.table.seats[0].hand) == dealt  # type: ignore[union-attr]
        await rig.time.advance(0.9)
        assert len(rig.table.dealer) + len(rig.table.seats[0].hand) == dealt  # type: ignore[union-attr]
        await rig.time.advance(0.1)


async def test_each_player_finishes_before_the_next_and_labels_stay(rig: Rig) -> None:
    #     dealer Ann Bob Cat  dealer Ann Bob Cat  hits
    stack(rig, "Ks 5s 6s As 7h 4s 5h Kh 2s 3s 9s")
    await rig.betting(ANN, BOB, CAT)
    for user in (ANN, BOB, CAT):
        await rig.bet(user, 1000)
    await rig.until_move()
    assert rig.text().split("\n")[1] == (
        f"**Ann's turn.** You have 9. Hit or stand? Panda stands for you "
        f"<t:{rig.table.deadline}:R>."
    )
    assert await rig.said(BOB, "hit") == "It's Ann's turn."
    assert await rig.said(ANN, "hit") is None
    assert rig.text().split("\n")[1].startswith(
        "**Still Ann's turn.** You have 11. Hit again or stand? Panda stands for you <t:"
    )
    assert await rig.said(ANN, "hit") is None
    assert rig.table.turn == 0 and "You have 14." in rig.text()
    assert await rig.said(ANN, "stand") is None
    assert rig.table.turn == 1 and "Ann stands on 14." in rig.text()
    assert await rig.said(ANN, "stand") == "It's Bob's turn."
    assert await rig.said(BOB, "double") is None
    await rig.time.advance(1.0)
    assert rig.table.turn == 1 and "Bob doubles and gets 20." in rig.text()
    assert all(rig.channel.shown[-1][1].values()), "no button works between turns"
    await rig.until_move()
    # Cat has a blackjack, so there is no turn for them: the dealer is next.
    assert "Cat has a blackjack!" in rig.lines()
    assert rig.table.phase == "idle"
    labels = [[c.label for c in chairs if c] for chairs, *_ in rig.pictures]
    assert ["Stand", "", ""] in labels and ["Stand", "Doubled", ""] in labels
    assert ["Stand", "Doubled", "Blackjack!"] in labels
    dealer_step = [
        [c.label for c in chairs if c]
        for chairs, dealer, *_ in rig.pictures
        if len(dealer) == 2 and None not in dealer
    ]
    assert dealer_step[0] == ["Stand", "Doubled", "Blackjack!"]
    assert labels[-1] == ["Lost", "Won", "Blackjack!"]
    assert rig.text().split("\n")[2] == (
        "The dealer has 17. Ann **-1,000** \u00b7 Bob **+2,000** \u00b7 Cat **+1,500**"
    )
    assert [rig.balance(u) for u in (ANN, BOB, CAT)] == [49_000, 52_000, 51_500]
    assert rig.db.blackjack_stakes() == []


async def test_the_dealer_takes_cards_to_17_as_their_own_steps(rig: Rig) -> None:
    await one_player(rig, "2s Ks 3s 9s 4s 8s")
    await rig.said(ANN, "stand")
    await rig.finish()
    assert rig.lines()[-5:-1] == [
        "Ann stands on 19.",
        "The dealer flips the hidden card and has 5.",
        "The dealer takes a card and has 9.",
        "The dealer takes a card and has 17.",
    ]
    assert rig.text().split("\n")[2] == "The dealer has 17. Ann **+1,000**"


@pytest.mark.parametrize(
    ("order", "moves"),
    [("2s Ks 3s 9s 8s", ["hit"]), ("2s As 3s Ks", [])],
    ids=["bust", "blackjack"],
)
async def test_the_dealer_takes_none_with_nobody_left_to_beat(
    rig: Rig, order: str, moves: list[str]
) -> None:
    await one_player(rig, order)
    for move in moves:
        await rig.said(ANN, move)
    await rig.finish()
    assert len(rig.table.dealer) == 2


async def test_21_ends_the_turn_by_itself(rig: Rig) -> None:
    await one_player(rig, "Ks 5s 7h 6s Kh")
    await rig.said(ANN, "hit")
    assert not rig.table.turn_open
    await rig.finish()
    assert rig.balance(ANN) == 51_000


async def test_a_dealers_blackjack_takes_only_the_first_bet_of_a_bust_double(rig: Rig) -> None:
    await one_player(rig, "As Ks Kh 6s 9s")
    assert "has a blackjack" not in rig.text()
    await rig.said(ANN, "double")
    await rig.finish()
    assert rig.balance(ANN) == 49_000
    assert rig.text().split("\n")[2] == "The dealer has a blackjack. Ann **-1,000**"
    assert rig.pictures[-1][0][0].bet == 1000 and rig.pictures[-1][0][0].label == "Bust"
    [row] = rig.db._conn.execute("SELECT staked, paid FROM blackjack_results").fetchall()
    assert tuple(row) == (2000, 1000)


async def test_the_hidden_card_is_never_given_away_before_the_flip(rig: Rig) -> None:
    await one_player(rig, "9s 5s Ah 6s 2d")
    hidden = ("A", "h")
    await rig.said(ANN, "hit")
    before = [p for p in rig.pictures if len(p[1]) == 2 and p[1][1] is None]
    assert len(before) >= 2
    assert all(hidden not in p[1] for p in rig.pictures)
    for text, buttons in rig.channel.shown:
        assert "Dealer" not in text and "dealer has" not in text
        assert all(c.startswith("panda:bj:") and c.rsplit(":", 1)[1].isdigit() for c in buttons)
    await rig.said(ANN, "stand")
    await rig.finish()
    assert rig.pictures[-1][1] == cards("9s Ah")


async def test_every_hand_has_its_own_new_deck(rig: Rig) -> None:
    for _ in range(3):
        await rig.betting(ANN) if rig.table.seats[0] is None else await rig.said(ANN, "deal")
        await rig.bet(ANN, 100)
        await rig.finish()
    assert len(rig.deck.decks) == 3
    assert all(len(set(deck)) == 52 for deck in rig.deck.decks)
    assert rig.deck.decks[0] != rig.deck.decks[1]


async def test_names_are_inert_and_never_mentions(rig: Rig) -> None:
    interaction = rig.interaction(ANN)
    interaction.user = Member(ANN, "@everyone **x**")
    await rig.table.press(interaction, "sit", rig.table.step)  # type: ignore[arg-type]
    await rig.said(ANN, "deal")
    await rig.bet(ANN, 100)
    await rig.finish()
    for text, _ in rig.channel.shown:
        assert "@everyone" not in text and "**x**" not in text and "<@" not in text


# Betting and bamboo


async def test_a_bet_leaves_the_balance_and_changing_it_moves_the_difference(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, "1,000")
    assert (rig.balance(ANN), rig.stake(ANN)) == (49_000, 1000)
    await rig.bet(ANN, 400)
    assert (rig.balance(ANN), rig.stake(ANN)) == (49_600, 400)
    await rig.bet(ANN, 900)
    assert (rig.balance(ANN), rig.stake(ANN)) == (49_100, 900)
    deltas = [
        r["delta"]
        for r in rig.db._conn.execute(
            "SELECT delta FROM bamboo_ledger WHERE reason LIKE 'blackjack%' ORDER BY id"
        )
    ]
    assert deltas == [-1000, 600, -500]


@pytest.mark.parametrize("typed", ["99", "10001", "lots", "", "-500", "1.5"])
async def test_a_bet_outside_the_limits_changes_nothing(rig: Rig, typed: str) -> None:
    await rig.betting(ANN, BOB)
    assert await rig.bet(ANN, typed) == f"Bets are from 100 to 10,000 {STAR}."
    assert (rig.balance(ANN), rig.stake(ANN)) == (START_BAMBOO, 0)


async def test_too_little_bamboo_for_a_bet_or_a_raise(rig: Rig) -> None:
    rig.db.bamboo_add(ANN, 500 - START_BAMBOO, "test", 0)
    await rig.betting(ANN, BOB)
    assert await rig.bet(ANN, 600) == f"You only have 500 {STAR} to spend."
    assert rig.stake(ANN) == 0
    await rig.bet(ANN, 300)
    assert await rig.bet(ANN, 501) == f"You only have 500 {STAR} to spend."
    assert (rig.balance(ANN), rig.stake(ANN)) == (200, 300)
    assert await rig.bet(ANN, 500) is None
    assert (rig.balance(ANN), rig.stake(ANN)) == (0, 500)


async def test_the_bet_box_says_what_they_have_including_the_stake(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 1000)
    box = await rig.open_box(ANN)
    assert box.title == "Place your bet"
    label = box.children[0]
    assert label.text == "How much to bet?"  # type: ignore[attr-defined]
    assert label.description == (  # type: ignore[attr-defined]
        f"You have 50,000 {STAR}. Bets are from 100 to 10,000."
    )


async def test_too_little_bamboo_to_double(rig: Rig) -> None:
    rig.db.bamboo_add(ANN, 1500 - START_BAMBOO, "test", 0)
    await one_player(rig, "Ks 5s 7h 6s")
    assert await rig.said(ANN, "double") == f"You need 500 {STAR} more to double."
    assert (rig.balance(ANN), rig.stake(ANN)) == (500, 1000)
    assert rig.table.turn_open and len(rig.table.seats[0].hand) == 2  # type: ignore[union-attr]


async def test_double_is_only_for_the_first_two_cards(rig: Rig) -> None:
    await one_player(rig, "Ks 2s 7h 3s 4s")
    await rig.said(ANN, "hit")
    step = rig.table.step
    assert rig.channel.shown[-1][1][f"panda:bj:double:{step}"] is True
    assert await rig.said(ANN, "double") is None
    assert rig.stake(ANN) == 1000 and len(rig.table.seats[0].hand) == 3  # type: ignore[union-attr]


async def test_same_bet_repeats_the_last_one_and_opens_the_box_without_one(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    interaction = await rig.press(ANN, "same")
    assert len(interaction.modals) == 1  # type: ignore[attr-defined]
    await rig.bet(ANN, 700)
    await rig.bet(BOB, 100)
    await rig.finish()
    await rig.said(ANN, "deal")
    assert await rig.said(ANN, "same") is None
    assert rig.stake(ANN) == 700


async def test_quick_bets_have_their_own_row_only_while_bets_are_open(rig: Rig) -> None:
    def rows() -> list[list[str]]:
        view = rig.table.view()
        return [
            [b.item.label for b in row.children]  # type: ignore[attr-defined]
            for row in view.children
            if isinstance(row, discord.ui.ActionRow)
        ]

    await rig.said(ANN, "sit")
    await rig.said(BOB, "sit")
    assert rows() == [["Sit", "Deal now", "Leave"]]
    await rig.said(ANN, "deal")
    assert rows() == [
        ["100", "500", "1,000", "5,000", "10,000"], ["Other amount", "Same bet", "Sit", "Leave"]
    ]
    await rig.bet(ANN, 100)
    await rig.bet(BOB, 100)
    await rig.time.settle()
    assert len(rows()) == 1


async def test_a_quick_bet_places_that_amount_and_another_replaces_it(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    assert await rig.said(ANN, "quick5000") is None
    assert (rig.balance(ANN), rig.stake(ANN)) == (START_BAMBOO - 5000, 5000)
    assert await rig.said(ANN, "quick500") is None
    assert (rig.balance(ANN), rig.stake(ANN)) == (START_BAMBOO - 500, 500)
    assert await rig.said(CAT, "quick500") == "Press Sit first."


async def test_a_quick_bet_needs_the_bamboo_and_the_limits_too(rig: Rig) -> None:
    rig.db.bamboo_add(ANN, 700 - START_BAMBOO, "test", 0)
    await rig.betting(ANN, BOB)
    assert await rig.said(ANN, "quick1000") == f"You only have 700 {STAR} to spend."
    # An id that Panda never made.
    assert "Bets are from 100 to 10,000" in (await rig.said(ANN, "quick999999") or "")
    assert rig.stake(ANN) == 0


async def test_same_bet_needs_the_bamboo_too(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 700)
    await rig.said(ANN, "leave")
    rig.db.bamboo_add(ANN, 100 - START_BAMBOO, "test", 0)
    await rig.said(ANN, "sit")
    assert await rig.said(ANN, "same") == f"You only have 100 {STAR} to spend."


async def test_leaving_during_betting_gives_the_stake_back(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 1000)
    assert await rig.said(ANN, "leave") == "You left the table."
    assert (rig.balance(ANN), rig.stake(ANN)) == (START_BAMBOO, 0)
    assert rig.table.phase == "betting"


async def test_everybody_leaving_during_betting_ends_the_hand(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 1000)
    await rig.said(ANN, "leave")
    await rig.said(BOB, "leave")
    assert rig.table.phase == "idle" and "Press Sit to join the table." in rig.text()
    assert NOBODY_BET not in rig.lines()
    await rig.time.advance(60)
    assert rig.table.dealer == [] and rig.balance(ANN) == START_BAMBOO
    await rig.betting(CAT)
    await rig.time.advance(19)
    assert rig.table.phase == "betting"


async def test_the_one_left_can_be_the_only_bettor_and_is_dealt_at_once(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 1000)
    await rig.said(BOB, "leave")
    assert rig.table.phase == "dealing"


async def test_cards_are_dealt_after_20_seconds(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    assert "**Place your bets.** The cards are dealt <t:1800000020:R>." in rig.text()
    await rig.bet(ANN, 100)
    await rig.time.advance(19.9)
    assert rig.table.phase == "betting"
    await rig.time.advance(0.2)
    assert rig.table.phase == "dealing"
    assert rig.pictures[-1][0][1].hand == ()
    assert rig.pictures[-1][3] == "Sitting out"


async def test_someone_can_sit_and_bet_while_the_bets_are_open(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    await rig.said(CAT, "sit")
    for user in (ANN, BOB, CAT):
        await rig.bet(user, 100)
    assert rig.table.phase == "dealing"


async def test_skipping_two_hands_in_a_row_frees_the_chair(rig: Rig) -> None:
    async def hand() -> None:
        await rig.said(ANN, "deal")
        await rig.bet(ANN, 100)
        await rig.finish()

    await rig.seat(ANN, BOB)
    await hand()
    assert rig.table.seats[1] is not None and rig.table.seats[1].skips == 1
    await rig.said(ANN, "deal")
    await rig.bet(ANN, 100)
    await rig.bet(BOB, 100)
    await rig.finish()
    await hand()
    assert rig.table.seats[1] is not None, "a bet in between starts the count again"
    await hand()
    assert rig.table.seats[1] is None and rig.table.seats[0] is not None


async def test_nobody_betting_deals_nothing_and_counts_as_a_skip(rig: Rig) -> None:
    await rig.betting(ANN)
    await rig.time.advance(21)
    assert rig.table.phase == "idle" and rig.table.dealer == []
    assert rig.text().split("\n")[2] == NOBODY_BET
    await rig.said(ANN, "deal")
    await rig.time.advance(21)
    assert rig.table.seats == [None] * 4 and "Press Sit to join" in rig.text()


# Who may press what


async def test_the_private_answers_between_hands_and_while_betting(rig: Rig) -> None:
    assert await rig.said(ANN, "deal") == "Press Sit first."
    assert await rig.said(ANN, "leave") == "You're not at the table."
    assert await rig.said(ANN, "bet") == "Wait for the next hand."
    await rig.seat(ANN, BOB, CAT, DAN)
    assert await rig.said(ANN, "sit") == "You're already at the table."
    assert await rig.said(EVE, "sit") == "All 4 chairs are taken."
    assert rig.channel.shown[-1][1][f"panda:bj:sit:{rig.table.step}"] is True
    await rig.said(ANN, "deal")
    assert await rig.said(EVE, "bet") == "Press Sit first."
    assert await rig.said(EVE, "same") == "Press Sit first."


async def test_nothing_but_moves_is_taken_once_the_cards_are_out(rig: Rig) -> None:
    await one_player(rig, "Ks 5s 7h 6s")
    for user, action in ((ANN, "leave"), (BOB, "sit"), (ANN, "bet"), (ANN, "deal")):
        assert await rig.said(user, action) == "This hand has already started."
    assert await rig.said(BOB, "hit") == "It's Ann's turn."
    assert rig.stake(ANN) == 1000


async def test_moves_out_of_phase_wait_for_the_next_hand(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    for action in ("hit", "stand", "double"):
        assert await rig.said(ANN, action) == "Wait for the next hand."


async def test_after_leaving_they_can_neither_move_nor_bet(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    await rig.said(ANN, "leave")
    assert await rig.said(ANN, "bet") == "Press Sit first."
    assert await rig.said(ANN, "leave") == "You're not at the table."
    await rig.bet(BOB, 100)
    await rig.until_move()
    if rig.table.phase == "playing":
        assert await rig.said(ANN, "hit") == "It's Bob's turn."


@pytest.mark.parametrize("action", ["hit", "stand", "double"])
async def test_a_second_click_on_a_move_does_nothing(rig: Rig, action: str) -> None:
    await one_player(rig, "Ks 2s 7h 3s 4s 5s")
    step = rig.table.step
    assert await rig.said(ANN, action, step) is None
    hand = list(rig.table.seats[0].hand)  # type: ignore[union-attr]
    stake = rig.stake(ANN)
    assert await rig.said(ANN, action, step) is None
    assert rig.table.seats[0].hand == hand and rig.stake(ANN) == stake  # type: ignore[union-attr]


async def test_two_clicks_on_hit_at_once_take_one_card(rig: Rig) -> None:
    await one_player(rig, "Ks 2s 7h 3s 4s 5s")
    step = rig.table.step
    await asyncio.gather(rig.press(ANN, "hit", step), rig.press(ANN, "hit", step))
    assert len(rig.table.seats[0].hand) == 3  # type: ignore[union-attr]


async def test_a_second_click_on_deal_now_does_nothing(rig: Rig) -> None:
    await rig.seat(ANN)
    step = rig.table.step
    await rig.said(ANN, "deal", step)
    await rig.bet(ANN, 100)
    await rig.finish()
    hands = len(rig.deck.decks)
    assert await rig.said(ANN, "deal", step) is None
    assert rig.table.phase == "idle" and len(rig.deck.decks) == hands


async def test_a_second_click_on_deal_now_is_quiet_while_betting(rig: Rig) -> None:
    await rig.seat(ANN)
    step = rig.table.step
    await rig.said(ANN, "deal", step)
    assert await rig.said(ANN, "deal", step) is None
    assert len([t for t in asyncio.all_tasks() if "_run_hand" in repr(t)]) == 1


async def test_a_double_click_on_bet_bets_once(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    box, other = await rig.open_box(ANN), await rig.open_box(ANN)
    await rig.submit(ANN, box, "1000")
    await rig.submit(ANN, other, "1000")
    assert (rig.balance(ANN), rig.stake(ANN)) == (49_000, 1000)
    await rig.said(ANN, "same")
    assert (rig.balance(ANN), rig.stake(ANN)) == (49_000, 1000)


async def test_a_bet_box_sent_late_is_checked_again(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    box, bobs = await rig.open_box(ANN), await rig.open_box(BOB)
    await rig.said(ANN, "leave")
    assert await rig.submit(ANN, box, "500") == "You're not at the table."
    await rig.time.advance(21)
    assert await rig.submit(BOB, bobs, "500") == "Wait for the next hand."
    await rig.seat(ANN)
    await rig.said(ANN, "deal")
    await rig.bet(ANN, 100)
    await rig.said(ANN, "leave")
    assert await rig.submit(ANN, box, "500") in (
        "This hand has already started.", "You're not at the table."
    )
    assert rig.balance(BOB) == START_BAMBOO and rig.stake(BOB) == 0


async def test_a_bet_box_sent_while_cards_are_out_is_refused(rig: Rig) -> None:
    await rig.betting(ANN)
    box = await rig.open_box(ANN)
    await rig.submit(ANN, box, "1000")
    assert await rig.submit(ANN, box, "5000") == "This hand has already started."
    assert rig.stake(ANN) == 1000


# Timers


async def test_a_turn_stands_after_20_seconds_from_when_the_picture_was_sent(rig: Rig) -> None:
    await one_player(rig, "Ks 5s 7h 6s")
    await rig.time.advance(19)
    assert rig.table.turn_open
    await rig.time.advance(1.5)
    assert not rig.table.turn_open
    assert "Ann stands on 11." in rig.lines()


async def test_every_move_gets_20_new_seconds(rig: Rig) -> None:
    await one_player(rig, "Ks 2s 7h 3s 4s")
    await rig.time.advance(15)
    await rig.said(ANN, "hit")
    await rig.time.advance(15)
    assert rig.table.turn_open


async def before_the_first_turn(rig: Rig) -> None:
    """Ann's cards are dealt, and the update that opens the turn is next."""
    stack(rig, "Ks 5s 7h 6s")
    await rig.betting(ANN)
    await rig.bet(ANN, 100)
    while len(rig.table.seats[0].hand) < 2:  # type: ignore[union-attr]
        await rig.time.advance(0.5)


def shown_deadline(rig: Rig) -> int:
    return int(rig.text().split("<t:")[1].split(":")[0])


async def test_the_time_shown_is_the_real_one_after_retries(rig: Rig) -> None:
    await before_the_first_turn(rig)
    rig.channel.error = OSError("down")
    await rig.time.advance(25)
    rig.channel.error = None
    await rig.time.advance(3)
    assert rig.table.turn_open
    left = shown_deadline(rig) - rig.time.now
    assert 17 <= left <= 20
    await rig.time.advance(left - 0.5)
    assert rig.table.turn_open
    await rig.time.advance(2)
    assert not rig.table.turn_open


async def test_a_slow_update_runs_at_most_2_seconds_past_the_time_shown(rig: Rig) -> None:
    await before_the_first_turn(rig)
    rig.channel.delay = 7
    while not (rig.table.turn_open and "<t:" in rig.text()):
        await rig.time.advance(0.5)
    rig.channel.delay = 0
    end = shown_deadline(rig) + 2
    await rig.time.advance(end - rig.time.now - 0.5)
    assert rig.table.turn_open
    await rig.time.advance(1)
    assert not rig.table.turn_open


async def test_the_turn_shows_20_seconds(rig: Rig) -> None:
    await one_player(rig, "Ks 2s 7h 3s 4s")
    assert shown_deadline(rig) == int(rig.time.now) + 20
    await rig.time.advance(5)
    await rig.said(ANN, "hit")
    assert shown_deadline(rig) == int(rig.time.now) + 20


async def test_a_redraw_during_a_countdown_keeps_its_time(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    first = shown_deadline(rig)
    await rig.time.advance(8)
    await rig.bet(ANN, 100)
    assert shown_deadline(rig) == first


async def test_a_turn_running_out_while_cut_off_gives_the_bets_back(rig: Rig) -> None:
    await one_player(rig, "Ks 5s 7h 6s")
    rig.bot.ws.open = False
    await rig.time.advance(21)
    assert rig.table.phase == "idle" and rig.text().split("\n")[2] == FAILED
    assert rig.balance(ANN) == START_BAMBOO and rig.db.blackjack_stakes() == []
    assert rig.table.seats[0] is not None and rig.table.seats[0].hand == []


async def test_after_10_quiet_minutes_every_chair_is_freed(rig: Rig) -> None:
    await rig.seat(ANN, BOB)
    await rig.time.advance(599)
    await rig.said(ANN, "sit")
    await rig.time.advance(599)
    assert rig.table.seats[0] is not None
    await rig.time.advance(2)
    assert rig.table.seats == [None] * 4 and "Press Sit to join" in rig.text()


async def test_the_10_minutes_start_when_a_hand_ends_and_never_cut_one(rig: Rig) -> None:
    await rig.seat(ANN)
    await rig.time.advance(590)
    await rig.said(ANN, "deal")
    await rig.bet(ANN, 100)
    await rig.time.advance(15)
    assert rig.table.seats[0] is not None
    await rig.finish()
    await rig.time.advance(500)
    assert rig.table.seats[0] is not None
    await rig.time.advance(110)
    assert rig.table.seats[0] is None


# Restarts, failures and crashes


async def mid_hand(rig: Rig) -> None:
    stack(rig, "Ks 5s 6s 7h 4s 5h")
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 1000)
    await rig.bet(BOB, 2000)
    await rig.until_move()
    assert rig.balance(ANN) == 49_000 and rig.balance(BOB) == 48_000


def restored(rig: Rig) -> bool:
    return (
        rig.balance(ANN) == rig.balance(BOB) == START_BAMBOO
        and rig.db.blackjack_stakes() == []
    )


async def test_closing_gives_every_stake_back_and_the_next_start_says_so(rig: Rig) -> None:
    await mid_hand(rig)
    await rig.table.close()
    assert restored(rig) and rig.db.get_setting(INTERRUPTED_KEY)
    assert rig.channel.messages, "the real table stays"
    table = rig.new_table()
    await table.start()
    assert rig.text().split("\n")[2] == RESTARTED
    assert rig.db.get_setting(INTERRUPTED_KEY) is None and rig.channel.sends == 1
    await table.close()


async def test_after_close_no_press_and_no_box_takes_bamboo(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    box = await rig.open_box(ANN)
    await rig.table.close()
    assert await rig.said(ANN, "same") == "Wait for the next hand."
    assert await rig.submit(ANN, box, "500") == "Wait for the next hand."
    assert rig.balance(ANN) == START_BAMBOO


async def test_a_start_after_a_crash_gives_the_stakes_back_before_posting(rig: Rig) -> None:
    await mid_hand(rig)
    crashed = rig.table
    crashed._closed = True
    assert crashed._hand is not None
    crashed._hand.cancel()
    table = rig.new_table()
    balances: list[int] = []
    rig.bot.channels[CHANNEL].attempt = lambda: _note(balances, rig)  # type: ignore[method-assign]
    await table.start()
    assert restored(rig) and balances == [START_BAMBOO]
    assert RESTARTED in rig.text()
    assert rig.db._conn.execute("SELECT COUNT(*) FROM blackjack_results").fetchone()[0] == 0
    await table.close()


async def _note(into: list[int], rig: Rig) -> None:
    into.append(rig.balance(ANN))


async def test_a_start_with_nothing_open_says_nothing(rig: Rig) -> None:
    assert RESTARTED not in rig.text()


async def test_a_failed_hand_gives_the_stakes_back(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    await mid_hand(rig)

    def broken(*_: Any) -> bool:
        raise RuntimeError("boom")

    monkeypatch.setattr(blackjack.cards, "dealer_draws", broken)
    await rig.said(ANN, "stand")
    await rig.said(BOB, "stand")
    await rig.finish()
    await rig.time.settle()
    assert restored(rig) and rig.text().split("\n")[2] == FAILED
    assert [s.hand for s in rig.table.seats if s] == [[], []]
    assert rig.table.dealer == []


class Crash(Exception):
    pass


@pytest.mark.parametrize("write", ["_bamboo_apply", "set_blackjack_stake"])
@pytest.mark.parametrize("nth", [1, 2, 3, 4, 5])
async def test_a_write_that_fails_anywhere_loses_no_bamboo(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, write: str, nth: int
) -> None:
    real = getattr(Database, write)
    calls = 0

    def failing(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == nth:
            raise Crash
        return real(*args)

    monkeypatch.setattr(
        Database, write, staticmethod(failing) if write == "_bamboo_apply" else failing
    )
    await play_one(rig)
    held = dict(rig.db.blackjack_stakes())
    won = dict(rig.db.blackjack_net(0, 2**40))
    for user in (ANN, BOB):
        assert rig.balance(user) + held.get(user, 0) == START_BAMBOO + won.get(user, 0)


@pytest.mark.parametrize("write", ["add_blackjack_result", "delete_blackjack_stake"])
@pytest.mark.parametrize("nth", [1, 2])
async def test_settling_is_all_or_nothing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, write: str, nth: int
) -> None:
    real = getattr(Database, write)
    calls = 0

    def failing(*args: Any) -> Any:
        nonlocal calls
        calls += 1
        if calls == nth:
            raise Crash
        return real(*args)

    monkeypatch.setattr(Database, write, failing)
    await play_one(rig)
    assert restored(rig)
    assert rig.db.blackjack_net(0, 2**40) == []
    assert FAILED in rig.text()


async def play_one(rig: Rig) -> None:
    """Ann doubles, Bob stands, whatever fails on the way."""
    stack(rig, "Ks 5s 6s 7h 4s 5h 9s")
    await rig.betting(ANN, BOB)
    for user, amount in ((ANN, 1000), (BOB, 2000)):
        with contextlib.suppress(Crash):
            await rig.bet(user, amount)
    for user, move in ((ANN, "double"), (BOB, "stand")):
        await rig.time.advance(10)
        await rig.press(user, move)
    await rig.finish()
    await rig.time.settle()


@pytest.mark.parametrize("seconds", [0, 1, 3, 5.5, 8, 10])
async def test_a_crash_at_any_moment_of_a_hand_loses_no_bamboo(rig: Rig, seconds: float) -> None:
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 1000)
    await rig.bet(BOB, 2000)
    await rig.time.advance(seconds)
    held = dict(rig.db.blackjack_stakes())
    won = dict(rig.db.blackjack_net(0, 2**40))
    for user in (ANN, BOB):
        assert rig.balance(user) + held.get(user, 0) == START_BAMBOO + won.get(user, 0)


async def test_a_hand_is_settled_once(rig: Rig) -> None:
    await one_player(rig, "Kh Ks 7h 9s")
    await rig.said(ANN, "stand")
    await rig.finish()
    hands = {ANN: cards("Ks 9s")}
    assert blackjack.settle(rig.db, cards("Kh 7h"), hands, 0) == {}
    assert rig.balance(ANN) == 51_000


async def test_the_results_are_paid_before_they_are_shown(rig: Rig) -> None:
    await one_player(rig, "Kh Ks 7h 9s")
    paid: list[int] = []
    record = rig.channel.record

    def watch(view: Any) -> None:
        record(view)
        if "Ann **+1,000**" in rig.text():
            paid.append(rig.balance(ANN))

    rig.channel.record = watch  # type: ignore[method-assign]
    await rig.said(ANN, "stand")
    await rig.finish()
    assert paid and set(paid) == {51_000}


async def test_valuations_count_what_is_on_the_table(rig: Rig) -> None:
    stocks = StockService(rig.bot, clock=rig.time.clock)
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 10_000)
    assert stocks.valuations()[ANN] == START_BAMBOO
    rig.db.bamboo_add(BOB, -START_BAMBOO + 500, "test", 0)
    await rig.bet(BOB, 500)
    assert stocks.valuations()[BOB] == 500


# Updates


def connection_errors() -> list[Exception]:
    return [OSError("down"), asyncio.TimeoutError(), aiohttp.ServerDisconnectedError(),
            forbidden(), server_error()]


@pytest.mark.parametrize("error", connection_errors())
async def test_an_update_that_fails_for_a_while_is_retried(rig: Rig, error: Exception) -> None:
    await rig.seat(ANN)
    await rig.said(ANN, "deal")
    rig.channel.error = error
    await rig.press(ANN, "same")
    box = await rig.open_box(ANN)
    box.amount._value = "100"
    task = asyncio.create_task(box.on_submit(rig.interaction(ANN)))  # type: ignore[arg-type]
    await rig.time.advance(20)
    assert rig.table.phase != "idle"
    rig.channel.error = None
    await rig.time.advance(10)
    await task
    await rig.finish()
    assert FAILED not in rig.lines() and rig.db.blackjack_net(0, 2**40)


async def test_an_update_that_fails_for_good_cancels_the_hand(rig: Rig) -> None:
    await mid_hand(rig)
    rig.channel.error = OSError("down")
    await rig.press(ANN, "hit")
    await rig.time.advance(29)
    assert rig.table.phase == "playing" and rig.stake(ANN) == 1000
    await rig.time.advance(5)
    assert rig.table.phase == "idle" and restored(rig)
    rig.channel.error = None
    await rig.time.advance(120)
    assert rig.text().split("\n")[2] == FAILED


async def test_an_update_failing_during_betting_cancels_the_hand(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    box = await rig.open_box(ANN)
    box.amount._value = "1000"
    rig.channel.error = OSError("down")
    task = asyncio.create_task(box.on_submit(rig.interaction(ANN)))  # type: ignore[arg-type]
    await rig.time.advance(100)
    await task
    assert rig.table.phase == "idle" and rig.balance(ANN) == START_BAMBOO
    assert rig.db.blackjack_stakes() == []
    rig.channel.error = None
    await rig.time.advance(120)
    assert FAILED in rig.text()


async def test_an_update_between_hands_is_retried_later(rig: Rig) -> None:
    rig.channel.error = OSError("down")
    task = asyncio.create_task(rig.press(ANN, "sit"))
    await rig.time.advance(40)
    await task
    rig.channel.error = None
    await rig.time.advance(61)
    assert "Press Deal now" in rig.text()


async def test_a_channel_that_disappears_mid_hand_cancels_the_hand(rig: Rig) -> None:
    await mid_hand(rig)
    rig.bot.channels.clear()
    await rig.press(ANN, "hit")
    await rig.time.advance(40)
    assert rig.table.phase == "idle" and restored(rig)


async def test_two_updates_at_once_end_with_the_newest(rig: Rig) -> None:
    gate = rig.channel.gate = asyncio.Event()
    rig.table.last = "old"
    first = asyncio.create_task(rig.table.show())
    await rig.time.settle()
    rig.table.last = "new"
    second = asyncio.create_task(rig.table.show())
    await rig.time.settle()
    assert rig.channel.attempts == 2, "the second waits for the first"
    gate.set()
    await asyncio.gather(first, second)
    assert [t.split("\n")[2] for t, _ in rig.channel.shown[-2:]] == ["old", "new"]


# The channel


async def test_the_table_is_posted_once_and_reposted_when_deleted(rig: Rig) -> None:
    first = rig.message_id
    assert rig.channel.tables == [first]
    await rig.table.recheck()
    assert rig.channel.sends == 1
    await rig.table.on_raw_message_delete(SimpleNamespace(message_id=5))  # type: ignore[arg-type]
    assert rig.channel.sends == 1
    del rig.channel.messages[first]
    await rig.table.on_raw_message_delete(SimpleNamespace(message_id=first))  # type: ignore[arg-type]
    assert rig.channel.sends == 2 and rig.channel.tables == [rig.message_id]
    del rig.channel.messages[rig.message_id]
    await rig.table.on_raw_bulk_message_delete(
        SimpleNamespace(message_ids={rig.message_id})  # type: ignore[arg-type]
    )
    assert rig.channel.sends == 3


async def test_an_update_that_finds_the_message_gone_posts_it_again(rig: Rig) -> None:
    rig.channel.messages.clear()
    await rig.seat(ANN)
    assert rig.channel.sends == 2 and rig.channel.tables == [rig.message_id]


async def test_other_messages_in_the_channel_are_deleted(rig: Rig) -> None:
    other = Posted(rig.channel, 7, author=55)
    rig.channel.messages[7] = other
    message = SimpleNamespace(
        channel=SimpleNamespace(id=CHANNEL), author=SimpleNamespace(id=55), delete=other.delete
    )
    await rig.table.on_message(message)  # type: ignore[arg-type]
    assert 7 not in rig.channel.messages
    mine = SimpleNamespace(
        channel=SimpleNamespace(id=CHANNEL), author=SimpleNamespace(id=1), delete=None
    )
    elsewhere = SimpleNamespace(
        channel=SimpleNamespace(id=1), author=SimpleNamespace(id=55), delete=None
    )
    await rig.table.on_message(mine)  # type: ignore[arg-type]
    await rig.table.on_message(elsewhere)  # type: ignore[arg-type]


async def test_a_start_clears_strays_but_keeps_the_table(rig: Rig) -> None:
    keep = rig.message_id
    rig.channel.messages[7] = Posted(rig.channel, 7, author=55)
    await rig.table.close()
    await rig.new_table().start()
    assert rig.channel.tables == [keep]


async def test_a_post_that_cannot_reach_discord_is_retried(
    tmp_path: Path, no_channel_setup: list[Any]
) -> None:
    db = Database(tmp_path / "other.db")
    rig = Rig(db)
    rig.channel.error = OSError("down")
    await rig.table.start()
    assert not rig.channel.tables and len(no_channel_setup) == 1
    rig.channel.error = None
    await rig.time.advance(61)
    assert rig.channel.tables == [rig.message_id]
    await rig.table.close()
    db.close()


@pytest.fixture
async def dev(tmp_path: Path) -> AsyncIterator[Rig]:
    db = Database(tmp_path / "dev.db")
    rig = Rig(db)
    rig.bot.config.background_jobs = False
    # A snapshot of prod's settings.
    db.set_setting(MESSAGE_KEY, "4444")
    demo = Channel(960, "panda-demo", rig.time)
    rig.bot.channels[960] = demo
    rig.bot.guild.text_channels.append(demo)
    await rig.table.start()
    yield rig
    await rig.table.close()
    db.close()


async def test_a_dev_session_uses_only_the_demo_channel(
    dev: Rig, no_channel_setup: list[Any]
) -> None:
    demo, real = dev.bot.channels[960], dev.channel
    assert no_channel_setup == [] and real.attempts == 0
    [message_id] = demo.tables
    assert len(demo.rules) == 1
    assert dev.db.get_setting(MESSAGE_KEY) == "4444"
    assert (await dev.press(ANN, "sit", message_id=4444)).response.sent
    assert dev.table.seats == [None] * 4
    assert (await dev.press(ANN, "sit", message_id=message_id)).response.deferred is not None
    assert dev.table.seats[0] is not None and real.attempts == 0
    await dev.table.on_message(
        SimpleNamespace(channel=SimpleNamespace(id=CHANNEL), author=SimpleNamespace(id=55))  # type: ignore[arg-type]
    )
    await dev.table.close()
    assert demo.messages == {} and dev.db.get_setting(MESSAGE_KEY) == "4444"
    assert dev.db.get_setting(BLACKJACK_CHANNEL_KEY) == str(CHANNEL)


async def test_a_dev_session_without_a_demo_channel_posts_nothing(tmp_path: Path) -> None:
    db = Database(tmp_path / "dev.db")
    rig = Rig(db)
    rig.bot.config.background_jobs = False
    await rig.table.start()
    assert rig.channel.attempts == 0
    assert await rig.said(ANN, "sit") == "Wait for the next hand."
    await rig.table.close()
    db.close()


async def test_buttons_work_after_a_restart_through_discords_own_dispatch(rig: Rig) -> None:
    sent = rig.table.view()
    await rig.table.close()
    table = rig.new_table()
    await table.start()
    message = SimpleNamespace(
        id=rig.message_id,
        flags=discord.MessageFlags(components_v2=True),
        components=[_component_factory(c) for c in sent.to_components()],
    )
    interaction = rig.interaction(ANN)
    interaction.message = message  # type: ignore[attr-defined]
    custom_id = next(
        i.custom_id for i in sent.walk_children()
        if isinstance(i, BlackjackButton) and i.item.label == "Sit"
    )
    interaction.data = {"custom_id": custom_id, "component_type": 2}
    store = ViewStore(SimpleNamespace())  # type: ignore[arg-type]
    store.add_dynamic_items(BlackjackButton)
    await store.schedule_dynamic_item_call(
        2, BlackjackButton, interaction, custom_id,  # type: ignore[arg-type]
        BlackjackButton.__discord_ui_compiled_template__.fullmatch(custom_id),  # type: ignore[arg-type]
    )
    assert table.seats[0] is not None
    await table.close()


async def test_an_unexpected_error_is_answered_privately(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def boom(*_: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(rig.table, "_sit", boom)
    with caplog.at_level(logging.ERROR):
        interaction = await rig.press(ANN, "sit")
    [sent] = interaction.response.sent
    assert sent.ephemeral and "wrong" in (sent.content or "")


# An old message


def hang(rig: Rig) -> None:
    """The next write never returns."""
    rig.channel.gate = asyncio.Event()


async def test_an_old_table_is_replaced_between_hands_without_a_notification(rig: Rig) -> None:
    first = rig.message_id
    await rig.time.advance(40 * 60 - 1)
    await rig.seat(ANN)
    assert rig.message_id == first and rig.channel.sends == 1
    await rig.time.advance(2)
    await rig.seat(BOB)
    assert rig.message_id != first and rig.channel.tables == [rig.message_id]
    assert rig.channel.silent[-1] is True and "Press Deal now" in rig.text()


async def test_an_old_table_is_replaced_as_betting_begins(rig: Rig) -> None:
    await rig.seat(ANN, BOB)
    first = rig.message_id
    rig.table._clock = lambda: rig.time.now + 45 * 60
    await rig.said(ANN, "deal")
    assert rig.message_id != first and rig.channel.tables == [rig.message_id]
    assert "Place your bets" in rig.text()


async def test_a_table_is_never_replaced_while_cards_are_out(rig: Rig) -> None:
    await mid_hand(rig)
    first = rig.message_id
    rig.table._clock = lambda: rig.time.now + 50 * 60
    await rig.table.show()
    assert rig.message_id == first and rig.channel.sends == 1


async def test_a_start_replaces_an_old_table(rig: Rig) -> None:
    first = rig.message_id
    await rig.table.close()
    await rig.time.advance(3600)
    table = rig.new_table()
    await table.start()
    assert rig.message_id != first and rig.channel.tables == [rig.message_id]
    await table.close()


async def test_the_old_table_is_used_while_a_new_one_cannot_be_posted(rig: Rig) -> None:
    first = rig.message_id
    await rig.time.advance(3600)
    rig.channel.send_error = server_error()
    await asyncio.wait_for(rig.seat(ANN), 1)
    assert rig.message_id == first and "Press Deal now" in rig.text()
    rig.channel.send_error = None
    await rig.seat(BOB)
    assert rig.message_id != first and rig.channel.tables == [rig.message_id]


async def test_a_new_table_that_hangs_falls_back_on_the_old_one(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(blackjack, "REPLACE_S", 0.02)
    first = rig.message_id
    await rig.time.advance(3600)
    hang(rig)
    await asyncio.wait_for(rig.seat(ANN), 1)
    assert rig.message_id == first and "Press Deal now" in rig.text()


@pytest.mark.parametrize("error", [server_error(), OSError("down")])
async def test_an_old_table_that_stays_is_dead_and_deleted_later(
    rig: Rig, error: Exception
) -> None:
    first = rig.message_id
    await rig.time.advance(3600)
    rig.channel.delete_error = error
    await rig.table._write()
    assert rig.message_id != first and first in rig.channel.messages
    response = (await rig.press(ANN, "sit", message_id=first)).response
    assert [s.content for s in response.sent] == ["Wait for the next hand."]
    assert rig.table.seats == [None] * 4
    rig.channel.delete_error = None
    await rig.seat(ANN)
    assert rig.channel.tables == [rig.message_id]


async def test_a_bet_box_still_works_after_the_table_is_replaced(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    box = await rig.open_box(ANN)
    interaction = rig.interaction(ANN)
    await rig.table.on_raw_message_delete(
        SimpleNamespace(message_id=rig.message_id)  # type: ignore[arg-type]
    )
    box.amount._value = "500"
    await box.on_submit(interaction)  # type: ignore[arg-type]
    assert rig.stake(ANN) == 500


async def test_a_table_that_cannot_be_edited_any_more_is_posted_anew(rig: Rig) -> None:
    await mid_hand(rig)
    first = rig.message_id
    spent = discord.HTTPException(
        SimpleNamespace(status=429, reason="Too Many Requests"),  # type: ignore[arg-type]
        {"code": 30046, "message": "Maximum number of edits reached"},
    )

    async def refuse(**_: Any) -> None:
        raise spent

    rig.channel.messages[first].edit = refuse  # type: ignore[method-assign]
    await rig.said(ANN, "hit")
    assert rig.message_id != first and rig.channel.tables == [rig.message_id]
    assert rig.table.phase == "playing"


async def test_a_dev_session_replaces_and_later_removes_its_old_table(dev: Rig) -> None:
    demo = dev.bot.channels[960]
    [first] = demo.tables
    await dev.time.advance(3600)
    demo.delete_error = server_error()
    await dev.table._write()
    assert len(demo.tables) == 2
    demo.delete_error = None
    await dev.table.close()
    assert demo.messages == {}


# Strays


async def test_a_stray_that_cannot_be_deleted_is_skipped_and_history_left_alone(
    rig: Rig,
) -> None:
    await rig.table.close()
    attempts: list[int] = []

    async def refuse() -> None:
        attempts.append(1)
        raise forbidden()

    stuck, other = Posted(rig.channel, 7, author=55), Posted(rig.channel, 8, author=55)
    stuck.delete = refuse  # type: ignore[method-assign]
    rig.channel.messages = {7: stuck, 8: other, **rig.channel.messages}
    reads = rig.channel.history_reads
    table = rig.table = rig.new_table()
    await table.start()
    assert 8 not in rig.channel.messages
    await rig.betting(ANN)
    await rig.bet(ANN, 100)
    await rig.finish()
    assert len(attempts) == 1 and rig.channel.history_reads == reads + 1
    await table.close()


async def test_strays_are_not_looked_for_during_a_hand(rig: Rig) -> None:
    await mid_hand(rig)
    rig.table._strays_due = True
    reads = rig.channel.history_reads
    await rig.said(ANN, "hit")
    assert rig.channel.history_reads == reads


# Slow and lost answers


async def test_a_hung_write_is_given_up_and_the_newest_state_shown(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(blackjack, "WRITE_S", 0.02)
    await mid_hand(rig)
    gate = asyncio.Event()
    rig.bot.http = SimpleNamespace(_global_over=gate)  # type: ignore[attr-defined]
    hang(rig)
    await rig.press(ANN, "hit")
    await asyncio.sleep(0.05)
    await rig.time.advance(3)
    assert gate.is_set(), "discord.py's other requests are let through"
    assert rig.table.phase == "playing" and "You have" in rig.text()


async def test_a_single_try_ends_when_its_write_hangs(
    rig: Rig, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(blackjack, "WRITE_S", 0.02)
    hang(rig)
    assert await asyncio.wait_for(rig.table.show(patience=0), 1) is False


async def test_a_reconnect_is_not_held_up_and_close_stops_the_check(rig: Rig) -> None:
    hang(rig)
    await asyncio.wait_for(rig.table.recheck(), 1)
    await rig.time.settle()
    task = rig.table._rechecking
    assert task is not None and not task.done()
    await rig.table.close()
    assert task.cancelled()


async def lost(rig: Rig, user: int, action: str) -> None:
    """A press whose acknowledgement never reaches Discord."""
    interaction = rig.interaction(user)

    async def fail(*_: Any, **__: Any) -> None:
        raise not_found()

    interaction.response.defer = fail  # type: ignore[method-assign]
    interaction.response.send_message = fail  # type: ignore[method-assign]
    button = BlackjackButton(discord.ui.Button(custom_id=f"panda:bj:{action}:{rig.table.step}"))
    await button.callback(interaction)  # type: ignore[arg-type]
    await rig.time.settle()


async def test_sit_and_leave_are_shown_when_the_answer_is_lost(
    rig: Rig, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        await lost(rig, ANN, "sit")
    assert "Press Deal now" in rig.text()
    assert "unexpected error in blackjack button sit" in caplog.text
    await lost(rig, ANN, "leave")
    assert "Press Sit to join" in rig.text()


async def test_a_bet_is_shown_when_the_answer_is_lost(rig: Rig) -> None:
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 100)
    await rig.finish()
    await rig.said(ANN, "deal")
    await lost(rig, ANN, "same")
    assert rig.pictures[-1][0][0].bet == 100


async def test_deal_now_and_moves_are_shown_when_the_answer_is_lost(rig: Rig) -> None:
    stack(rig, "Ks 2s 7h 3s 4s")
    await rig.seat(ANN)
    await lost(rig, ANN, "deal")
    assert "Place your bets" in rig.text()
    await rig.bet(ANN, 100)
    await rig.until_move()
    await lost(rig, ANN, "hit")
    assert "You have 9." in rig.text()


# Smaller guards


async def test_betting_begins_by_returning_any_stake_left_over(rig: Rig) -> None:
    await rig.seat(ANN)
    assert blackjack.place_bet(rig.db, BOB, 500, 0)
    await rig.said(ANN, "deal")
    assert rig.balance(BOB) == START_BAMBOO and rig.stake(BOB) == 0


async def test_the_chairs_are_freed_after_a_failed_hand(rig: Rig) -> None:
    await one_player(rig, "Ks 5s 7h 6s")
    rig.bot.ws.open = False
    await rig.time.advance(21)
    assert rig.table.phase == "idle" and rig.table.seats[0] is not None
    await rig.time.advance(601)
    assert rig.table.seats == [None] * 4


@pytest.mark.parametrize(("delay", "gap"), [(0.6, 1.0), (1.5, 1.5)])
async def test_a_slow_update_counts_towards_the_second_between_cards(
    rig: Rig, delay: float, gap: float
) -> None:
    await rig.betting(ANN)
    box = await rig.open_box(ANN)
    box.amount._value = "100"
    rig.channel.delay = delay
    press = asyncio.create_task(box.on_submit(rig.interaction(ANN)))  # type: ignore[arg-type]
    times: list[float] = []
    for _ in range(100):
        await rig.time.advance(0.1)
        dealt = len(rig.table.dealer) + len(rig.table.seats[0].hand)  # type: ignore[union-attr]
        if dealt > len(times):
            times.append(rig.time.now)
    await press
    # The first card also waits for the redraw that the bet itself asked for.
    assert [b - a for a, b in zip(times[1:3], times[2:4])] == pytest.approx([gap] * 2, abs=0.11)


def test_the_first_step_is_not_a_fixed_number(rig: Rig) -> None:
    steps = {rig.new_table().step for _ in range(3)}
    assert len(steps) == 3


async def test_a_bust_is_red_before_the_hand_is_settled(rig: Rig) -> None:
    await mid_hand(rig)
    rig.table.deck.append(("K", "h"))
    rig.table.deck.append(("Q", "h"))
    await rig.said(ANN, "hit")
    await rig.said(ANN, "hit")
    chair = rig.pictures[-1][0][0]
    assert (chair.label, chair.won) == ("Bust", -1000) and rig.stake(ANN) == 1000


async def test_the_real_picture_is_drawn_through_a_hand(rig: Rig) -> None:
    await rig.table.close()
    pictures: list[bytes] = []
    table = blackjack.BlackjackTable(
        rig.bot, clock=rig.time.clock, sleep=rig.time.sleep, rng=rig.deck
    )
    rig.table = rig.bot.blackjack = table
    real = table._render

    async def keep(*args: Any) -> bytes:
        pictures.append(await real(*args))
        return pictures[-1]

    table._render = keep
    await table.start()

    async def drawn(done: Any) -> None:
        for _ in range(500):
            if done():
                return
            await asyncio.sleep(0.01)
            await rig.time.advance(0.5)
        raise AssertionError(table.phase)

    stack(rig, "Ks 5s 7h 6s")
    await rig.betting(ANN)
    await rig.bet(ANN, 100)
    await drawn(lambda: table.turn_open)
    await rig.said(ANN, "stand")
    await drawn(lambda: table.phase == "idle" and "Ann **" in rig.text())
    assert len(pictures) > 6 and all(p.startswith(b"\x89PNG") for p in pictures)
    await table.close()


async def test_one_members_valuation_counts_their_stake(rig: Rig) -> None:
    stocks = StockService(rig.bot, clock=rig.time.clock)
    await rig.betting(ANN, BOB)
    await rig.bet(ANN, 10_000)
    assert stocks.valuation(ANN) == stocks.valuations()[ANN] == START_BAMBOO


# Random play


async def test_hundreds_of_random_hands_create_and_lose_no_bamboo(rig: Rig) -> None:
    rng = random.Random(11)
    users = list(NAMES)
    start = {u: START_BAMBOO for u in users}
    rig.db.bamboo_add(EVE, 900 - START_BAMBOO, "test", 0)
    start[EVE] = 900
    boxes: list[tuple[int, Any]] = []
    actions = ["sit", "sit", "leave", "deal", "deal", "bet", "same", "same", "hit", "stand",
               "double"]
    hands = 0
    for n in range(40_000):
        if hands >= 300:
            break
        table = rig.table
        user, roll = rng.choice(users), rng.random()
        was = table.phase
        if roll < 0.12:
            await rig.time.advance(rng.choice([0.5, 1, 3, 8, 21]))
        elif roll < 0.2 and boxes:
            user, box = rng.choice(boxes)
            await rig.submit(user, box, str(rng.choice([50, 100, 250, 999, 10_000, 20_000])))
        else:
            if table.phase == "playing" and table.turn >= 0 and rng.random() < 0.7:
                seat = table.seats[table.turn]
                assert seat is not None
                user, action = seat.user_id, rng.choice(["hit", "stand", "double"])
            else:
                action = rng.choice(actions)
            step = table.step if rng.random() < 0.9 else table.step - 1
            interaction = await rig.press(user, action, step)
            boxes = [*boxes, *((user, m) for m in interaction.modals)][-8:]  # type: ignore[attr-defined]
        if was != "idle" and table.phase == "idle":
            hands += 1
        held = dict(rig.db.blackjack_stakes())
        won = dict(rig.db.blackjack_net(0, 2**40))
        for u in users:
            assert rig.balance(u) + held.get(u, 0) == start[u] + won.get(u, 0), (n, u)
        if table.phase == "idle":
            assert held == {}, n
        else:
            bets = {s.user_id: s.bet for s in table.seats if s and s.bet}
            assert held == bets, n
        assert FAILED not in table.last
        if rig.balance(user) < 100:
            rig.db.bamboo_add(user, 2000, "test", 0)
            start[user] += 2000
    assert hands >= 300
    assert rig.db._conn.execute("SELECT COUNT(*) FROM blackjack_results").fetchone()[0] > 200
    reasons = {r[0] for r in rig.db._conn.execute("SELECT DISTINCT reason FROM bamboo_ledger")}
    assert reasons == {"test", "blackjack bet", "blackjack refund", "blackjack win"}
    await rig.table.close()
    assert rig.db.blackjack_stakes() == []


async def test_the_last_players_stand_is_shown_before_the_dealer_turns(rig: Rig) -> None:
    await mid_hand(rig)
    await rig.said(ANN, "stand")
    await rig.said(BOB, "stand")
    assert rig.text().split("\n")[1:] == ["**Bob's turn.**", "Bob stands on 11."]
    await rig.finish()
    assert any(line.startswith("The dealer flips") for line in rig.lines())


async def test_no_move_is_taken_once_a_turn_is_over(rig: Rig) -> None:
    await one_player(rig, "Ks 5s 7h 6s 2s 3s")
    await rig.said(ANN, "double")
    assert rig.table.phase == "playing" and not rig.table.turn_open
    for action in ("hit", "stand", "double"):
        assert await rig.said(ANN, action) == "Wait for the next hand."
    assert len(rig.table.seats[0].hand) == 3  # type: ignore[union-attr]
    assert rig.stake(ANN) == 2000


async def test_a_second_start_leaves_a_hand_that_is_on(rig: Rig) -> None:
    await mid_hand(rig)
    await rig.table.start()
    assert rig.stake(ANN) == 1000 and rig.stake(BOB) == 2000
    assert rig.table.phase == "playing"


async def test_a_bet_that_cannot_be_shown_cancels_the_hand_even_if_discord_comes_back(
    rig: Rig,
) -> None:
    await rig.betting(ANN, BOB)
    box = await rig.open_box(ANN)
    box.amount._value = "1000"
    rig.channel.error = OSError("down")
    task = asyncio.create_task(box.on_submit(rig.interaction(ANN)))  # type: ignore[arg-type]
    await rig.time.advance(31)
    rig.channel.error = None
    await rig.time.advance(10)
    await task
    assert rig.table.phase == "idle" and rig.balance(ANN) == START_BAMBOO
    assert FAILED in rig.text() and rig.table.dealer == []


async def test_a_press_at_the_end_of_the_10_minutes_keeps_the_chairs(rig: Rig) -> None:
    await rig.seat(ANN)
    await rig.time.advance(599)
    gate = rig.channel.gate = asyncio.Event()
    press = asyncio.create_task(rig.press(BOB, "sit"))
    await rig.time.advance(5)
    gate.set()
    await press
    assert [s.user_id for s in rig.table.seats if s] == [ANN, BOB]


async def test_the_rules_are_above_the_table_and_posted_once(rig: Rig) -> None:
    await rig.table.start()
    assert list(rig.channel.messages) == [int(rig.db.get_setting(RULES_KEY) or 0), rig.message_id]
    [text] = rig.channel.rules.values()
    assert text == RULES and len(text) <= 2000
    assert "bet 100 to 10,000" in text and "17 or more" in text
    before = list(rig.channel.messages)
    rig.table = rig.new_table()
    await rig.table.start()
    assert list(rig.channel.messages) == before


async def test_the_rules_are_brought_up_to_date_by_a_start(rig: Rig) -> None:
    await rig.table.start()
    [rules] = rig.channel.rules
    rig.channel.rules[rules] = "old"
    rig.table = rig.new_table()
    await rig.table.start()
    assert rig.channel.rules == {rules: RULES}


async def test_the_rules_stay_above_when_the_table_is_replaced(rig: Rig) -> None:
    await rig.table.start()
    [rules], first = rig.channel.rules, rig.message_id
    rig.time.now += 3600
    await rig.said(ANN, "sit")
    assert rig.message_id != first
    assert list(rig.channel.messages) == [rules, rig.message_id]


async def test_deleted_rules_come_back_above_a_new_table(rig: Rig) -> None:
    await rig.table.start()
    [rules], first = rig.channel.rules, rig.message_id
    del rig.channel.messages[rules], rig.channel.rules[rules]
    await rig.table.on_raw_message_delete(SimpleNamespace(message_id=rules))  # type: ignore[arg-type]
    [again] = rig.channel.rules
    assert again != rules and rig.message_id != first
    assert list(rig.channel.messages) == [again, rig.message_id]


async def test_rules_deleted_during_a_hand_wait_for_its_end(rig: Rig) -> None:
    await one_player(rig, "Ks 5s 7h 6s")
    [rules], first = rig.channel.rules, rig.message_id
    del rig.channel.messages[rules], rig.channel.rules[rules]
    await rig.table.on_raw_message_delete(SimpleNamespace(message_id=rules))  # type: ignore[arg-type]
    assert not rig.channel.rules and rig.message_id == first
    await rig.finish()
    [again] = rig.channel.rules
    assert list(rig.channel.messages) == [again, rig.message_id]


async def test_rules_that_cannot_be_posted_do_not_stop_the_table(rig: Rig) -> None:
    rig.channel.messages.clear()
    rig.channel.rules.clear()
    rig.db.delete_setting(RULES_KEY)
    rig.table = rig.new_table()
    rig.channel.rules_error = ConnectionResetError()
    await rig.table.start()
    assert rig.channel.tables == [rig.message_id] and not rig.channel.rules
    rig.channel.rules_error = None
    await rig.said(ANN, "sit")
    [rules] = rig.channel.rules
    assert list(rig.channel.messages) == [rules, rig.message_id]
