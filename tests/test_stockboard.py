"""stockboard.py: the public price list, the private board and every trade it answers."""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
import re
import threading
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import aiohttp
import discord
import pytest
from discord.components import _component_factory
from discord.ui.view import ViewStore

from panda import stockboard, stocks
from panda.db import Database
from panda.setup import STOCK_CHANNEL_KEY
from panda.stockboard import (
    STOCK_MESSAGE_KEY,
    AmountModal,
    StockBoard,
    StockButton,
    board_view,
    parse_amount,
    public_listing,
    public_view,
)
from panda.stocks import StockService
from tests.interaction_fakes import (
    FakeInteraction,
    FakeUser,
    bad_request,
    forbidden,
    not_found,
)
from tests.test_stocks import ANN, BOB, OPENING, Clock

CHANNEL = 900


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(STOCK_CHANNEL_KEY, str(CHANNEL))
    yield database
    database.close()


class Bot:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.config = SimpleNamespace(background_jobs=True)
        self.user = SimpleNamespace(id=1)
        self.clock = Clock(OPENING)
        self.stocks = StockService(self, clock=self.clock, rng=random.Random(4))
        self.stocks.seed()
        self.channel: Any = None

    def get_channel(self, channel_id: int) -> Any:
        return self.channel


@pytest.fixture
def bot(db: Database) -> Bot:
    return Bot(db)


def stock(bot: Bot, name: str) -> Any:
    return next(s for s in bot.stocks.live_stocks() if s.name == name)


def pay(bot: Bot, user_id: int, amount: int) -> None:
    bot.db.bamboo_add(user_id, amount, "test", 0)


def buy(bot: Bot, user_id: int, name: str, amount: int) -> None:
    trade = bot.stocks.buy(
        user_id, stock(bot, name).id, amount,
        tick=bot.stocks.current_tick, nonce=f"t{user_id}{name}{bot.stocks.current_tick}{amount}",
    )
    assert trade.ok


def set_price(bot: Bot, name: str, price: float) -> None:
    bot.db._conn.execute("UPDATE stocks SET price = ? WHERE name = ?", (price, name))


def next_hour(bot: Bot, name: str, price: float) -> None:
    """A later tick with a price of the test's choosing."""
    set_price(bot, name, price)
    bot.db.set_setting("stock_last_hour", str(bot.stocks.current_tick + 1))
    bot.clock.now += 3600


def walk(view: Any) -> list[Any]:
    return list(view.walk_children())


def text_of(view: Any) -> str:
    return "\n".join(i.content for i in walk(view) if isinstance(i, discord.ui.TextDisplay))


def buttons(view: Any) -> dict[str, Any]:
    """custom_id to button, for the dynamic items of a view."""
    return {i.custom_id: i for i in walk(view) if isinstance(i, StockButton)}


def find(view: Any, label: str, nth: int = 0) -> str:
    return [c for c, b in buttons(view).items() if b.item.label == label][nth]


def view_of(bot: Bot) -> Any:
    return public_view(bot.stocks.current_tick, public_listing(bot.stocks))


def galleries(view: Any) -> list[Any]:
    return [i for i in walk(view) if isinstance(i, discord.ui.MediaGallery)]


def alt_texts(view: Any) -> list[str]:
    return [g.items[0].description for g in galleries(view)]


def count_components(components: list[dict[str, Any]]) -> int:
    total = 0
    for c in components:
        total += 1 + count_components(c.get("components", []))
        if "accessory" in c:
            total += 1
    return total


async def click(bot: Bot, user_id: int, custom_id: str) -> FakeInteraction:
    """Press a button the way discord.py does after a restart: from its custom id alone."""
    interaction = FakeInteraction(bot, user=FakeUser(user_id))
    modals: list[AmountModal] = []

    async def send_modal(modal: AmountModal) -> None:
        modals.append(modal)

    interaction.response.send_modal = send_modal  # type: ignore[attr-defined]
    interaction.modals = modals  # type: ignore[attr-defined]
    assert len(custom_id) <= 100
    assert StockButton.__discord_ui_compiled_template__.fullmatch(custom_id)
    item = await StockButton.from_custom_id(
        interaction, discord.ui.Button(custom_id=custom_id), None  # type: ignore[arg-type]
    )
    await item.callback(interaction)  # type: ignore[arg-type]
    return interaction


def shown(interaction: FakeInteraction) -> Any:
    [edit] = interaction.response.edited
    assert set(edit) == {"view"}
    return edit["view"]


def assert_left_alone(interaction: FakeInteraction) -> None:
    """Acknowledged, with the message not changed."""
    response = interaction.response
    assert response.deferred == {} and response.sent == [] and response.edited == []


async def assert_catching_up(bot: Bot, view: Any) -> None:
    text = text_of(view)
    assert text == (
        "**The market is still catching up. Try again in a minute.**\n"
        f"You have {bot.db.bamboo_balance(ANN):,} \U0001f38b left to spend."
    )
    assert [b.item.label for b in buttons(view).values()] == ["Close"]
    assert "## My board" in text_of(shown(await click(bot, ANN, find(view, "Close"))))


async def submit(bot: Bot, user_id: int, modal: AmountModal, typed: str) -> Any:
    modal.amount._value = typed
    interaction = FakeInteraction(bot, user=FakeUser(user_id))
    await modal.on_submit(interaction)  # type: ignore[arg-type]
    return shown(interaction)


async def ask(bot: Bot, user_id: int, action: str, name: str, typed: str) -> Any:
    """Press Buy or Sell and type an amount."""
    pressed = await click(bot, user_id, f"panda:stk:{action}:{stock(bot, name).id}:1:0")
    [modal] = pressed.modals  # type: ignore[attr-defined]
    return await submit(bot, user_id, modal, typed)


# The public list


