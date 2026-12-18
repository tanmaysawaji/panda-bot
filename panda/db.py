"""The database: one SQLite connection, migrations, and every query Panda runs.

A single `Database` object is created at startup and shared. It uses stdlib
`sqlite3` synchronously on the event loop: the data is a
few dozen rows and every query is sub-millisecond.

Rows come back as frozen `Sound` dataclasses so callers never touch cursors.
Failures that the command layer turns into user replies are distinct
exceptions (`SoundNotFound`, `AlreadyActive`, `NotActive`, `BoardFull`, and
`validate.NameTaken`); the wording for them lives with the commands.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from .validate import NameTaken, name_key

BOARD_SIZE = 25

# Applied in order; PRAGMA user_version records how many have run. Append only:
# editing a shipped entry would leave existing databases on the old shape.
MIGRATIONS: tuple[str, ...] = (
    """
    CREATE TABLE sounds (
      id          INTEGER PRIMARY KEY AUTOINCREMENT,
      name        TEXT    NOT NULL,
      name_key    TEXT    NOT NULL UNIQUE,
      emoji       TEXT    NOT NULL,
      duration_ms INTEGER NOT NULL,
      added_by    INTEGER NOT NULL,
      added_at    TEXT    NOT NULL,
      position    INTEGER UNIQUE
    );

    CREATE TABLE settings (
      key   TEXT PRIMARY KEY,
      value TEXT NOT NULL
    );
    """,
    """
    CREATE TABLE entrances (
      user_id  INTEGER PRIMARY KEY,
      sound_id INTEGER NOT NULL REFERENCES sounds(id) ON DELETE CASCADE
    );
    """,
)


class SoundNotFound(LookupError):
    """No sound has the given id (never existed, or was removed)."""

    def __init__(self, sound_id: int) -> None:
        super().__init__(f"no sound with id {sound_id}")
        self.sound_id = sound_id


class AlreadyActive(Exception):
    """`activate` on a sound that is already on the board."""

    def __init__(self, sound: Sound) -> None:
        super().__init__(f"sound {sound.id} is already on the board")
        self.sound = sound


class NotActive(Exception):
    """`deactivate` on a sound that is not on the board."""

    def __init__(self, sound: Sound) -> None:
        super().__init__(f"sound {sound.id} is not on the board")
        self.sound = sound


class BoardFull(Exception):
    """`activate` when `BOARD_SIZE` sounds are already on the board."""

    def __init__(self, sound: Sound) -> None:
        super().__init__(f"board is full; cannot activate sound {sound.id}")
        self.sound = sound


@dataclass(frozen=True)
class Sound:
    id: int
    name: str
    emoji: str
    duration_ms: int
    added_by: int
    """Discord user id of whoever ran /add_sound."""
    added_at: datetime
    """Timezone-aware, UTC."""
    position: int | None
    """Board order; None when the sound is not on the board."""

    @property
    def active(self) -> bool:
        return self.position is not None

    @property
    def duration_s(self) -> float:
        """Seconds, for the `{d:.1f}s` displays."""
        return self.duration_ms / 1000

    @classmethod
    def _from_row(cls, row: sqlite3.Row) -> Sound:
        return cls(
            id=row["id"],
            name=row["name"],
            emoji=row["emoji"],
            duration_ms=row["duration_ms"],
            added_by=row["added_by"],
            added_at=datetime.fromisoformat(row["added_at"]),
            position=row["position"],
        )


class Database:
    """Panda's single SQLite connection. Opening it applies pending migrations."""

    def __init__(self, path: Path | str) -> None:
        """Open (creating if needed) the database at `path`.

        `":memory:"` works too, which is what the tests use for speed.
        """
        # Autocommit plus explicit BEGIN: sqlite3's implicit transactions
        # behave differently across Python versions.
        self._conn = sqlite3.connect(str(path), isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._conn.execute("PRAGMA busy_timeout=5000")
        self._migrate()

    def close(self) -> None:
        self._conn.close()

    @property
    def schema_version(self) -> int:
        """The number of migrations applied."""
        return self._conn.execute("PRAGMA user_version").fetchone()[0]

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        # IMMEDIATE takes the write lock up front, so a read-then-write (the
        # board count before assigning a position) cannot interleave.
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield self._conn
        except BaseException:
            self._conn.execute("ROLLBACK")
            raise
        self._conn.execute("COMMIT")

    def _migrate(self) -> None:
        current = self.schema_version
        for version, script in enumerate(MIGRATIONS[current:], start=current + 1):
            # executescript would COMMIT first and break atomicity, so run the
            # statements one by one inside our own transaction.
            with self._transaction() as conn:
                for statement in _split_sql(script):
                    conn.execute(statement)
                conn.execute(f"PRAGMA user_version = {version}")

    def add_sound(
        self,
        *,
        name: str,
        emoji: str,
        duration_ms: int,
        added_by: int,
        added_at: datetime | None = None,
    ) -> int:
        """Insert an inactive sound and return its id.

        `name` should already have been through `validate.clean_name`. Raises
        `validate.NameTaken` (carrying the existing sound's name as stored) if
        its `validate.name_key` matches another sound's. Ids are never reused.
        """
        when = (added_at or datetime.now(timezone.utc)).astimezone(timezone.utc)
        try:
            cursor = self._conn.execute(
                "INSERT INTO sounds"
                " (name, name_key, emoji, duration_ms, added_by, added_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (name, name_key(name), emoji, duration_ms, added_by, when.isoformat()),
            )
        except sqlite3.IntegrityError as exc:
            if "sounds.name_key" not in str(exc):
                raise
            existing = self.find_by_name(name)
            raise NameTaken(existing.name if existing else name) from exc
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def get_sound(self, sound_id: int) -> Sound | None:
        row = self._conn.execute(
            "SELECT * FROM sounds WHERE id = ?", (sound_id,)
        ).fetchone()
        return Sound._from_row(row) if row else None

    def find_by_name(self, name: str) -> Sound | None:
        """The sound whose name matches under `validate.name_key`, if any."""
        row = self._conn.execute(
            "SELECT * FROM sounds WHERE name_key = ?", (name_key(name),)
        ).fetchone()
        return Sound._from_row(row) if row else None

    def list_active(self) -> list[Sound]:
        """Sounds on the board, in board order."""
        rows = self._conn.execute(
            "SELECT * FROM sounds WHERE position IS NOT NULL ORDER BY position"
        ).fetchall()
        return [Sound._from_row(r) for r in rows]

    def list_inactive(self) -> list[Sound]:
        """Sounds off the board, newest first."""
        rows = self._conn.execute(
            "SELECT * FROM sounds WHERE position IS NULL"
            " ORDER BY added_at DESC, id DESC"
        ).fetchall()
        return [Sound._from_row(r) for r in rows]

    def count_active(self) -> int:
        return self._conn.execute(
            "SELECT COUNT(*) FROM sounds WHERE position IS NOT NULL"
        ).fetchone()[0]

    def search(
        self, query: str, *, active: bool | None = None, limit: int = 25
    ) -> list[Sound]:
        """Sounds whose name contains `query`, for autocomplete.

        Matching uses `validate.name_key` on both sides, so it ignores case and
        Unicode encoding the same way uniqueness does. `active` restricts to
        sounds on (True) or off (False) the board; None means all. Results are
        ordered by key. An empty query matches all.
        """
        sql = "SELECT * FROM sounds WHERE instr(name_key, ?) > 0"
        if active is True:
            sql += " AND position IS NOT NULL"
        elif active is False:
            sql += " AND position IS NULL"
        sql += " ORDER BY name_key, id LIMIT ?"
        rows = self._conn.execute(sql, (name_key(query.strip()), max(limit, 0)))
        return [Sound._from_row(r) for r in rows]

    def activate(self, sound_id: int) -> int:
        """Append the sound to the end of the board; return the new board count.

        Raises `SoundNotFound`, `AlreadyActive` or `BoardFull`. The count check
        and the position assignment run in one transaction.
        """
        with self._transaction() as conn:
            sound = self.get_sound(sound_id)
            if sound is None:
                raise SoundNotFound(sound_id)
            if sound.active:
                raise AlreadyActive(sound)
            count = self.count_active()
            if count >= BOARD_SIZE:
                raise BoardFull(sound)
            conn.execute(
                "UPDATE sounds SET position ="
                " (SELECT COALESCE(MAX(position), 0) + 1 FROM sounds)"
                " WHERE id = ?",
                (sound_id,),
            )
        return count + 1

    def deactivate(self, sound_id: int) -> Sound:
        """Take the sound off the board, keeping it; return it as it now is.

        Raises `SoundNotFound` or `NotActive`.
        """
        with self._transaction() as conn:
            sound = self.get_sound(sound_id)
            if sound is None:
                raise SoundNotFound(sound_id)
            if not sound.active:
                raise NotActive(sound)
            conn.execute("UPDATE sounds SET position = NULL WHERE id = ?", (sound_id,))
        return replace(sound, position=None)

    def delete_sound(self, sound_id: int) -> Sound:
        """Delete the row and return it as it was, so the caller can tell
        whether it was on the board. The .ogg file is the caller's job.

        Raises `SoundNotFound`.
        """
        with self._transaction() as conn:
            sound = self.get_sound(sound_id)
            if sound is None:
                raise SoundNotFound(sound_id)
            conn.execute("DELETE FROM sounds WHERE id = ?", (sound_id,))
        return sound

    def set_entrance(self, user_id: int, sound_id: int) -> None:
        """Make `sound_id` the entrance sound of `user_id`, replacing any other.

        Raises `SoundNotFound` if there is no such sound.
        """
        try:
            self._conn.execute(
                "INSERT INTO entrances (user_id, sound_id) VALUES (?, ?)"
                " ON CONFLICT (user_id) DO UPDATE SET sound_id = excluded.sound_id",
                (user_id, sound_id),
            )
        except sqlite3.IntegrityError as exc:
            if "FOREIGN KEY" not in str(exc):
                raise
            raise SoundNotFound(sound_id) from exc

    def clear_entrance(self, user_id: int) -> bool:
        """Remove the user's entrance sound. False if they had none."""
        cursor = self._conn.execute("DELETE FROM entrances WHERE user_id = ?", (user_id,))
        return cursor.rowcount > 0

    def get_entrance(self, user_id: int) -> Sound | None:
        """The user's entrance sound, or None if they have none.

        Removing a sound deletes the entrances pointing at it, so this never
        returns a sound that is gone.
        """
        row = self._conn.execute(
            "SELECT sounds.* FROM entrances JOIN sounds ON sounds.id = entrances.sound_id"
            " WHERE entrances.user_id = ?",
            (user_id,),
        ).fetchone()
        return Sound._from_row(row) if row else None

    def get_setting(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def _split_sql(script: str) -> list[str]:
    """Split a migration into statements. Migrations must not put `;` in
    string literals or triggers, which keeps this naive split correct."""
    return [s.strip() for s in script.split(";") if s.strip()]
