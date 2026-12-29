"""The stock market's screens: the public price list and each member's private board.

#stock-market holds one message, edited after every tick, with one button. The button
opens a private board that only its owner sees. Every button is a `DynamicItem` whose
custom id carries all it needs, so they keep working after a restart, and every click
redraws from current data. Holdings are only ever read with the clicker's own id. The
menu under the board swaps it for a picture of one stock's price history.
"""

from __future__ import annotations

import asyncio
import io
import logging
import re
import secrets
from typing import Any

import aiohttp
import discord

from . import market, pricegraph
from .bamboo import format_bamboo
from .checks import answer_unexpected_error, stored_id
from .setup import STOCK_CHANNEL_KEY
from .stocks import (
    DUPLICATE,
    GONE,
    MAX_PUT_IN,
    MIN_BUY,
    NOT_ENOUGH,
    NOT_OWNED,
    NOT_READY,
    OVER_LIMIT,
    OVER_WORTH,
    PRICE_CHANGED,
    TOO_SMALL,
    Holding,
    StockView,
    Tick,
    Trade,
)

log = logging.getLogger(__name__)

STOCK_MESSAGE_KEY = "stock_board_message_id"
CLEANUP_HISTORY_LIMIT = 50
RETRY_DELAY = 60.0
MODAL_TIMEOUT_S = 900.0
# What a send fails with when Discord can't be reached at all.
CONNECTION_ERRORS = (OSError, asyncio.TimeoutError, aiohttp.ClientError)

# A board message holds 40 components and a stock takes 5.
PER_PAGE = 6
PER_PAGE_WITH_ARROWS = 5
# With 6 stocks and the menu a board is exactly at the 40.
TABS = ("My stocks", "Stable", "Tech", "Meme", "Mystery")
GROUPS = (("stable", "Stable"), ("tech", "Tech"), ("meme", "Meme \u26a0\ufe0f"), ("mystery", "Mystery"))

# What a graph covers: (button, hours back or None for everything, words after the change).
RANGES: tuple[tuple[str, int | None, str], ...] = (
    ("Last 24 hours", 24, "in the last 24 hours"),
    ("All time", None, "since it was listed"),
)
GRAPH_FILE = "graph.png"

# Sides of a trade, as they appear in a confirm button's id.
BUY, SELL, SELL_ALL = "b", "s", "a"

NO_STOCKS = "You don't own any stocks yet. Pick another tab to buy one."
EMPTY_TAB = "Nothing listed here right now."
NOT_A_NUMBER = "Type a whole number."
ALREADY_TRADED = "That trade already went through."
PRICE_MOVED = "The price changed, so check again."
HOLDING_MOVED = "What you own changed, so check again."
NO_GRAPH = "That stock isn't on the market any more."
CATCHING_UP = "The market is still catching up. Try again in a minute."


def change_text(change: float) -> str:
    arrow = "\u25b2" if change >= 0 else "\u25bc"
    return f"{arrow} {abs(change) * 100:.1f}%"


def _changed_at(tick: int) -> str:
    return f"Prices change every hour. Last change: <t:{tick * 3600}:t>"


def public_text(stocks: list[StockView], tick: int) -> str:
    """The public price list, grouped by type."""
    lines = ["## Stock market", _changed_at(tick)]
    for kind, title in GROUPS:
        rows = [s for s in stocks if s.kind == kind]
        if not rows:
            continue
        lines.append(f"**{title}**")
        lines += [
            f"{s.name} \u00b7 {market.price_text(s.price)} \U0001f38b "
            f"\u00b7 {change_text(s.change_24h)}"
            for s in rows
        ]
    return "\n".join(lines)


def _tab_stocks(
    tab: int, stocks: list[StockView], held: dict[int, Holding]
) -> list[StockView]:
    if tab == 0:
        return [s for s in stocks if s.id in held]
    # The other tabs are the groups of the public list, in its order.
    return [s for s in stocks if s.kind == GROUPS[tab - 1][0]]


def _button(
    label: str,
    action: str,
    *args: Any,
    style: discord.ButtonStyle = discord.ButtonStyle.secondary,
    disabled: bool = False,
) -> StockButton:
    custom_id = ":".join(["panda:stk", action, *map(str, args)])
    return StockButton(
        discord.ui.Button(label=label, custom_id=custom_id, style=style, disabled=disabled)
    )


def public_view() -> discord.ui.View:
    view = discord.ui.View(timeout=None)
    view.add_item(_button("Open my board", "open", style=discord.ButtonStyle.primary))
    return view