def test_the_list_has_a_picture_per_type_between_the_words_and_the_button(bot: Bot) -> None:
    view = view_of(bot)
    head, *middle, row = view.children
    assert head.content == (
        "## Stock market\n"
        f"Prices change every hour. Last change: <t:{bot.stocks.current_tick * 3600}:t>"
    )
    assert [g.items[0].media.url for g in middle] == [
        f"attachment://stocks-{kind}.png" for kind in ("stable", "tech", "meme", "mystery")
    ]
    assert [b.item.label for b in row.children] == ["Open my board"]
    stable, tech, meme, mystery = alt_texts(view)
    assert stable.startswith("Stable stocks over 24 hours.\nCane-a-Cola: 100, up 0.0%.\n")
    assert tech.count("\n") == 9 and meme.count("\n") == 5 and "The Basement" in mystery


def test_the_list_shows_each_stocks_last_day(bot: Bot) -> None:
    listed = stock(bot, "Bamazon")
    for hour in range(1, 31):
        bot.db.add_stock_price(listed.id, bot.stocks.current_tick + 1, 100 + hour)
        next_hour(bot, "Bamazon", 100 + hour)
    rows = dict(public_listing(bot.stocks))["tech"]
    [row] = [r for r in rows if r.name == "Bamazon"]
    assert row.history == tuple(float(100 + hour) for hour in range(6, 31))
    assert (row.price, row.change) == (130.0, pytest.approx(130 / 106 - 1))


def test_a_stock_with_no_price_from_the_last_day_is_still_listed(bot: Bot) -> None:
    bot.db.set_setting("stock_last_hour", str(bot.stocks.current_tick + 48))
    [first, *_] = dict(public_listing(bot.stocks))["stable"]
    assert (first.history, first.change) == ((100.0,), 0.0)


def test_the_list_and_board_never_say_what_a_mystery_is(bot: Bot) -> None:
    pay(bot, ANN, 1000)
    buy(bot, ANN, "The Basement", 500)
    listing = public_listing(bot.stocks)
    mystery = alt_texts(view_of(bot))[-1]
    assert "The Basement" in mystery
    before = text_of(board_view(bot, ANN, 0, 0))
    bot.db._conn.execute("UPDATE stocks SET kind = 'meme' WHERE mystery = 1")
    assert public_listing(bot.stocks) == listing
    assert alt_texts(view_of(bot))[-1] == mystery
    assert text_of(board_view(bot, ANN, 0, 0)) == before


def test_an_empty_slot_is_not_listed(bot: Bot) -> None:
    bot.db.end_stock(stock(bot, "Ubear").id, 0.0, OPENING, "died")
    assert "Ubear" not in "".join(alt_texts(view_of(bot)))
    assert "Ubear" not in text_of(board_view(bot, ANN, 2, 0))


def test_a_type_with_nothing_listed_has_no_picture(bot: Bot) -> None:
    for listed in bot.stocks.live_stocks():
        if listed.kind == "meme":
            bot.db.end_stock(listed.id, 0.0, OPENING, "died")
    assert [kind for kind, _ in public_listing(bot.stocks)] == ["stable", "tech", "mystery"]
    assert len(galleries(view_of(bot))) == 3


def test_prices_and_changes_read_well() -> None:
    assert stockboard.change_text(0.041) == "\u25b2 4.1%"
    assert stockboard.change_text(-0.61) == "\u25bc 61.0%"


@pytest.mark.parametrize("action", ["buy", "sell", "all"])
async def test_a_market_catching_up_refuses_at_once_with_no_price(bot: Bot, action: str) -> None:
    pay(bot, ANN, 2_000)
    buy(bot, ANN, "Bamazon", 1_000)
    bot.clock.now += 3600
    pressed = await click(bot, ANN, f"panda:stk:{action}:{stock(bot, 'Bamazon').id}:2:0")
    assert pressed.modals == []  # type: ignore[attr-defined]
    await assert_catching_up(bot, shown(pressed))


@pytest.mark.parametrize(("action", "typed"), [("buy", "500"), ("sell", "500"), ("sell", "no")])
async def test_an_amount_typed_as_the_market_falls_behind_is_refused(
    bot: Bot, action: str, typed: str
) -> None:
    pay(bot, ANN, 2_000)
    buy(bot, ANN, "Bamazon", 1_000)
    pressed = await click(bot, ANN, f"panda:stk:{action}:{stock(bot, 'Bamazon').id}:2:0")
    [modal] = pressed.modals  # type: ignore[attr-defined]
    bot.clock.now += 3600
    await assert_catching_up(bot, await submit(bot, ANN, modal, typed))


@pytest.mark.parametrize("action", ["buy", "sell", "all"])
async def test_a_confirm_while_the_market_catches_up_is_refused(bot: Bot, action: str) -> None:
    pay(bot, ANN, 2_000)
    buy(bot, ANN, "Bamazon", 1_000)
    if action == "all":
        confirm = shown(await click(bot, ANN, f"panda:stk:all:{stock(bot, 'Bamazon').id}:2:0"))
    else:
        confirm = await ask(bot, ANN, action, "Bamazon", "500")
    bot.clock.now += 3600
    await assert_catching_up(bot, shown(await click(bot, ANN, find(confirm, "Confirm"))))
    assert bot.db.bamboo_balance(ANN) == 1_000


async def test_cancel_goes_back_to_the_same_tab_and_page(bot: Bot) -> None:
    pay(bot, ANN, 100_000)
    for held in bot.stocks.live_stocks()[:12]:
        buy(bot, ANN, held.name, 100)
    board = board_view(bot, ANN, 0, 1)
    confirm = shown(await click(bot, ANN, find(board, "Sell all")))
    back = shown(await click(bot, ANN, find(confirm, "Cancel")))
    assert text_of(back) == text_of(board)
    pressed = await click(bot, ANN, find(board, "Sell"))
    [modal] = pressed.modals  # type: ignore[attr-defined]
    error = await submit(bot, ANN, modal, "lots")
    assert text_of(shown(await click(bot, ANN, find(error, "Cancel")))) == text_of(board)


