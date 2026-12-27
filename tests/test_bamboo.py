"""bamboo.py: earning, the balance API, rank roles, announcements and the rename."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import discord
import pytest

from panda import db as db_module
from panda.activity import PACIFIC
from panda.bamboo import (
    BLOCKED_FOR_S,
    ROLE_REASON,
    TIERS,
    BambooService,
    next_tier,
    tier_index,
    tier_up_text,
)
from panda.checks import COMMANDS_CHANNEL_KEY
from panda.commands.bamboo import NOBODY, Bamboo
from panda.db import MIGRATIONS, Database
from tests.interaction_fakes import FakeBot, FakeInteraction, FakeUser, forbidden
from tests.valorant_fakes import Clock

GUILD_ID = 1
PANDA_CHANNEL = 700
PANDA_ROLE = 50


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    database.set_setting(COMMANDS_CHANNEL_KEY, str(PANDA_CHANNEL))
    yield database
    database.close()


def pacific(year: int, month: int, day: int, hour: int = 12, minute: int = 0) -> float:
    return datetime(year, month, day, hour, minute, tzinfo=PACIFIC).timestamp()


class FakeRole:
    def __init__(
        self,
        role_id: int,
        name: str,
        position: int = 0,
        *,
        permissions: int = 0,
        managed: bool = False,
    ) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.permissions = discord.Permissions(permissions)
        self.managed = managed
        self.edits: list[tuple[str, str | None]] = []
        self.edit_error: Exception | None = None

    async def edit(self, *, name: str, reason: str | None = None) -> None:
        if self.edit_error is not None:
            raise self.edit_error
        self.edits.append((name, reason))
        self.name = name


class FakeVoice:
    def __init__(self, self_deaf: bool = False, deaf: bool = False) -> None:
        self.self_deaf = self_deaf
        self.deaf = deaf


class FakeMember:
    def __init__(
        self,
        user_id: int,
        name: str = "Name",
        *,
        bot: bool = False,
        voice: FakeVoice | None = None,
        roles: list[FakeRole] | None = None,
    ) -> None:
        self.id = user_id
        self.display_name = name
        self.bot = bot
        self.voice = voice if voice is not None else FakeVoice()
        self.roles: list[FakeRole] = roles if roles is not None else []
        self.calls: list[tuple[str, list[int], str | None]] = []
        self.error: Exception | None = None

    @property
    def mention(self) -> str:
        return f"<@{self.id}>"

    async def add_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(("add", [r.id for r in roles], reason))
        self.roles.extend(roles)

    async def remove_roles(self, *roles: FakeRole, reason: str | None = None) -> None:
        if self.error is not None:
            raise self.error
        self.calls.append(("remove", [r.id for r in roles], reason))
        self.roles = [r for r in self.roles if r not in roles]


class FakeChannel:
    def __init__(self, channel_id: int, *members: FakeMember) -> None:
        self.id = channel_id
        self.type = discord.ChannelType.voice
        self.members = list(members)
        self.sent: list[str] = []
        self.fail = False

    async def send(self, content: str, **kwargs: Any) -> None:
        assert not kwargs
        if self.fail:
            raise forbidden()
        self.sent.append(content)


class FakeGuild:
    def __init__(self) -> None:
        self.id = GUILD_ID
        self.unavailable = False
        self.panda = FakeRole(PANDA_ROLE, "panda-bot", 3)
        self.roles: list[FakeRole] = [
            FakeRole(GUILD_ID, "@everyone", 0),
            FakeRole(20, "Gamer", 1),
            FakeRole(21, "Mod", 2),
            self.panda,
        ]
        self.me = SimpleNamespace(top_role=self.panda)
        self.members: list[FakeMember] = []
        self.voice_channels: list[FakeChannel] = []
        self.afk_channel: FakeChannel | None = None
        self.text = FakeChannel(PANDA_CHANNEL)
        self.created: list[dict[str, Any]] = []
        self.moves: list[dict[int, int]] = []
        self.create_error: Exception | None = None
        self.move_error: Exception | None = None
        self.fetches = 0
        self._next_id = 900

    def get_member(self, user_id: int) -> FakeMember | None:
        return next((m for m in self.members if m.id == user_id), None)

    def get_channel(self, channel_id: int) -> FakeChannel | None:
        return self.text if channel_id == PANDA_CHANNEL else None

    async def create_role(self, **kwargs: Any) -> FakeRole:
        if self.create_error is not None:
            raise self.create_error
        self.created.append(kwargs)
        # Discord puts a new role at the bottom and pushes the others up.
        for role in self.roles[1:]:
            role.position += 1
        self._next_id += 1
        role = FakeRole(self._next_id, kwargs["name"], 1)
        self.roles.append(role)
        return role

    async def fetch_roles(self) -> list[FakeRole]:
        self.fetches += 1
        return list(self.roles)

    async def edit_role_positions(self, positions: dict[Any, int], *, reason: str | None = None) -> None:
        if self.move_error is not None:
            raise self.move_error
        assert reason == ROLE_REASON
        self.moves.append({obj.id: pos for obj, pos in positions.items()})
        for role in self.roles:
            for obj, pos in positions.items():
                if obj.id == role.id:
                    role.position = pos

    def tier_roles(self) -> list[FakeRole]:
        return [r for r in self.roles if r.name in {t.name for t in TIERS}]

    def role(self, name: str) -> FakeRole:
        return next(r for r in self.roles if r.name == name)

    def role_by_id(self, role_id: int) -> FakeRole:
        return next(r for r in self.roles if r.id == role_id)

    def order(self) -> list[str]:
        """Names bottom to top, ranked the way discord.py ranks roles."""
        return [r.name for r in sorted(self.roles, key=lambda r: (r.position, -r.id))]


class FakeClientBot:
    def __init__(self, db: Database, guild: FakeGuild, background_jobs: bool = True) -> None:
        self.db = db
        self.guild = guild
        self.config = SimpleNamespace(guild_id=GUILD_ID, background_jobs=background_jobs)
        self.ws = SimpleNamespace(open=True)

    def get_guild(self, guild_id: int) -> FakeGuild | None:
        return self.guild if guild_id == GUILD_ID else None


@pytest.fixture
def guild() -> FakeGuild:
    return FakeGuild()


@pytest.fixture
def clock() -> Clock:
    return Clock(pacific(2026, 12, 24))


@pytest.fixture
def service(db: Database, guild: FakeGuild, clock: Clock) -> BambooService:
    return BambooService(FakeClientBot(db, guild), clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]


def voice_room(guild: FakeGuild, room_id: int, *members: FakeMember) -> FakeChannel:
    channel = FakeChannel(room_id, *members)
    guild.members.extend(m for m in members if m not in guild.members)
    guild.voice_channels.append(channel)
    return channel


def message(user: FakeMember | None, guild: FakeGuild | None, **extra: Any) -> Any:
    return SimpleNamespace(
        author=user, guild=guild, type=extra.pop("type", discord.MessageType.default), **extra
    )


def give(db: Database, user_id: int, amount: int) -> None:
    db.bamboo_add(user_id, amount, "test", 0)


def totals(db: Database, *user_ids: int) -> list[int]:
    return [db.bamboo_balance(i) for i in user_ids]


# Migration and database


def seed_old_database(path: Path, monkeypatch: pytest.MonkeyPatch) -> Database:
    """A database from just before bamboo, which the test then upgrades by reopening."""
    bamboo = next(i for i, m in enumerate(MIGRATIONS) if "CREATE TABLE bamboo_balances" in m)
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:bamboo])
    old = Database(path)
    monkeypatch.undo()
    return old


def test_the_migration_seeds_balances_times_ten_with_one_ledger_row_each(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    old = seed_old_database(path, monkeypatch)
    before = old.schema_version
    old.set_setting("keep", "me")
    old.add_voice_seconds([7], "2026-12-01", 150)
    old.add_voice_seconds([7], "2026-12-02", 30)
    old.count_message(7, "2026-12-02", 1000, 60)
    old.add_voice_seconds([8], "2026-12-02", 59)
    old.count_message(9, "2026-12-02", 1000, 60)
    old.close()

    upgraded = Database(path)
    assert upgraded.schema_version == len(MIGRATIONS) > before
    assert upgraded.get_setting("keep") == "me"
    # 7: (150 + 30) // 60 = 3 minutes and 1 message, so 4, times ten. 8: under a minute.
    assert upgraded.all_bamboo_balances() == [(7, 40), (9, 10)]
    rows = upgraded._conn.execute(
        "SELECT user_id, delta, reason FROM bamboo_ledger ORDER BY user_id"
    ).fetchall()
    assert [(r["user_id"], r["delta"], r["reason"]) for r in rows] == [
        (7, 40, "switch-over"), (9, 10, "switch-over"),
    ]
    assert upgraded.activity_totals(7) == (180, 1)
    upgraded.close()


def test_the_migration_on_a_database_with_no_activity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    seed_old_database(path, monkeypatch).close()
    upgraded = Database(path)
    assert upgraded.all_bamboo_balances() == []
    assert upgraded._conn.execute("SELECT COUNT(*) FROM bamboo_ledger").fetchone()[0] == 0
    upgraded.close()


def test_the_migration_moves_the_grinder_setting_to_hustler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    old = seed_old_database(path, monkeypatch)
    old.set_setting("tier_role_id:Grinder", "301")
    old.close()
    upgraded = Database(path)
    assert upgraded.get_setting("tier_role_id:Hustler") == "301"
    assert upgraded.get_setting("tier_role_id:Grinder") is None
    upgraded.close()


def test_the_migration_keeps_an_existing_hustler_setting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    old = seed_old_database(path, monkeypatch)
    old.set_setting("tier_role_id:Grinder", "301")
    old.set_setting("tier_role_id:Hustler", "302")
    old.close()
    upgraded = Database(path)
    assert upgraded.get_setting("tier_role_id:Hustler") == "302"
    upgraded.close()


def test_a_balance_can_never_be_stored_below_zero(db: Database) -> None:
    import sqlite3

    with pytest.raises(sqlite3.IntegrityError):
        db._conn.execute("INSERT INTO bamboo_balances (user_id, balance) VALUES (1, -1)")


def test_activity_daily_is_still_written_for_the_recap(db: Database) -> None:
    db.add_voice_seconds([1], "2026-12-01", 150)
    db.add_voice_seconds([1], "2026-12-02", 30)
    db.count_message(1, "2026-12-02", 1000, 60)
    assert db.activity_totals(1) == (180, 1)


def test_a_message_counts_at_most_once_a_minute(db: Database) -> None:
    assert db.count_message(1, "d", 1000, 60) is True
    assert db.count_message(1, "d", 1059, 60) is False
    assert db.count_message(1, "d", 1060, 60) is True
    assert db.activity_totals(1) == (0, 2)


def test_the_leaderboard_is_by_balance_then_lower_id(db: Database) -> None:
    give(db, 9, 50)
    give(db, 3, 50)
    give(db, 4, 90)
    give(db, 8, 1)
    db.bamboo_add(8, -1, "test", 0)
    assert db.all_bamboo_balances() == [(4, 90), (3, 50), (9, 50)]


def test_add_and_spend_change_the_balance_and_write_the_ledger(db: Database) -> None:
    assert db.bamboo_add(1, 100, "win", 5) == 100
    assert db.bamboo_spend(1, 30, "bet", 6) is True
    assert db.bamboo_add(1, -20, "fine", 7) == 50
    rows = db._conn.execute("SELECT user_id, delta, reason, at FROM bamboo_ledger ORDER BY id")
    assert [tuple(r) for r in rows] == [
        (1, 100, "win", 5), (1, -30, "bet", 6), (1, -20, "fine", 7),
    ]


def test_taking_more_than_there_is_changes_nothing(db: Database) -> None:
    give(db, 1, 50)
    assert db.bamboo_spend(1, 51, "bet", 0) is False
    assert db.bamboo_add(1, -51, "fine", 0) is None
    assert db.bamboo_spend(2, 1, "bet", 0) is False
    assert db.bamboo_balance(1) == 50
    assert db._conn.execute("SELECT COUNT(*) FROM bamboo_ledger").fetchone()[0] == 1
    assert db.bamboo_spend(1, 50, "bet", 0) is True
    assert db.bamboo_balance(1) == 0


def test_a_negative_spend_is_a_mistake(db: Database) -> None:
    with pytest.raises(ValueError):
        db.bamboo_spend(1, -5, "oops", 0)


def test_the_daily_bonus_is_claimed_once_per_day(db: Database) -> None:
    assert db.bamboo_claim_daily(1, "2026-12-24", 250, 0) is True
    assert db.bamboo_claim_daily(1, "2026-12-24", 250, 1) is False
    assert db.bamboo_claim_daily(1, "2026-12-25", 250, 2) is True
    assert db.bamboo_claim_daily(2, "2026-12-24", 250, 3) is True
    assert db.bamboo_balances([1, 2]) == {1: 500, 2: 250}
    assert db._conn.execute(
        "SELECT COUNT(*) FROM bamboo_ledger WHERE reason = 'daily'"
    ).fetchone()[0] == 3


# The balance API


async def test_the_api_adds_spends_and_records_the_ledger(
    service: BambooService, db: Database
) -> None:
    assert service.balance(1) == 0
    assert await service.add(1, 100, "win") == 100
    assert await service.spend(1, 40, "bet") is True
    assert await service.spend(1, 61, "bet") is False
    assert await service.add(1, -61, "fine") is None
    assert service.balance(1) == 60
    rows = db._conn.execute("SELECT delta, reason FROM bamboo_ledger ORDER BY id").fetchall()
    assert [(r["delta"], r["reason"]) for r in rows] == [(100, "win"), (-40, "bet")]


async def test_two_spends_at_once_cannot_overdraw(service: BambooService, db: Database) -> None:
    give(db, 1, 100)
    results = await asyncio.gather(
        service.spend(1, 80, "bet"), service.spend(1, 80, "bet"), service.spend(1, 80, "bet")
    )
    assert sorted(results) == [False, False, True]
    assert service.balance(1) == 20
    rows = db._conn.execute(
        "SELECT delta FROM bamboo_ledger WHERE reason = 'bet'"
    ).fetchall()
    assert [r["delta"] for r in rows] == [-80]


async def test_a_spend_that_drops_a_rank_removes_the_role_quietly(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    ann = FakeMember(1, roles=[guild.role("Veteran")])
    guild.members.append(ann)
    give(db, 1, 70_000)
    assert await service.spend(1, 60_000, "bet") is True
    await service.wait_idle()
    assert [r.name for r in ann.roles] == ["Regular"]
    assert guild.text.sent == []


async def test_going_below_rookie_removes_every_rank_role(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    ann = FakeMember(1, roles=[guild.role("Gamer"), guild.role("Rookie")])
    guild.members.append(ann)
    give(db, 1, 1_600)
    await service.add(1, -200, "fine")
    await service.wait_idle()
    assert [r.name for r in ann.roles] == ["Gamer"]
    assert guild.text.sent == []


async def test_a_grant_that_raises_a_rank_announces_it(
    service: BambooService, guild: FakeGuild
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await service.add(1, 145_000, "grant")
    await service.wait_idle()
    assert [r.name for r in ann.roles] == ["Elite"]
    assert guild.text.sent == ["<@1> is now an **Elite**."]


async def test_the_api_works_but_changes_no_roles_with_background_jobs_off(
    db: Database, guild: FakeGuild, clock: Clock
) -> None:
    off = BambooService(FakeClientBot(db, guild, background_jobs=False), clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]
    ann = FakeMember(1)
    guild.members.append(ann)
    assert await off.add(1, 5_000, "grant") == 5_000
    assert guild.created == [] and ann.roles == [] and guild.text.sent == []


# Earning: the daily bonus and voice joins


def voice_event(
    guild: FakeGuild, member: FakeMember, before: FakeChannel | None, after: FakeChannel | None
) -> tuple[Any, Any, Any]:
    who = SimpleNamespace(id=member.id, bot=member.bot, guild=guild)
    return who, SimpleNamespace(channel=before), SimpleNamespace(channel=after)


async def test_joining_voice_gives_the_daily_bonus_once_a_pacific_day(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    ann = FakeMember(1)
    room = voice_room(guild, 1)
    await service.on_voice_state_update(*voice_event(guild, ann, None, room))  # type: ignore[arg-type]
    assert db.bamboo_balance(1) == 250
    await service.on_voice_state_update(*voice_event(guild, ann, None, room))  # type: ignore[arg-type]
    assert db.bamboo_balance(1) == 250
    clock.t = pacific(2026, 12, 24, 23, 59)
    clock.t += 120
    await service.on_voice_state_update(*voice_event(guild, ann, None, room))  # type: ignore[arg-type]
    assert db.bamboo_balance(1) == 500


async def test_a_message_and_a_join_on_one_day_share_one_bonus(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await service.on_message(message(ann, guild))
    await service.on_voice_state_update(*voice_event(guild, ann, None, voice_room(guild, 1)))  # type: ignore[arg-type]
    assert db.bamboo_balance(1) == 255


async def test_only_joining_a_voice_room_gives_the_bonus(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    ann = FakeMember(1)
    room, other = voice_room(guild, 1), voice_room(guild, 2)
    guild.afk_channel = afk = voice_room(guild, 3)
    # Leaving, moving between rooms and joining the AFK channel earn nothing.
    await service.on_voice_state_update(*voice_event(guild, ann, room, None))  # type: ignore[arg-type]
    await service.on_voice_state_update(*voice_event(guild, ann, room, other))  # type: ignore[arg-type]
    await service.on_voice_state_update(*voice_event(guild, ann, None, afk))  # type: ignore[arg-type]
    assert db.bamboo_balance(1) == 0
    # Coming back from the AFK channel is a join.
    await service.on_voice_state_update(*voice_event(guild, ann, afk, room))  # type: ignore[arg-type]
    assert db.bamboo_balance(1) == 250


async def test_bots_and_other_servers_and_background_off_get_no_bonus(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    room = voice_room(guild, 1)
    robot = FakeMember(1, bot=True)
    await service.on_voice_state_update(*voice_event(guild, robot, None, room))  # type: ignore[arg-type]
    elsewhere = voice_event(guild, FakeMember(2), None, room)
    elsewhere[0].guild = SimpleNamespace(id=999, afk_channel=None)
    await service.on_voice_state_update(*elsewhere)  # type: ignore[arg-type]
    off = BambooService(FakeClientBot(db, guild, background_jobs=False), clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]
    await off.on_voice_state_update(*voice_event(guild, FakeMember(3), None, room))  # type: ignore[arg-type]
    assert db.all_bamboo_balances() == []


async def test_the_bonus_can_raise_a_rank(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1_250)
    await service.on_voice_state_update(*voice_event(guild, ann, None, voice_room(guild, 1)))  # type: ignore[arg-type]
    assert [r.name for r in ann.roles] == ["Rookie"]
    assert guild.text.sent == ["<@1> is now a **Rookie**."]


async def test_a_bots_message_earns_no_bonus(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    robot = FakeMember(1, bot=True)
    await service.on_message(message(robot, guild))
    assert db.bamboo_balances([1]) == {1: 0}
    assert db._conn.execute("SELECT COUNT(*) FROM bamboo_daily").fetchone()[0] == 0


async def test_voice_minutes_are_ten_each_and_logged(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    voice_room(guild, 1, FakeMember(1), FakeMember(2))
    await service.tick()
    await service.tick()
    assert totals(db, 1, 2) == [270, 270]
    rows = db._conn.execute("SELECT delta, reason FROM bamboo_ledger WHERE user_id = 1").fetchall()
    assert [(r["delta"], r["reason"]) for r in rows] == [
        (250, "daily"), (10, "voice"), (10, "voice")
    ]
    assert db.activity_totals(1) == (120, 0)


# The Hustler rename


async def test_a_grinder_role_stored_by_id_is_renamed_in_place(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.panda.position = 5
    grinder = FakeRole(301, "Grinder", 2)
    guild.roles.append(grinder)
    db.set_setting("tier_role_id:Hustler", "301")
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert grinder.name == "Hustler" and grinder.edits == [("Hustler", ROLE_REASON)]
    assert "Hustler" not in [c["name"] for c in guild.created]
    assert [r.name for r in guild.roles].count("Hustler") == 1
    assert [r.name for r in guild.roles].count("Grinder") == 0
    assert db.get_setting("tier_role_id:Hustler") == "301"


async def test_a_grinder_role_found_by_its_old_name_is_renamed_not_duplicated(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.panda.position = 5
    grinder = FakeRole(301, "grinder", 2)
    guild.roles.append(grinder)
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert grinder.name == "Hustler"
    assert len(guild.created) == 7
    assert db.get_setting("tier_role_id:Hustler") == "301"


@pytest.mark.parametrize("kind", ["permissions", "managed", "above"])
async def test_an_unsafe_grinder_role_is_never_touched(
    service: BambooService, guild: FakeGuild, db: Database, kind: str
) -> None:
    guild.panda.position = 5
    unsafe = FakeRole(
        301, "Grinder", 6 if kind == "above" else 2,
        permissions=8 if kind == "permissions" else 0, managed=kind == "managed",
    )
    guild.roles.append(unsafe)
    db.set_setting("tier_role_id:Hustler", "301")
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert unsafe.edits == [] and unsafe.name == "Grinder"


async def test_an_unsafe_grinder_role_not_stored_is_left_and_a_hustler_is_made(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.panda.position = 5
    unsafe = FakeRole(301, "Grinder", 2, permissions=8)
    guild.roles.append(unsafe)
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert unsafe.edits == []
    assert "Hustler" in [c["name"] for c in guild.created]
    assert db.get_setting("tier_role_id:Hustler") != "301"


async def test_an_already_renamed_role_is_a_no_op(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    hustler = guild.role("Hustler")
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert hustler.edits == []
    assert len(guild.created) == 8


async def test_no_rename_when_the_new_name_is_already_taken(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.panda.position = 5
    grinder = FakeRole(301, "Grinder", 2)
    taken = FakeRole(302, "Hustler", 3, permissions=8)
    guild.roles += [grinder, taken]
    db.set_setting("tier_role_id:Hustler", "301")
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert grinder.edits == [] and grinder.name == "Grinder"


async def test_a_refused_rename_pauses_role_changes_and_is_logged(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    guild.panda.position = 5
    grinder = FakeRole(301, "Grinder", 2)
    grinder.edit_error = forbidden()
    guild.roles.append(grinder)
    db.set_setting("tier_role_id:Hustler", "301")
    with caplog.at_level(logging.ERROR):
        await service.reconcile(guild)  # type: ignore[arg-type]
    assert "could not rename the Grinder role" in caplog.text
    assert service._blocked_until == clock() + BLOCKED_FOR_S

# Tiers


@pytest.mark.parametrize(
    ("balance", "index"),
    [
        (0, None), (1499, None), (1500, 0), (9999, 0), (10_000, 1), (34_999, 1), (35_000, 2),
        (64_999, 2), (65_000, 3), (144_999, 3), (145_000, 4), (214_999, 4), (215_000, 5),
        (289_999, 5), (290_000, 6), (579_999, 6), (580_000, 7), (10**9, 7),
    ],
)
def test_rank_brackets_at_the_boundaries(balance: int, index: int | None) -> None:
    assert tier_index(balance) == index


def test_the_table_is_as_agreed() -> None:
    assert [(t.name, t.bamboo, f"#{t.colour:06X}") for t in TIERS] == [
        ("Rookie", 1500, "#95A5A6"), ("Regular", 10000, "#3498DB"), ("Hustler", 35000, "#1ABC9C"),
        ("Veteran", 65000, "#9B59B6"), ("Elite", 145000, "#E91E63"), ("Legend", 215000, "#F39C12"),
        ("Mythic", 290000, "#E74C3C"), ("Immortal", 580000, "#FFD700"),
    ]


def test_the_next_tier() -> None:
    assert next_tier(0) == TIERS[0]
    assert next_tier(1499) == TIERS[0]
    assert next_tier(1500) == TIERS[1]
    assert next_tier(579_999) == TIERS[7]
    assert next_tier(580_000) is None


def test_the_announcement_says_an_before_elite_and_immortal() -> None:
    texts = {t.name: tier_up_text("<@1>", t) for t in TIERS}
    assert texts["Veteran"] == "<@1> is now a **Veteran**."
    assert texts["Elite"] == "<@1> is now an **Elite**."
    assert texts["Immortal"] == "<@1> is now an **Immortal**."
    assert {n for n, t in texts.items() if " an " in t} == {"Elite", "Immortal"}


# Voice ticks


async def test_two_humans_in_a_room_each_earn_a_minute(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    voice_room(guild, 1, FakeMember(1), FakeMember(2))
    await service.tick()
    assert db.bamboo_balance(1) == 260
    assert db.bamboo_balance(2) == 260


async def test_alone_earns_nothing(service: BambooService, guild: FakeGuild, db: Database) -> None:
    voice_room(guild, 1, FakeMember(1))
    await service.tick()
    assert db.all_bamboo_balances() == []
    assert db.bamboo_balance(1) == 0


async def test_a_bot_does_not_make_company(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    voice_room(guild, 1, FakeMember(1), FakeMember(2, bot=True))
    await service.tick()
    assert db.bamboo_balance(1) == 0
    assert db.bamboo_balance(2) == 0


async def test_two_humans_and_a_bot_count_only_the_humans(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    voice_room(guild, 1, FakeMember(1), FakeMember(2), FakeMember(3, bot=True))
    await service.tick()
    assert totals(db, 1, 2, 3) == [260, 260, 0]


@pytest.mark.parametrize("voice", [FakeVoice(self_deaf=True), FakeVoice(deaf=True)])
async def test_a_deafened_member_earns_nothing_but_still_keeps_company(
    service: BambooService, guild: FakeGuild, db: Database, voice: FakeVoice
) -> None:
    voice_room(guild, 1, FakeMember(1, voice=voice), FakeMember(2))
    await service.tick()
    assert db.bamboo_balance(1) == 0
    assert db.bamboo_balance(2) == 260


async def test_the_afk_channel_earns_nothing(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.afk_channel = voice_room(guild, 1, FakeMember(1), FakeMember(2))
    voice_room(guild, 2, FakeMember(3), FakeMember(4))
    await service.tick()
    assert totals(db, 1, 2, 3, 4) == [0, 0, 260, 260]


async def test_rooms_are_counted_separately(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    voice_room(guild, 1, FakeMember(1))
    voice_room(guild, 2, FakeMember(2))
    await service.tick()
    assert db.all_bamboo_balances() == []


async def test_a_member_with_no_voice_state_earns_nothing(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    ghost = FakeMember(1)
    ghost.voice = None  # type: ignore[assignment]
    voice_room(guild, 1, ghost, FakeMember(2))
    await service.tick()
    assert db.bamboo_balance(1) == 0


async def test_the_day_is_the_pacific_day(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    voice_room(guild, 1, FakeMember(1), FakeMember(2))
    # 23:59 Pacific on the 24th is already the 25th in UTC.
    clock.t = pacific(2026, 12, 24, 23, 59)
    await service.tick()
    clock.t = pacific(2026, 12, 25, 0, 1)
    await service.tick()
    rows = db._conn.execute(
        "SELECT day, voice_seconds FROM activity_daily WHERE user_id = 1 ORDER BY day"
    ).fetchall()
    assert [(r["day"], r["voice_seconds"]) for r in rows] == [("2026-12-24", 60), ("2026-12-25", 60)]


async def test_an_unavailable_guild_is_skipped(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    voice_room(guild, 1, FakeMember(1), FakeMember(2))
    guild.unavailable = True
    await service.tick()
    assert db.all_bamboo_balances() == []


async def test_the_loop_ticks_every_sixty_seconds_and_survives_a_failing_tick(
    db: Database, guild: FakeGuild, clock: Clock, caplog: pytest.LogCaptureFixture
) -> None:
    voice_room(guild, 1, FakeMember(1), FakeMember(2))
    service = BambooService(FakeClientBot(db, guild), clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]
    real = db.record_voice_minute
    calls = {"n": 0}

    def flaky(*args: Any) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("disk")
        real(*args)

    db.record_voice_minute = flaky  # type: ignore[method-assign]
    with caplog.at_level(logging.ERROR):
        await service.start()
        for _ in range(10):
            await asyncio.sleep(0)
        await service.close()
    assert clock.slept[:3] == [60, 60, 60]
    assert db.bamboo_balance(1) >= 260
    assert "a tick failed" in caplog.text


async def test_the_loop_callback_logs_a_dead_loop_and_ignores_a_cancelled_one(
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def dies() -> None:
        raise RuntimeError("boom")

    async def forever() -> None:
        await asyncio.Event().wait()

    dead = asyncio.create_task(dies())
    await asyncio.gather(dead, return_exceptions=True)
    stopped = asyncio.create_task(forever())
    await asyncio.sleep(0)
    stopped.cancel()
    await asyncio.gather(stopped, return_exceptions=True)
    with caplog.at_level(logging.ERROR):
        BambooService._on_loop_done(stopped)
        assert caplog.text == ""
        BambooService._on_loop_done(dead)
    assert "the tick loop died" in caplog.text


# Messages


async def test_a_message_counts_once_a_minute(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await service.on_message(message(ann, guild))
    clock.t += 59
    await service.on_message(message(ann, guild))
    # 5 for the message and the day's 250.
    assert db.bamboo_balance(1) == 255
    assert db.activity_totals(1) == (0, 1)
    clock.t += 1
    await service.on_message(message(ann, guild))
    assert db.bamboo_balance(1) == 260
    assert db.activity_totals(1) == (0, 2)


async def test_bots_dms_and_other_message_types_do_not_count(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    bot_user = FakeMember(1, bot=True)
    human = FakeMember(2)
    guild.members.extend([bot_user, human])
    await service.on_message(message(bot_user, guild))
    await service.on_message(message(human, None))
    await service.on_message(message(human, SimpleNamespace(id=999)))
    await service.on_message(message(human, guild, type=discord.MessageType.pins_add))
    assert db.all_bamboo_balances() == []
    await service.on_message(message(human, guild, type=discord.MessageType.reply))
    assert db.activity_totals(2) == (0, 1)
    assert db.bamboo_balance(2) == 255


async def test_nothing_counts_with_background_jobs_off(
    db: Database, guild: FakeGuild, clock: Clock
) -> None:
    off = BambooService(FakeClientBot(db, guild, background_jobs=False), clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]
    ann = FakeMember(1)
    guild.members.append(ann)
    await off.on_message(message(ann, guild))
    assert db.all_bamboo_balances() == []
    assert guild.created == []


# Tier roles


async def test_missing_roles_are_created_with_colour_and_no_permissions(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert [c["name"] for c in guild.created] == [t.name for t in TIERS]
    for tier, kwargs in zip(TIERS, guild.created):
        assert kwargs == {
            "name": tier.name,
            "colour": discord.Colour(tier.colour),
            "hoist": False,
            "mentionable": False,
            "permissions": discord.Permissions.none(),
            "reason": ROLE_REASON,
        }
        assert db.get_setting(f"tier_role_id:{tier.name}") == str(guild.role(tier.name).id)


async def test_roles_are_ordered_directly_below_pandas_role(
    service: BambooService, guild: FakeGuild
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    order = [r.name for r in sorted(guild.roles[1:], key=lambda r: r.position)]
    assert order == ["Gamer", "Mod", *(t.name for t in TIERS), "panda-bot"]
    assert guild.panda.position == 11
    assert len(guild.moves) == 1
    assert PANDA_ROLE not in guild.moves[0]


async def test_existing_roles_in_the_wrong_order_are_moved_at_startup_only(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    for offset, tier in enumerate(TIERS):
        role = FakeRole(300 + offset, tier.name, 8 - offset)
        guild.roles.append(role)
    for role in guild.roles[1:4]:
        role.position += 8
    guild.panda.position = 11
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert guild.created == []
    order = [r.name for r in sorted(guild.roles[1:], key=lambda r: r.position)]
    assert order == ["Gamer", "Mod", *(t.name for t in TIERS), "panda-bot"]
    fetched, moves = guild.fetches, len(guild.moves)
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1245)
    await service.on_message(message(ann, guild))
    assert (guild.fetches, len(guild.moves)) == (fetched, moves)
    assert [r.name for r in ann.roles] == ["Rookie"]


async def test_no_room_below_pandas_role_moves_nothing(
    service: BambooService, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    for role in guild.roles[1:3]:
        role.position = 1
    guild.panda.position = 2
    for offset, tier in enumerate(TIERS):
        guild.roles.append(FakeRole(300 + offset, tier.name, 1))
    with caplog.at_level(logging.ERROR):
        await service.reconcile(guild)  # type: ignore[arg-type]
    assert guild.moves == []
    assert "no room" in caplog.text


async def test_roles_are_found_by_stored_id_then_by_name(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.panda.position = 5
    renamed = FakeRole(300, "Old Veteran", 3)
    named = FakeRole(301, "rookie", 4)
    guild.roles += [renamed, named]
    db.set_setting("tier_role_id:Veteran", "300")
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert "Veteran" not in [c["name"] for c in guild.created]
    assert "Rookie" not in [c["name"] for c in guild.created]
    assert len(guild.created) == 6
    assert db.get_setting("tier_role_id:Veteran") == "300"
    assert db.get_setting("tier_role_id:Rookie") == "301"


TIER_NAMES = [t.name for t in TIERS]


def add_tiers(guild: FakeGuild, positions: list[int] | None = None, first_id: int = 300) -> list[FakeRole]:
    made = [
        FakeRole(first_id + n, t.name, positions[n] if positions else 1)
        for n, t in enumerate(TIERS)
    ]
    guild.roles.extend(made)
    return made


async def test_only_roles_below_pandas_are_in_the_payload_as_positions_one_up(
    service: BambooService, guild: FakeGuild
) -> None:
    admin = FakeRole(60, "Admin", 5)
    panda_admin = FakeRole(61, "panda-admin", 4)
    guild.roles += [admin, panda_admin]
    await service.reconcile(guild)  # type: ignore[arg-type]
    [moves] = guild.moves
    assert set(moves) == {20, 21, *(r.id for r in guild.tier_roles())}
    assert sorted(moves.values()) == list(range(1, 11))
    assert not {GUILD_ID, PANDA_ROLE, 60, 61} & set(moves)
    # Creating the eight pushed them up by eight and the call never named them.
    assert (admin.position, panda_admin.position) == (13, 12)
    assert guild.order() == [
        "@everyone", "Gamer", "Mod", *TIER_NAMES, "panda-bot", "panda-admin", "Admin"
    ]


async def test_tied_positions_still_end_in_the_right_order(
    service: BambooService, guild: FakeGuild
) -> None:
    # Nothing shifted when the tiers were made: everything sits at position 1.
    for role in guild.roles[1:3]:
        role.position = 1
    guild.panda.position = 20
    add_tiers(guild)
    await service.reconcile(guild)  # type: ignore[arg-type]
    [moves] = guild.moves
    assert sorted(moves.values()) == list(range(1, 11))
    # Equal positions: the higher id is the lower role, so Mod (21) was under Gamer (20).
    assert guild.order() == ["@everyone", "Mod", "Gamer", *TIER_NAMES, "panda-bot"]


async def test_gaps_in_positions_are_closed_up(
    service: BambooService, guild: FakeGuild
) -> None:
    guild.roles[1].position, guild.roles[2].position, guild.panda.position = 4, 9, 40
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert guild.order() == ["@everyone", "Gamer", "Mod", *TIER_NAMES, "panda-bot"]
    assert guild.panda.position == 48


def in_order_layout(guild: FakeGuild) -> None:
    """Gamer, Mod, the eight tiers in order, then Panda; and the service has seen them."""
    guild.panda.position = 11
    for n, role in enumerate(add_tiers(guild, [3 + k for k in range(8)])):
        assert role.name == TIER_NAMES[n]


async def test_a_layout_that_is_fine_is_left_alone_even_with_an_admins_role_above_the_tiers(
    service: BambooService, guild: FakeGuild
) -> None:
    in_order_layout(guild)
    vip = FakeRole(70, "VIP", 11)
    guild.panda.position = 12
    guild.roles.append(vip)
    await service.reconcile(guild)  # type: ignore[arg-type]
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert guild.moves == [] and guild.created == []
    assert guild.fetches == 2
    assert vip.position == 11


async def test_the_tiers_are_moved_when_a_new_role_was_made(
    service: BambooService, guild: FakeGuild
) -> None:
    in_order_layout(guild)
    guild.roles.remove(guild.role("Immortal"))
    guild.roles.remove(guild.role("Mythic"))
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert [c["name"] for c in guild.created] == ["Mythic", "Immortal"]
    assert len(guild.moves) == 1
    assert guild.order() == ["@everyone", "Gamer", "Mod", *TIER_NAMES, "panda-bot"]


async def test_the_tiers_are_moved_when_out_of_order_among_themselves(
    service: BambooService, guild: FakeGuild
) -> None:
    in_order_layout(guild)
    guild.role("Elite").position, guild.role("Legend").position = 8, 7
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert guild.created == [] and len(guild.moves) == 1
    assert guild.order() == ["@everyone", "Gamer", "Mod", *TIER_NAMES, "panda-bot"]


async def test_the_tiers_are_moved_when_one_ranks_below_gamer(
    service: BambooService, guild: FakeGuild
) -> None:
    in_order_layout(guild)
    # In order among themselves, but Rookie is under Gamer, so its colour is hidden.
    guild.role("Gamer").position = 4
    guild.role("Rookie").position = 3
    guild.role("Regular").position = 5
    guild.role("Hustler").position = 6
    guild.role("Mod").position = 2
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert len(guild.moves) == 1
    assert guild.order() == ["@everyone", "Mod", "Gamer", *TIER_NAMES, "panda-bot"]


async def test_a_tie_with_gamer_is_judged_like_discordpy_does(
    service: BambooService, guild: FakeGuild
) -> None:
    in_order_layout(guild)
    # Rookie (id 300) and Gamer (id 20) at one position: the higher id is lower, so
    # Rookie is under Gamer.
    guild.role("Gamer").position = 3
    guild.role("Rookie").position = 3
    for n, name in enumerate(TIER_NAMES[1:], start=4):
        guild.role(name).position = n
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert len(guild.moves) == 1
    assert guild.order().index("Gamer") < guild.order().index("Rookie")


async def test_a_tier_role_above_pandas_is_reported_and_nothing_is_moved(
    service: BambooService, guild: FakeGuild, db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    add_tiers(guild, [1] * 7 + [9])
    guild.panda.position = 5
    db.set_setting("tier_role_id:Immortal", "307")
    with caplog.at_level(logging.ERROR):
        await service.reconcile(guild)  # type: ignore[arg-type]
    assert guild.moves == []
    assert "not below Panda's role" in caplog.text


async def test_a_second_pass_with_everything_in_place_makes_no_calls(
    service: BambooService, guild: FakeGuild
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    created, moves = len(guild.created), len(guild.moves)
    ann = FakeMember(1, roles=[guild.role("Regular")])
    guild.members.append(ann)
    give(service._bot.db, 1, 12000)
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert (len(guild.created), len(guild.moves)) == (created, moves)
    assert ann.calls == []


async def test_reconcile_fixes_only_the_members_that_are_wrong(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    right = FakeMember(1, roles=[guild.role("Regular")])
    missing = FakeMember(2)
    wrong = FakeMember(3, roles=[guild.role("Rookie"), guild.role("Gamer")])
    below = FakeMember(4, roles=[guild.role("Rookie")])
    zero = FakeMember(5, roles=[guild.role("Gamer")])
    robot = FakeMember(6, bot=True, roles=[guild.role("Rookie")])
    guild.members += [right, missing, wrong, below, zero, robot]
    give(db, 1, 12000)
    give(db, 2, 70000)
    give(db, 3, 12000)
    give(db, 4, 1245)
    await service.reconcile(guild)  # type: ignore[arg-type]
    regular, veteran, rookie = (guild.role(n).id for n in ("Regular", "Veteran", "Rookie"))
    assert right.calls == [] and zero.calls == [] and robot.calls == []
    assert missing.calls == [("add", [veteran], ROLE_REASON)]
    assert wrong.calls == [("add", [regular], ROLE_REASON), ("remove", [rookie], ROLE_REASON)]
    assert below.calls == [("remove", [rookie], ROLE_REASON)]
    assert [r.name for r in wrong.roles] == ["Gamer", "Regular"]
    assert guild.text.sent == []


async def test_the_run_loop_reconciles_before_its_first_tick(
    db: Database, guild: FakeGuild, clock: Clock
) -> None:
    service = BambooService(FakeClientBot(db, guild), clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1600)
    await service.start()
    for _ in range(5):
        await asyncio.sleep(0)
    await service.close()
    assert [r.name for r in ann.roles] == ["Rookie"]


async def test_a_refused_role_creation_waits_ten_minutes_before_trying_again(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    guild.create_error = forbidden()
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1245)
    with caplog.at_level(logging.ERROR):
        await service.on_message(message(ann, guild))
    assert "Manage Roles" in caplog.text
    assert guild.created == []
    assert ann.calls == []
    guild.create_error = None
    clock.t += 61
    await service.on_message(message(ann, guild))
    assert guild.created == []
    clock.t += BLOCKED_FOR_S
    await service.on_message(message(ann, guild))
    assert len(guild.created) == 8
    assert [r.name for r in ann.roles] == ["Rookie"]


async def test_a_refused_member_change_is_logged_not_raised(
    service: BambooService, guild: FakeGuild, db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    ann = FakeMember(1)
    ann.error = forbidden()
    guild.members.append(ann)
    give(db, 1, 1245)
    with caplog.at_level(logging.ERROR):
        await service.on_message(message(ann, guild))
    assert "could not change 1's tier role" in caplog.text
    assert ann.roles == []


async def test_a_failed_reorder_is_logged_and_the_roles_still_work(
    service: BambooService, guild: FakeGuild, db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild.move_error = RuntimeError("boom")
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1245)
    with caplog.at_level(logging.ERROR):
        await service.on_message(message(ann, guild))
    assert "could not order the tier roles" in caplog.text
    assert [r.name for r in ann.roles] == ["Rookie"]


# Adopting roles by name


@pytest.mark.parametrize("kind", ["permissions", "managed", "above"])
async def test_an_unsafe_role_with_a_tiers_name_is_not_adopted(
    service: BambooService, guild: FakeGuild, db: Database, caplog: pytest.LogCaptureFixture,
    kind: str,
) -> None:
    guild.panda.position = 5
    unsafe = FakeRole(
        300, "Rookie", 6 if kind == "above" else 2,
        permissions=8 if kind == "permissions" else 0, managed=kind == "managed",
    )
    guild.roles.append(unsafe)
    with caplog.at_level(logging.WARNING):
        await service.reconcile(guild)  # type: ignore[arg-type]
    assert "Rookie" in [c["name"] for c in guild.created]
    assert len(guild.created) == 8
    stored = int(db.get_setting("tier_role_id:Rookie") or 0)
    assert stored != 300 and guild.role_by_id(stored).name == "Rookie"
    assert "not using the existing role 'Rookie'" in caplog.text
    # Below Panda it is just another role to keep in place; above, it is never touched.
    assert (unsafe.id in guild_moves_ids(guild)) == (kind != "above")


def guild_moves_ids(guild: FakeGuild) -> set[int]:
    return {rid for move in guild.moves for rid in move}


async def test_a_safe_role_with_a_tiers_name_is_adopted_and_an_unsafe_one_stored_by_id_is_kept(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.panda.position = 5
    safe = FakeRole(300, "Regular", 3)
    stored = FakeRole(301, "Old Hustler", 4, permissions=8)
    guild.roles += [safe, stored]
    db.set_setting("tier_role_id:Hustler", "301")
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert "Regular" not in [c["name"] for c in guild.created]
    assert "Hustler" not in [c["name"] for c in guild.created]
    assert db.get_setting("tier_role_id:Regular") == "300"
    assert db.get_setting("tier_role_id:Hustler") == "301"


async def test_an_unsafe_name_match_is_warned_about_once(
    service: BambooService, guild: FakeGuild, caplog: pytest.LogCaptureFixture
) -> None:
    guild.roles.append(FakeRole(300, "Rookie", 1, managed=True))
    with caplog.at_level(logging.WARNING):
        service._find_roles(guild)  # type: ignore[arg-type]
        service._find_roles(guild)  # type: ignore[arg-type]
    assert caplog.text.count("not using the existing role") == 1


# Backing off


def http_error(status: int, code: int) -> discord.HTTPException:
    return discord.HTTPException(
        SimpleNamespace(status=status, reason="x"), {"message": "no", "code": code}
    )


@pytest.mark.parametrize("where", ["create", "move", "member"])
@pytest.mark.parametrize("error", [(400, 30005), (503, 0)])
async def test_any_http_failure_pauses_role_changes_and_logs_once(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock,
    caplog: pytest.LogCaptureFixture, where: str, error: tuple[int, int],
) -> None:
    failure = http_error(*error)
    if where == "create":
        guild.create_error = failure
    elif where == "move":
        guild.move_error = failure
    else:
        await service.reconcile(guild)  # type: ignore[arg-type]
    people = [FakeMember(n) for n in (1, 2, 3)]
    guild.members += people
    for person in people:
        give(db, person.id, 1245)
        if where == "member":
            person.error = failure
    with caplog.at_level(logging.ERROR):
        for person in people:
            await service.on_message(message(person, guild))
    assert caplog.text.count("no role changes for 10 minutes") == 1
    assert [p.calls for p in people] == [[], [], []]
    # Bamboo kept counting, and the pause ends.
    assert db.bamboo_balances([1, 2, 3]) == {1: 1500, 2: 1500, 3: 1500}
    guild.create_error = guild.move_error = None
    for person in people:
        person.error = None
    clock.t += BLOCKED_FOR_S + 61
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert all([r.name for r in p.roles] == ["Rookie"] for p in people)


async def test_a_failed_move_blocks_before_the_first_member_is_touched(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    guild.move_error = forbidden()
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1245)
    await service.on_message(message(ann, guild))
    assert service._blocked_until == clock() + BLOCKED_FOR_S
    assert ann.calls == []


async def test_reconcile_stops_while_blocked_and_when_a_member_change_blocks(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    first, second = FakeMember(1), FakeMember(2)
    guild.members += [first, second]
    give(db, 1, 1600)
    give(db, 2, 1600)
    service._block("test")
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert first.calls == [] and second.calls == []
    clock.t += BLOCKED_FOR_S
    first.error = http_error(500, 0)
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert second.calls == []


# Tier-ups


async def test_crossing_a_threshold_adds_the_role_removes_the_lower_one_and_announces(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    ann = FakeMember(1, roles=[guild.role("Gamer"), guild.role("Rookie")])
    guild.members.append(ann)
    give(db, 1, 9740)
    await service.on_message(message(ann, guild))
    assert ann.calls == [] and guild.text.sent == []
    clock.t += 60
    await service.on_message(message(ann, guild))
    assert db.bamboo_balances([1]) == {1: 10_000}
    assert ann.calls == [
        ("add", [guild.role("Regular").id], ROLE_REASON),
        ("remove", [guild.role("Rookie").id], ROLE_REASON),
    ]
    assert guild.text.sent == ["<@1> is now a **Regular**."]
    clock.t += 60
    await service.on_message(message(ann, guild))
    assert len(ann.calls) == 2 and len(guild.text.sent) == 1


async def test_a_voice_tick_can_cross_a_threshold_too(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    ann, bob = FakeMember(1), FakeMember(2)
    voice_room(guild, 1, ann, bob)
    give(db, 1, 1490)
    await service.tick()
    assert [r.name for r in ann.roles] == ["Rookie"]
    assert bob.roles == []
    assert guild.text.sent == ["<@1> is now a **Rookie**."]


async def test_the_first_tier_is_announced_from_no_tier(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1245)
    await service.on_message(message(ann, guild))
    assert guild.text.sent == ["<@1> is now a **Rookie**."]


async def test_a_member_whose_role_was_removed_gets_it_back_without_an_announcement(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    await service.reconcile(guild)  # type: ignore[arg-type]
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 12000)
    await service.on_message(message(ann, guild))
    assert [r.name for r in ann.roles] == ["Regular"]
    assert guild.text.sent == []


async def test_a_failed_announcement_is_logged_and_roles_are_still_given(
    service: BambooService, guild: FakeGuild, db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild.text.fail = True
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1245)
    with caplog.at_level(logging.ERROR):
        await service.on_message(message(ann, guild))
    assert "could not announce" in caplog.text
    assert [r.name for r in ann.roles] == ["Rookie"]


async def test_someone_who_left_is_counted_but_gets_no_role_or_announcement(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    gone = FakeMember(1)
    give(db, 1, 1245)
    await service.on_message(message(gone, guild))
    assert db.bamboo_balances([1]) == {1: 1500}
    assert guild.text.sent == []


# Commands


@pytest.fixture
def cog(db: Database) -> Bamboo:
    return Bamboo(FakeBot(db))  # type: ignore[arg-type]


def reply(interaction: FakeInteraction) -> tuple[str | None, bool]:
    [sent] = interaction.response.sent
    return sent.content, sent.ephemeral


async def test_balance_with_nothing(cog: Bamboo) -> None:
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    interaction.user.display_name = "Ann"  # type: ignore[attr-defined]
    await cog.balance.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction) == (
        "**Ann**: 0 \N{TANABATA TREE} \u00b7 no rank yet. Next: **Rookie** at 1,500 \N{TANABATA TREE}.",
        False,
    )


async def test_balance_at_the_top_has_no_next(cog: Bamboo, db: Database) -> None:
    give(db, 1, 580_000)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    interaction.user.display_name = "Ann"  # type: ignore[attr-defined]
    await cog.balance.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction) == ("**Ann**: 580,000 \N{TANABATA TREE} \u00b7 Immortal.", False)


async def test_balance_for_another_member_escapes_the_name(cog: Bamboo, db: Database) -> None:
    give(db, 2, 1_500)
    interaction = FakeInteraction(cog.bot, user=FakeUser(1))
    await cog.balance.callback(cog, interaction, FakeMember(2, "*_Bob_*"))  # type: ignore[arg-type]
    assert reply(interaction) == (
        "**\\*\\_Bob\\_\\***: 1,500 \N{TANABATA TREE} \u00b7 Rookie. Next: **Regular** at 10,000 \N{TANABATA TREE}.",
        False,
    )


async def test_top_lists_ten_in_order_with_ranks(cog: Bamboo, db: Database) -> None:
    guild = FakeGuild()
    for n in range(1, 13):
        guild.members.append(FakeMember(n, f"P{n}"))
        give(db, n, n * 1000)
    give(db, 99, 500_000)  # left the server
    interaction = FakeInteraction(cog.bot)
    interaction.guild = guild  # type: ignore[attr-defined]
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    content, ephemeral = reply(interaction)
    assert ephemeral is False
    lines = (content or "").split("\n")
    assert len(lines) == 10
    assert lines[0] == "**1.** P12: 12,000 \N{TANABATA TREE} (Regular)"
    assert lines[1] == "**2.** P11: 11,000 \N{TANABATA TREE} (Regular)"
    assert lines[9] == "**10.** P3: 3,000 \N{TANABATA TREE} (Rookie)"


async def test_top_ties_go_to_the_lower_id_and_low_balances_have_no_rank(
    cog: Bamboo, db: Database
) -> None:
    guild = FakeGuild()
    guild.members += [FakeMember(2, "Two"), FakeMember(1, "One"), FakeMember(3, "Three")]
    give(db, 2, 500)
    give(db, 1, 500)
    give(db, 3, 1_500)
    interaction = FakeInteraction(cog.bot)
    interaction.guild = guild  # type: ignore[attr-defined]
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction)[0] == (
        "**1.** Three: 1,500 \N{TANABATA TREE} (Rookie)\n"
        "**2.** One: 500 \N{TANABATA TREE} (no rank yet)\n"
        "**3.** Two: 500 \N{TANABATA TREE} (no rank yet)"
    )


async def test_top_with_nobody(cog: Bamboo) -> None:
    interaction = FakeInteraction(cog.bot)
    interaction.guild = FakeGuild()  # type: ignore[attr-defined]
    await cog.top.callback(cog, interaction)  # type: ignore[arg-type]
    assert reply(interaction) == (NOBODY, False)


async def test_no_voice_minutes_are_given_while_cut_off_from_discord(
    db: Database, guild: FakeGuild, clock: Clock
) -> None:
    bot = FakeClientBot(db, guild)
    service = BambooService(bot, clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]
    bot.ws = SimpleNamespace(open=False)  # type: ignore[assignment]
    calls: list[Any] = []
    service.voice_members_to_count = lambda g: calls.append(g) or []  # type: ignore[method-assign]
    await service.tick()
    assert calls == []
    bot.ws = SimpleNamespace(open=True)  # type: ignore[assignment]
    await service.tick()
    assert calls == [guild]


async def test_a_spend_that_fails_re_checks_nobodys_rank(
    service: BambooService, guild: FakeGuild, db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[int] = []

    async def watch(user_id: int, before: dict[int, int], after: dict[int, int]) -> None:
        calls.append(user_id)

    monkeypatch.setattr(service, "_recheck", watch)
    give(db, 1, 10)
    assert await service.spend(1, 11, "bet") is False
    assert await service.add(1, -11, "fine") is None
    assert calls == []
    assert await service.spend(1, 10, "bet") is True
    assert await service.add(1, 5, "win") == 5
    await service.wait_idle()
    assert calls == [1, 1]


async def test_a_role_with_an_unrelated_custom_name_is_not_renamed(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.panda.position = 5
    custom = FakeRole(301, "Old Hustler", 2)
    guild.roles.append(custom)
    db.set_setting("tier_role_id:Hustler", "301")
    await service.reconcile(guild)  # type: ignore[arg-type]
    assert custom.edits == [] and custom.name == "Old Hustler"


async def test_no_rename_is_tried_while_role_changes_are_paused(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    guild.panda.position = 5
    grinder = FakeRole(301, "Grinder", 2)
    guild.roles.append(grinder)
    db.set_setting("tier_role_id:Hustler", "301")
    service._block("test")
    await service._rename_old(guild, {"Hustler": grinder})  # type: ignore[arg-type]
    assert grinder.edits == []


# Follow-up fixes


async def test_add_and_spend_return_while_the_lock_is_held_and_the_re_check_runs_after(
    service: BambooService, guild: FakeGuild
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    await service.reconcile(guild)  # type: ignore[arg-type]
    async with service._lock:
        assert await asyncio.wait_for(service.add(1, 1_600, "grant"), 1) == 1_600
        assert await asyncio.wait_for(service.spend(1, 100, "bet"), 1) is True
        for _ in range(5):
            await asyncio.sleep(0)
        assert ann.roles == [] and guild.text.sent == []
    await service.wait_idle()
    assert [r.name for r in ann.roles] == ["Rookie"]
    assert guild.text.sent == ["<@1> is now a **Rookie**."]


async def test_re_checks_announce_in_the_order_the_balances_changed(
    service: BambooService, guild: FakeGuild
) -> None:
    ann, bob = FakeMember(1), FakeMember(2)
    guild.members += [ann, bob]
    await service.reconcile(guild)  # type: ignore[arg-type]
    async with service._lock:
        await service.add(1, 1_600, "grant")
        await service.add(2, 11_000, "grant")
        await service.add(1, 9_000, "grant")
    await service.wait_idle()
    assert guild.text.sent == [
        "<@1> is now a **Rookie**.", "<@2> is now a **Regular**.", "<@1> is now a **Regular**."
    ]
    assert [r.name for r in ann.roles] == ["Regular"]


async def test_a_failing_re_check_task_is_logged(
    service: BambooService, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def boom(user_id: int, before: dict[int, int], after: dict[int, int]) -> None:
        raise RuntimeError("down")

    monkeypatch.setattr(service, "_recheck", boom)
    with caplog.at_level(logging.ERROR):
        await service.add(1, 5, "win")
        await service.wait_idle()
    assert "a rank re-check failed" in caplog.text
    assert service._rechecks == set()


def grant_cog(db: Database, service: BambooService, logged: list[Any]) -> tuple[Bamboo, Any]:
    bot = FakeBot(db)
    bot.bamboo = service  # type: ignore[attr-defined]

    async def record(admin: Any, member: Any, delta: int, balance: int) -> None:
        logged.append((delta, balance))

    bot.adminlog = SimpleNamespace(bamboo_granted=record)  # type: ignore[attr-defined]
    return Bamboo(bot), bot  # type: ignore[arg-type]


async def test_a_grant_replies_while_the_lock_is_held(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    logged: list[Any] = []
    cog, bot = grant_cog(db, service, logged)
    guild.members.append(FakeMember(6, "Bob"))
    interaction = FakeInteraction(bot, user=FakeUser(9))
    async with service._lock:
        await asyncio.wait_for(
            cog.grant.callback(cog, interaction, FakeMember(6, "Bob"), 2_000),  # type: ignore[arg-type]
            1,
        )
    await service.wait_idle()
    assert reply(interaction)[1] is True
    assert logged == [(2_000, 2_000)]
    assert guild.text.sent == ["<@6> is now a **Rookie**."]


async def test_a_grant_is_logged_even_if_the_reply_fails(
    service: BambooService, db: Database
) -> None:
    logged: list[Any] = []
    cog, bot = grant_cog(db, service, logged)
    interaction = FakeInteraction(bot, user=FakeUser(9))

    async def boom(*args: Any, **kwargs: Any) -> None:
        raise forbidden()

    interaction.response.send_message = boom  # type: ignore[method-assign]
    with pytest.raises(discord.Forbidden):
        await cog.grant.callback(cog, interaction, FakeMember(6, "Bob"), 100)  # type: ignore[arg-type]
    assert db.bamboo_balance(6) == 100
    assert logged == [(100, 100)]


async def test_a_grant_is_logged_after_the_reply(service: BambooService, db: Database) -> None:
    cog, bot = grant_cog(db, service, [])
    interaction = FakeInteraction(bot, user=FakeUser(9))
    seen: list[bool] = []

    async def record(admin: Any, member: Any, delta: int, balance: int) -> None:
        seen.append(bool(interaction.response.sent))

    bot.adminlog = SimpleNamespace(bamboo_granted=record)
    await cog.grant.callback(cog, interaction, FakeMember(6, "Bob"), 100)  # type: ignore[arg-type]
    assert seen == [True]


async def test_the_switch_over_renames_grinder_and_moves_ranks_without_a_word(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    guild: FakeGuild,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="panda.bamboo")
    path = tmp_path / "panda.db"
    old = seed_old_database(path, monkeypatch)
    old.set_setting(COMMANDS_CHANNEL_KEY, str(PANDA_CHANNEL))
    old.set_setting("tier_role_id:Grinder", "301")
    old.set_setting("tier_role_id:Regular", "302")
    old.add_voice_seconds([7], "2026-12-01", 700 * 60)
    old.close()

    db = Database(path)
    try:
        assert db.bamboo_balance(7) == 7_000
        assert db.get_setting("tier_role_id:Hustler") == "301"
        guild.panda.position = 5
        grinder = FakeRole(301, "Grinder", 2)
        regular = FakeRole(302, "Regular", 3)
        guild.roles += [grinder, regular]
        holder = FakeMember(7, roles=[regular])
        idle = FakeMember(8)
        guild.members += [holder, idle]
        service = BambooService(FakeClientBot(db, guild), clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]
        await service.reconcile(guild)  # type: ignore[arg-type]
        assert guild.role("Hustler") is grinder
        assert grinder.edits == [("Hustler", ROLE_REASON)]
        assert any(
            "renamed the Grinder role to Hustler" in r.getMessage() for r in caplog.records
        )
        assert all(r.name != "Grinder" for r in guild.roles)
        assert "Hustler" not in [c["name"] for c in guild.created]
        rookie = guild.role("Rookie")
        assert holder.calls == [("add", [rookie.id], ROLE_REASON), ("remove", [302], ROLE_REASON)]
        assert [r.name for r in holder.roles] == ["Rookie"]
        assert idle.calls == []
        assert guild.text.sent == []
    finally:
        db.close()


async def test_a_skipped_rename_is_warned_about_once_per_role(
    service: BambooService, guild: FakeGuild, db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild.panda.position = 5
    unsafe = FakeRole(301, "Grinder", 2, permissions=8)
    guild.roles.append(unsafe)
    db.set_setting("tier_role_id:Hustler", "301")
    with caplog.at_level(logging.WARNING):
        await service.reconcile(guild)  # type: ignore[arg-type]
        await service.reconcile(guild)  # type: ignore[arg-type]
    assert caplog.text.count("not renaming the role 'Grinder' (301)") == 1
    assert "permissions" in caplog.text


async def test_a_rename_skipped_for_a_taken_name_is_warned_about(
    service: BambooService, guild: FakeGuild, db: Database, caplog: pytest.LogCaptureFixture
) -> None:
    guild.panda.position = 5
    guild.roles += [FakeRole(301, "Grinder", 2), FakeRole(302, "Hustler", 3, permissions=8)]
    db.set_setting("tier_role_id:Hustler", "301")
    with caplog.at_level(logging.WARNING):
        await service.reconcile(guild)  # type: ignore[arg-type]
        await service.reconcile(guild)  # type: ignore[arg-type]
    assert caplog.text.count("not renaming the role 'Grinder' (301)") == 1
    assert "'Hustler' already exists" in caplog.text


async def test_a_reconcile_cut_short_by_a_block_runs_again_when_it_expires(
    db: Database, guild: FakeGuild, clock: Clock
) -> None:
    service = BambooService(FakeClientBot(db, guild), clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1_600)
    guild.create_error = forbidden()
    await service.start()
    for _ in range(3):
        await asyncio.sleep(0)
    assert service._reconcile_pending is True and ann.roles == []
    guild.create_error = None
    for _ in range(30):
        await asyncio.sleep(0)
    await service.close()
    assert [r.name for r in ann.roles] == ["Rookie"]
    assert service._reconcile_pending is False


async def test_a_reconcile_that_finished_is_not_repeated(
    db: Database, guild: FakeGuild, clock: Clock, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = BambooService(FakeClientBot(db, guild), clock=clock, sleep=clock.sleep)  # type: ignore[arg-type]
    runs: list[int] = []
    real = service.reconcile

    async def counted(g: Any) -> bool:
        runs.append(1)
        return await real(g)

    monkeypatch.setattr(service, "reconcile", counted)
    await service.start()
    for _ in range(30):
        await asyncio.sleep(0)
    await service.close()
    assert runs == [1]


async def test_a_member_cut_short_by_a_failed_change_is_retried_too(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    ann = FakeMember(1)
    guild.members.append(ann)
    give(db, 1, 1_600)
    ann.error = http_error(500, 0)
    assert await service.reconcile(guild) is False  # type: ignore[arg-type]
    ann.error = None
    clock.t += BLOCKED_FOR_S
    assert await service.reconcile(guild) is True  # type: ignore[arg-type]
    assert [r.name for r in ann.roles] == ["Rookie"]


async def test_voice_across_pacific_midnight_gets_one_bonus_a_day_without_a_join_or_message(
    service: BambooService, guild: FakeGuild, db: Database, clock: Clock
) -> None:
    voice_room(guild, 1, FakeMember(1), FakeMember(2))
    clock.t = pacific(2026, 12, 24, 23, 58)
    await service.tick()
    assert totals(db, 1, 2) == [260, 260]
    clock.t = pacific(2026, 12, 25, 0, 0) + 30
    await service.tick()
    assert totals(db, 1, 2) == [520, 520]
    clock.t += 60
    await service.tick()
    assert totals(db, 1, 2) == [530, 530]
    days = db._conn.execute(
        "SELECT user_id, day FROM bamboo_daily ORDER BY user_id, day"
    ).fetchall()
    assert [(r["user_id"], r["day"]) for r in days] == [
        (1, "2026-12-24"), (1, "2026-12-25"), (2, "2026-12-24"), (2, "2026-12-25"),
    ]


async def test_a_tick_after_a_join_bonus_does_not_pay_it_twice(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    ann, bob = FakeMember(1), FakeMember(2)
    room = voice_room(guild, 1, ann, bob)
    await service.on_voice_state_update(*voice_event(guild, ann, None, room))  # type: ignore[arg-type]
    await service.tick()
    assert totals(db, 1, 2) == [260, 260]


async def test_a_deafened_member_gets_no_bonus_from_the_tick(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    voice_room(guild, 1, FakeMember(1, voice=FakeVoice(self_deaf=True)), FakeMember(2))
    await service.tick()
    assert totals(db, 1, 2) == [0, 260]


def test_the_voice_seconds_and_the_bamboo_of_a_minute_are_one_transaction(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = Database._bamboo_apply
    calls = {"n": 0}

    def flaky(*args: Any) -> Any:
        calls["n"] += 1
        if calls["n"] == 3:
            raise RuntimeError("disk")
        return real(*args)

    monkeypatch.setattr(Database, "_bamboo_apply", staticmethod(flaky))
    with pytest.raises(RuntimeError):
        db.record_voice_minute([1, 2], "2026-12-24", 60, 10, 250, 0)
    assert db.activity_totals(1) == (0, 0) and db.activity_totals(2) == (0, 0)
    assert db.all_bamboo_balances() == []
    assert db._conn.execute("SELECT COUNT(*) FROM bamboo_daily").fetchone()[0] == 0


async def test_a_stage_channel_gives_no_bonus_but_leaving_it_for_a_room_does(
    service: BambooService, guild: FakeGuild, db: Database
) -> None:
    ann = FakeMember(1)
    stage = FakeChannel(5)
    stage.type = discord.ChannelType.stage_voice
    room = voice_room(guild, 1)
    await service.on_voice_state_update(*voice_event(guild, ann, None, stage))  # type: ignore[arg-type]
    assert db.bamboo_balance(1) == 0
    await service.on_voice_state_update(*voice_event(guild, ann, stage, room))  # type: ignore[arg-type]
    assert db.bamboo_balance(1) == 250


@pytest.mark.parametrize("bad", [True, False, 1.0, "5", None, 2**0.5])
async def test_the_api_refuses_anything_but_a_plain_int(
    service: BambooService, db: Database, bad: Any
) -> None:
    with pytest.raises(TypeError):
        await service.add(1, bad, "x")
    with pytest.raises(TypeError):
        await service.spend(1, bad, "x")
    with pytest.raises(TypeError):
        db.bamboo_add(1, bad, "x", 0)
    with pytest.raises(TypeError):
        db.bamboo_spend(1, bad, "x", 0)
    assert db.all_bamboo_balances() == []
    assert db._conn.execute("SELECT COUNT(*) FROM bamboo_ledger").fetchone()[0] == 0


@pytest.mark.parametrize("amount", [0, -1, -500])
async def test_a_spend_must_be_positive(
    service: BambooService, db: Database, amount: int
) -> None:
    give(db, 1, 100)
    with pytest.raises(ValueError):
        await service.spend(1, amount, "x")
    with pytest.raises(ValueError):
        db.bamboo_spend(1, amount, "x", 0)
    assert db.bamboo_balance(1) == 100


async def test_an_add_of_zero_is_refused_and_a_negative_one_takes_away(
    service: BambooService, db: Database
) -> None:
    with pytest.raises(ValueError):
        await service.add(1, 0, "x")
    with pytest.raises(ValueError):
        db.bamboo_add(1, 0, "x", 0)
    assert await service.add(1, 100, "x") == 100
    assert await service.add(1, -30, "x") == 70
    assert await service.add(1, -71, "x") is None
    assert db.bamboo_balance(1) == 70
