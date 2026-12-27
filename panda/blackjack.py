"""The blackjack table: 4 chairs, one message in #blackjack, played with real bamboo.

A message with the rules stays above it.

A bet leaves the balance when it is placed and waits in `blackjack_bets` until the hand is
settled or cancelled. Every move of bamboo is one transaction, and every click is judged
and written before anything is awaited, so no second click can come in between. A hand
runs in its own task; clicks change the table and wake it. Updates to the message go out
one at a time, each drawn from the table as it is when the update starts. Discord allows
few edits to a message over an hour old, so between hands an ageing one is replaced.

With background jobs off (a dev session on a copy of the database) the table is posted in
#panda-demo only, and removed on close.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import logging
import random
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import aiohttp
import discord

from . import blackjackpic, cards
from .activity import gateway_open
from .bamboo import format_bamboo
from .cards import Card, natural, total
from .checks import answer_unexpected_error, stored_id
from .db import Database
from .quotes import escape_text
from .setup import BLACKJACK_CHANNEL_KEY, BLACKJACK_CHANNEL_NAME, ensure_blackjack_channel

log = logging.getLogger(__name__)

MESSAGE_KEY = "blackjack_message_id"
RULES_KEY = "blackjack_rules_id"
# Set when a shutdown gave stakes back, so the next start can say so.
INTERRUPTED_KEY = "blackjack_interrupted"
DEMO_CHANNEL_NAME = "panda-demo"
PICTURE = "table.png"

CHAIRS = 4
MIN_BET, MAX_BET = 100, 10_000
# Bets with a button of their own while bets are open; one row holds 5.
QUICK_BETS = (100, 500, 1_000, 5_000, 10_000)
BET_S, TURN_S = 20, 20
IDLE_S = 600
SKIPS_ALLOWED = 1
# A pause long enough to read a result, and the shortest one between two cards: Discord
# takes about one edit a second in a channel before it makes Panda wait.
STEP_S, DEAL_S = 1.8, 1.0
GIVE_UP_S, RETRY_STEP_S = 30.0, 2.0
# The longest one write may take, and what the last try gets when patience is nearly out.
WRITE_S, LAST_WRITE_S = 8.0, 2.0
# Shorter, to leave time in the same write to fall back on the old message.
REPLACE_S, DELETE_S = 4.0, 3.0
# How far a countdown may run past the time shown when an update was slow.
SLACK_S = 2
# A hand can then run for 20 minutes before the message is an hour old.
REPLACE_AFTER_S = 40 * 60
# Discord's "maximum number of edits to messages older than 1 hour reached".
EDITS_SPENT = 30046
IDLE_RETRY_S = 60.0
MODAL_TIMEOUT_S = 900.0
CLEANUP_HISTORY_LIMIT = 50
CONNECTION_ERRORS = (OSError, asyncio.TimeoutError, aiohttp.ClientError)

# Phases
IDLE, BETTING, DEALING, PLAYING, DEALER = "idle", "betting", "dealing", "playing", "dealer"

SIT_FIRST = "Press Sit first."
ALREADY_SEATED = "You're already at the table."
FULL = "All 4 chairs are taken."
NOT_SEATED = "You're not at the table."
STARTED = "This hand has already started."
NEXT_HAND = "Wait for the next hand."
LEFT = "You left the table."
BAD_BET = f"Bets are from {MIN_BET:,} to {format_bamboo(MAX_BET)}."
NOBODY_BET = "Nobody placed a bet, so no cards were dealt."
RESTARTED = "Panda restarted, so everyone got their bet back."
FAILED = "Something went wrong, so everyone got their bet back."
QUIET = "Up to 4 people can play together."


# Bamboo. Each of these is one transaction, and none of them awaits.


def place_bet(db: Database, user_id: int, amount: int, now: int) -> bool:
    """Put `amount` on the table in place of any earlier bet, moving only the difference.
    False, changing nothing, if they don't have it."""
    with db.transaction():
        held = db.blackjack_stake(user_id)
        delta = amount - (held[0] if held else 0)
        if delta:
            reason = "blackjack bet" if delta > 0 else "blackjack refund"
            if db.bamboo_change(user_id, -delta, reason, now) is None:
                return False
        db.set_blackjack_stake(user_id, amount, amount, now)
    return True


def double_bet(db: Database, user_id: int, now: int) -> int:
    """Take the stake once more. Returns 0, or how much bamboo they are short."""
    with db.transaction():
        held = db.blackjack_stake(user_id)
        if held is None:
            raise LookupError(f"user {user_id} has no stake to double")
        stake, first_bet = held
        if db.bamboo_change(user_id, -stake, "blackjack bet", now) is None:
            return stake - db.bamboo_balance(user_id)
        db.set_blackjack_stake(user_id, stake * 2, first_bet, now)
    return 0


def refund(db: Database, user_id: int, now: int) -> None:
    """Give back `user_id`'s open stake, if they have one."""
    with db.transaction():
        held = db.blackjack_stake(user_id)
        if held is not None:
            db.bamboo_change(user_id, held[0], "blackjack refund", now)
            db.delete_blackjack_stake(user_id)


