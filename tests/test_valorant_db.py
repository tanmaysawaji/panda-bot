"""db.py, Valorant part: migration 3 and the link, rank, snapshot and match queries."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from panda import db as db_module
from panda.db import MIGRATIONS, Database, RiotIdTaken

DAY = 24 * 3600
NOW = 2_000_000_000


@pytest.fixture
def db(tmp_path: Path) -> Iterator[Database]:
    database = Database(tmp_path / "panda.db")
    yield database
    database.close()


def link(db: Database, user_id: int = 1, puuid: str = "p1", **kwargs: object) -> None:
    db.link_valorant(
        user_id,
        puuid=puuid,
        name=str(kwargs.get("name", "Name")),
        tag=str(kwargs.get("tag", "TAG")),
        region="eu",
        linked_at=int(kwargs.get("linked_at", NOW)),  # type: ignore[call-overload]
        match_ids=kwargs.get("match_ids", ()),  # type: ignore[arg-type]
    )


def rank(db: Database, user_id: int, elo: int, now: int, *, tier: int = 20, rr: int = 10) -> bool:
    return db.update_valorant_rank(
        user_id, tier=tier, tier_name=f"T{tier}", rr=rr, elo=elo, now=now
    )


def test_migration_3_on_a_database_at_version_2_with_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "panda.db"
    monkeypatch.setattr(db_module, "MIGRATIONS", MIGRATIONS[:2])
    old = Database(path)
    assert old.schema_version == 2
    sound = old.add_sound(name="kept", emoji="🔨", duration_ms=900, added_by=1)
    old._conn.execute("UPDATE sounds SET position = 1 WHERE id = ?", (sound,))
    old.set_entrance(7, sound)
    old.set_setting("board_message_id", "123")
    old.close()
    monkeypatch.undo()

    upgraded = Database(path)
    assert upgraded.schema_version == len(MIGRATIONS)
    found = upgraded.get_sound(sound)
    assert found is not None and found.name == "kept" and found.position == 1
    assert upgraded.get_entrance(7) == found
    assert upgraded.get_setting("board_message_id:memes") == "123"
    link(upgraded)
    assert upgraded.get_valorant_link(1) is not None
    upgraded.close()


def test_a_new_link_starts_unranked(db: Database) -> None:
    link(db, name="Panda", tag="EUW")
    stored = db.get_valorant_link(1)
    assert stored is not None
    assert (stored.riot_id, stored.region, stored.linked_at) == ("Panda#EUW", "eu", NOW)
    assert stored.tier is None and stored.rr is None and stored.elo is None


def test_linking_again_replaces_your_own_link_and_its_snapshots(db: Database) -> None:
    link(db, puuid="old")
    rank(db, 1, 1000, NOW)
    link(db, puuid="new", name="Other")
    assert [l.puuid for l in db.list_valorant_links()] == ["new"]
    assert db.valorant_elo_change(1, NOW) is None


def test_relinking_the_same_account_is_fine(db: Database) -> None:
    link(db, puuid="p")
    link(db, puuid="p", name="Renamed")
    assert db.get_valorant_link(1).name == "Renamed"  # type: ignore[union-attr]


def test_an_account_linked_to_someone_else_is_refused_and_changes_nothing(db: Database) -> None:
    link(db, 1, "shared")
    link(db, 2, "mine")
    with pytest.raises(RiotIdTaken):
        link(db, 2, "shared")
    assert db.get_valorant_link(1).puuid == "shared"  # type: ignore[union-attr]
    assert db.get_valorant_link(2).puuid == "mine"  # type: ignore[union-attr]


def test_link_records_current_matches_as_seen(db: Database) -> None:
    link(db, match_ids=["m1", "m2"])
    assert db.has_valorant_match("m1") and db.has_valorant_match("m2")
    assert not db.has_valorant_match("m3")


def test_unlink_deletes_the_link_and_snapshots_but_keeps_matches(db: Database) -> None:
    link(db, match_ids=["m1"])
    rank(db, 1, 1000, NOW)
    gone = db.unlink_valorant(1)
    assert gone is not None and gone.puuid == "p1"
    assert db.get_valorant_link(1) is None
    assert db._conn.execute("SELECT COUNT(*) FROM valorant_elo").fetchone()[0] == 0
    assert db.has_valorant_match("m1")
    assert db.unlink_valorant(1) is None


def test_links_list_oldest_first(db: Database) -> None:
    link(db, 2, "b", linked_at=NOW + 5)
    link(db, 1, "a", linked_at=NOW)
    assert [l.user_id for l in db.list_valorant_links()] == [1, 2]


def test_update_rank_reports_changes_and_snapshots_only_when_elo_moves(db: Database) -> None:
    link(db)
    assert rank(db, 1, 1000, NOW) is True
    assert rank(db, 1, 1000, NOW + 100) is False
    assert rank(db, 1, 1015, NOW + 200, rr=25) is True
    rows = db._conn.execute("SELECT at, elo FROM valorant_elo ORDER BY at").fetchall()
    assert [(r["at"], r["elo"]) for r in rows] == [(NOW, 1000), (NOW + 200, 1015)]
    stored = db.get_valorant_link(1)
    assert stored is not None and (stored.rr, stored.rank_updated_at) == (25, NOW + 200)


def test_a_missing_peak_keeps_the_stored_one(db: Database) -> None:
    link(db)
    db.update_valorant_rank(1, tier=20, tier_name="T", rr=1, elo=1, now=NOW, peak_tier_name="Ascendant 1")
    rank(db, 1, 2, NOW + 1)
    assert db.get_valorant_link(1).peak_tier_name == "Ascendant 1"  # type: ignore[union-attr]


def test_the_peak_rises_with_a_higher_current_rank(db: Database) -> None:
    link(db)
    db.update_valorant_rank(
        1, tier=15, tier_name="Plat 1", rr=1, elo=1, now=NOW,
        peak_tier_name="Plat 3", peak_tier=17,
    )  # fmt: skip
    db.update_valorant_rank(1, tier=16, tier_name="Plat 2", rr=1, elo=2, now=NOW + 1)
    assert db.get_valorant_link(1).peak_tier_name == "Plat 3"  # type: ignore[union-attr]
    db.update_valorant_rank(1, tier=18, tier_name="Diamond 1", rr=1, elo=3, now=NOW + 2)
    stored = db.get_valorant_link(1)
    assert stored is not None and (stored.peak_tier_name, stored.peak_tier) == ("Diamond 1", 18)


def test_unranked_update_stores_nulls_without_a_snapshot(db: Database) -> None:
    link(db)
    db.update_valorant_rank(1, tier=None, tier_name=None, rr=None, elo=None, now=NOW)
    assert db._conn.execute("SELECT COUNT(*) FROM valorant_elo").fetchone()[0] == 0
    assert db.valorant_elo_change(1, NOW) is None


def test_snapshots_older_than_8_days_are_pruned_except_the_newest_before_the_cutoff(
    db: Database,
) -> None:
    link(db, linked_at=NOW - 20 * DAY)
    rank(db, 1, 900, NOW - 12 * DAY)
    rank(db, 1, 1000, NOW - 10 * DAY)
    rank(db, 1, 1010, NOW - 7 * DAY)
    rank(db, 1, 1020, NOW)
    ats = [r["at"] for r in db._conn.execute("SELECT at FROM valorant_elo ORDER BY at")]
    assert ats == [NOW - 10 * DAY, NOW - 7 * DAY, NOW]


def test_the_seven_day_change_survives_a_prune_while_the_player_is_idle(db: Database) -> None:
    link(db, linked_at=NOW - 20 * DAY)
    rank(db, 1, 1200, NOW - 12 * DAY)
    rank(db, 1, 1250, NOW - 2 * DAY)
    # Nothing moved since, but the prune on each poll must keep the 1200 baseline.
    for hours in range(48):
        rank(db, 1, 1250, NOW - 2 * DAY + hours * 3600)
    rank(db, 1, 1250, NOW)
    assert db.valorant_elo_change(1, NOW) == 50


def test_pruning_keeps_each_members_own_baseline(db: Database) -> None:
    link(db, 1, "p1", linked_at=NOW - 30 * DAY)
    link(db, 2, "p2", linked_at=NOW - 30 * DAY)
    rank(db, 1, 1000, NOW - 20 * DAY)
    rank(db, 2, 2000, NOW - 15 * DAY)
    rank(db, 1, 1100, NOW)
    rank(db, 2, 2100, NOW)
    assert db.valorant_elo_change(1, NOW) == 100
    assert db.valorant_elo_change(2, NOW) == 100


def test_seven_day_change_uses_the_latest_snapshot_at_or_before_a_week_ago(db: Database) -> None:
    link(db, linked_at=NOW - 30 * DAY)
    rank(db, 1, 900, NOW - 7 * DAY - 3600)
    rank(db, 1, 1000, NOW - 7 * DAY)
    rank(db, 1, 1100, NOW - 3 * DAY)
    rank(db, 1, 1130, NOW)
    # Base is the snapshot exactly a week old (1000), not the older one or a newer one.
    assert db.valorant_elo_change(1, NOW) == 130


def test_seven_day_change_for_a_recent_link_compares_with_the_oldest_snapshot(db: Database) -> None:
    link(db, linked_at=NOW - DAY)
    rank(db, 1, 1000, NOW - DAY)
    rank(db, 1, 1040, NOW - 100)
    rank(db, 1, 1050, NOW)
    assert db.valorant_elo_change(1, NOW) == 50


def test_identity_refresh(db: Database) -> None:
    link(db, name="Old", tag="AAA")
    assert db.update_valorant_identity(1, "New", "BBB") is True
    assert db.update_valorant_identity(1, "New", "BBB") is False
    assert db.get_valorant_link(1).riot_id == "New#BBB"  # type: ignore[union-attr]


def test_recording_a_match_twice_says_so_the_second_time(db: Database) -> None:
    assert db.record_valorant_match("m", NOW) is True
    assert db.record_valorant_match("m", NOW + 1) is False
    db.set_valorant_match_message("m", 99)
    assert db.get_valorant_match_message("m") == 99
    assert db.get_valorant_match_message("other") is None
