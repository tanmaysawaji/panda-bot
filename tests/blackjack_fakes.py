"""A blackjack table on fake time, a fake channel and a deck in a chosen order."""

from __future__ import annotations

import asyncio
import heapq
import itertools
import random
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

import discord

from panda.blackjack import MESSAGE_KEY, BetModal, BlackjackButton, BlackjackTable
from panda.cards import Card
from panda.db import Database
from panda.setup import BLACKJACK_CHANNEL_KEY
from tests.interaction_fakes import FakeInteraction, FakeUser, not_found

CHANNEL = 950
ANN, BOB, CAT, DAN, EVE = 1, 2, 3, 4, 5
NAMES = {ANN: "Ann", BOB: "Bob", CAT: "Cat", DAN: "Dan", EVE: "Eve"}
START_BAMBOO = 50_000


class FakeTime:
    """A clock that only moves when a test says so."""

    def __init__(self) -> None:
        # After Discord's epoch, so message ids can carry it.
        self.now = 1_800_000_000.0
        self._sleepers: list[tuple[float, int, asyncio.Future[None]]] = []
        self._order = itertools.count()

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        if seconds <= 0:
            await asyncio.sleep(0)
            return
        future: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        heapq.heappush(self._sleepers, (self.now + seconds, next(self._order), future))
        await future

    async def settle(self) -> None:
        for _ in range(60):
            await asyncio.sleep(0)

    async def advance(self, seconds: float) -> None:
        end = self.now + seconds
        await self.settle()
        while self._sleepers and self._sleepers[0][0] <= end:
            at, _, future = heapq.heappop(self._sleepers)
            self.now = max(self.now, at)
            if not future.done():
                future.set_result(None)
                await self.settle()
        self.now = end


class Stack(random.Random):
    """Shuffles, then puts `order` on top so it is dealt first."""

    def __init__(self) -> None:
        super().__init__(7)
        self.order: list[Card] = []
        self.decks: list[list[Card]] = []

    def shuffle(self, x: Any) -> None:  # type: ignore[override]
        super().shuffle(x)
        top = list(self.order)
        for card in top:
            x.remove(card)
        x.extend(reversed(top))
        self.decks.append(list(x))


def cards(text: str) -> list[Card]:
    """Cards in dealing order, e.g. "Ks 9h". No card may repeat."""
    return [(c[:-1], c[-1]) for c in text.split()]


class Posted:
    def __init__(self, channel: Channel, message_id: int, author: int = 1) -> None:
        self.channel, self.id = channel, message_id
        self.author = SimpleNamespace(id=author)

    async def edit(
        self, *, view: Any = None, attachments: Any = None, content: str | None = None
    ) -> None:
        if content is not None:
            if self.channel.rules_error is not None:
                raise self.channel.rules_error
            if self.id not in self.channel.messages:
                raise not_found()
            self.channel.rules[self.id] = content
            return
        await self.channel.attempt()
        if self.id not in self.channel.messages:
            raise not_found()
        self.channel.record(view)

    async def delete(self) -> None:
        if self.channel.delete_error is not None:
            raise self.channel.delete_error
        if self.channel.messages.pop(self.id, None) is None:
            raise not_found()


class Channel(discord.TextChannel):
    def __init__(
        self, channel_id: int = CHANNEL, name: str = "blackjack", time: FakeTime | None = None
    ) -> None:
        self.id, self.name = channel_id, name
        self.time = time or FakeTime()
        # Failures of sending and deleting alone, and how long every write takes.
        self.send_error: Exception | None = None
        self.delete_error: Exception | None = None
        self.delay = 0.0
        self.history_reads = 0
        # The rules above the table: their text by message, and a failure of their own.
        self.rules: dict[int, str] = {}
        self.rules_error: Exception | None = None
        self.silent: list[bool] = []
        self.messages: dict[int, Posted] = {}
        self.sends = 0
        self.ids = 0
        # The text and buttons of every update that got through.
        self.shown: list[tuple[str, dict[str, bool]]] = []
        self.error: Exception | None = None
        self.gate: asyncio.Event | None = None
        self.attempts = 0

    async def attempt(self) -> None:
        self.attempts += 1
        if self.gate is not None:
            gate, self.gate = self.gate, None
            await gate.wait()
        if self.delay:
            await self.time.sleep(self.delay)
        if self.error is not None:
            raise self.error

    def record(self, view: Any) -> None:
        view.to_components()
        text = next(
            i.content for i in view.walk_children() if isinstance(i, discord.ui.TextDisplay)
        )
        buttons = {
            i.custom_id: i.item.disabled
            for i in view.walk_children()
            if isinstance(i, BlackjackButton)
        }
        self.shown.append((text, buttons))

    async def send(  # type: ignore[override]
        self, content: str | None = None, *, view: Any = None, file: Any = None,
        silent: bool = False,
    ) -> Posted:
        if content is not None:
            if self.rules_error is not None:
                raise self.rules_error
            assert silent
            message = Posted(self, self.new_id())
            self.messages[message.id] = message
            self.rules[message.id] = content
            return message
        await self.attempt()
        if self.send_error is not None:
            raise self.send_error
        self.sends += 1
        self.silent.append(silent)
        message = Posted(self, self.new_id())
        self.messages[message.id] = message
        self.record(view)
        return message

    @property
    def tables(self) -> list[int]:
        """Every message but the rules."""
        return [m for m in self.messages if m not in self.rules]

    def new_id(self) -> int:
        self.ids += 1
        posted = datetime.fromtimestamp(self.time.now, timezone.utc)
        return discord.utils.time_snowflake(posted) + self.ids

    def get_partial_message(self, message_id: int) -> Any:
        return self.messages.get(message_id) or Posted(self, message_id)

    async def history(self, limit: int) -> Any:  # type: ignore[override]
        self.history_reads += 1
        for message in list(self.messages.values()):
            yield message