def refund_all(db: Database, now: int) -> int:
    """Give back every open stake, all or none. Returns how many there were."""
    with db.transaction():
        stakes = db.blackjack_stakes()
        for user_id, stake in stakes:
            db.bamboo_change(user_id, stake, "blackjack refund", now)
            db.delete_blackjack_stake(user_id)
    return len(stakes)


def settle(
    db: Database, dealer: list[Card], hands: dict[int, list[Card]], now: int
) -> dict[int, int]:
    """Pay every hand, record it and close its stake, all or none. Returns what each
    member won (negative: lost). A member with no open stake is left out, so a hand
    can't be paid twice."""
    nets: dict[int, int] = {}
    with db.transaction():
        for user_id, hand in hands.items():
            held = db.blackjack_stake(user_id)
            if held is None:
                continue
            stake, first_bet = held
            paid = cards.payout(hand, dealer, stake, first_bet)
            if paid:
                reason = "blackjack win" if paid > stake else "blackjack refund"
                db.bamboo_change(user_id, paid, reason, now)
            db.add_blackjack_result(user_id, now, stake, paid)
            db.delete_blackjack_stake(user_id)
            nets[user_id] = paid - stake
    return nets


@dataclass
class Seat:
    """A member in a chair, and what they have in the current or last hand."""

    user_id: int
    name: str
    username: str
    bet: int = 0
    hand: list[Card] = field(default_factory=list)
    label: str = ""
    won: int = 0
    skips: int = 0

    @property
    def shown_name(self) -> str:
        """The name as it goes into message text: inert."""
        return escape_text(self.name)

    def clear(self) -> None:
        self.bet, self.hand, self.label, self.won = 0, [], "", 0


class _HandFailed(Exception):
    """The hand can't go on, and its stakes have to be given back."""


class BetModal(discord.ui.Modal, title="Place your bet"):
    """Asks how much to bet. It can be submitted long after it was opened."""

    def __init__(self, table: BlackjackTable, available: int) -> None:
        super().__init__(timeout=MODAL_TIMEOUT_S)
        self.table = table
        self.amount: discord.ui.TextInput[Any] = discord.ui.TextInput(
            placeholder="1000", max_length=20
        )
        self.add_item(
            discord.ui.Label(
                text="How much to bet?",
                description=(
                    f"You have {format_bamboo(available)}. "
                    f"Bets are from {MIN_BET:,} to {MAX_BET:,}."
                ),
                component=self.amount,
            )
        )

    async def on_submit(self, interaction: discord.Interaction) -> None:
        typed = re.sub(r"[, ]", "", self.amount.value)
        amount = int(typed) if re.fullmatch(r"[0-9]+", typed) else 0
        await self.table.submit_bet(interaction, amount)

    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await answer_unexpected_error(interaction, error, "blackjack bet box")


class BlackjackButton(
    discord.ui.DynamicItem[discord.ui.Button[Any]],
    template=r"panda:bj:(?P<action>sit|leave|deal|bet|same|quick[0-9]+|hit|stand|double):(?P<step>[0-9]+)",
):
    """Every button under the table. The id carries the action and the step it was drawn
    at, so a second click on a move is known to be old."""

    @classmethod
    async def from_custom_id(
        cls,
        interaction: discord.Interaction,
        item: discord.ui.Button[Any],
        match: Any,
        /,
    ) -> BlackjackButton:
        return cls(item)

    async def callback(self, interaction: discord.Interaction) -> None:
        # Dynamic items bypass View.on_error; discord.py would only log this.
        match = self.template.fullmatch(self.custom_id)
        assert match is not None
        action = match["action"]
        try:
            bot: Any = interaction.client
            await bot.blackjack.press(interaction, action, int(match["step"]))
        except Exception as exc:
            await answer_unexpected_error(interaction, exc, f"blackjack button {action}")


async def _say(interaction: discord.Interaction, text: str) -> None:
    await interaction.response.send_message(text, ephemeral=True)


RULES = f"""## How to play blackjack
Get closer to 21 than the dealer without going over.

**The cards**
2 to 10 count as their number. J, Q and K count as 10. An ace counts as 11, or as 1 if 11 would take you over 21.

**Playing a hand**
1. Press **Sit** to take one of the {CHAIRS} chairs. You can also play alone.
2. Press **Deal now** when everyone is ready. You then have {BET_S} seconds to bet {MIN_BET:,} to {MAX_BET:,} \U0001f38b.
3. On your turn, press **Hit** to take a card or **Stand** to stop. **Double** makes your bet twice as big and gives you exactly one more card. You can only double as your first move. You have {TURN_S} seconds for each move, then Panda stands for you.
4. When everyone is done, the dealer flips the hidden card and takes cards until they have 17 or more.

**What you win**
- **Win:** as much as you bet.
- **Blackjack** (an ace and a 10, J, Q or K as your first two cards): one and a half times your bet.
- **Tie:** you get your bet back.
- **The dealer has a blackjack:** you lose unless you have one too. If you doubled, you only lose your first bet."""