async def test_a_broken_amount_box_is_answered(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    pressed = await click(bot, ANN, f"panda:stk:buy:{stock(bot, 'Ubear').id}:2:0")
    [modal] = pressed.modals  # type: ignore[attr-defined]
    interaction = FakeInteraction(bot, user=FakeUser(ANN))
    with caplog.at_level(logging.ERROR):
        await modal.on_error(interaction, RuntimeError("secret"))  # type: ignore[arg-type]
    [sent] = interaction.response.sent
    assert sent.ephemeral and "wrong" in (sent.content or "")
    assert "secret" not in (sent.content or "")


async def test_with_background_jobs_off_the_private_board_still_opens(bot: Bot) -> None:
    bot.config.background_jobs = False
    interaction = await click(bot, ANN, "panda:stk:open")
    assert "## My board" in text_of(interaction.response.sent[0].kwargs["view"])


def test_the_public_button_survives_a_restart(bot: Bot) -> None:
    view = view_of(bot)
    assert view.is_persistent()
    [button] = view.children[-1].children
    assert (button.item.label, button.custom_id) == ("Open my board", "panda:stk:open")  # type: ignore[attr-defined]


# The private board


async def test_open_sends_a_private_board_on_my_stocks(bot: Bot) -> None:
    interaction = await click(bot, ANN, "panda:stk:open")
    [sent] = interaction.response.sent
    assert sent.content is None and sent.ephemeral
    view = sent.kwargs["view"]
    assert isinstance(view, discord.ui.LayoutView)
    assert "You don't own any stocks yet. Pick another tab to buy one." in text_of(view)
    assert "To spend: **0 \U0001f38b**. Everything together: **0 \U0001f38b**" in text_of(view)
    assert [b.item.label for b in buttons(view).values()] == list(stockboard.TABS)


def test_each_tab_lists_its_stocks(bot: Bot) -> None:
    def names(tab: int, page: int = 0) -> list[str]:
        return re.findall(r"^\*\*([^*:]+)\*\*$", text_of(board_view(bot, ANN, tab, page)), re.M)

    assert stockboard.TABS == ("My stocks", "Stable", "Tech", "Meme", "Mystery")
    assert names(1) == ["Cane-a-Cola", "McBamboo's", "Panda & Panda"]
    assert names(2) == ["Bamazon", "NapFlix", "Ubear", "Bearbnb", "PawPal"]
    assert names(2, 1) == ["Teslaw", "PandaSoft", "Envydia", "MetaWorse"]
    assert len(names(3)) == 5
    assert names(4) == ["Project Eggplant", "Unmarked Van LLC", "The Basement"]


def test_a_row_shows_what_was_put_in_and_what_it_is_worth(bot: Bot) -> None:
    pay(bot, ANN, 5_000)
    buy(bot, ANN, "Bamazon", 2_000)
    set_price(bot, "Bamazon", 150.0)
    text = text_of(board_view(bot, ANN, 0, 0))
    assert "Price 150 \u00b7 Last 24h \u25b2 50.0%\nYou put in 2,000 \u00b7 Worth now 3,000 (\u25b2 50.0%)" in text
    assert "To spend: **3,000 \U0001f38b**. Everything together: **6,000 \U0001f38b**" in text
    assert "You put in \u2013 \u00b7 Worth now \u2013\n" in text_of(board_view(bot, BOB, 1, 0)) + "\n"

    set_price(bot, "Bamazon", 75.0)
    assert "Worth now 1,500 (\u25bc 25.0%)" in text_of(board_view(bot, ANN, 0, 0))


def test_every_board_fits_in_a_message_when_someone_owns_all_20(bot: Bot) -> None:
    pay(bot, ANN, 100_000)
    for held in bot.stocks.live_stocks():
        buy(bot, ANN, held.name, 100)
    seen: list[str] = []
    for tab, pages in ((0, 4), (1, 1), (2, 2), (3, 1), (4, 1)):
        for page in range(pages):
            view = board_view(bot, ANN, tab, page)
            assert count_components(view.to_components()) <= 40
            assert view.content_length() <= 4000
            ids = [c.custom_id for c in walk(view) if isinstance(c, StockButton)]
            assert len(ids) == len(set(ids))
            if tab == 0:
                seen += re.findall(r"^\*\*([^*:]+)\*\*$", text_of(view), re.M)
    assert len(seen) == len(set(seen)) == 20
    # Six stocks without arrows is the fullest screen.
    for held in bot.stocks.live_stocks()[:6]:
        pay(bot, BOB, 200)
        buy(bot, BOB, held.name, 100)
    full = board_view(bot, BOB, 0, 0)
    assert count_components(full.to_components()) == 38
    assert not any(isinstance(i, discord.ui.Select) for i in walk(full))


async def test_back_and_next_page_through_my_stocks(bot: Bot) -> None:
    pay(bot, ANN, 100_000)
    for held in bot.stocks.live_stocks()[:7]:
        buy(bot, ANN, held.name, 100)
    view = board_view(bot, ANN, 0, 0)
    assert buttons(view)[find(view, "Back")].item.disabled
    view = shown(await click(bot, ANN, find(view, "Next")))
    assert "**Teslaw**" not in text_of(view) and "**PawPal**" not in text_of(view)
    assert buttons(view)[find(view, "Next")].item.disabled
    view = shown(await click(bot, ANN, find(view, "Back")))
    assert "**Cane-a-Cola**" in text_of(view)


async def test_a_page_that_no_longer_exists_shows_the_last(bot: Bot) -> None:
    pay(bot, ANN, 100_000)
    for held in bot.stocks.live_stocks()[:7]:
        buy(bot, ANN, held.name, 100)
    view = shown(await click(bot, ANN, "panda:stk:page:0:3"))
    assert "**Ubear**" in text_of(view) and "**Cane-a-Cola**" not in text_of(view)


async def test_a_button_only_ever_touches_the_clickers_own_holdings(bot: Bot) -> None:
    pay(bot, ANN, 1_000)
    buy(bot, ANN, "Bamazon", 1_000)
    mine = board_view(bot, ANN, 0, 0)
    for label in ("Sell", "Sell all"):
        view = shown(await click(bot, BOB, find(mine, label)))
        assert "You don't own any Bamazon." in text_of(view)
    confirm = shown(await click(bot, ANN, find(mine, "Sell all")))
    view = shown(await click(bot, BOB, find(confirm, "Confirm")))
    assert "You don't own any Bamazon." in text_of(view)
    assert bot.stocks.holdings(ANN) and bot.db.bamboo_balance(BOB) == 0


# Trading


async def test_buying_asks_confirms_and_reports(bot: Bot) -> None:
    pay(bot, ANN, 12_400)
    pressed = await click(bot, ANN, f"panda:stk:buy:{stock(bot, 'Bamazon').id}:2:0")
    [modal] = pressed.modals  # type: ignore[attr-defined]
    assert modal.title == "Buy Bamazon"
    [label] = modal.children
    assert (label.text, label.description) == ("How much to put in?", "You have 12,400 \U0001f38b")
    assert label.component.placeholder == "1000"

    confirm = await submit(bot, ANN, modal, "5,000")
    assert text_of(confirm) == (
        "## Buy Bamazon\nPut 5,000 \U0001f38b into Bamazon at 100 \U0001f38b a share?"
    )
    assert bot.db.bamboo_balance(ANN) == 12_400
    done = shown(await click(bot, ANN, find(confirm, "Confirm")))
    assert text_of(done) == (
        "**You put 5,000 \U0001f38b into Bamazon.**\nYou have 7,400 \U0001f38b left to spend."
    )
    back = shown(await click(bot, ANN, find(done, "Close")))
    assert "**Bamazon**" in text_of(back) and "**Teslaw**" not in text_of(back)


async def test_selling_part_and_all(bot: Bot) -> None:
    pay(bot, ANN, 3_000)
    buy(bot, ANN, "Bamazon", 3_000)
    confirm = await ask(bot, ANN, "sell", "Bamazon", "1000")
    assert text_of(confirm) == (
        "## Sell Bamazon\nSell 1,000 \U0001f38b of Bamazon? "
        "You made no gain, so there's no fee. You get 1,000 \U0001f38b."
    )
    done = shown(await click(bot, ANN, find(confirm, "Confirm")))
    assert "You sold 1,000 \U0001f38b of Bamazon and got 1,000 \U0001f38b." in text_of(done)

    pressed = await click(bot, ANN, f"panda:stk:all:{stock(bot, 'Bamazon').id}:0:0")
    assert pressed.modals == []  # type: ignore[attr-defined]
    confirm = shown(pressed)
    assert "Sell 2,000 \U0001f38b of Bamazon?" in text_of(confirm)
    done = shown(await click(bot, ANN, find(confirm, "Confirm")))
    assert "got 2,000 \U0001f38b." in text_of(done)
    assert bot.stocks.holdings(ANN) == [] and bot.db.bamboo_balance(ANN) == 3_000


@pytest.mark.parametrize(
    ("action", "typed", "message"),
    [
        ("buy", "lots", "Type a whole number."),
        ("buy", "0", "Type a whole number."),
        ("buy", "-5", "Type a whole number."),
        ("buy", "1.5", "Type a whole number."),
        ("buy", "99", "The minimum is 100 \U0001f38b."),
        ("buy", "60001", "You only have 58,000 \U0001f38b to spend."),
        ("buy", "49001", "The limit is 50,000 \U0001f38b in one stock."),
        ("sell", "", "Type a whole number."),
        ("sell", "1001", "Yours is only worth 1,000 \U0001f38b."),
    ],
)
async def test_an_amount_that_cannot_be_traded_says_why(
    bot: Bot, action: str, typed: str, message: str
) -> None:
    pay(bot, ANN, 59_000)
    buy(bot, ANN, "Bamazon", 1_000)
    view = await ask(bot, ANN, action, "Bamazon", typed)
    assert text_of(view) == f"## {action.title()} Bamazon\n{message}"
    assert [b.item.label for b in buttons(view).values()] == ["Try again", "Cancel"]
    again = await click(bot, ANN, find(view, "Try again"))
    assert len(again.modals) == 1  # type: ignore[attr-defined]


@pytest.mark.parametrize("action", ["buy", "sell", "all"])
async def test_a_stock_that_is_gone_says_so(bot: Bot, action: str) -> None:
    pay(bot, ANN, 1_000)
    gone = stock(bot, "Ubear")
    bot.db.end_stock(gone.id, 0.0, OPENING, "died")
    pressed = await click(bot, ANN, f"panda:stk:{action}:{gone.id}:2:0")
    assert pressed.modals == []  # type: ignore[attr-defined]
    assert "Ubear isn't on the market any more." in text_of(shown(pressed))


async def test_a_stock_that_goes_before_confirm_trades_nothing(bot: Bot) -> None:
    pay(bot, ANN, 1_000)
    confirm = await ask(bot, ANN, "buy", "Ubear", "500")
    bot.db.end_stock(stock(bot, "Ubear").id, 0.0, OPENING, "died")
    view = shown(await click(bot, ANN, find(confirm, "Confirm")))
    assert "Ubear isn't on the market any more." in text_of(view)
    assert bot.db.bamboo_balance(ANN) == 1_000


@pytest.mark.parametrize("action", ["sell", "all"])
async def test_selling_what_you_do_not_own_says_so_at_once(bot: Bot, action: str) -> None:
    pressed = await click(bot, ANN, f"panda:stk:{action}:{stock(bot, 'Ubear').id}:2:0")
    assert pressed.modals == []  # type: ignore[attr-defined]
    assert "You don't own any Ubear." in text_of(shown(pressed))


async def test_a_double_click_on_confirm_trades_once(bot: Bot) -> None:
    pay(bot, ANN, 5_000)
    confirm = await ask(bot, ANN, "buy", "Bamazon", "1000")
    custom_id = find(confirm, "Confirm")
    await click(bot, ANN, custom_id)
    again = await click(bot, ANN, custom_id)
    assert_left_alone(again)
    assert bot.db.bamboo_balance(ANN) == 4_000
    # Another screen is another trade.
    second = await ask(bot, ANN, "buy", "Bamazon", "1000")
    await click(bot, ANN, find(second, "Confirm"))
    assert bot.db.bamboo_balance(ANN) == 3_000


async def test_a_double_click_on_sell_all_says_it_went_through(bot: Bot) -> None:
    pay(bot, ANN, 1_000)
    buy(bot, ANN, "Bamazon", 1_000)
    confirm = shown(await click(bot, ANN, f"panda:stk:all:{stock(bot, 'Bamazon').id}:0:0"))
    custom_id = find(confirm, "Confirm")
    await click(bot, ANN, custom_id)
    assert_left_alone(await click(bot, ANN, custom_id))
    assert bot.db.bamboo_balance(ANN) == 1_000
    # Still so after buying again, though "all" would now be another amount.
    buy(bot, ANN, "Bamazon", 500)
    assert_left_alone(await click(bot, ANN, custom_id))
    assert bot.stocks.holdings(ANN)[0].worth == 500


@pytest.mark.parametrize(
    ("action", "asked"),
    [
        ("buy", "Put 500 \U0001f38b into Bamazon at 200 \U0001f38b a share?"),
        ("sell", "Sell 500 \U0001f38b of Bamazon? You made 250 \U0001f38b. "
         "After the 1% fee on that, you get 497 \U0001f38b."),
        ("all", "Sell 2,000 \U0001f38b of Bamazon? You made 1,000 \U0001f38b. "
         "After the 1% fee on that, you get 1,990 \U0001f38b."),
    ],
)
async def test_a_price_change_before_confirm_asks_again(
    bot: Bot, action: str, asked: str
) -> None:
    pay(bot, ANN, 2_000)
    buy(bot, ANN, "Bamazon", 1_000)
    if action == "all":
        confirm = shown(await click(bot, ANN, f"panda:stk:all:{stock(bot, 'Bamazon').id}:0:0"))
    else:
        confirm = await ask(bot, ANN, action, "Bamazon", "500")
    next_hour(bot, "Bamazon", 200.0)
    held = bot.stocks.holdings(ANN)[0].shares
    again = shown(await click(bot, ANN, find(confirm, "Confirm")))
    assert f"The price changed, so check again.\n{asked}" in text_of(again)
    assert bot.stocks.holdings(ANN)[0].shares == held and bot.db.bamboo_balance(ANN) == 1_000
    assert find(again, "Confirm") != find(confirm, "Confirm")
    done = shown(await click(bot, ANN, find(again, "Confirm")))
    assert "left to spend" in text_of(done)


async def test_a_price_fall_that_makes_the_sale_too_big_says_the_new_worth(bot: Bot) -> None:
    pay(bot, ANN, 1_000)
    buy(bot, ANN, "Bamazon", 1_000)
    confirm = await ask(bot, ANN, "sell", "Bamazon", "800")
    next_hour(bot, "Bamazon", 50.0)
    view = shown(await click(bot, ANN, find(confirm, "Confirm")))
    assert "Yours is only worth 500 \U0001f38b." in text_of(view)
    assert bot.stocks.holdings(ANN)[0].put_in == 1_000


async def test_sell_all_never_sells_more_than_the_screen_said(bot: Bot) -> None:
    pay(bot, ANN, 2_000)
    buy(bot, ANN, "Bamazon", 1_000)
    confirm = shown(await click(bot, ANN, f"panda:stk:all:{stock(bot, 'Bamazon').id}:0:0"))
    buy(bot, ANN, "Bamazon", 500)
    again = shown(await click(bot, ANN, find(confirm, "Confirm")))
    assert "What you own changed, so check again.\nSell 1,500 \U0001f38b" in text_of(again)
    assert bot.stocks.holdings(ANN)[0].worth == 1_500


def test_every_trade_status_has_words(bot: Bot) -> None:
    view = stock(bot, "Bamazon")
    source = inspect.getsource(stocks)
    block = source.split("# `Trade.status`\n")[1].split("\n@dataclass")[0]
    statuses = {getattr(stocks, name) for name in re.findall(r"^([A-Z_]+) = ", block, re.M)}
    assert {stocks.OK, stocks.NOT_READY} <= statuses
    for status in statuses - {stocks.OK}:
        assert stockboard.refusal_text(stocks.Trade(status, 1, view))


def test_amounts_are_read_with_commas() -> None:
    assert parse_amount(" 5,000 ") == 5_000
    assert parse_amount("\u00b2") is None


async def test_an_unexpected_error_is_answered_without_details(
    bot: Bot, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.ERROR):
        interaction = await click(bot, ANN, "panda:stk:tab:x")
    [sent] = interaction.response.sent
    assert sent.ephemeral and "wrong" in (sent.content or "")


# The message in #stock-market


def shown_on(view: Any, files: list[discord.File]) -> Any:
    """A written price list, checked for every picture it names being with it."""
    assert [g.items[0].media.url for g in galleries(view)] == [
        f"attachment://{file.filename}" for file in files
    ]
    assert all(file.fp.read().startswith(b"\x89PNG") for file in files)
    return view


class Message:
    def __init__(self, channel: Channel, message_id: int, author: int = 1) -> None:
        self.channel, self.id = channel, message_id
        self.author = SimpleNamespace(id=author)

    async def edit(self, **kwargs: Any) -> None:
        if self.id not in self.channel.messages:
            raise not_found()
        if self.channel.edit_error is not None:
            # The request has read the files by the time Discord refuses it.
            for file in kwargs["attachments"]:
                file.fp.read()
            raise self.channel.edit_error
        # What turns the old plain message into this one, and replaces the pictures.
        assert set(kwargs) == {"content", "view", "attachments"}
        assert kwargs["content"] is None
        self.channel.edits.append(shown_on(kwargs["view"], kwargs["attachments"]))

    async def delete(self) -> None:
        self.channel.messages.pop(self.id)


class Channel(discord.TextChannel):
    def __init__(self) -> None:
        self.id = CHANNEL
        self.messages: dict[int, Message] = {}
        self.sent: list[Any] = []
        self.edits: list[Any] = []
        self.error: Exception | None = None
        self.edit_error: Exception | None = None
        self._next = 100

    async def send(self, **kwargs: Any) -> Message:  # type: ignore[override]
        if self.error is not None:
            raise self.error
        assert set(kwargs) == {"view", "files", "silent"} and kwargs["silent"]
        self._next += 1
        self.sent.append(shown_on(kwargs["view"], kwargs["files"]))
        self.messages[self._next] = Message(self, self._next)
        return self.messages[self._next]

    def get_partial_message(self, message_id: int) -> Any:
        return self.messages.get(message_id) or Message(self, message_id)

    async def history(self, limit: int) -> Any:  # type: ignore[override]
        for message in list(self.messages.values()):
            yield message


@pytest.fixture
def channel(bot: Bot) -> Channel:
    bot.channel = Channel()
    return bot.channel


async def test_the_list_is_posted_once_and_edited_after_a_tick(
    bot: Bot, channel: Channel
) -> None:
    board = StockBoard(bot)
    await board.start()
    await board.refresh()
    assert len(channel.sent) == 1 and channel.edits == []
    bot.clock.now += 3600
    bot.stocks.tick()
    for task in list(bot.stocks._listening):
        await task
    assert len(channel.sent) == 1 and len(channel.edits) == 1
    assert channel.edits[0].to_components() == view_of(bot).to_components()


async def test_the_message_is_found_again_after_a_restart(bot: Bot, channel: Channel) -> None:
    await StockBoard(bot).start()
    await StockBoard(bot).start()
    assert len(channel.sent) == 1 and len(channel.edits) == 1


async def test_a_deleted_message_is_posted_again(bot: Bot, channel: Channel) -> None:
    board = StockBoard(bot)
    await board.start()
    first = int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)
    channel.messages.pop(first)
    await board.on_raw_message_delete(SimpleNamespace(message_id=5))  # type: ignore[arg-type]
    assert len(channel.sent) == 1
    await board.on_raw_message_delete(SimpleNamespace(message_id=first))  # type: ignore[arg-type]
    assert len(channel.sent) == 2
    second = int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)
    channel.messages.pop(second)
    await board.on_raw_bulk_message_delete(SimpleNamespace(message_ids={second}))  # type: ignore[arg-type]
    assert len(channel.sent) == 3


