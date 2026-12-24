"""quotes: text handling, formatting, the three commands, migration 4 and the monthly post."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import db as db_module
from panda.checks import ADMIN_ROLE_KEY, COMMANDS_CHANNEL_KEY
from panda.commands.quotes import EMPTY, NO_QUOTES, NOT_ALLOWED, TOO_LONG, Quotes
from panda.db import MIGRATIONS, Database
from panda.quotes import (
    MAX_SLEEP_S,
    PACIFIC,
    QuoteService,
    clean_quote_text,
    escape_text,
    format_quote,
    month_slot,
    pick_random_quote,
    resolve_name,
)
from tests.interaction_fakes import FakeBot, FakeInteraction, FakeRole, FakeUser, forbidden
from tests.valorant_fakes import Clock

CHANNEL_ID = 700
ADMIN_ROLE = 900
DONSELF = 111
ADDER = 222
STRANGER = 333
SNOWFLAKE = 123456789012345678


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(COMMANDS_CHANNEL_KEY, str(CHANNEL_ID))
    database.set_setting(ADMIN_ROLE_KEY, str(ADMIN_ROLE))
    yield database
    database.close()


def ts(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> int:
    """Unix seconds for a Pacific wall-clock time."""
    return int(datetime(year, month, day, hour, minute, tzinfo=PACIFIC).timestamp())


def save(db: Database, text: str = "What a Save", *, quoted: int = DONSELF, at: int = 0) -> int:
    return db.add_quote(
        text=text, quoted_id=quoted, quoted_name="Donself", added_by=ADDER, added_at=at or ts(2026, 6, 1)
    )


# Migration


def test_migration_4_on_a_database_at_version_3_with_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:3])
    old = Database(path)
    assert old.schema_version == 3
    sound = old.add_sound(name="kept", emoji="🔨", duration_ms=900, added_by=1)
    old.set_entrance(7, sound)
    old.set_setting("board_message_id", "123")
    old.link_valorant(
        7, puuid="p", name="N", tag="T", region="eu", linked_at=5, match_ids=["m1"]
    )
    old.close()
    monkeypatch.undo()

    upgraded = Database(path)
    assert upgraded.schema_version == len(MIGRATIONS) >= 4
    assert upgraded.get_entrance(7) is not None
    assert upgraded.get_setting("board_message_id:memes") == "123"
    assert upgraded.get_valorant_link(7) is not None
    assert upgraded.has_valorant_match("m1")
    number = save(upgraded)
    assert upgraded.get_quote(number) is not None
    assert upgraded.claim_quote_month("2026-12", number, 1)
    upgraded.close()


# Text handling


@pytest.mark.parametrize(
    ("raw", "cleaned"),
    [
        ("  What a Save  ", "What a Save"),
        ('"What a Save"', "What a Save"),
        ("\u201cWhat a Save\u201d", "What a Save"),
        ("'What a Save'", "What a Save"),
        ("\u2018What a Save\u2019", "What a Save"),
        ('  " spaced "  ', "spaced"),
        # Other quote marks inside: no single pair wraps the whole quote.
        ('""nested""', '""nested""'),
        ('"nice" he said, "really nice"', '"nice" he said, "really nice"'),
        ("\u201cnice\u201d he said, \u201creally nice\u201d", "\u201cnice\u201d he said, \u201creally nice\u201d"),
        ("'rock 'n' roll'", "'rock 'n' roll'"),
        ('Don said "great match", it was not', 'Don said "great match", it was not'),
        # Apostrophes inside words aren't quote marks.
        ("'Don't do that'", "Don't do that"),
        ("\u2018Don\u2019t do that\u2019", "Don\u2019t do that"),
        # Marks of the other kind inside don't stop the outer pair coming off.
        ("'he said \"hi\" twice'", 'he said "hi" twice'),
        ('"unbalanced', '"unbalanced'),
        ("\"mismatch'", "\"mismatch'"),
        ("\u201cwrong way\u201c", "\u201cwrong way\u201c"),
        ("line one\nline two", "line one line two"),
        ("a\r\n\r\n  b\n", "a b"),
        ('""', ""),
        ("   ", ""),
        ('"', '"'),
    ],
)
def test_clean_quote_text(raw: str, cleaned: str) -> None:
    assert clean_quote_text(raw) == cleaned


def test_format(db: Database) -> None:
    quote = db.get_quote(save(db, at=ts(2026, 3, 3)))
    assert quote is not None
    assert format_quote(quote, "Donself") == '"What a Save" - Donself, 2026'


def test_the_year_is_the_pacific_year(db: Database) -> None:
    late = db.get_quote(save(db, at=ts(2025, 12, 31, 23, 30)))
    assert late is not None
    # 23:30 on 31 Dec Pacific is already 2026 in UTC.
    assert datetime.fromtimestamp(late.added_at, timezone.utc).year == 2026
    assert format_quote(late, "D").endswith(", 2025")
    early = db.get_quote(save(db, at=ts(2026, 1, 1, 0, 30)))
    assert early is not None and format_quote(early, "D").endswith(", 2026")


ID = "123456789012345678"


@pytest.mark.parametrize(
    ("raw", "escaped"),
    [
        # Masked links and bare URLs get no exemption.
        ("[a](b) [click](https://evil.example) z", r"\[a\]\(b\) \[click\]\(https\://evil.example\) z"),
        # Formatting inside a masked-link span.
        ("[a](b) ||spoiler|| **bold** `code` (c)", r"\[a\]\(b\) \|\|spoiler\|\| \*\*bold\*\* \`code\` \(c\)"),
        # A typed backslash is itself escaped, so it can't cancel the next escape.
        (f"https://a.b/x\\<#{ID}> hi", rf"https\://a.b/x\\\<\#{ID}\> hi"),
        (f"[a](b) \\<#{ID}> )", rf"\[a\]\(b\) \\\<\#{ID}\> \)"),
        (f"https://a.b<#{ID}>", rf"https\://a.b\<\#{ID}\>"),
        # Mentions, timestamps and slash commands.
        (f"<@{ID}> <@!{ID}>", rf"\<@{ID}\> \<@!{ID}\>"),
        (f"<@&{ID}>", rf"\<@&{ID}\>"),
        (f"<#{ID}>", rf"\<\#{ID}\>"),
        ("<t:1800000000:R>", r"\<t\:1800000000\:R\>"),
        (f"</cmd:{ID}>", rf"\</cmd\:{ID}\>"),
        ("@everyone @here", "@\u200beveryone @\u200bhere"),
        # Custom emoji render; look-alikes do not.
        (f"<:pog:{ID}> and <a:dance_x:{ID}>", f"<:pog:{ID}> and <a:dance_x:{ID}>"),
        (f"<:pog:abc> <:{ID}>", r"\<\:pog\:abc\> \<\:" + ID + r"\>"),
        ("I <3 u", r"I \<3 u"),
        ("# head - list *x* _y_ ~z~", r"\# head \- list \*x\* \_y\_ \~z\~"),
        ("plain words", "plain words"),
    ],
)
def test_escape_text(raw: str, escaped: str) -> None:
    assert escape_text(raw) == escaped


def test_a_quote_and_its_name_are_both_escaped(db: Database) -> None:
    quote = db.get_quote(save(db, "**bold** [a](b) @everyone"))
    assert quote is not None
    shown = format_quote(quote, f"*Don*_self @here <@{ID}> <:pog:{ID}>")
    assert shown == (
        '"\\*\\*bold\\*\\* \\[a\\]\\(b\\) @\u200beveryone" - '
        f"\\*Don\\*\\_self @\u200bhere \\<@{ID}\\> <:pog:{ID}>, 2026"
    )


# Names


class FakeMember:
    def __init__(self, user_id: int, display_name: str) -> None:
        self.id = user_id
        self.display_name = display_name


class FakeGuild:
    def __init__(self, *members: FakeMember) -> None:
        self._members = {m.id: m for m in members}

    def get_member(self, user_id: int) -> FakeMember | None:
        return self._members.get(user_id)


def test_the_name_comes_from_the_live_member_and_refreshes_the_stored_one(db: Database) -> None:
    quote = db.get_quote(save(db))
    assert quote is not None and quote.quoted_name == "Donself"
    guild = FakeGuild(FakeMember(DONSELF, "Don the Great"))
    assert resolve_name(db, quote, guild) == "Don the Great"  # type: ignore[arg-type]
    refreshed = db.get_quote(quote.id)
    assert refreshed is not None and refreshed.quoted_name == "Don the Great"


def test_a_leaver_keeps_their_last_known_name(db: Database) -> None:
    quote = db.get_quote(save(db))
    assert quote is not None
    assert resolve_name(db, quote, FakeGuild()) == "Donself"  # type: ignore[arg-type]
    assert resolve_name(db, quote, None) == "Donself"
    assert db.get_quote(quote.id) == quote


# Commands


def interaction(
    bot: Any, user_id: int = ADDER, *, roles: tuple[int, ...] = (), guild: Any = None, at: int | None = None
) -> FakeInteraction:
    inter = FakeInteraction(
        bot, user=FakeUser(id=user_id, roles=[FakeRole(r) for r in roles]), channel_id=CHANNEL_ID
    )
    inter.guild = guild  # type: ignore[attr-defined]
    when = at if at is not None else ts(2026, 6, 1)
    inter.created_at = datetime.fromtimestamp(when, timezone.utc)  # type: ignore[attr-defined]
    return inter


@pytest.fixture
def cog(db: Database) -> Quotes:
    return Quotes(FakeBot(db))  # type: ignore[arg-type]


def reply(inter: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = inter.response.sent
    return sent.content, sent.ephemeral


async def add(cog: Quotes, text: str, *, member: FakeMember | None = None, **kw: Any) -> FakeInteraction:
    inter = interaction(cog.bot, **kw)
    await cog.add_quote.callback(cog, inter, member or FakeMember(DONSELF, "Donself"), text)  # type: ignore[arg-type]
    return inter


async def test_add(cog: Quotes, db: Database) -> None:
    inter = await add(cog, '  "What a Save"  ', at=ts(2026, 6, 1))
    assert reply(inter) == (f'Quote #1 saved by <@{ADDER}>: "What a Save" - Donself, 2026', False)
    quote = db.get_quote(1)
    assert quote is not None
    assert (quote.text, quote.quoted_id, quote.quoted_name, quote.added_by) == (
        "What a Save", DONSELF, "Donself", ADDER,
    )
    assert quote.added_at == ts(2026, 6, 1)


async def test_add_uses_the_pacific_year_of_the_moment_it_was_added(cog: Quotes, db: Database) -> None:
    inter = await add(cog, "late", at=ts(2025, 12, 31, 23, 30))
    assert reply(inter)[0] is not None and reply(inter)[0].endswith("late\" - Donself, 2025")  # type: ignore[union-attr]


async def test_add_is_announced_with_the_adder_mention_and_escaped_text(cog: Quotes) -> None:
    inter = await add(cog, "@everyone <@123> **hi**")
    content, ephemeral = reply(inter)
    assert content is not None and not ephemeral
    assert content.startswith(f"Quote #1 saved by <@{ADDER}>: ")
    assert "@everyone" not in content and "**hi**" not in content
    assert "<" not in content.replace("\\<", "").replace(f"<@{ADDER}>", "")


async def test_add_too_long(cog: Quotes, db: Database) -> None:
    inter = await add(cog, "x" * 501)
    assert reply(inter) == (TOO_LONG, True)
    assert TOO_LONG == "Quotes can be up to 500 characters."
    assert db.quote_ids() == []


async def test_add_at_the_limit(cog: Quotes, db: Database) -> None:
    inter = await add(cog, "x" * 500)
    assert reply(inter)[1] is False
    assert db.quote_ids() == [1]


@pytest.mark.parametrize("text", ["", "   ", '""', "\n"])
async def test_add_empty(cog: Quotes, db: Database, text: str) -> None:
    inter = await add(cog, text)
    assert reply(inter) == (EMPTY, True)
    assert EMPTY == "That quote is empty."
    assert db.quote_ids() == []


async def test_random_quote(cog: Quotes, db: Database) -> None:
    save(db, at=ts(2026, 6, 1))
    inter = interaction(cog.bot, guild=FakeGuild(FakeMember(DONSELF, "Don")))
    await cog.random_quote.callback(cog, inter)  # type: ignore[arg-type]
    assert reply(inter) == ('"What a Save" - Don, 2026', False)


async def test_random_quote_with_none(cog: Quotes) -> None:
    inter = interaction(cog.bot)
    await cog.random_quote.callback(cog, inter)  # type: ignore[arg-type]
    assert reply(inter) == (NO_QUOTES, True)
    assert NO_QUOTES == "No quotes yet. Add one with /add_quote."


async def test_random_quote_does_not_use_up_quotes(cog: Quotes, db: Database) -> None:
    save(db)
    for _ in range(3):
        inter = interaction(cog.bot)
        await cog.random_quote.callback(cog, inter)  # type: ignore[arg-type]
        assert reply(inter)[1] is False
    assert db.list_quote_months() == {}


def test_pick_is_uniform_over_every_quote(db: Database) -> None:
    ids = [save(db, f"q{i}") for i in range(4)]
    picked = pick_random_quote(db, choose=lambda seen: seen[-1])
    assert picked is not None and picked.id == ids[-1]
    seen: list[Any] = []
    pick_random_quote(db, choose=lambda options: (seen.append(list(options)), options[0])[1])
    assert seen == [ids]
    assert pick_random_quote(Database(":memory:")) is None


async def remove(cog: Quotes, number: int, user_id: int, roles: tuple[int, ...] = ()) -> FakeInteraction:
    inter = interaction(cog.bot, user_id, roles=roles)
    await cog.remove_quote.callback(cog, inter, number)  # type: ignore[arg-type]
    return inter


@pytest.mark.parametrize(
    ("user_id", "roles"), [(ADDER, ()), (DONSELF, ()), (STRANGER, (ADMIN_ROLE,))]
)
async def test_remove_allowed(cog: Quotes, db: Database, user_id: int, roles: tuple[int, ...]) -> None:
    number = save(db)
    inter = await remove(cog, number, user_id, roles)
    assert reply(inter) == (f"Quote #{number} removed.", True)
    assert db.get_quote(number) is None


async def test_remove_refused_for_others(cog: Quotes, db: Database) -> None:
    number = save(db)
    inter = await remove(cog, number, STRANGER, roles=(ADMIN_ROLE + 1,))
    assert reply(inter) == (NOT_ALLOWED, True)
    assert NOT_ALLOWED == "You can only remove quotes you added or that are about you."
    assert db.get_quote(number) is not None


async def test_admin_cannot_remove_while_the_role_is_unknown(cog: Quotes, db: Database) -> None:
    number = save(db)
    db._conn.execute("DELETE FROM settings WHERE key = ?", (ADMIN_ROLE_KEY,))
    inter = await remove(cog, number, STRANGER, roles=(ADMIN_ROLE,))
    assert reply(inter) == (NOT_ALLOWED, True)


@pytest.mark.parametrize("number", [99, 0, -1])
async def test_remove_unknown_number(cog: Quotes, number: int) -> None:
    inter = await remove(cog, number, ADDER)
    assert reply(inter) == (f"There's no quote #{number}.", True)


async def test_unknown_number_is_reported_even_to_someone_not_allowed(cog: Quotes) -> None:
    inter = await remove(cog, 5, STRANGER)
    assert reply(inter) == ("There's no quote #5.", True)


async def test_numbers_are_not_reused_after_a_removal(cog: Quotes, db: Database) -> None:
    first, second = save(db), save(db)
    await remove(cog, second, ADDER)
    third = save(db)
    assert (first, second, third) == (1, 2, 3)
    inter = await add(cog, "again")
    assert reply(inter)[0].startswith("Quote #4 ")  # type: ignore[union-attr]


async def test_removing_a_quote_does_not_stop_the_month_row_naming_it(cog: Quotes, db: Database) -> None:
    number = save(db)
    assert db.claim_quote_month("2026-05", number, 1)
    await remove(cog, number, ADDER)
    assert db.list_quote_months() == {"2026-05": number}


# The slot


@pytest.mark.parametrize(
    ("year", "month", "day"),
    [(2026, 1, 31), (2026, 4, 30), (2026, 2, 28), (2028, 2, 29), (2026, 12, 31), (2100, 2, 28)],
)
def test_the_slot_is_the_last_day_at_8pm_pacific(year: int, month: int, day: int) -> None:
    slot = month_slot(year, month)
    assert (slot.year, slot.month, slot.day, slot.hour, slot.minute) == (year, month, day, 20, 0)
    assert slot.tzinfo is PACIFIC


def test_the_slot_follows_both_dst_transitions() -> None:
    # March ends in daylight time (UTC-7), November in standard time (UTC-8).
    march = month_slot(2026, 3)
    assert march.utcoffset() == timedelta(hours=-7)
    assert datetime.fromtimestamp(march.timestamp(), timezone.utc) == datetime(2026, 4, 1, 3, tzinfo=timezone.utc)
    november = month_slot(2026, 11)
    assert november.utcoffset() == timedelta(hours=-8)
    assert datetime.fromtimestamp(november.timestamp(), timezone.utc) == datetime(2026, 12, 1, 4, tzinfo=timezone.utc)


# The monthly post


class Channel(discord.TextChannel):
    def __init__(self) -> None:  # noqa: D107 - test fake
        self.id = CHANNEL_ID
        self.posts: list[tuple[str, float]] = []
        self.error: Exception | None = None
        self.clock: Clock | None = None

    async def send(self, content: str | None = None, **_: Any) -> None:  # type: ignore[override]
        if self.error is not None:
            raise self.error
        assert content is not None and self.clock is not None
        self.posts.append((content, self.clock()))


class Bot:
    def __init__(self, db: Database, channel: Channel, guild: FakeGuild | None = None) -> None:
        self.db = db
        self.channel = channel
        self.guild = guild or FakeGuild()
        self.config = SimpleNamespace(guild_id=1)

    def get_channel(self, channel_id: int) -> Channel | None:
        return self.channel if channel_id == CHANNEL_ID else None

    def get_guild(self, guild_id: int) -> FakeGuild:
        return self.guild


class Harness:
    def __init__(self, db: Database, start: float) -> None:
        self.db = db
        self.clock = Clock(start)
        self.channel = Channel()
        self.channel.clock = self.clock
        self.bot = Bot(db, self.channel)

    async def run(self, until: float) -> None:
        """Run a fresh service, as after a restart, until virtual time reaches `until`."""
        service = QuoteService(self.bot, clock=self.clock, sleep=self.clock.sleep)
        await service.start()
        await self.spin(until)
        await service.close()
        # A dead loop leaves virtual time where it was, which would otherwise pass.
        assert self.clock.t >= until, "virtual time never reached `until`: the loop is dead"

    async def spin(self, until: float) -> None:
        """Yield to the loop until virtual time reaches `until` (or give up)."""
        for _ in range(20000):
            if self.clock.t >= until:
                break
            await asyncio.sleep(0)

    @property
    def texts(self) -> list[str]:
        return [text for text, _ in self.channel.posts]


def slot_ts(year: int, month: int) -> float:
    return month_slot(year, month).timestamp()


async def test_posts_at_the_slot_with_the_wording(db: Database) -> None:
    save(db, at=ts(2026, 3, 3))
    h = Harness(db, ts(2026, 12, 1))
    h.bot.guild = FakeGuild(FakeMember(DONSELF, "Don"))
    await h.run(slot_ts(2026, 12) + 3600)
    assert h.texts == ['Quote of the month: "What a Save" - Don, 2026']
    assert h.channel.posts[0][1] == slot_ts(2026, 12)
    assert db.list_quote_months() == {"2026-12": 1}


async def test_posts_once_per_month_and_keeps_going(db: Database) -> None:
    save(db)
    h = Harness(db, ts(2026, 11, 1))
    await h.run(slot_ts(2027, 2) + 60)
    times = [t for _, t in h.channel.posts]
    assert times == [slot_ts(2026, 11), slot_ts(2026, 12), slot_ts(2027, 1), slot_ts(2027, 2)]
    assert sorted(db.list_quote_months()) == ["2026-11", "2026-12", "2027-01", "2027-02"]


async def test_the_sleep_across_a_dst_change_uses_real_elapsed_time(db: Database) -> None:
    save(db)
    # 1 March is in standard time and the slot on 31 March in daylight time.
    h = Harness(db, ts(2026, 3, 1, 0, 0))
    await h.run(slot_ts(2026, 3) + 60)
    assert [t for _, t in h.channel.posts] == [slot_ts(2026, 3)]


async def test_a_won_quote_can_win_again(db: Database) -> None:
    only = save(db)
    h = Harness(db, ts(2026, 10, 1))
    await h.run(slot_ts(2026, 11) + 60)
    assert db.list_quote_months() == {"2026-10": only, "2026-11": only}
    assert len(h.texts) == 2


async def test_exactly_once_per_month_across_a_restart(db: Database) -> None:
    save(db)
    h = Harness(db, ts(2026, 12, 1))
    await h.run(slot_ts(2026, 12) + 60)
    assert len(h.texts) == 1
    # Restarted later the same evening: the month already has its row.
    h.clock.t = slot_ts(2026, 12) + 1800
    await h.run(slot_ts(2026, 12) + 7200)
    assert len(h.texts) == 1


async def test_catch_up_on_the_same_day(db: Database) -> None:
    save(db)
    start = ts(2026, 12, 31, 22, 30)
    h = Harness(db, start)
    await h.run(start + 60)
    assert [t for _, t in h.channel.posts] == [start]
    assert list(db.list_quote_months()) == ["2026-12"]


async def test_no_catch_up_the_next_day(db: Database) -> None:
    save(db)
    h = Harness(db, ts(2027, 1, 1, 0, 5))
    await h.run(slot_ts(2027, 1) - 3600)
    assert h.texts == []
    assert db.list_quote_months() == {}
    # The skipped month is not made up, but January's own slot still posts.
    await h.run(slot_ts(2027, 1) + 60)
    assert [t for _, t in h.channel.posts] == [slot_ts(2027, 1)]


async def test_no_catch_up_two_days_late_in_a_short_month(db: Database) -> None:
    save(db)
    h = Harness(db, ts(2026, 4, 30, 19, 59) + 3 * 24 * 3600)
    await h.run(h.clock.t + 3600)
    assert h.texts == []


async def test_nothing_is_posted_or_recorded_without_quotes(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    h = Harness(db, ts(2026, 12, 1))
    with caplog.at_level(logging.WARNING):
        await h.run(slot_ts(2026, 12) + 60)
    assert h.texts == []
    assert db.list_quote_months() == {"2026-12": None}
    assert [r for r in caplog.records if r.levelno >= logging.ERROR] == []


async def test_an_empty_month_is_recorded_so_a_late_restart_does_not_post(db: Database) -> None:
    h = Harness(db, ts(2026, 12, 31, 19, 0))
    await h.run(slot_ts(2026, 12) + 60)
    assert db.list_quote_months() == {"2026-12": None}
    # A quote added after the slot, then a restart the same evening.
    save(db)
    h.clock.t = slot_ts(2026, 12) + 1800
    await h.run(slot_ts(2026, 12) + 7200)
    assert h.texts == [] and db.list_quote_months() == {"2026-12": None}


async def test_a_quote_added_after_an_empty_slot_is_picked_next_month(db: Database) -> None:
    h = Harness(db, ts(2026, 11, 1))
    await h.run(slot_ts(2026, 11) + 60)
    assert h.texts == []
    save(db)
    h.clock.t = ts(2026, 12, 1)
    await h.run(slot_ts(2026, 12) + 60)
    assert len(h.texts) == 1 and sorted(db.list_quote_months()) == ["2026-11", "2026-12"]


async def test_the_month_is_recorded_before_the_post(db: Database) -> None:
    save(db)
    h = Harness(db, ts(2026, 12, 1))
    seen: list[dict[str, int | None]] = []
    original = h.channel.send

    async def spy(content: str | None = None, **kw: Any) -> None:
        seen.append(db.list_quote_months())
        await original(content, **kw)

    h.channel.send = spy  # type: ignore[method-assign]
    await h.run(slot_ts(2026, 12) + 60)
    assert seen == [{"2026-12": 1}]


async def test_a_failed_send_loses_the_post_but_never_duplicates_or_stops_the_loop(
    db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    save(db)
    h = Harness(db, ts(2026, 11, 1))
    h.channel.error = forbidden()
    with caplog.at_level(logging.ERROR):
        await h.run(slot_ts(2026, 11) + 3600)
    assert h.texts == [] and list(db.list_quote_months()) == ["2026-11"]
    assert caplog.records
    # A restart the same evening does not retry the recorded month.
    h.channel.error = None
    h.clock.t = slot_ts(2026, 11) + 1800
    await h.run(slot_ts(2026, 11) + 7200)
    assert h.texts == []
    # The loop carries on: the next month posts normally.
    await h.run(slot_ts(2026, 12) + 60)
    assert len(h.texts) == 1


async def test_an_unexpected_error_in_a_month_does_not_stop_the_loop(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    save(db)
    h = Harness(db, ts(2026, 11, 1))
    calls: list[str] = []
    real = db.claim_quote_month

    def flaky(month: str, quote_id: int, posted_at: int) -> bool:
        calls.append(month)
        if month == "2026-11":
            raise RuntimeError("boom")
        return real(month, quote_id, posted_at)

    monkeypatch.setattr(db, "claim_quote_month", flaky)
    with caplog.at_level(logging.ERROR):
        await h.run(slot_ts(2026, 12) + 60)
    assert calls == ["2026-11", "2026-12"]
    assert len(h.texts) == 1


async def test_nothing_is_posted_or_recorded_when_panda_is_unknown(db: Database) -> None:
    save(db)
    db._conn.execute("DELETE FROM settings WHERE key = ?", (COMMANDS_CHANNEL_KEY,))
    h = Harness(db, ts(2026, 12, 1))
    await h.run(slot_ts(2026, 12) + 60)
    assert h.texts == [] and db.list_quote_months() == {}


async def test_a_dead_loop_is_logged_at_error(
    db: Database, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def dead(self: QuoteService) -> None:
        raise RuntimeError("loop died")

    monkeypatch.setattr(QuoteService, "_loop", dead)
    h = Harness(db, ts(2026, 12, 1))
    service = QuoteService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    with caplog.at_level(logging.ERROR):
        await service.start()
        for _ in range(3):
            await asyncio.sleep(0)
    assert any(r.levelno == logging.ERROR and "monthly loop died" in r.message for r in caplog.records)
    await service.close()


async def test_a_cancelled_loop_is_not_logged_as_dead(db: Database, caplog: pytest.LogCaptureFixture) -> None:
    h = Harness(db, ts(2026, 12, 1))
    service = QuoteService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    with caplog.at_level(logging.ERROR):
        await service.start()
        await asyncio.sleep(0)
        await service.close()
    assert caplog.records == []


async def test_the_harness_notices_a_dead_loop(db: Database, monkeypatch: pytest.MonkeyPatch) -> None:
    async def dead(self: QuoteService) -> None:
        raise RuntimeError("loop died")

    monkeypatch.setattr(QuoteService, "_loop", dead)
    h = Harness(db, ts(2026, 12, 1))
    with pytest.raises(AssertionError, match="loop is dead"):
        await h.run(slot_ts(2026, 12) + 60)


async def test_a_clock_that_jumps_back_after_a_post_does_not_post_again(db: Database) -> None:
    save(db)
    h = Harness(db, ts(2026, 12, 1))
    service = QuoteService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    await service.start()
    await h.spin(slot_ts(2026, 12) + 60)
    assert len(h.texts) == 1
    # Even with the month's row gone, the running loop remembers it handled December.
    db._conn.execute("DELETE FROM quote_months")
    h.clock.t = slot_ts(2026, 12) - 7200
    await h.spin(slot_ts(2026, 12) + 7200)
    await service.close()
    assert len(h.texts) == 1


async def test_a_clock_that_jumps_forward_past_the_slot_posts_on_the_next_wake(db: Database) -> None:
    save(db)
    h = Harness(db, ts(2026, 12, 1))
    service = QuoteService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    await service.start()
    await asyncio.sleep(0)
    assert h.texts == []
    # A Pi syncing its clock after boot: it was weeks early and is suddenly late evening.
    h.clock.t = slot_ts(2026, 12) + 600
    jumped_to = h.clock.t
    await h.spin(jumped_to + MAX_SLEEP_S + 60)
    await service.close()
    assert h.texts and h.channel.posts[0][1] <= jumped_to + MAX_SLEEP_S
    assert len(h.texts) == 1
    # No sleep is long enough to outlast a jump of the real clock.
    assert max(h.clock.slept) <= MAX_SLEEP_S


async def test_close_stops_the_loop(db: Database) -> None:
    h = Harness(db, ts(2026, 12, 1))
    service = QuoteService(h.bot, clock=h.clock, sleep=h.clock.sleep)
    await service.start()
    await asyncio.sleep(0)
    await service.close()
    t = h.clock.t
    for _ in range(5):
        await asyncio.sleep(0)
    assert h.clock.t == t