def _screen(text: str, *buttons: StockButton) -> discord.ui.LayoutView:
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(discord.ui.TextDisplay(text))
    view.add_item(discord.ui.ActionRow(*buttons))
    return view


def portfolio_text(held: list[Holding]) -> str:
    """Everything in `held` against what was put into it, or "" with nothing held."""
    put_in, worth = sum(h.put_in for h in held), sum(h.worth for h in held)
    if not put_in:
        return ""
    return (
        f"**Portfolio {change_text(worth / put_in - 1)}** \u00b7 "
        f"You put in {put_in:,} \u00b7 Worth now {worth:,}\n"
    )


def board_view(bot: Any, user_id: int, tab: int, page: int) -> discord.ui.LayoutView:
    """`user_id`'s private board on one tab."""
    stocks = bot.stocks.live_stocks()
    held = {h.stock.id: h for h in bot.stocks.holdings(user_id)}
    rows = _tab_stocks(tab, stocks, held)
    size = PER_PAGE if len(rows) <= PER_PAGE else PER_PAGE_WITH_ARROWS
    pages = max(1, -(-len(rows) // size))
    page = min(max(page, 0), pages - 1)

    view = discord.ui.LayoutView(timeout=None)
    view.add_item(
        discord.ui.TextDisplay(
            f"## My board\n{portfolio_text(list(held.values()))}"
            f"{_changed_at(bot.stocks.current_tick)}"
        )
    )
    primary, plain = discord.ButtonStyle.primary, discord.ButtonStyle.secondary
    view.add_item(
        discord.ui.ActionRow(
            *(
                _button(name, "tab", i, style=primary if i == tab else plain)
                for i, name in enumerate(TABS)
            )
        )
    )
    if not rows:
        view.add_item(discord.ui.TextDisplay(NO_STOCKS if tab == 0 else EMPTY_TAB))
    for stock in rows[page * size : (page + 1) * size]:
        holding = held.get(stock.id)
        put_in = f"{holding.put_in:,}" if holding else "\u2013"
        worth = f"{holding.worth:,}" if holding else "\u2013"
        if holding and holding.put_in:
            worth += f" ({change_text(holding.worth / holding.put_in - 1)})"
        view.add_item(
            discord.ui.TextDisplay(
                f"**{stock.name}**\n"
                f"Price {market.price_text(stock.price)} "
                f"\u00b7 Last 24h {change_text(stock.change_24h)}\n"
                f"You put in {put_in} \u00b7 Worth now {worth}"
            )
        )
        where = (stock.id, tab, page)
        view.add_item(
            discord.ui.ActionRow(
                _button("Buy", "buy", *where, style=discord.ButtonStyle.success),
                _button("Sell", "sell", *where, style=discord.ButtonStyle.danger),
                _button("Sell all", "all", *where, style=discord.ButtonStyle.danger),
            )
        )
    if pages > 1:
        view.add_item(
            discord.ui.ActionRow(
                _button("Back", "page", tab, max(page - 1, 0), disabled=page == 0),
                _button(
                    "Next", "page", tab, min(page + 1, pages - 1), disabled=page == pages - 1
                ),
            )
        )
    view.add_item(discord.ui.ActionRow(_graph_menu(stocks, tab, page)))
    cash = bot.db.bamboo_balance(user_id)
    total = cash + sum(h.worth for h in held.values())
    view.add_item(
        discord.ui.TextDisplay(
            f"To spend: **{format_bamboo(cash)}**. Everything together: **{format_bamboo(total)}**"
        )
    )
    return view


def _graph_menu(stocks: list[StockView], tab: int, page: int) -> StockMenu:
    options = [
        discord.SelectOption(label=s.name, value=str(s.id), description=title)
        for kind, title in GROUPS
        for s in stocks
        if s.kind == kind
    ]
    return StockMenu(
        discord.ui.Select(
            custom_id=f"panda:stkgraph:{tab}:{page}",
            placeholder="See a stock's graph\u2026",
            options=options,
        )
    )


def graph_view(
    stock: StockView, points: list[tuple[int, float]], range_: int, tab: int, page: int
) -> discord.ui.LayoutView:
    """The screen around a graph; the picture goes with it as `GRAPH_FILE`."""
    first, last = points[0][1], points[-1][1]
    change = f"{change_text(last / first - 1)} {RANGES[range_][2]}"
    view = discord.ui.LayoutView(timeout=None)
    view.add_item(
        discord.ui.TextDisplay(
            f"## {stock.name}\nPrice {market.price_text(stock.price)} \U0001f38b \u00b7 {change}"
        )
    )
    view.add_item(
        discord.ui.MediaGallery(
            discord.MediaGalleryItem(
                f"attachment://{GRAPH_FILE}", description=f"{stock.name}: {change}"
            )
        )
    )
    primary, plain = discord.ButtonStyle.primary, discord.ButtonStyle.secondary
    view.add_item(
        discord.ui.ActionRow(
            *(
                _button(
                    label, "graph", stock.id, i, tab, page, style=primary if i == range_ else plain
                )
                for i, (label, _, _) in enumerate(RANGES)
            ),
            _button("Back to my board", "board", tab, page),
        )
    )
    return view


async def _show_graph(
    interaction: discord.Interaction, stock_id: int, range_: int, tab: int, page: int
) -> None:
    bot: Any = interaction.client
    stock = next((s for s in bot.stocks.live_stocks() if s.id == stock_id), None)
    points = bot.stocks.history(stock_id, RANGES[range_][1])
    if stock is None or not points:
        await interaction.response.edit_message(
            view=_screen(f"**{NO_GRAPH}**", _button("Back to my board", "board", tab, page)),
            attachments=[],
        )
        return
    picture = await asyncio.to_thread(pricegraph.draw, points)
    await interaction.response.edit_message(
        view=graph_view(stock, points, range_, tab, page),
        attachments=[discord.File(io.BytesIO(picture), GRAPH_FILE)],
    )


def _name(trade: Trade) -> str:
    return trade.stock.name if trade.stock is not None else "That stock"


def _title(side: str, trade: Trade) -> str:
    return f"{'Buy' if side == BUY else 'Sell'} {_name(trade)}"


def refusal_text(trade: Trade) -> str:
    """Why a trade that isn't `OK` changed nothing."""
    return {
        GONE: f"{_name(trade)} isn't on the market any more.",
        NOT_OWNED: f"You don't own any {_name(trade)}.",
        TOO_SMALL: f"The minimum is {format_bamboo(MIN_BUY)}.",
        NOT_ENOUGH: f"You only have {format_bamboo(trade.cash)} to spend.",
        OVER_LIMIT: f"The limit is {format_bamboo(MAX_PUT_IN)} in one stock.",
        OVER_WORTH: f"Yours is only worth {format_bamboo(trade.worth)}.",
        DUPLICATE: ALREADY_TRADED,
        PRICE_CHANGED: PRICE_MOVED,
        NOT_READY: CATCHING_UP,
    }[trade.status]


def _done_view(text: str, cash: int, tab: int, page: int) -> discord.ui.LayoutView:
    return _screen(
        f"**{text}**\nYou have {format_bamboo(cash)} left to spend.",
        _button("Close", "back", tab, page),
    )


def _error_view(
    side: str, trade: Trade, text: str, tab: int, page: int
) -> discord.ui.LayoutView:
    """An amount that can't be traded, with the way back to the amount box."""
    assert trade.stock is not None
    action = "buy" if side == BUY else "sell"
    return _screen(
        f"## {_title(side, trade)}\n{text}",
        _button("Try again", action, trade.stock.id, tab, page, style=discord.ButtonStyle.primary),
        _button("Cancel", "back", tab, page),
    )


def _refused_view(side: str, trade: Trade, tab: int, page: int) -> discord.ui.LayoutView:
    if trade.status in (GONE, NOT_OWNED, DUPLICATE, NOT_READY):
        return _done_view(refusal_text(trade), trade.cash, tab, page)
    return _error_view(side, trade, refusal_text(trade), tab, page)


def _confirm_view(
    side: str, quote: Trade, tab: int, page: int, note: str | None = None
) -> discord.ui.LayoutView:
    """The question before a trade, or why it can't be made."""
    if not quote.ok:
        return _refused_view(side, quote, tab, page)
    assert quote.stock is not None
    if side == BUY:
        ask = (
            f"Put {format_bamboo(quote.amount)} into {quote.stock.name} at "
            f"{market.price_text(quote.stock.price)} \U0001f38b a share?"
        )
    else:
        ask = f"Sell {format_bamboo(quote.amount)} of {quote.stock.name}? "
        if quote.gain:
            ask += (
                f"You made {format_bamboo(quote.gain)}. After the 1% fee on that, "
                f"you get {format_bamboo(quote.received)}."
            )
        else:
            ask += (
                f"You made no gain, so there's no fee. You get {format_bamboo(quote.received)}."
            )
    text = f"## {_title(side, quote)}\n" + (f"{note}\n" if note else "") + ask
    # One nonce per screen, so a double click on it trades once.
    nonce = secrets.token_hex(8)
    return _screen(
        text,
        _button(
            "Confirm", "yes", side, quote.stock.id, quote.amount, quote.tick, nonce, tab, page,
            style=discord.ButtonStyle.success,
        ),
        _button("Cancel", "back", tab, page),
    )


def parse_amount(typed: str) -> int | None:
    """A positive whole number, with commas and spaces allowed; else None."""
    digits = re.sub(r"[, ]", "", typed)
    if not re.fullmatch(r"[0-9]+", digits):
        return None
    return int(digits) or None


class AmountModal(discord.ui.Modal):
    """Asks how much to buy or sell, then shows the confirm step."""

    def __init__(self, side: str, quote: Trade, tab: int, page: int) -> None:
        super().__init__(title=_title(side, quote)[:45], timeout=MODAL_TIMEOUT_S)
        assert quote.stock is not None
        self.side, self.stock_id, self.tab, self.page = side, quote.stock.id, tab, page
        self.amount: discord.ui.TextInput[Any] = discord.ui.TextInput(
            placeholder="1000", max_length=20
        )
        if side == BUY:
            text, have = "How much to put in?", f"You have {format_bamboo(quote.cash)}"
        else:
            text, have = "How much to sell?", f"Yours is worth {format_bamboo(quote.worth)}"
        self.add_item(discord.ui.Label(text=text, description=have, component=self.amount))

    async def on_submit(self, interaction: discord.Interaction) -> None:
        bot: Any = interaction.client
        user_id = interaction.user.id
        amount = parse_amount(self.amount.value)
        quote_of = bot.stocks.quote_buy if self.side == BUY else bot.stocks.quote_sell
        # An unreadable amount is still quoted, for the stock's name and whether it is there.
        quote = quote_of(user_id, self.stock_id, amount or 0)
        if amount is None and quote.status not in (GONE, NOT_OWNED, NOT_READY):
            view = _error_view(self.side, quote, NOT_A_NUMBER, self.tab, self.page)
        else:
            view = _confirm_view(self.side, quote, self.tab, self.page)
        await interaction.response.edit_message(view=view)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await answer_unexpected_error(interaction, error, "stock amount box")


async def _start_trade(
    interaction: discord.Interaction, action: str, stock_id: int, tab: int, page: int
) -> None:
    bot: Any = interaction.client
    user_id = interaction.user.id
    if action == "buy":
        side, quote = BUY, bot.stocks.quote_buy(user_id, stock_id, MIN_BUY)
        # Only whether the stock is still there matters yet; the amount comes next.
        blocked = quote.status in (GONE, NOT_READY)
    else:
        side = SELL_ALL if action == "all" else SELL
        quote = bot.stocks.quote_sell(user_id, stock_id, None)
        blocked = quote.status in (GONE, NOT_OWNED, NOT_READY)
    if blocked:
        await interaction.response.edit_message(view=_refused_view(side, quote, tab, page))
    elif side == SELL_ALL:
        await interaction.response.edit_message(view=_confirm_view(side, quote, tab, page))
    else:
        await interaction.response.send_modal(AmountModal(side, quote, tab, page))


def _trade(
    bot: Any, user_id: int, side: str, stock_id: int, amount: int, tick: int, nonce: str,
    tab: int, page: int,
) -> discord.ui.LayoutView | None:
    """Make a confirmed trade and return the screen that says how it went, or None if
    this Confirm has traded already and the screen should stay as it is."""
    if bot.db.has_stock_nonce(nonce):
        return None
    stocks = bot.stocks
    wanted = None if side == SELL_ALL else amount
    if side == BUY:
        trade = stocks.buy(user_id, stock_id, amount, tick=tick, nonce=nonce)
    else:
        if side == SELL_ALL:
            quote = stocks.quote_sell(user_id, stock_id, None)
            # "All" must not sell more than the screen said, after buying on another one.
            if quote.ok and quote.tick == tick and quote.worth != amount:
                return _confirm_view(side, quote, tab, page, HOLDING_MOVED)
        trade = stocks.sell(user_id, stock_id, wanted, tick=tick, nonce=nonce)
    if trade.status == PRICE_CHANGED:
        if side == BUY:
            quote = stocks.quote_buy(user_id, stock_id, amount)
        else:
            quote = stocks.quote_sell(user_id, stock_id, wanted)
        return _confirm_view(side, quote, tab, page, PRICE_MOVED if quote.ok else None)
    if not trade.ok:
        return _refused_view(side, trade, tab, page)
    name = _name(trade)
    if side == BUY:
        text = f"You put {format_bamboo(trade.amount)} into {name}."
    else:
        text = (
            f"You sold {format_bamboo(trade.amount)} of {name} and got "
            f"{format_bamboo(trade.received)}."
        )
    return _done_view(text, trade.cash, tab, page)


async def handle_click(interaction: discord.Interaction, action: str, args: list[str]) -> None:
    """Act on a stock button for whoever clicked it."""
    bot: Any = interaction.client
    user_id = interaction.user.id
    if action == "open":
        await interaction.response.send_message(
            view=board_view(bot, user_id, 0, 0), ephemeral=True
        )
        return
    if action in ("buy", "sell", "all"):
        stock_id, tab, page = map(int, args)
        await _start_trade(interaction, action, stock_id, tab, page)
        return
    if action == "graph":
        stock_id, range_, tab, page = map(int, args)
        await _show_graph(interaction, stock_id, range_, tab, page)
        return
    if action == "board":
        # Without this the graph's picture would stay attached under the board.
        view = board_view(bot, user_id, int(args[0]), int(args[1]))
        await interaction.response.edit_message(view=view, attachments=[])
        return
    if action == "yes":
        side, nonce = args[0], args[4]
        stock_id, amount, tick, tab, page = map(int, (*args[1:4], *args[5:]))
        view = _trade(bot, user_id, side, stock_id, amount, tick, nonce, tab, page)
        if view is None:
            await interaction.response.defer()
            return
    else:
        tab = int(args[0])
        view = board_view(bot, user_id, tab, int(args[1]) if len(args) > 1 else 0)
    await interaction.response.edit_message(view=view)


class StockButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"panda:stk:(?P<action>open|tab|page|back|board|graph|buy|sell|all|yes)(?P<args>(?::[0-9a-z]+)*)",
):
    """Every button of the stock market; its custom id says what it does."""

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button[Any],
        match: Any,
        /,
    ) -> StockButton:
        return cls(item)

    async def callback(self, interaction: discord.Interaction) -> None:
        # Dynamic items bypass View.on_error; discord.py would only log this.
        match = self.template.fullmatch(self.custom_id)
        assert match is not None
        action = match["action"]
        try:
            await handle_click(interaction, action, match["args"].split(":")[1:])
        except Exception as exc:
            await answer_unexpected_error(interaction, exc, f"stock button {action}")