async def test_a_message_deleted_while_away_is_noticed_on_reconnect(
    bot: Bot, channel: Channel
) -> None:
    board = StockBoard(bot)
    await board.start()
    channel.messages.clear()
    await board.recheck()
    assert len(channel.sent) == 2


async def test_other_messages_are_cleared_from_the_channel(bot: Bot, channel: Channel) -> None:
    board = StockBoard(bot)
    channel.messages[7] = Message(channel, 7, author=55)
    await board.start()
    assert list(channel.messages) == [int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)]
    channel.messages[8] = Message(channel, 8, author=55)
    await board.on_message(channel.messages[8])  # type: ignore[arg-type]
    assert 8 not in channel.messages
    ours = int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)
    await board.on_message(channel.messages[ours])  # type: ignore[arg-type]
    assert ours in channel.messages
    elsewhere = SimpleNamespace(channel=SimpleNamespace(id=1), author=SimpleNamespace(id=55))
    await board.on_message(elsewhere)  # type: ignore[arg-type]


async def test_nothing_is_deleted_when_the_list_could_not_be_posted(
    bot: Bot, channel: Channel, caplog: pytest.LogCaptureFixture
) -> None:
    channel.error = forbidden()
    channel.messages[7] = Message(channel, 7, author=55)
    board = StockBoard(bot, retry_delay=0)
    await board.start()
    assert list(channel.messages) == [7]
    channel.error = None
    assert board._retry is not None
    await board._retry
    assert len(channel.sent) == 1
    await board.close()


