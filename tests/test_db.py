"""db.py: migrations, sounds and settings."""

from __future__ import annotations

from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from panda import db as db_module
from panda.db import (
    AlreadyOnBoard,
    BOARD_SIZE,
    MIGRATIONS,
    AlreadyActive,
    BoardFull,
    Database,
    NotActive,
    SoundNotFound,
)
from panda.validate import NameTaken


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


def add(db: Database, name: str, **kw: object) -> int:
    fields: dict = {"emoji": "🐸", "duration_ms": 1500, "added_by": 42} | kw
    return db.add_sound(name=name, **fields)


def test_migrations_on_fresh_database(tmp_path: Path) -> None:
    path = tmp_path / "panda.db"
    db = Database(path)
    assert db.schema_version == len(MIGRATIONS)
    mode = db._conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert mode == "wal"
    assert db._conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db._conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    tables = {
        r[0]
        for r in db._conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    assert {"sounds", "settings", "entrances", "sqlite_sequence"} <= tables
    sound_id = add(db, "keep")
    db.close()

    reopened = Database(path)
    assert reopened.schema_version == len(MIGRATIONS)
    assert reopened.get_sound(sound_id) is not None
    reopened.close()


def test_add_and_get(db: Database) -> None:
    when = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    sound_id = add(db, "Bruh", emoji="💀", duration_ms=2300, added_by=7, added_at=when)
    sound = db.get_sound(sound_id)
    assert sound is not None
    assert (sound.name, sound.emoji, sound.duration_ms, sound.added_by) == (
        "Bruh",
        "💀",
        2300,
        7,
    )
    assert sound.added_at == when
    assert sound.added_at.tzinfo is not None
    assert sound.duration_s == pytest.approx(2.3)
    assert sound.position is None and not sound.active
    assert db.get_sound(9999) is None


def test_name_unique_case_insensitive(db: Database) -> None:
    add(db, "Bruh")
    with pytest.raises(NameTaken) as exc:
        add(db, "bRUH")
    assert exc.value.existing_name == "Bruh"
    assert str(exc.value) == "There's already a sound called Bruh."
    found = db.find_by_name("BRUH")
    assert found is not None and found.name == "Bruh"
    assert db.find_by_name("nope") is None


@pytest.mark.parametrize(
    ("first", "second"),
    [("Café", "CAFÉ"), ("Café", "cafe\u0301"), ("cafe\u0301", "CAFÉ"), ("Straße", "STRASSE")],
)
def test_name_unique_beyond_ascii(db: Database, first: str, second: str) -> None:
    add(db, first)
    with pytest.raises(NameTaken) as exc:
        add(db, second)
    assert exc.value.existing_name == first
    found = db.find_by_name(second)
    assert found is not None and found.name == first


def test_ids_never_reused(db: Database) -> None:
    a = add(db, "a")
    b = add(db, "b")
    db.delete_sound(b)
    c = add(db, "c")
    assert c > b > a


def test_activation_appends(db: Database) -> None:
    a, b, c = add(db, "a"), add(db, "b"), add(db, "c")
    assert db.activate(c, "memes") == 1
    assert db.activate(a, "memes") == 2
    assert db.activate(b, "memes") == 3
    assert [s.id for s in db.list_active()] == [c, a, b]
    assert db.count_active() == 3


def test_activate_errors(db: Database) -> None:
    sound_id = add(db, "a")
    db.activate(sound_id, "memes")
    with pytest.raises(AlreadyActive) as exc:
        db.activate(sound_id, "memes")
    assert exc.value.sound.id == sound_id
    with pytest.raises(SoundNotFound):
        db.activate(9999, "memes")


def test_26th_activation_refused(db: Database) -> None:
    ids = [add(db, f"s{i}") for i in range(BOARD_SIZE + 1)]
    for n, sound_id in enumerate(ids[:BOARD_SIZE], start=1):
        assert db.activate(sound_id, "memes") == n
    with pytest.raises(BoardFull) as exc:
        db.activate(ids[-1], "memes")
    assert exc.value.sound.id == ids[-1]
    assert db.count_active() == BOARD_SIZE
    last = db.get_sound(ids[-1])
    assert last is not None and last.position is None


def test_deactivate(db: Database) -> None:
    a, b = add(db, "a"), add(db, "b")
    db.activate(a, "memes")
    db.activate(b, "memes")
    sound = db.deactivate(a)
    assert sound.id == a and sound.position is None
    assert [s.id for s in db.list_active()] == [b]
    assert [s.id for s in db.list_inactive()] == [a]
    with pytest.raises(NotActive) as exc:
        db.deactivate(a)
    assert exc.value.sound.id == a
    with pytest.raises(SoundNotFound):
        db.deactivate(9999)


def test_delete(db: Database) -> None:
    a, b = add(db, "a"), add(db, "b")
    db.activate(a, "memes")
    removed = db.delete_sound(a)
    assert removed.id == a and removed.active
    assert db.get_sound(a) is None
    assert db.list_active() == []
    assert not db.delete_sound(b).active
    with pytest.raises(SoundNotFound):
        db.delete_sound(a)


def test_positions_after_gaps(db: Database) -> None:
    a, b, c, d = (add(db, n) for n in "abcd")
    for sound_id in (a, b, c):
        db.activate(sound_id, "memes")
    db.deactivate(b)
    db.delete_sound(a)
    db.activate(d, "memes")
    db.activate(b, "memes")
    active = db.list_active()
    assert [s.id for s in active] == [c, d, b]
    positions = [s.position for s in active]
    assert positions == sorted(positions)
    assert len(set(positions)) == 3
    # Gaps are never renumbered; new sounds always land after the current end.
    assert positions == [3, 4, 5]


def test_deactivating_the_last_frees_its_position(db: Database) -> None:
    a, b = add(db, "a"), add(db, "b")
    db.activate(a, "memes")
    db.activate(b, "memes")
    db.deactivate(b)
    db.activate(b, "memes")
    assert [s.id for s in db.list_active()] == [a, b]


def test_list_inactive_newest_first(db: Database) -> None:
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    old = add(db, "old", added_at=base)
    new = add(db, "new", added_at=base + timedelta(days=2))
    mid = add(db, "mid", added_at=base + timedelta(days=1))
    on_board = add(db, "board", added_at=base + timedelta(days=3))
    db.activate(on_board, "memes")
    assert [s.id for s in db.list_inactive()] == [new, mid, old]


def test_search(db: Database) -> None:
    bruh, vine = add(db, "Bruh"), add(db, "vine boom")
    boom, cafe = add(db, "BOOM"), add(db, "Café")
    db.activate(boom, "memes")
    assert [s.id for s in db.search("boom")] == [boom, vine]
    assert [s.id for s in db.search("BoO", active=True)] == [boom]
    assert [s.id for s in db.search("boo", active=False)] == [vine]
    assert [s.id for s in db.search("")] == [boom, bruh, cafe, vine]
    assert [s.id for s in db.search("CAFÉ")] == [cafe]
    assert [s.id for s in db.search("cafe\u0301")] == [cafe]
    assert [s.id for s in db.search("  af ")] == [cafe]
    assert db.search("zzz") == []
    assert len(db.search("", limit=2)) == 2


def test_search_limit_defaults_to_25(db: Database) -> None:
    for i in range(30):
        add(db, f"s{i:02}")
    assert len(db.search("s")) == 25


def test_settings(db: Database) -> None:
    assert db.get_setting("board_message_id") is None
    db.set_setting("board_message_id", "123")
    assert db.get_setting("board_message_id") == "123"
    db.set_setting("board_message_id", "456")
    assert db.get_setting("board_message_id") == "456"


def test_migration_2_on_a_database_at_version_1(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Prod was created before migration 2 existed and has sounds in it.
    path = tmp_path / "panda.db"
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:1])
    old = Database(path)
    assert old.schema_version == 1
    kept = add(old, "kept")
    old._conn.execute("UPDATE sounds SET position = 1 WHERE id = ?", (kept,))
    old.set_setting("board_message_id", "123")
    old.close()
    monkeypatch.undo()

    upgraded = Database(path)
    assert upgraded.schema_version == len(MIGRATIONS)
    sound = upgraded.get_sound(kept)
    assert sound is not None and sound.name == "kept" and sound.position == 1
    assert upgraded.get_setting("board_message_id:memes") == "123"
    upgraded.set_entrance(7, kept)
    assert upgraded.get_entrance(7) == sound
    upgraded.close()