class Member(FakeUser):
    def __init__(self, user_id: int, display_name: str | None = None) -> None:
        super().__init__(user_id)
        self.name = f"user{user_id}"
        self.display_name = display_name or NAMES[user_id]


class Bot:
    def __init__(self, db: Database) -> None:
        self.db = db
        self.config = SimpleNamespace(background_jobs=True, guild_id=1)
        self.user = SimpleNamespace(id=1)
        self.ws = SimpleNamespace(open=True)
        self.channels: dict[int, Channel] = {CHANNEL: Channel()}
        self.guild = SimpleNamespace(text_channels=list(self.channels.values()))
        self.blackjack: BlackjackTable

    def get_channel(self, channel_id: int) -> Any:
        return self.channels.get(channel_id)

    def get_guild(self, guild_id: int) -> Any:
        return self.guild


class Rig:
    """The table with everything around it."""

    def __init__(self, db: Database) -> None:
        db.set_setting(BLACKJACK_CHANNEL_KEY, str(CHANNEL))
        for user_id in NAMES:
            if not db.bamboo_balance(user_id):
                db.bamboo_add(user_id, START_BAMBOO, "test", 0)
        self.db = db
        self.time = FakeTime()
        self.deck = Stack()
        self.bot = Bot(db)
        self.bot.channels[CHANNEL].time = self.time
        self.pictures: list[tuple[Any, ...]] = []
        self.table = self.new_table()

    def new_table(self) -> BlackjackTable:
        async def render(*args: Any) -> bytes:
            self.pictures.append(args)
            return b"png"

        table = BlackjackTable(
            self.bot, clock=self.time.clock, sleep=self.time.sleep, rng=self.deck, render=render
        )
        self.bot.blackjack = table
        return table

    @property
    def channel(self) -> Channel:
        return self.bot.channels[CHANNEL]

    @property
    def message_id(self) -> int:
        return int(self.db.get_setting(MESSAGE_KEY) or 0)

    def balance(self, user_id: int) -> int:
        return self.db.bamboo_balance(user_id)

    def stake(self, user_id: int) -> int:
        held = self.db.blackjack_stake(user_id)
        return held[0] if held else 0

    def text(self) -> str:
        return self.channel.shown[-1][0]

    def lines(self) -> list[str]:
        """Every distinct last line shown, in order."""
        seen = [text.split("\n")[2] for text, _ in self.channel.shown]
        return [line for line, _ in itertools.groupby(seen)]

    def interaction(self, user_id: int, message_id: int | None = None) -> FakeInteraction:
        interaction = FakeInteraction(self.bot, user=Member(user_id))
        interaction.message = SimpleNamespace(  # type: ignore[attr-defined]
            id=self.message_id if message_id is None else message_id
        )
        interaction.modals = []  # type: ignore[attr-defined]

        async def send_modal(modal: BetModal) -> None:
            interaction.modals.append(modal)  # type: ignore[attr-defined]

        interaction.response.send_modal = send_modal  # type: ignore[attr-defined]
        return interaction

    async def press(
        self, user_id: int, action: str, step: int | None = None, *, message_id: int | None = None
    ) -> FakeInteraction:
        step = self.table.step if step is None else step
        custom_id = f"panda:bj:{action}:{step}"
        assert BlackjackButton.__discord_ui_compiled_template__.fullmatch(custom_id)
        interaction = self.interaction(user_id, message_id)
        button = BlackjackButton(discord.ui.Button(custom_id=custom_id))
        await button.callback(interaction)  # type: ignore[arg-type]
        await self.time.settle()
        return interaction

    async def said(self, user_id: int, action: str, step: int | None = None) -> str | None:
        """What only the presser was told, or None if the press was just acknowledged."""
        response = (await self.press(user_id, action, step)).response
        if response.sent:
            [sent] = response.sent
            assert sent.ephemeral
            return sent.content
        assert response.deferred is not None
        return None

    async def submit(self, user_id: int, modal: BetModal, typed: str) -> str | None:
        modal.amount._value = typed
        interaction = self.interaction(user_id)
        await modal.on_submit(interaction)  # type: ignore[arg-type]
        await self.time.settle()
        if interaction.response.sent:
            return interaction.response.sent[0].content
        assert interaction.response.deferred is not None
        return None

    async def open_box(self, user_id: int) -> BetModal:
        [modal] = (await self.press(user_id, "bet")).modals  # type: ignore[attr-defined]
        return modal

    async def bet(self, user_id: int, amount: int | str) -> str | None:
        return await self.submit(user_id, await self.open_box(user_id), str(amount))

    async def seat(self, *users: int) -> None:
        for user_id in users:
            assert await self.said(user_id, "sit") is None

    async def betting(self, *users: int) -> None:
        """Everyone sits and the first presses Deal now."""
        await self.seat(*users)
        assert await self.said(users[0], "deal") is None

    async def until_move(self) -> None:
        """Let time pass until somebody can move or the hand is over."""
        for _ in range(200):
            await self.time.settle()
            table = self.table
            if table.phase == "idle" or (table.phase == "playing" and table.turn_open):
                return
            await self.time.advance(0.5)
        raise AssertionError(f"stuck in {self.table.phase}")

    async def finish(self) -> None:
        """Let the hand play out, standing for whoever doesn't move."""
        for _ in range(300):
            await self.time.settle()
            if self.table.phase == "idle":
                return
            await self.time.advance(1)
        raise AssertionError(f"stuck in {self.table.phase}")