async def test_no_market_posts_nothing(bot: Bot, channel: Channel) -> None:
    bot.db.delete_setting("stock_last_hour")
    await StockBoard(bot).start()
    assert channel.sent == []


async def test_discordpy_routes_a_click_on_a_board_from_before_a_restart(bot: Bot) -> None:
    """The library's own dispatch: rebuild the message's components, then swap in ours."""
    pay(bot, ANN, 1_000)
    buy(bot, ANN, "Bamazon", 500)
    sent = board_view(bot, ANN, 0, 0)
    message = SimpleNamespace(
        id=5,
        components=[_component_factory(c) for c in sent.to_components()],
        flags=discord.MessageFlags(components_v2=True),
    )
    interaction = FakeInteraction(bot, user=FakeUser(ANN))
    interaction.message = message  # type: ignore[attr-defined]
    custom_id = find(sent, "Sell all")
    interaction.data = {"custom_id": custom_id, "component_type": 2}
    store = ViewStore(SimpleNamespace())  # type: ignore[arg-type]
    store.add_dynamic_items(StockButton)
    await store.schedule_dynamic_item_call(
        2, StockButton, interaction, custom_id,  # type: ignore[arg-type]
        StockButton.__discord_ui_compiled_template__.fullmatch(custom_id),  # type: ignore[arg-type]
    )
    assert "Sell 500 \U0001f38b of Bamazon?" in text_of(shown(interaction))
    # A private board timing out must not unregister the buttons for everyone.
    store.add_view(sent, 5)
    store.remove_view(sent)
    assert StockButton in store._dynamic_items.values()