class StockMenu(
    discord.ui.DynamicItem[discord.ui.Select[Any]],
    template=r"panda:stkgraph:(?P<tab>[0-9]+):(?P<page>[0-9]+)",
):
    """The menu under a private board that opens a stock's graph."""

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Select[Any],
        match: Any,
        /,
    ) -> StockMenu:
        return cls(item)

    async def callback(self, interaction: discord.Interaction) -> None:
        match = self.template.fullmatch(self.custom_id)
        assert match is not None
        try:
            await _show_graph(
                interaction, int(self.item.values[0]), 0, int(match["tab"]), int(match["page"])
            )
        except Exception as exc:
            await answer_unexpected_error(interaction, exc, "stock graph menu")


class StockBoard:
    """Keeps the public price list in #stock-market current."""

    def __init__(self, bot: Any, *, retry_delay: float = RETRY_DELAY) -> None:
        self._bot = bot
        self._retry_delay = retry_delay
        self._retry: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        # What was last written; None makes the next publish edit the message.
        self._written: str | None = None
        # Set at startup until other messages have been cleared from the channel.
        self._strays_due = False
        bot.stocks.subscribe(self._on_tick)

    def _on_tick(self, tick: Tick) -> Any:
        return self.refresh()

    def _channel(self) -> discord.TextChannel | None:
        channel_id = stored_id(self._bot.db, STOCK_CHANNEL_KEY)
        if channel_id is None:
            return None
        channel = self._bot.get_channel(channel_id)
        return channel if isinstance(channel, discord.TextChannel) else None

    async def start(self) -> None:
        """Post or update the price list, then clear other messages from its channel.

        Call once at startup, after server setup and after the market is open. With
        background jobs off it only posts the list, and only if there is none.
        """
        async with self._lock:
            self._strays_due = self._bot.config.background_jobs
            await self._update()

    async def refresh(self) -> None:
        """Bring the message up to date. Never raises; failures are logged."""
        async with self._lock:
            try:
                await self._update()
            except Exception:
                log.exception("stock board: refresh failed")

    async def recheck(self) -> None:
        """Verify the message still exists, after a gateway reconnect."""
        self._written = None
        await self.refresh()

    async def close(self) -> None:
        """Cancel a pending retry."""
        task, self._retry = self._retry, None
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _schedule_retry(self) -> None:
        if self._retry is None or self._retry.done():
            self._retry = asyncio.ensure_future(self._retry_later())

    async def _retry_later(self) -> None:
        await asyncio.sleep(self._retry_delay)
        # Cleared first: refresh may schedule the next retry, and close() must see that one.
        self._retry = None
        await self.refresh()

    async def _update(self) -> None:
        channel = await self._publish()
        if channel is not None and self._strays_due:
            self._strays_due = not await self._delete_strays(channel)

    async def _publish(self) -> discord.TextChannel | None:
        """Edit the message if what it shows changed, or post it if there is none."""
        channel = self._channel()
        if channel is None:
            log.error("stock board: #stock-market is unknown, so the prices can't be posted")
            return None
        tick = self._bot.stocks.current_tick
        if not tick:
            log.error("stock board: the market isn't open, so there is nothing to post")
            return None
        content = public_text(self._bot.stocks.live_stocks(), tick)
        message_id = stored_id(self._bot.db, STOCK_MESSAGE_KEY)
        try:
            if message_id is not None:
                # A dev session must not touch the list that prod posted.
                if not self._bot.config.background_jobs or self._written == content:
                    return channel
                try:
                    await channel.get_partial_message(message_id).edit(
                        content=content, view=public_view()
                    )
                    self._written = content
                    return channel
                except discord.NotFound:
                    log.info("stock board: the message is gone; posting it again")
            sent = await channel.send(content, view=public_view())
        except (discord.HTTPException, *CONNECTION_ERRORS) as exc:
            log.error("stock board: could not update the prices: %r", exc)
            self._schedule_retry()
            return channel
        self._bot.db.set_setting(STOCK_MESSAGE_KEY, str(sent.id))
        self._written = content
        return channel

    async def on_message(self, message: discord.Message) -> None:
        """Delete what others post here; the owner and admins bypass the permissions."""
        if not self._bot.config.background_jobs:
            return
        if message.channel.id != stored_id(self._bot.db, STOCK_CHANNEL_KEY):
            return
        if message.author.id == self._bot.user.id:
            return
        try:
            await message.delete()
        except (discord.HTTPException, *CONNECTION_ERRORS) as exc:
            log.error("stock board: could not delete message %d: %r", message.id, exc)

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Repost the price list when it is deleted."""
        await self._handle_deleted({payload.message_id})

    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        """A moderator's purge takes the price list with it just as surely."""
        await self._handle_deleted(set(payload.message_ids))

    async def _handle_deleted(self, deleted: set[int]) -> None:
        if not self._bot.config.background_jobs:
            return
        if stored_id(self._bot.db, STOCK_MESSAGE_KEY) not in deleted:
            return
        self._bot.db.delete_setting(STOCK_MESSAGE_KEY)
        log.info("stock board: the message was deleted; posting it again")
        await self.refresh()

    async def _delete_strays(self, channel: discord.TextChannel) -> bool:
        """Delete everything but the price list. False if that has to be tried again."""
        keep = stored_id(self._bot.db, STOCK_MESSAGE_KEY)
        # Without its message, anything here might be it.
        if keep is None:
            return False
        done = True
        try:
            async for message in channel.history(limit=CLEANUP_HISTORY_LIMIT):
                if message.id == keep:
                    continue
                try:
                    await message.delete()
                except discord.HTTPException as exc:
                    log.error("stock board: could not delete stray %d: %s", message.id, exc)
                except CONNECTION_ERRORS as exc:
                    log.error("stock board: could not delete stray %d: %r", message.id, exc)
                    self._schedule_retry()
                    done = False
        except discord.HTTPException as exc:
            log.error("stock board: could not read #stock-market history: %s", exc)
            return False
        except CONNECTION_ERRORS as exc:
            log.error("stock board: could not read #stock-market history: %r", exc)
            self._schedule_retry()
            return False
        return done