def test_entrance_set_get_and_replace(db: Database) -> None:
    a, b = add(db, "a"), add(db, "b")
    assert db.get_entrance(7) is None
    db.set_entrance(7, a)
    assert db.get_entrance(7) == db.get_sound(a)
    db.set_entrance(7, b)
    assert db.get_entrance(7) == db.get_sound(b)
    db.set_entrance(8, b)
    assert db.get_entrance(8) == db.get_sound(b)


def test_entrance_can_be_any_sound_on_the_board_or_not(db: Database) -> None:
    on, off = add(db, "on"), add(db, "off")
    db.activate(on, "memes")
    db.set_entrance(7, on)
    db.set_entrance(8, off)
    assert db.get_entrance(7).active  # type: ignore[union-attr]
    assert not db.get_entrance(8).active  # type: ignore[union-attr]


def test_entrance_for_a_missing_sound(db: Database) -> None:
    with pytest.raises(SoundNotFound):
        db.set_entrance(7, 9999)
    assert db.get_entrance(7) is None


def test_clear_entrance(db: Database) -> None:
    a = add(db, "a")
    assert db.clear_entrance(7) is False
    db.set_entrance(7, a)
    assert db.clear_entrance(7) is True
    assert db.get_entrance(7) is None
    assert db.clear_entrance(7) is False