def connection_errors() -> list[Exception]:
    key = aiohttp.client_reqrep.ConnectionKey("discord.com", 443, True, True, None, None, None)
    return [
        OSError(113, "No route to host"),
        asyncio.TimeoutError(),
        aiohttp.ClientConnectorError(key, OSError(113, "No route to host")),
        aiohttp.ServerDisconnectedError(),
    ]


@pytest.mark.parametrize("error", connection_errors())
async def test_a_post_that_cannot_reach_discord_is_retried_and_still_cleans_up(
    bot: Bot, channel: Channel, error: Exception
) -> None:
    channel.error = error
    channel.messages[7] = Message(channel, 7, author=55)
    board = StockBoard(bot, retry_delay=0)
    await board.start()
    assert list(channel.messages) == [7] and board._retry is not None
    channel.error = None
    await board._retry
    assert list(channel.messages) == [int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)]
    await board.close()


@pytest.mark.parametrize(
    ("where", "error"),
    [("history", OSError("down")), ("history", forbidden()), ("delete", OSError("down"))],
)
async def test_a_cleanup_that_fails_is_done_later(
    bot: Bot, channel: Channel, error: Exception, where: str
) -> None:
    stray = Message(channel, 7, author=55)
    channel.messages[7] = stray
    history = channel.history

    async def broken_history(limit: int) -> Any:
        raise error
        yield

    async def broken_delete() -> None:
        raise error

    if where == "history":
        channel.history = broken_history  # type: ignore[method-assign]
    else:
        stray.delete = broken_delete  # type: ignore[method-assign]
    board = StockBoard(bot, retry_delay=0)
    await board.start()
    assert 7 in channel.messages
    assert (board._retry is not None) is isinstance(error, OSError)
    channel.history = history  # type: ignore[method-assign]
    vars(stray).pop("delete", None)
    await (board._retry if board._retry is not None else board.refresh())
    assert 7 not in channel.messages
    # Once only: it is a startup job.
    channel.messages[8] = Message(channel, 8, author=55)
    await board.refresh()
    assert 8 in channel.messages
    await board.close()