class BlackjackTable:
    """The one table: who sits where, the hand being played and the message showing it."""

    def __init__(
        self,
        bot: Any,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        rng: random.Random | None = None,
        render: Callable[..., Awaitable[bytes]] | None = None,
    ) -> None:
        self._bot = bot
        self._clock = clock
        self._sleep = sleep
        self._rng = rng or random.SystemRandom()
        self._render = render or (lambda *a: asyncio.to_thread(blackjackpic.draw, *a))
        self.seats: list[Seat | None] = [None] * CHAIRS
        self.dealer: list[Card] = []
        self.deck: list[Card] = []
        self.phase = IDLE
        self.turn = -1
        # Whether the player whose turn it is can still move.
        self.turn_open = False
        self.deadline = 0
        # When the running countdown ends; None until its update has got through.
        self._ends: float | None = None
        self.last = ""
        # Random to begin with, so a button drawn before a restart doesn't match.
        self.step = random.randrange(10**9)
        self.last_bets: dict[int, int] = {}
        self._hole = True
        self._wake = asyncio.Event()
        self._lock = asyncio.Lock()
        self._hand: asyncio.Task[None] | None = None
        self._idle: asyncio.Task[None] | None = None
        self._retry: asyncio.Task[None] | None = None
        self._rechecking: asyncio.Task[None] | None = None
        self._ready = False
        self._closed = False
        self._strays_due = False
        # Replaced tables that are still to be deleted.
        self._doomed: set[int] = set()
        self._demo_channel_id: int | None = None
        self._demo_message_id: int | None = None
        self._demo_rules_id: int | None = None
        # Set until the rules above the table are known to be there and up to date.
        self._rules_due = True

    def _now(self) -> int:
        return int(self._clock())

    @property
    def _live(self) -> bool:
        return bool(self._bot.config.background_jobs)

    # Starting and stopping

    async def start(self) -> None:
        """Give back any open stake, then post or update the table. Call once at startup,
        after server setup."""
        db: Database = self._bot.db
        # A second try must not refund a hand that began after the first.
        if not self._ready:
            if refund_all(db, self._now()) or db.get_setting(INTERRUPTED_KEY):
                self.last = RESTARTED
                db.delete_setting(INTERRUPTED_KEY)
            self._ready = True
        guild = self._bot.get_guild(self._bot.config.guild_id)
        if guild is None:
            log.error("blackjack: the server is not known, so the table can't be posted")
            return
        if self._live:
            await ensure_blackjack_channel(guild, db)
        else:
            demo = discord.utils.get(guild.text_channels, name=DEMO_CHANNEL_NAME)
            self._demo_channel_id = demo.id if demo is not None else None
            taken = discord.utils.get(guild.text_channels, name=BLACKJACK_CHANNEL_NAME)
            # Going live adopts such a channel and clears it.
            log.info("blackjack: a channel of that name exists: %s", taken is not None)
        if self._channel() is None:
            log.log(
                logging.ERROR if self._live else logging.INFO,
                "blackjack: there is no channel for the table",
            )
            return
        self._strays_due = self._live
        if not await self.show(patience=0):
            self._schedule_retry()

    async def recheck(self) -> None:
        """Verify the message still exists, after a gateway reconnect. Returns at once:
        the update runs in a task of its own, so a slow one holds nothing up."""
        idle = self._rechecking is None or self._rechecking.done()
        if self._ready and not self._closed and idle:
            self._rechecking = asyncio.create_task(self._refresh())

    async def close(self) -> None:
        """Stop the table and give back every open stake. Call before the database closes;
        a second call does nothing."""
        if self._closed:
            return
        self._closed = True
        running = (self._hand, self._idle, self._retry, self._rechecking)
        tasks = [t for t in running if t is not None]
        self._hand = self._idle = self._retry = self._rechecking = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        db: Database = self._bot.db
        if refund_all(db, self._now()):
            db.set_setting(INTERRUPTED_KEY, "1")
        if self._live:
            return
        async with self._lock:
            channel = self._channel()
            if channel is None:
                return
            for shown in (self._demo_message_id, self._demo_rules_id):
                if shown is not None:
                    self._doomed.add(shown)
            self._demo_message_id = self._demo_rules_id = None
            for message_id in list(self._doomed):
                try:
                    async with self._time_limit(DELETE_S):
                        await self._remove(channel, message_id)
                except (discord.HTTPException, *CONNECTION_ERRORS) as exc:
                    log.error("blackjack: could not delete the demo table: %r", exc)

    # The message

    def _channel(self) -> discord.TextChannel | None:
        channel_id = (
            stored_id(self._bot.db, BLACKJACK_CHANNEL_KEY) if self._live else self._demo_channel_id
        )
        if channel_id is None:
            return None
        channel = self._bot.get_channel(channel_id)
        return channel if isinstance(channel, discord.TextChannel) else None

    def _message_id(self) -> int | None:
        return stored_id(self._bot.db, MESSAGE_KEY) if self._live else self._demo_message_id

    def _keep_message_id(self, message_id: int | None) -> None:
        if not self._live:
            self._demo_message_id = message_id
        elif message_id is None:
            self._bot.db.delete_setting(MESSAGE_KEY)
        else:
            self._bot.db.set_setting(MESSAGE_KEY, str(message_id))

    def _rules_id(self) -> int | None:
        return stored_id(self._bot.db, RULES_KEY) if self._live else self._demo_rules_id

    def _keep_rules_id(self, message_id: int | None) -> None:
        if not self._live:
            self._demo_rules_id = message_id
        elif message_id is None:
            self._bot.db.delete_setting(RULES_KEY)
        else:
            self._bot.db.set_setting(RULES_KEY, str(message_id))

    async def _show_rules(self) -> None:
        """Post the rules, or bring them up to date. Never raises: the table matters more,
        and it is tried again with the next update between hands."""
        channel = self._channel()
        if channel is None:
            return
        try:
            async with self._time_limit(WRITE_S):
                rules_id = self._rules_id()
                if rules_id is not None:
                    try:
                        await channel.get_partial_message(rules_id).edit(content=RULES)
                        self._rules_due = False
                        return
                    except discord.NotFound:
                        self._keep_rules_id(None)
                try:
                    sent = await channel.send(RULES, silent=True)
                except BaseException:
                    # It may have arrived all the same.
                    self._strays_due = self._live
                    raise
                self._keep_rules_id(sent.id)
                self._rules_due = False
        except Exception as exc:
            log.error("blackjack: could not post the rules: %r", exc)

    @contextlib.asynccontextmanager
    async def _time_limit(self, seconds: float) -> AsyncIterator[None]:
        try:
            async with asyncio.timeout(seconds):
                yield
        except TimeoutError:
            # discord.py leaves every request of the bot blocked if one is cancelled while
            # it sits out a global rate limit.
            gate = getattr(getattr(self._bot, "http", None), "_global_over", None)
            if isinstance(gate, asyncio.Event):
                gate.set()
            raise

    async def show(self, patience: float = GIVE_UP_S) -> bool:
        """Bring the message up to date, trying again for `patience` seconds. False if
        it still couldn't be done. Never raises."""
        async with self._lock:
            if self._rules_due and self.phase == IDLE and not self._closed:
                await self._show_rules()
            began = self._clock()
            while not self._closed:
                left = patience - (self._clock() - began) if patience else WRITE_S
                try:
                    async with self._time_limit(min(WRITE_S, max(left, LAST_WRITE_S))):
                        await self._write()
                    break
                except Exception as exc:
                    log.error("blackjack: could not update the table: %r", exc)
                if self._clock() - began >= patience:
                    return False
                await self._sleep(RETRY_STEP_S)
            # Never during a hand, which it would slow down.
            if self.phase == IDLE and not self._closed:
                await self._tidy()
            return True

    async def _write(self) -> None:
        channel = self._channel()
        if channel is None:
            # A hand nobody can see must not be played on.
            if self.phase != IDLE:
                raise LookupError("the table's channel is gone")
            return
        length = {BETTING: BET_S, PLAYING: TURN_S}.get(self.phase)
        if length and self._ends is None:
            self.deadline = self._now() + length
        # Words, buttons and picture are all taken now, before anything is awaited.
        view = self.view()
        chairs = [
            None if s is None else blackjackpic.Chair(
                s.name, s.username, s.bet, tuple(s.hand), s.label, s.won
            )
            for s in self.seats
        ]
        turn = self.turn if self.phase == PLAYING else -1
        no_bet = {IDLE: "Ready", BETTING: "No bet yet"}.get(self.phase, "Sitting out")
        png = await self._render(chairs, self._dealer_shown(), turn, no_bet)
        if self._closed:
            return
        message_id = self._message_id()
        if message_id is not None:
            if self.phase in (IDLE, BETTING) and self._ageing(message_id):
                try:
                    async with self._time_limit(REPLACE_S):
                        await self._post(channel, view, png)
                    return
                except Exception as exc:
                    log.error("blackjack: could not replace the old table: %r", exc)
                    # The new one is up, and only deleting the old one ran out of time.
                    if self._message_id() != message_id:
                        return
            try:
                await channel.get_partial_message(message_id).edit(
                    view=view, attachments=[discord.File(io.BytesIO(png), PICTURE)]
                )
                return
            except discord.NotFound:
                log.info("blackjack: the message is gone; posting it again")
            except discord.HTTPException as exc:
                if exc.code != EDITS_SPENT:
                    raise
                log.warning("blackjack: the message can't be edited any more; posting anew")
        await self._post(channel, view, png)

    def _ageing(self, message_id: int) -> bool:
        """Whether the table is due a new message: it is old, or it is above the rules."""
        if message_id < (self._rules_id() or 0):
            return True
        posted = discord.utils.snowflake_time(message_id).timestamp()
        return self._clock() - posted > REPLACE_AFTER_S

    async def _post(
        self, channel: discord.TextChannel, view: discord.ui.LayoutView, png: bytes
    ) -> None:
        """Send the table as a new message, then delete the one it replaces."""
        old = self._message_id()
        try:
            sent = await channel.send(
                view=view, file=discord.File(io.BytesIO(png), PICTURE), silent=True
            )
        except BaseException:
            # It may have arrived all the same.
            self._strays_due = self._live
            raise
        self._keep_message_id(sent.id)
        if old is None:
            return
        self._doomed.add(old)
        try:
            async with self._time_limit(DELETE_S):
                await self._remove(channel, old)
        except (discord.HTTPException, *CONNECTION_ERRORS) as exc:
            log.error("blackjack: could not delete the old table: %r", exc)

    async def _remove(self, channel: discord.TextChannel, message_id: int) -> None:
        with contextlib.suppress(discord.NotFound):
            await channel.get_partial_message(message_id).delete()
        self._doomed.discard(message_id)

    def _dealer_shown(self) -> list[Card | None]:
        """The dealer's cards as everyone may see them: the hidden one is None."""
        return [None if self._hole and i == 1 else c for i, c in enumerate(self.dealer)]

    async def _refresh(self) -> None:
        """Update the message for something that isn't a step of the hand's own task."""
        if await self.show():
            return
        if self.phase != IDLE:
            await self._fail()
        else:
            self._schedule_retry()

    def _schedule_retry(self) -> None:
        if not self._closed and (self._retry is None or self._retry.done()):
            self._retry = asyncio.create_task(self._retry_later())

    async def _retry_later(self) -> None:
        await self._sleep(IDLE_RETRY_S)
        # Cleared first: a failure below schedules the next one.
        self._retry = None
        await self._refresh()

    def text(self) -> str:
        """The words above the picture."""
        seat = self.seats[self.turn] if self.turn >= 0 else None
        if self.phase == PLAYING and seat is not None:
            if not self.turn_open:
                now = f"**{seat.shown_name}'s turn.**"
            else:
                moved = len(seat.hand) > 2
                still, again = ("Still ", "Hit again") if moved else ("", "Hit")
                now = (
                    f"**{still}{seat.shown_name}'s turn.** You have {total(seat.hand)}. "
                    f"{again} or stand? Panda stands for you <t:{self.deadline}:R>."
                )
        elif self.phase == BETTING:
            now = f"**Place your bets.** The cards are dealt <t:{self.deadline}:R>."
        elif self.phase == DEALING:
            now = "**Dealing the cards.**"
        elif self.phase == DEALER:
            now = "**The dealer's turn.**"
        elif any(self.seats):
            now = "**Press Deal now when everyone is ready.**"
        else:
            now = "**Press Sit to join the table.**"
        return f"## Blackjack\n{now}\n{self.last or QUIET}"

    def view(self) -> discord.ui.LayoutView:
        """The whole message: words, the picture's place and the buttons."""
        view = discord.ui.LayoutView(timeout=None)
        view.add_item(discord.ui.TextDisplay(self.text()))
        view.add_item(
            discord.ui.MediaGallery(discord.MediaGalleryItem(f"attachment://{PICTURE}"))
        )
        style = discord.ButtonStyle
        full = None not in self.seats
        if self.phase == IDLE:
            row = [
                ("sit", "Sit", style.success, full),
                ("deal", "Deal now", style.primary, not any(self.seats)),
                ("leave", "Leave", style.secondary, False),
            ]
        elif self.phase == BETTING:
            row = [
                ("bet", "Other amount", style.secondary, False),
                ("same", "Same bet", style.secondary, False),
                ("sit", "Sit", style.secondary, full),
                ("leave", "Leave", style.secondary, False),
            ]
        else:
            off = not (self.phase == PLAYING and self.turn_open)
            seat = self.seats[self.turn] if not off else None
            row = [
                ("hit", "Hit", style.success, off),
                ("stand", "Stand", style.danger, off),
                ("double", "Double", style.primary, seat is None or len(seat.hand) != 2),
            ]
        rows = [row]
        if self.phase == BETTING:
            quick = [(f"quick{n}", f"{n:,}", style.success, False) for n in QUICK_BETS]
            rows.insert(0, quick)
        for row in rows:
            view.add_item(self._row(row))
        return view

    def _row(self, row: list[tuple[str, str, discord.ButtonStyle, bool]]) -> Any:
        return discord.ui.ActionRow(
            *(
                BlackjackButton(
                    discord.ui.Button(
                        label=label,
                        style=kind,
                        disabled=disabled,
                        custom_id=f"panda:bj:{action}:{self.step}",
                    )
                )
                for action, label, kind, disabled in row
            )
        )

    # What people press

    def _seat_of(self, user_id: int) -> Seat | None:
        return next((s for s in self.seats if s and s.user_id == user_id), None)

    def _open(self) -> bool:
        return self._ready and not self._closed

    async def press(self, interaction: discord.Interaction, action: str, step: int) -> None:
        """Act on one of the table's buttons for whoever pressed it."""
        # Only the current table's buttons act: not a replaced one's, a stray's, or in a
        # dev session prod's.
        message = getattr(interaction, "message", None)
        if not self._open() or message is None or message.id != self._message_id():
            await _say(interaction, NEXT_HAND)
            return
        self._touch()
        try:
            if action in ("hit", "stand", "double"):
                await self._move(interaction, action, step)
            elif action == "deal":
                await self._deal_now(interaction, step)
            elif action == "sit":
                await self._sit(interaction)
            elif action == "leave":
                await self._leave(interaction)
            else:
                await self._bet_button(interaction, action)
        finally:
            self._touch()

    async def _answer_and_show(self, answer: Awaitable[Any]) -> None:
        """Answer a click that changed the table and redraw it, even if answering fails."""
        try:
            await answer
        finally:
            await self._refresh()

    async def _sit(self, interaction: discord.Interaction) -> None:
        user = interaction.user
        if self.phase not in (IDLE, BETTING):
            await _say(interaction, STARTED)
        elif self._seat_of(user.id) is not None:
            await _say(interaction, ALREADY_SEATED)
        elif None not in self.seats:
            await _say(interaction, FULL)
        else:
            self.seats[self.seats.index(None)] = Seat(user.id, user.display_name, user.name)
            await self._answer_and_show(interaction.response.defer())

    async def _leave(self, interaction: discord.Interaction) -> None:
        seat = self._seat_of(interaction.user.id)
        if self.phase not in (IDLE, BETTING):
            await _say(interaction, STARTED)
            return
        if seat is None:
            await _say(interaction, NOT_SEATED)
            return
        if self.phase == BETTING:
            refund(self._bot.db, seat.user_id, self._now())
        self.seats[self.seats.index(seat)] = None
        if not any(self.seats):
            if self.phase == BETTING:
                self._stop_hand()
            self.dealer, self.last = [], ""
        self._wake.set()
        await self._answer_and_show(_say(interaction, LEFT))

    async def _deal_now(self, interaction: discord.Interaction, step: int) -> None:
        if step != self.step:
            await interaction.response.defer()
        elif self.phase != IDLE:
            await _say(interaction, STARTED)
        elif self._seat_of(interaction.user.id) is None:
            await _say(interaction, SIT_FIRST)
        else:
            self._begin_betting()
            await interaction.response.defer()

    def _refusal_to_bet(self, user_id: int) -> str | None:
        if self.phase == IDLE:
            return NEXT_HAND
        if self.phase != BETTING:
            return STARTED
        return None if self._seat_of(user_id) else SIT_FIRST

    def _available(self, user_id: int) -> int:
        """What they could bet: their balance, and what they already have on this hand."""
        held = self._bot.db.blackjack_stake(user_id)
        return self._bot.db.bamboo_balance(user_id) + (held[0] if held else 0)

    async def _bet_button(self, interaction: discord.Interaction, action: str) -> None:
        user_id = interaction.user.id
        refusal = self._refusal_to_bet(user_id)
        if refusal:
            await _say(interaction, refusal)
        elif action.startswith("quick"):
            await self._bet(interaction, int(action.removeprefix("quick")))
        elif action == "same" and user_id in self.last_bets:
            await self._bet(interaction, self.last_bets[user_id])
        else:
            await interaction.response.send_modal(BetModal(self, self._available(user_id)))

    async def submit_bet(self, interaction: discord.Interaction, amount: int) -> None:
        """A bet typed into the box. Everything is checked again, as of now."""
        # The table may have been replaced since the box opened, so its message isn't checked.
        if not self._open():
            await _say(interaction, NEXT_HAND)
            return
        self._touch()
        refusal = self._refusal_to_bet(interaction.user.id)
        if refusal == SIT_FIRST:
            # They had a chair when the box opened.
            refusal = NOT_SEATED
        try:
            if refusal:
                await _say(interaction, refusal)
            else:
                await self._bet(interaction, amount)
        finally:
            self._touch()

    async def _bet(self, interaction: discord.Interaction, amount: int) -> None:
        seat = self._seat_of(interaction.user.id)
        assert seat is not None
        if not MIN_BET <= amount <= MAX_BET:
            await _say(interaction, BAD_BET)
            return
        if not place_bet(self._bot.db, seat.user_id, amount, self._now()):
            have = format_bamboo(self._available(seat.user_id))
            await _say(interaction, f"You only have {have} to spend.")
            return
        seat.bet = self.last_bets[seat.user_id] = amount
        self._wake.set()
        await self._answer_and_show(interaction.response.defer())

    async def _move(self, interaction: discord.Interaction, action: str, step: int) -> None:
        if step != self.step:
            await interaction.response.defer()
            return
        seat = self.seats[self.turn] if self.turn >= 0 else None
        if self.phase != PLAYING or not self.turn_open or seat is None:
            await _say(interaction, NEXT_HAND)
        elif interaction.user.id != seat.user_id:
            await _say(interaction, f"It's {seat.shown_name}'s turn.")
        elif action == "double" and len(seat.hand) != 2:
            await interaction.response.defer()
        else:
            if action == "double":
                short = double_bet(self._bot.db, seat.user_id, self._now())
                if short:
                    await _say(interaction, f"You need {format_bamboo(short)} more to double.")
                    return
                seat.bet *= 2
            self._apply(seat, action)
            await interaction.response.defer()

    def _apply(self, seat: Seat, action: str) -> None:
        """Make a move that has been accepted, and wake the hand."""
        if action == "stand":
            seat.label = "Stand"
            self.last = f"{seat.shown_name} stands on {total(seat.hand)}."
            self.turn_open = False
        else:
            seat.hand.append(self.deck.pop())
            value = total(seat.hand)
            did = "doubles and gets" if action == "double" else "hits and has"
            self.last = f"{seat.shown_name} {did} {value}."
            if action == "double":
                seat.label = "Doubled"
            if value > 21:
                seat.label, seat.won = "Bust", -seat.bet
                self.last = f"{seat.shown_name} goes over with {value}."
            if value >= 21 or action == "double":
                self.turn_open = False
        self.step += 1
        self._wake.set()

    # Between hands

    def _touch(self) -> None:
        """Start the 10 minutes again, or stop them while a hand is on."""
        if self._idle is not None:
            self._idle.cancel()
            self._idle = None
        if not self._closed and self.phase == IDLE and any(self.seats):
            self._idle = asyncio.create_task(self._free_chairs_later())

    async def _free_chairs_later(self) -> None:
        await self._sleep(IDLE_S)
        # Cleared first: a press during the update must not cancel it.
        self._idle = None
        if self.phase != IDLE:
            return
        self.seats = [None] * CHAIRS
        self.dealer, self.last = [], ""
        await self._refresh()

    # The hand

    def _begin_betting(self) -> None:
        # In case an earlier cancel couldn't write.
        refund_all(self._bot.db, self._now())
        for seat in self.seats:
            if seat is not None:
                seat.clear()
        self.dealer, self.last, self._hole, self.turn = [], "", True, -1
        self.phase = BETTING
        self.step += 1
        self._ends = None
        self._hand = asyncio.create_task(self._run_hand())

    def _stop_hand(self) -> None:
        """Back to between hands. The caller sees to the stakes."""
        task = self._hand
        # The hand's own task stays referenced, so that close() can still cancel it.
        if task is not None and task is not asyncio.current_task():
            task.cancel()
        self.phase, self.turn, self.turn_open = IDLE, -1, False
        self.step += 1

    async def _fail(self) -> None:
        """Cancel the hand and give everyone their bet back."""
        self._stop_hand()
        try:
            refund_all(self._bot.db, self._now())
        except Exception:
            log.exception("blackjack: could not give the bets back")
        for seat in self.seats:
            if seat is not None:
                seat.clear()
        self.dealer, self.last = [], FAILED
        self._touch()
        await self._refresh()

    async def _run_hand(self) -> None:
        try:
            players = await self._take_bets()
            if players:
                await self._deal(players)
                await self._take_turns(players)
                await self._dealer_turn(players)
                self._settle(players)
            else:
                self._stop_hand()
                self.last = NOBODY_BET
        except asyncio.CancelledError:
            raise
        except _HandFailed as exc:
            log.error("blackjack: the hand was cancelled: %s", exc)
            await self._fail()
            return
        except Exception:
            log.exception("blackjack: the hand failed")
            await self._fail()
            return
        self._touch()
        await self._refresh()

    async def _update(self) -> None:
        """Show a step of the hand."""
        if not await self.show():
            raise _HandFailed("the table couldn't be updated")

    async def _wait(self, seconds: float) -> None:
        """Sleep for `seconds`, or until somebody does something."""
        woken = asyncio.ensure_future(self._wake.wait())
        timer = asyncio.ensure_future(self._sleep(seconds))
        try:
            await asyncio.wait((woken, timer), return_when=asyncio.FIRST_COMPLETED)
        finally:
            woken.cancel()
            timer.cancel()

    def _count_down(self, seconds: int) -> float:
        """Start a countdown now that it is on show, ending close to the time shown."""
        self._ends = min(self._clock() + seconds, self.deadline + SLACK_S)
        self.deadline = int(self._ends)
        return self._ends

    async def _take_bets(self) -> list[tuple[int, Seat]]:
        """Wait for bets, then free chairs skipped twice. Returns who is playing."""
        await self._update()
        end = self._count_down(BET_S)
        while True:
            self._wake.clear()
            left = end - self._clock()
            if left <= 0 or all(s is None or s.bet for s in self.seats):
                break
            await self._wait(left)
        for i, seat in enumerate(self.seats):
            if seat is not None:
                seat.skips = 0 if seat.bet else seat.skips + 1
                if seat.skips > SKIPS_ALLOWED:
                    self.seats[i] = None
        return [(i, s) for i, s in enumerate(self.seats) if s is not None and s.bet]

    async def _deal(self, players: list[tuple[int, Seat]]) -> None:
        self.phase = DEALING
        self.deck = cards.new_deck(self._rng)
        # One card at a time: the dealer, then around the table, twice.
        for first in (True, False):
            for seat in (None, *(s for _, s in players)):
                began = self._clock()
                hand = self.dealer if seat is None else seat.hand
                hand.append(self.deck.pop())
                if seat is not None:
                    self.last = f"{seat.shown_name} gets {'a card' if first else 'a second card'}."
                elif first:
                    self.last = "The dealer gets a card, face up."
                else:
                    self.last = "The dealer gets a hidden card."
                await self._update()
                await self._sleep(max(0.0, DEAL_S - (self._clock() - began)))

    async def _take_turns(self, players: list[tuple[int, Seat]]) -> None:
        for n, (index, seat) in enumerate(players):
            if natural(seat.hand):
                seat.label = "Blackjack!"
                self.last = f"{seat.shown_name} has a blackjack!"
                self.phase, self.turn = DEALING, -1
                await self._update()
                await self._sleep(STEP_S)
            else:
                # The next player's turn still says what this one did; nothing else would.
                followed = n + 1 < len(players) and not natural(players[n + 1][1].hand)
                await self._take_turn(index, seat, followed)

    async def _take_turn(self, index: int, seat: Seat, followed: bool) -> None:
        self.phase, self.turn, self.turn_open = PLAYING, index, True
        self.step += 1
        while self.turn_open:
            step = self.step
            self._ends = None
            self._wake.clear()
            await self._update()
            if step != self.step:
                continue
            await self._wait(self._count_down(TURN_S) - self._clock())
            if step != self.step:
                continue
            # Nobody could press anything, so standing for them wouldn't be fair.
            if not gateway_open(self._bot):
                raise _HandFailed("a turn ran out while Panda was cut off")
            self._apply(seat, "stand")
        if seat.label != "Stand" or not followed:
            await self._update()
            await self._sleep(STEP_S)

    async def _dealer_turn(self, players: list[tuple[int, Seat]]) -> None:
        self.phase, self.turn, self._hole = DEALER, -1, False
        self.step += 1
        self.last = (
            "The dealer flips the hidden card: it's a blackjack!"
            if natural(self.dealer)
            else f"The dealer flips the hidden card and has {total(self.dealer)}."
        )
        await self._update()
        await self._sleep(STEP_S)
        left_to_beat = any(s.label != "Bust" and not natural(s.hand) for _, s in players)
        while left_to_beat and cards.dealer_draws(self.dealer):
            self.dealer.append(self.deck.pop())
            self.last = f"The dealer takes a card and has {total(self.dealer)}."
            await self._update()
            await self._sleep(STEP_S)

    def _settle(self, players: list[tuple[int, Seat]]) -> None:
        """Pay the hand, then word the results. Nothing is shown before it is paid."""
        hands = {s.user_id: s.hand for _, s in players}
        nets = settle(self._bot.db, self.dealer, hands, self._now())
        dealer, dealt = total(self.dealer), natural(self.dealer)
        lines = []
        for _, seat in players:
            won = seat.won = nets[seat.user_id]
            value = total(seat.hand)
            if dealt and won < 0:
                # Only the first bet of a double is lost, so that is what is shown.
                seat.bet = -won
            if value <= 21:
                if natural(seat.hand) and won > 0:
                    seat.label = "Blackjack!"
                else:
                    seat.label = "Won" if won > 0 else "Lost" if won < 0 else "Tie"
            lines.append(f"{seat.shown_name} **{won:+,}**" if won else f"{seat.shown_name} **tie**")
        head = (
            "The dealer has a blackjack" if dealt
            else f"The dealer goes over with {dealer}" if dealer > 21
            else f"The dealer has {dealer}"
        )
        self.last = f"{head}. " + " \u00b7 ".join(lines)
        self._stop_hand()

    # The channel

    async def _tidy(self) -> None:
        """Delete replaced tables, and after a start or a doubtful post everything else
        in #blackjack. A message Discord refuses to delete is skipped."""
        channel = self._channel()
        if channel is None:
            return
        try:
            async with self._time_limit(WRITE_S):
                for message_id in list(self._doomed):
                    try:
                        await self._remove(channel, message_id)
                    except discord.HTTPException as exc:
                        log.error("blackjack: could not delete message %d: %r", message_id, exc)
                        self._doomed.discard(message_id)
                if self._strays_due:
                    self._strays_due = not await self._delete_strays(channel)
        except (discord.HTTPException, *CONNECTION_ERRORS) as exc:
            # Tried again with the next update between hands.
            log.error("blackjack: could not clear the channel: %r", exc)

    async def _delete_strays(self, channel: discord.TextChannel) -> bool:
        """Delete everything but the table. False if that has to be tried again."""
        keep = self._message_id()
        # Without its message, anything here might be it.
        if keep is None:
            return False
        done = True
        async for message in channel.history(limit=CLEANUP_HISTORY_LIMIT):
            if message.id in (keep, self._rules_id()):
                continue
            try:
                await message.delete()
            except discord.NotFound:
                pass
            except discord.HTTPException as exc:
                log.error("blackjack: could not delete stray %d: %r", message.id, exc)
            except CONNECTION_ERRORS as exc:
                log.error("blackjack: could not delete stray %d: %r", message.id, exc)
                done = False
        return done

    async def on_message(self, message: discord.Message) -> None:
        """Delete what others post in #blackjack; the owner and admins bypass the permissions."""
        if not self._live or self._closed:
            return
        if message.channel.id != stored_id(self._bot.db, BLACKJACK_CHANNEL_KEY):
            return
        if message.author.id == self._bot.user.id:
            return
        try:
            await message.delete()
        except (discord.HTTPException, *CONNECTION_ERRORS) as exc:
            log.error("blackjack: could not delete message %d: %r", message.id, exc)

    async def on_raw_message_delete(self, payload: discord.RawMessageDeleteEvent) -> None:
        """Repost the table when it is deleted."""
        await self._handle_deleted({payload.message_id})

    async def on_raw_bulk_message_delete(
        self, payload: discord.RawBulkMessageDeleteEvent
    ) -> None:
        """A moderator's purge takes the table with it just as surely."""
        await self._handle_deleted(set(payload.message_ids))

    async def _handle_deleted(self, deleted: set[int]) -> None:
        if not self._ready or self._closed:
            return
        table, rules = self._message_id() in deleted, self._rules_id() in deleted
        if not (table or rules):
            return
        if table:
            self._keep_message_id(None)
        if rules:
            self._keep_rules_id(None)
            self._rules_due = True
        log.info("blackjack: a message was deleted; posting it again")
        await self._refresh()