def test_removing_a_sound_removes_its_entrances(db: Database) -> None:
    a, b = add(db, "a"), add(db, "b")
    db.set_entrance(7, a)
    db.set_entrance(8, a)
    db.set_entrance(9, b)
    db.delete_sound(a)
    assert db.get_entrance(7) is None and db.get_entrance(8) is None
    assert db.get_entrance(9) == db.get_sound(b)
    assert db._conn.execute("SELECT COUNT(*) FROM entrances").fetchone()[0] == 1


def _invariant(db: Database) -> None:
    rows = db._conn.execute("SELECT position, board FROM sounds").fetchall()
    assert all((r["position"] is None) == (r["board"] is None) for r in rows)


def test_migration_6_moves_the_board_to_memes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:5])
    old = Database(path)
    assert old.schema_version == 5
    ids = [add(old, name) for name in ("a", "b", "c", "d")]
    for sound_id, position in ((ids[2], 1), (ids[0], 2), (ids[3], 5)):
        old._conn.execute("UPDATE sounds SET position = ? WHERE id = ?", (position, sound_id))
    old.set_setting("board_message_id", "123")
    old.set_setting("other", "x")
    before = [dict(r) for r in old._conn.execute("SELECT * FROM sounds ORDER BY id")]
    old.close()
    monkeypatch.undo()

    upgraded = Database(path)
    assert upgraded.schema_version == len(MIGRATIONS)
    assert [s.id for s in upgraded.list_board("memes")] == [ids[2], ids[0], ids[3]]
    assert upgraded.list_board("rap") == []
    assert upgraded.get_sound(ids[1]).board is None  # type: ignore[union-attr]
    assert upgraded.get_setting("board_message_id") is None
    assert upgraded.get_setting("board_message_id:memes") == "123"
    assert upgraded.get_setting("other") == "x"
    after = [dict(r) for r in upgraded._conn.execute("SELECT * FROM sounds ORDER BY id")]
    assert [{k: v for k, v in r.items() if k != "board"} for r in after] == before
    _invariant(upgraded)
    upgraded.close()