async def test_an_edit_that_cannot_reach_discord_is_retried(bot: Bot, channel: Channel) -> None:
    board = StockBoard(bot, retry_delay=0)
    await board.start()

    async def unreachable(**kwargs: Any) -> None:
        raise OSError("down")

    message = next(iter(channel.messages.values()))
    message.edit = unreachable  # type: ignore[method-assign]
    await board.recheck()
    assert board._retry is not None
    del message.edit
    await board._retry
    assert len(channel.edits) == 1
    await board.close()


async def test_a_delete_that_cannot_reach_discord_is_only_logged(
    bot: Bot, channel: Channel, caplog: pytest.LogCaptureFixture
) -> None:
    async def unreachable() -> None:
        raise OSError("down")

    other = Message(channel, 8, author=55)
    other.delete = unreachable  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR):
        await StockBoard(bot).on_message(other)  # type: ignore[arg-type]
    assert "could not delete message 8" in caplog.text


async def test_with_background_jobs_off_the_list_is_posted_only_if_there_is_none(
    bot: Bot, channel: Channel
) -> None:
    bot.config.background_jobs = False
    channel.messages[7] = Message(channel, 7, author=55)
    board = StockBoard(bot)
    await board.start()
    assert len(channel.sent) == 1 and 7 in channel.messages
    ours = int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)
    set_price(bot, "Bamazon", 150.0)
    await board.start()
    await board.refresh()
    await board.recheck()
    await board.on_message(channel.messages[7])  # type: ignore[arg-type]
    assert channel.edits == [] and 7 in channel.messages
    channel.messages.pop(ours)
    await board.on_raw_message_delete(SimpleNamespace(message_id=ours))  # type: ignore[arg-type]
    await board.on_raw_bulk_message_delete(SimpleNamespace(message_ids={ours}))  # type: ignore[arg-type]
    await board.start()
    await board.recheck()
    assert len(channel.sent) == 1 and channel.edits == []
    assert bot.db.get_setting(STOCK_MESSAGE_KEY) == str(ours)


def test_the_portfolio_adds_up_every_stock_held(bot: Bot) -> None:
    pay(bot, ANN, 10_000)
    assert "Portfolio" not in text_of(board_view(bot, ANN, 0, 0))
    buy(bot, ANN, "Bamazon", 2_000)
    buy(bot, ANN, "Ubear", 6_000)
    set_price(bot, "Bamazon", 150.0)
    set_price(bot, "Ubear", 90.0)
    line = "**Portfolio \u25b2 5.0%** \u00b7 You put in 8,000 \u00b7 Worth now 8,400\nPrices"
    for tab in range(len(stockboard.TABS)):
        assert line in text_of(board_view(bot, ANN, tab, 0))
    set_price(bot, "Ubear", 60.0)
    assert "Portfolio \u25bc 17.5%" in text_of(board_view(bot, ANN, 0, 0))


def draws(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The types drawn from here on."""
    drawn: list[str] = []
    real = stockboard.stockpic.draw

    def draw(kind: str, rows: Any) -> bytes:
        drawn.append(kind)
        return real(kind, rows)

    monkeypatch.setattr(stockboard.stockpic, "draw", draw)
    return drawn


async def test_nothing_is_drawn_or_edited_when_nothing_changed(
    bot: Bot, channel: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = StockBoard(bot)
    await board.start()
    drawn = draws(monkeypatch)
    await board.refresh()
    assert drawn == [] and channel.edits == []
    set_price(bot, "Bamazon", 150.0)
    await board.refresh()
    assert drawn == ["stable", "tech", "meme", "mystery"] and len(channel.edits) == 1


async def test_with_background_jobs_off_nothing_is_drawn_for_a_posted_list(
    bot: Bot, channel: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    await StockBoard(bot).start()
    bot.config.background_jobs = False
    drawn = draws(monkeypatch)
    await StockBoard(bot).start()
    assert drawn == []


async def test_the_words_and_pictures_are_of_one_moment(
    bot: Bot, channel: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    tick = bot.stocks.current_tick
    real = stockboard.stockpic.draw
    drawn: list[float] = []

    def draw(kind: str, rows: Any) -> bytes:
        if kind == "stable":
            next_hour(bot, "Bamazon", 150.0)
        drawn.extend(r.price for r in rows if r.name == "Bamazon")
        return real(kind, rows)

    async def inline(function: Any, *args: Any) -> Any:
        return function(*args)

    # On the loop's thread, which the database belongs to.
    monkeypatch.setattr(stockboard.asyncio, "to_thread", inline)
    monkeypatch.setattr(stockboard.stockpic, "draw", draw)
    await StockBoard(bot).start()
    assert drawn == [100.0]
    assert f"<t:{tick * 3600}:t>" in text_of(channel.sent[0])


async def test_a_refused_edit_posts_anew_and_deletes_the_old_message(
    bot: Bot, channel: Channel
) -> None:
    await StockBoard(bot).start()
    first = int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)
    channel.edit_error = bad_request()
    await StockBoard(bot).refresh()
    second = int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)
    assert second != first and len(channel.sent) == 2
    assert list(channel.messages) == [second]


async def test_the_old_message_stays_until_its_replacement_is_posted(
    bot: Bot, channel: Channel
) -> None:
    await StockBoard(bot).start()
    first = int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)
    channel.edit_error, channel.error = bad_request(), bad_request()
    board = StockBoard(bot, retry_delay=0)
    await board.refresh()
    assert list(channel.messages) == [first] and board._retry is not None
    channel.error = None
    await board._retry
    assert list(channel.messages) == [int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)] != [first]
    await board.close()


async def test_an_edit_refused_for_another_reason_posts_nothing(
    bot: Bot, channel: Channel
) -> None:
    await StockBoard(bot).start()
    channel.edit_error = forbidden()
    board = StockBoard(bot, retry_delay=0)
    await board.refresh()
    assert len(channel.sent) == 1 and board._retry is not None
    await board.close()


async def test_a_picture_that_fails_is_logged_and_drawn_later(
    bot: Bot,
    channel: Channel,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    board = StockBoard(bot, retry_delay=0)
    real = stockboard.stockpic.draw

    def broken(kind: str, rows: Any) -> bytes:
        raise RuntimeError("no font")

    monkeypatch.setattr(stockboard.stockpic, "draw", broken)
    with caplog.at_level(logging.ERROR):
        # Startup must carry on.
        await board.start()
    assert "could not draw the prices" in caplog.text
    assert channel.sent == [] and board._retry is not None
    monkeypatch.setattr(stockboard.stockpic, "draw", real)
    await board._retry
    assert len(channel.sent) == 1
    await board.close()


def refusal(status: int, code: int = 0) -> discord.HTTPException:
    response: Any = SimpleNamespace(status=status, reason="no")
    return discord.HTTPException(response, {"code": code, "message": "no"})


@pytest.mark.parametrize("status", [413, 429, 500])
async def test_only_a_refused_edit_posts_anew(
    bot: Bot, channel: Channel, status: int
) -> None:
    await StockBoard(bot).start()
    channel.edit_error = refusal(status)
    board = StockBoard(bot, retry_delay=0)
    await board.refresh()
    assert len(channel.sent) == 1 and board._retry is not None
    await board.close()


async def test_a_message_out_of_edits_is_replaced(bot: Bot, channel: Channel) -> None:
    await StockBoard(bot).start()
    channel.edit_error = refusal(429, stockboard.EDITS_SPENT)
    await StockBoard(bot).refresh()
    assert list(channel.messages) == [int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)]
    assert len(channel.sent) == 2


@pytest.mark.parametrize("live", [True, False])
async def test_a_post_whose_answer_is_lost_leaves_no_second_list(
    bot: Bot, channel: Channel, monkeypatch: pytest.MonkeyPatch, live: bool
) -> None:
    bot.config.background_jobs = live
    board, send = StockBoard(bot, retry_delay=0), channel.send

    async def lost(**kwargs: Any) -> None:
        await send(**kwargs)
        raise OSError("down")

    monkeypatch.setattr(channel, "send", lost)
    await board.refresh()
    monkeypatch.setattr(channel, "send", send)
    assert board._retry is not None
    await board._retry
    kept = int(bot.db.get_setting(STOCK_MESSAGE_KEY) or 0)
    # A dev session clears nothing from the channel.
    assert list(channel.messages) == ([kept] if live else [kept - 1, kept])
    await board.close()


async def test_a_stray_discord_failed_to_delete_is_tried_again(
    bot: Bot, channel: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    stray = channel.messages[7] = Message(channel, 7, author=55)
    delete = stray.delete

    async def failing() -> None:
        raise refusal(500)

    monkeypatch.setattr(stray, "delete", failing)
    board = StockBoard(bot)
    await board.start()
    assert 7 in channel.messages
    monkeypatch.setattr(stray, "delete", delete)
    await board.refresh()
    assert 7 not in channel.messages


async def test_closing_while_drawing_posts_nothing(
    bot: Bot, channel: Channel, monkeypatch: pytest.MonkeyPatch
) -> None:
    board = StockBoard(bot, retry_delay=0)
    started, go = threading.Event(), threading.Event()
    draw = stockboard.stockpic.draw

    def slow(kind: str, rows: Any) -> bytes:
        assert threading.current_thread() is not threading.main_thread()
        started.set()
        go.wait(5)
        return draw(kind, rows)

    monkeypatch.setattr(stockboard.stockpic, "draw", slow)
    task = asyncio.create_task(board.refresh())
    await asyncio.to_thread(started.wait, 5)
    await board.close()
    go.set()
    await task
    assert started.is_set() and channel.sent == [] and board._retry is None