def test_reopening_reconciles_board_with_position(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    path = tmp_path / "panda.db"
    first = Database(path)
    ids = [add(first, name) for name in ("kept", "off", "gained", "odd")]
    first.activate(ids[0], "rap")
    first.activate(ids[1], "memes")
    first.activate(ids[3], "sports")
    # What code that ignores `board` leaves behind.
    first._conn.execute("UPDATE sounds SET position = NULL WHERE id = ?", (ids[1],))
    first._conn.execute("UPDATE sounds SET position = 9 WHERE id = ?", (ids[2],))
    first._conn.execute("UPDATE sounds SET board = 'jazz' WHERE id = ?", (ids[3],))
    first.close()

    with caplog.at_level("WARNING", logger="panda.db"):
        db = Database(path)
    assert [db.get_sound(i).board for i in ids] == ["rap", None, "memes", "memes"]  # type: ignore[union-attr]
    _invariant(db)
    assert {m.getMessage()[:6] for m in caplog.records} == {"db: 1 ", "db: 2 "}
    caplog.clear()
    db.close()

    with caplog.at_level("WARNING", logger="panda.db"):
        Database(path).close()
    assert caplog.records == []


def test_board_queries_ignore_a_row_without_a_position(db: Database) -> None:
    sound_id = add(db, "ghost")
    db.activate(sound_id, "rap")
    db._conn.execute("UPDATE sounds SET position = NULL WHERE id = ?", (sound_id,))
    assert db.list_board("rap") == []
    assert db.count_board("rap") == 0


def test_activate_picks_the_board_and_sets_the_invariant(db: Database) -> None:
    a, b = add(db, "a"), add(db, "b")
    assert db.activate(a, "rap") == 1
    assert db.activate(b, "memes") == 1
    sound = db.get_sound(a)
    assert sound is not None and sound.board == "rap"
    assert [s.id for s in db.list_board("rap")] == [a]
    assert [s.id for s in db.list_active()] == [a, b]
    assert db.count_board("rap") == 1 and db.count_board("sports") == 0
    _invariant(db)


def test_unknown_board_is_a_value_error(db: Database) -> None:
    a = add(db, "a")
    with pytest.raises(ValueError):
        db.activate(a, "jazz")
    db.activate(a, "memes")
    with pytest.raises(ValueError):
        db.move_sound(a, "jazz")
    with pytest.raises(ValueError):
        db.list_board("jazz")
    with pytest.raises(ValueError):
        db.count_board("jazz")


def test_already_active_carries_its_board(db: Database) -> None:
    a = add(db, "a")
    db.activate(a, "movies")
    with pytest.raises(AlreadyActive) as exc:
        db.activate(a, "rap")
    assert exc.value.sound.board == "movies"


def test_capacity_is_per_board(db: Database) -> None:
    ids = [add(db, f"s{i}") for i in range(BOARD_SIZE + 2)]
    for sound_id in ids[:BOARD_SIZE]:
        db.activate(sound_id, "memes")
    assert db.activate(ids[BOARD_SIZE], "rap") == 1
    with pytest.raises(BoardFull) as exc:
        db.activate(ids[BOARD_SIZE + 1], "memes")
    assert exc.value.board == "memes" and exc.value.sound.id == ids[-1]
    assert db.count_board("memes") == BOARD_SIZE
    assert db.get_sound(ids[-1]).board is None  # type: ignore[union-attr]
    _invariant(db)


def test_move_appends_to_the_end_of_the_target(db: Database) -> None:
    a, b, c = add(db, "a"), add(db, "b"), add(db, "c")
    db.activate(a, "memes")
    db.activate(b, "rap")
    db.activate(c, "memes")
    assert db.move_sound(a, "rap") == 2
    assert [s.id for s in db.list_board("rap")] == [b, a]
    assert [s.id for s in db.list_board("memes")] == [c]
    moved = db.get_sound(a)
    assert moved is not None and moved.board == "rap"
    _invariant(db)


def test_move_errors(db: Database) -> None:
    a, b = add(db, "a"), add(db, "b")
    db.activate(a, "memes")
    with pytest.raises(SoundNotFound):
        db.move_sound(9999, "rap")
    with pytest.raises(NotActive):
        db.move_sound(b, "rap")
    with pytest.raises(AlreadyOnBoard) as same:
        db.move_sound(a, "memes")
    assert same.value.sound.id == a
    assert [s.id for s in db.list_board("memes")] == [a]


def test_move_into_a_full_board_is_refused(db: Database) -> None:
    for i in range(BOARD_SIZE):
        db.activate(add(db, f"s{i}"), "rap")
    a = add(db, "a")
    db.activate(a, "memes")
    with pytest.raises(BoardFull) as exc:
        db.move_sound(a, "rap")
    assert exc.value.board == "rap"
    moved = db.get_sound(a)
    assert moved is not None and moved.board == "memes"
    _invariant(db)


def test_deactivate_and_delete_keep_the_invariant(db: Database) -> None:
    a, b = add(db, "a"), add(db, "b")
    db.activate(a, "sports")
    db.activate(b, "sports")
    sound = db.deactivate(a)
    assert sound.board is None and sound.position is None
    got = db.get_sound(a)
    assert got is not None and got.board is None
    db.delete_sound(b)
    assert db.count_board("sports") == 0
    _invariant(db)


def test_rename_sound(db: Database) -> None:
    a = add(db, "old")
    db.activate(a, "rap")
    renamed = db.rename_sound(a, "New")
    assert renamed.name == "New" and renamed.board == "rap"
    assert db.get_sound(a) == renamed
    assert db.find_by_name("new") == renamed
    assert db.find_by_name("old") is None
    # The old name is free again.
    assert add(db, "OLD") != a
    _invariant(db)


def test_rename_to_a_name_another_sound_has(db: Database) -> None:
    a, b = add(db, "a"), add(db, "Taken")
    with pytest.raises(NameTaken) as exc:
        db.rename_sound(a, "TAKEN")
    assert exc.value.existing_name == "Taken"
    sound = db.get_sound(a)
    assert sound is not None and sound.name == "a"
    assert db.get_sound(b).name == "Taken"  # type: ignore[union-attr]


def test_rename_to_a_new_capitalization_of_its_own_name(db: Database) -> None:
    a = add(db, "bonk")
    assert db.rename_sound(a, "BONK").name == "BONK"
    assert db.find_by_name("bonk").name == "BONK"  # type: ignore[union-attr]


def test_rename_missing_sound(db: Database) -> None:
    with pytest.raises(SoundNotFound):
        db.rename_sound(9999, "x")


def test_rename_race_on_the_unique_constraint(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    a = add(db, "a")
    add(db, "Taken")
    monkeypatch.setattr(db, "find_by_name", lambda name: None)
    with pytest.raises(NameTaken):
        db.rename_sound(a, "taken")


def test_delete_setting(db: Database) -> None:
    db.set_setting("k", "v")
    db.delete_setting("k")
    assert db.get_setting("k") is None
    db.delete_setting("k")


def test_search_by_adder(db: Database) -> None:
    mine, theirs = add(db, "mine", added_by=5), add(db, "theirs", added_by=6)
    assert [s.id for s in db.search("", added_by=5)] == [mine]
    assert [s.id for s in db.search("")] == [mine, theirs]


def test_the_blackjack_migration_only_adds_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:-1])
    old = Database(path)
    old.bamboo_add(7, 500, "test", 0)
    before = old._conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
    old.close()
    monkeypatch.undo()

    upgraded = Database(path)
    after = upgraded._conn.execute("SELECT sql FROM sqlite_master ORDER BY name").fetchall()
    assert {r[0] for r in before} <= {r[0] for r in after}
    assert upgraded.bamboo_balance(7) == 500
    assert upgraded.blackjack_stakes() == [] and upgraded.blackjack_stake(7) is None
    with upgraded.transaction():
        upgraded.set_blackjack_stake(7, 200, 100, 1)
        upgraded.add_blackjack_result(7, 5, 100, 300)
    assert upgraded.blackjack_stake(7) == (200, 100)
    assert upgraded.blackjack_net(5, 6) == [(7, 200)]
    assert upgraded.blackjack_net(0, 5) == []
    upgraded.close()
