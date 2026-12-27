"""The database: one SQLite connection, migrations, and every query Panda runs.

A single `Database` object is created at startup and shared. It uses stdlib
`sqlite3` synchronously on the event loop: the data is a
few dozen rows and every query is sub-millisecond.

Rows come back as frozen `Sound` dataclasses so callers never touch cursors.
Failures that the command layer turns into user replies are distinct
exceptions (`SoundNotFound`, `AlreadyActive`, `NotActive`, `AlreadyOnBoard`, `BoardFull`,
and `validate.NameTaken`); the wording for them lives with the commands.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path

from .validate import NameTaken, name_key

log = logging.getLogger(__name__)

BOARD_SIZE = 25
"""Sounds per board."""
BOARDS: tuple[str, ...] = ("memes", "movies", "rap", "sports")
"""Board keys in display order, top to bottom."""
BOARD_NAMES = {"memes": "Memes", "movies": "Movies", "rap": "Rap", "sports": "Sports"}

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
    """
    CREATE TABLE valorant_links (
      user_id   INTEGER PRIMARY KEY,
      puuid     TEXT NOT NULL UNIQUE,
      name      TEXT NOT NULL,
      tag       TEXT NOT NULL,
      region    TEXT NOT NULL,
      linked_at INTEGER NOT NULL,
      tier      INTEGER,
      tier_name TEXT,
      rr        INTEGER,
      elo       INTEGER,
      peak_tier_name  TEXT,
      peak_tier       INTEGER,
      rank_updated_at INTEGER
    );

    CREATE TABLE valorant_elo (
      user_id INTEGER NOT NULL REFERENCES valorant_links(user_id) ON DELETE CASCADE,
      at      INTEGER NOT NULL,
      elo     INTEGER NOT NULL,
      PRIMARY KEY (user_id, at)
    );

    CREATE TABLE valorant_matches (
      match_id   TEXT PRIMARY KEY,
      seen_at    INTEGER NOT NULL,
      message_id INTEGER
    );
    """,
    """
    CREATE TABLE quotes (
      id          INTEGER PRIMARY KEY AUTOINCREMENT,
      text        TEXT NOT NULL,
      quoted_id   INTEGER NOT NULL,
      quoted_name TEXT NOT NULL,
      added_by    INTEGER NOT NULL,
      added_at    INTEGER NOT NULL
    );

    CREATE TABLE quote_months (
      month     TEXT PRIMARY KEY,
      quote_id  INTEGER,
      posted_at INTEGER NOT NULL
    );
    """,
    """
    CREATE TABLE event_reminders (
      event_id INTEGER NOT NULL,
      start_at INTEGER NOT NULL,
      sent_at  INTEGER NOT NULL,
      PRIMARY KEY (event_id, start_at)
    );
    """,
    """
    ALTER TABLE sounds ADD COLUMN board TEXT;
    UPDATE sounds SET board = 'memes' WHERE position IS NOT NULL;
    UPDATE settings SET key = 'board_message_id:memes' WHERE key = 'board_message_id'
    """,
    """
    CREATE TABLE birthdays (
      user_id INTEGER PRIMARY KEY,
      month   INTEGER NOT NULL,
      day     INTEGER NOT NULL,
      set_at  INTEGER NOT NULL
    );
    CREATE TABLE birthday_posts (
      celebrated_on TEXT    NOT NULL,
      user_id       INTEGER NOT NULL,
      posted_at     INTEGER NOT NULL,
      PRIMARY KEY (celebrated_on, user_id)
    );
    """,
    """
    CREATE TABLE reminders (
      id         INTEGER PRIMARY KEY,
      user_id    INTEGER NOT NULL,
      due_at     INTEGER NOT NULL,
      text       TEXT    NOT NULL,
      created_at INTEGER NOT NULL,
      sent_at    INTEGER
    );
    CREATE INDEX reminders_by_due ON reminders (sent_at, due_at)
    """,
    """
    CREATE TABLE activity_daily (
      user_id       INTEGER NOT NULL,
      day           TEXT    NOT NULL,
      voice_seconds INTEGER NOT NULL DEFAULT 0,
      messages      INTEGER NOT NULL DEFAULT 0,
      PRIMARY KEY (user_id, day)
    );
    CREATE TABLE activity_last_message (
      user_id INTEGER PRIMARY KEY,
      at      INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE game_daily (
      user_id INTEGER NOT NULL,
      game    TEXT    NOT NULL,
      day     TEXT    NOT NULL,
      seconds INTEGER NOT NULL,
      PRIMARY KEY (user_id, game, day)
    );
    CREATE TABLE games_optout (
      user_id INTEGER PRIMARY KEY,
      at      INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE sound_clicks (
      sound_id INTEGER NOT NULL,
      day      TEXT    NOT NULL,
      clicks   INTEGER NOT NULL,
      PRIMARY KEY (sound_id, day)
    );
    CREATE TABLE valorant_results (
      match_id TEXT    NOT NULL,
      user_id  INTEGER NOT NULL,
      won      INTEGER NOT NULL,
      at       INTEGER NOT NULL,
      PRIMARY KEY (match_id, user_id)
    );
    CREATE TABLE recap_weeks (
      week      TEXT PRIMARY KEY,
      posted_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE bamboo_balances (
      user_id INTEGER PRIMARY KEY,
      balance INTEGER NOT NULL CHECK (balance >= 0)
    );
    CREATE TABLE bamboo_ledger (
      id      INTEGER PRIMARY KEY,
      user_id INTEGER NOT NULL,
      delta   INTEGER NOT NULL,
      reason  TEXT    NOT NULL,
      at      INTEGER NOT NULL
    );
    CREATE INDEX bamboo_ledger_by_user ON bamboo_ledger (user_id);
    CREATE TABLE bamboo_daily (
      user_id INTEGER NOT NULL,
      day     TEXT    NOT NULL,
      PRIMARY KEY (user_id, day)
    );
    INSERT INTO bamboo_balances (user_id, balance)
      SELECT user_id, (SUM(voice_seconds) / 60 + SUM(messages)) * 10
      FROM activity_daily GROUP BY user_id
      HAVING SUM(voice_seconds) / 60 + SUM(messages) > 0;
    INSERT INTO bamboo_ledger (user_id, delta, reason, at)
      SELECT user_id, balance, 'switch-over', CAST(strftime('%s', 'now') AS INTEGER)
      FROM bamboo_balances;
    UPDATE settings SET key = 'tier_role_id:Hustler' WHERE key = 'tier_role_id:Grinder'
      AND NOT EXISTS (SELECT 1 FROM settings WHERE key = 'tier_role_id:Hustler')
    """,
    """
    CREATE TABLE stocks (
      id        INTEGER PRIMARY KEY,
      name      TEXT    NOT NULL,
      kind      TEXT    NOT NULL CHECK (kind IN ('stable', 'tech', 'meme')),
      mystery   INTEGER NOT NULL,
      slot      INTEGER NOT NULL CHECK (slot BETWEEN 0 AND 19),
      price     REAL    NOT NULL,
      state     TEXT    NOT NULL,
      listed_at INTEGER NOT NULL,
      buyout_at INTEGER,
      ended_at  INTEGER,
      end_kind  TEXT    CHECK (end_kind IN ('died', 'bought'))
    );
    CREATE UNIQUE INDEX stocks_live_slot ON stocks (slot) WHERE ended_at IS NULL;
    CREATE TABLE stock_prices (
      stock_id INTEGER NOT NULL,
      hour     INTEGER NOT NULL,
      price    REAL    NOT NULL,
      PRIMARY KEY (stock_id, hour)
    );
    CREATE TABLE stock_holdings (
      user_id  INTEGER NOT NULL,
      stock_id INTEGER NOT NULL,
      shares   REAL    NOT NULL CHECK (shares > 0),
      put_in   INTEGER NOT NULL CHECK (put_in >= 0),
      PRIMARY KEY (user_id, stock_id)
    );
    CREATE TABLE stock_trades (
      id       INTEGER PRIMARY KEY,
      user_id  INTEGER NOT NULL,
      stock_id INTEGER NOT NULL,
      kind     TEXT    NOT NULL CHECK (kind IN ('buy', 'sell', 'buyout', 'wipeout')),
      bamboo   INTEGER NOT NULL,
      shares   REAL    NOT NULL,
      price    REAL    NOT NULL,
      at       INTEGER NOT NULL,
      nonce    TEXT    UNIQUE
    );
    CREATE INDEX stock_trades_by_time ON stock_trades (at);
    CREATE TABLE stock_week_values (
      week    TEXT    NOT NULL,
      user_id INTEGER NOT NULL,
      value   INTEGER NOT NULL,
      PRIMARY KEY (week, user_id)
    );
    CREATE TABLE stock_pending (
      id       INTEGER PRIMARY KEY,
      kind     TEXT    NOT NULL CHECK (kind IN ('rumor', 'shock')),
      stock_id INTEGER,
      good     INTEGER,
      due_hour INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE headline_uses (
      line_key TEXT    PRIMARY KEY,
      uses     INTEGER NOT NULL
    );
    CREATE TABLE stock_news (
      id        INTEGER PRIMARY KEY,
      day       TEXT    UNIQUE,
      text      TEXT    NOT NULL,
      at        INTEGER NOT NULL,
      tried_at  INTEGER,
      done_at   INTEGER
    );
    CREATE TABLE stock_events (
      id       INTEGER PRIMARY KEY,
      kind     TEXT    NOT NULL,
      stock_id INTEGER,
      good     INTEGER,
      hour     INTEGER NOT NULL,
      paper_id INTEGER
    );
    CREATE INDEX stock_events_by_paper ON stock_events (paper_id)
    """,
    """
    CREATE TABLE bamboo_ranks (
      user_id INTEGER PRIMARY KEY,
      tier    TEXT,
      total   INTEGER NOT NULL DEFAULT 0
    )
    """,
    """
    CREATE TABLE bamboo_messages (
      message_id INTEGER PRIMARY KEY,
      user_id    INTEGER NOT NULL,
      at         INTEGER NOT NULL
    );
    CREATE INDEX bamboo_messages_by_user ON bamboo_messages (user_id, at);
    CREATE TABLE welcomes (
      user_id   INTEGER NOT NULL,
      joined_at INTEGER NOT NULL,
      what      TEXT    NOT NULL,
      PRIMARY KEY (user_id, joined_at, what)
    )
    """,
    """
    CREATE TABLE blackjack_bets (
      user_id   INTEGER PRIMARY KEY,
      stake     INTEGER NOT NULL,
      first_bet INTEGER NOT NULL,
      placed_at INTEGER NOT NULL
    );
    CREATE TABLE blackjack_results (
      id      INTEGER PRIMARY KEY,
      user_id INTEGER NOT NULL,
      at      INTEGER NOT NULL,
      staked  INTEGER NOT NULL,
      paid    INTEGER NOT NULL
    );
    CREATE INDEX blackjack_results_by_time ON blackjack_results (at)
    """,
)

ELO_KEEP_S = 8 * 24 * 3600

# The newest ledger row and market hour this version wrote. An older version, run after
# a rollback, writes past them without moving them.
OWN_LEDGER_KEY = "own_ledger_id"
OWN_MARKET_HOUR_KEY = "own_market_hour"
# The latest moment an older version is known to have been running.
OLDER_UNTIL_KEY = "older_version_until"


StepPay = Callable[[int, int], int]
"""(how many already counted that day, how many more) to the bamboo for those more."""


class RiotIdTaken(Exception):
    """`link_valorant` for a Riot account another member already linked."""


class SoundNotFound(LookupError):
    """No sound has the given id (never existed, or was removed)."""

    def __init__(self, sound_id: int) -> None:
        super().__init__(f"no sound with id {sound_id}")
        self.sound_id = sound_id


class AlreadyActive(Exception):
    """`activate` on a sound that is already on a board (`sound.board`)."""

    def __init__(self, sound: Sound) -> None:
        super().__init__(f"sound {sound.id} is already on the board")
        self.sound = sound


class NotActive(Exception):
    """`deactivate` on a sound that is not on the board."""

    def __init__(self, sound: Sound) -> None:
        super().__init__(f"sound {sound.id} is not on the board")
        self.sound = sound


class AlreadyOnBoard(Exception):
    """`move_sound` to the board the sound is already on."""

    def __init__(self, sound: Sound) -> None:
        super().__init__(f"sound {sound.id} is already on {sound.board}")
        self.sound = sound


class BoardFull(Exception):
    """`activate` or `move_sound` when the target already holds `BOARD_SIZE` sounds."""

    def __init__(self, sound: Sound, board: str) -> None:
        super().__init__(f"{board} is full; cannot place sound {sound.id}")
        self.sound = sound
        self.board = board


@dataclass(frozen=True)
class Sound:
    id: int
    name: str
    emoji: str
    duration_ms: int
    added_by: int
    """Discord user id of whoever ran /soundboard add."""
    added_at: datetime
    """Timezone-aware, UTC."""
    position: int | None
    """Order among all boards; None when the sound is not on a board."""
    board: str | None = None
    """The board key (see `BOARDS`); None exactly when `position` is."""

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
            board=row["board"],
        )


@dataclass(frozen=True)
class ValorantLink:
    """A member's linked Riot account and the rank last seen for it."""

    user_id: int
    puuid: str
    name: str
    tag: str
    region: str
    linked_at: int
    """Unix seconds."""
    tier: int | None
    tier_name: str | None
    rr: int | None
    elo: int | None
    peak_tier_name: str | None
    rank_updated_at: int | None
    peak_tier: int | None = None

    @property
    def riot_id(self) -> str:
        return f"{self.name}#{self.tag}"

    @classmethod
    def _from_row(cls, row: sqlite3.Row) -> ValorantLink:
        return cls(**{key: row[key] for key in row.keys()})


@dataclass(frozen=True)
class Reminder:
    """A reminder someone set for themselves. `text` is stored as cleaned, never pre-escaped."""

    id: int
    user_id: int
    due_at: int
    """Unix seconds."""
    text: str


@dataclass(frozen=True)
class Quote:
    """A saved quote. `text` is stored as typed (cleaned), never pre-escaped."""

    id: int
    text: str
    quoted_id: int
    quoted_name: str
    """The quoted member's last known display name."""
    added_by: int
    added_at: int
    """Unix seconds."""

    @classmethod
    def _from_row(cls, row: sqlite3.Row) -> Quote:
        return cls(**dict(row))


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
        self._reconcile_boards()
        self._note_older_version()

    def _note_older_version(self) -> None:
        """Store how late an older version ran since this one last did, going by what
        it wrote. Called at open, before anything here writes."""
        if not self._conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name = 'bamboo_ledger'"
        ).fetchone():
            return
        newest = self._conn.execute("SELECT COALESCE(MAX(id), 0) AS i FROM bamboo_ledger")
        top = newest.fetchone()["i"]
        own = self.get_setting(OWN_LEDGER_KEY)
        hour = self.get_setting("stock_last_hour")
        own_hour = self.get_setting(OWN_MARKET_HOUR_KEY)
        seen: list[int] = []
        if own is not None and top > int(own):
            row = self._conn.execute(
                "SELECT MAX(at) AS at FROM bamboo_ledger WHERE id > ?", (int(own),)
            ).fetchone()
            seen.append(row["at"])
        if hour is not None and own_hour is not None and int(hour) > int(own_hour):
            seen.append(int(hour) * 3600)
        with self._transaction():
            if seen:
                until = max(seen)
                self.set_setting(OLDER_UNTIL_KEY, str(until))
                log.warning("db: an older version ran until at least %d", until)
            self.set_setting(OWN_LEDGER_KEY, str(top))
            if hour is not None:
                self.set_setting(OWN_MARKET_HOUR_KEY, hour)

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

    def _reconcile_boards(self) -> None:
        """Make `board` agree with `position` after code that ignores `board` wrote to the file.

        `position` is the truth: a sound with none is on no board, and one with
        one is on a known board (Memes if its board is missing or unknown).
        """
        columns = {r["name"] for r in self._conn.execute("PRAGMA table_info(sounds)")}
        if "board" not in columns:
            return
        marks = ", ".join("?" for _ in BOARDS)
        cleared = self._conn.execute(
            "UPDATE sounds SET board = NULL WHERE position IS NULL AND board IS NOT NULL"
        ).rowcount
        restored = self._conn.execute(
            "UPDATE sounds SET board = ? WHERE position IS NOT NULL"
            f" AND (board IS NULL OR board NOT IN ({marks}))",
            (BOARDS[0], *BOARDS),
        ).rowcount
        if cleared:
            log.warning("db: %d inactive sound(s) had a board; cleared it", cleared)
        if restored:
            log.warning("db: %d active sound(s) had no valid board; put on %s", restored, BOARDS[0])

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
        """Sounds on any board, in position order."""
        rows = self._conn.execute(
            "SELECT * FROM sounds WHERE position IS NOT NULL ORDER BY position"
        ).fetchall()
        return [Sound._from_row(r) for r in rows]

    def list_board(self, board: str) -> list[Sound]:
        """Sounds on one board, in its order."""
        _check_board(board)
        rows = self._conn.execute(
            "SELECT * FROM sounds WHERE board = ? AND position IS NOT NULL"
            " ORDER BY position", (board,)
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

    def count_board(self, board: str) -> int:
        """How many sounds are on `board`."""
        _check_board(board)
        return self._conn.execute(
            "SELECT COUNT(*) FROM sounds WHERE board = ? AND position IS NOT NULL", (board,)
        ).fetchone()[0]

    def search(
        self,
        query: str,
        *,
        active: bool | None = None,
        added_by: int | None = None,
        limit: int = 25,
    ) -> list[Sound]:
        """Sounds whose name contains `query`, for autocomplete.

        Matching uses `validate.name_key` on both sides, so it ignores case and
        Unicode encoding the same way uniqueness does. `active` restricts to
        sounds on (True) or off (False) a board; None means all. `added_by` restricts
        to one member's sounds. Results are
        ordered by key. An empty query matches all.
        """
        sql = "SELECT * FROM sounds WHERE instr(name_key, ?) > 0"
        if active is True:
            sql += " AND position IS NOT NULL"
        elif active is False:
            sql += " AND position IS NULL"
        params: list[object] = [name_key(query.strip())]
        if added_by is not None:
            sql += " AND added_by = ?"
            params.append(added_by)
        sql += " ORDER BY name_key, id LIMIT ?"
        rows = self._conn.execute(sql, (*params, max(limit, 0)))
        return [Sound._from_row(r) for r in rows]

    def _append(self, sound: Sound, board: str) -> int:
        """Put `sound` at the end of `board`; return that board's new count.

        Call inside a transaction, after the checks that depend on the sound.
        """
        count = self.count_board(board)
        if count >= BOARD_SIZE:
            raise BoardFull(sound, board)
        self._conn.execute(
            "UPDATE sounds SET board = ?, position ="
            " (SELECT COALESCE(MAX(position), 0) + 1 FROM sounds)"
            " WHERE id = ?",
            (board, sound.id),
        )
        return count + 1

    def activate(self, sound_id: int, board: str) -> int:
        """Append the sound to the end of `board`; return that board's new count.

        Raises `SoundNotFound`, `AlreadyActive` or `BoardFull`, and `ValueError`
        for an unknown board. The count check and the write run in one transaction.
        """
        _check_board(board)
        with self._transaction():
            sound = self.get_sound(sound_id)
            if sound is None:
                raise SoundNotFound(sound_id)
            if sound.active:
                raise AlreadyActive(sound)
            return self._append(sound, board)

    def move_sound(self, sound_id: int, board: str) -> int:
        """Move an active sound to the end of another board; return its new count.

        Raises `SoundNotFound`, `NotActive`, `AlreadyOnBoard` or `BoardFull`, and
        `ValueError` for an unknown board.
        """
        _check_board(board)
        with self._transaction():
            sound = self.get_sound(sound_id)
            if sound is None:
                raise SoundNotFound(sound_id)
            if not sound.active:
                raise NotActive(sound)
            if sound.board == board:
                raise AlreadyOnBoard(sound)
            return self._append(sound, board)

    def rename_sound(self, sound_id: int, name: str) -> Sound:
        """Rename a sound and return it as it now is.

        `name` should already have been through `validate.clean_name`. Raises
        `SoundNotFound`, or `validate.NameTaken` when another sound has the same
        `validate.name_key`. A new capitalization of its own name is fine.
        """
        with self._transaction():
            sound = self.get_sound(sound_id)
            if sound is None:
                raise SoundNotFound(sound_id)
            other = self.find_by_name(name)
            if other is not None and other.id != sound_id:
                raise NameTaken(other.name)
            try:
                self._conn.execute(
                    "UPDATE sounds SET name = ?, name_key = ? WHERE id = ?",
                    (name, name_key(name), sound_id),
                )
            except sqlite3.IntegrityError as exc:
                if "sounds.name_key" not in str(exc):
                    raise
                raced = self.find_by_name(name)
                raise NameTaken(raced.name if raced else name) from exc
        return replace(sound, name=name)

    def deactivate(self, sound_id: int) -> Sound:
        """Take the sound off its board, keeping it; return it as it now is.

        Raises `SoundNotFound` or `NotActive`.
        """
        with self._transaction() as conn:
            sound = self.get_sound(sound_id)
            if sound is None:
                raise SoundNotFound(sound_id)
            if not sound.active:
                raise NotActive(sound)
            conn.execute(
                "UPDATE sounds SET position = NULL, board = NULL WHERE id = ?",
                (sound_id,),
            )
        return replace(sound, position=None, board=None)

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

    def link_valorant(
        self,
        user_id: int,
        *,
        puuid: str,
        name: str,
        tag: str,
        region: str,
        linked_at: int,
        match_ids: Iterable[str] = (),
    ) -> None:
        """Link `user_id` to a Riot account, replacing any link they had.

        `match_ids` are recorded as seen in the same transaction, so the games
        played before linking never get a recap. Raises `RiotIdTaken` if another
        member holds the account.
        """
        with self._transaction() as conn:
            holder = conn.execute(
                "SELECT user_id FROM valorant_links WHERE puuid = ?", (puuid,)
            ).fetchone()
            if holder is not None and holder["user_id"] != user_id:
                raise RiotIdTaken(puuid)
            conn.execute("DELETE FROM valorant_links WHERE user_id = ?", (user_id,))
            conn.execute(
                "INSERT INTO valorant_links (user_id, puuid, name, tag, region, linked_at)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (user_id, puuid, name, tag, region, linked_at),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO valorant_matches (match_id, seen_at) VALUES (?, ?)",
                [(match_id, linked_at) for match_id in match_ids],
            )

    def get_valorant_link(self, user_id: int) -> ValorantLink | None:
        row = self._conn.execute(
            "SELECT * FROM valorant_links WHERE user_id = ?", (user_id,)
        ).fetchone()
        return ValorantLink._from_row(row) if row else None

    def list_valorant_links(self) -> list[ValorantLink]:
        """Every link, oldest first."""
        rows = self._conn.execute(
            "SELECT * FROM valorant_links ORDER BY linked_at, user_id"
        ).fetchall()
        return [ValorantLink._from_row(r) for r in rows]

    def unlink_valorant(self, user_id: int) -> ValorantLink | None:
        """Delete the member's link (and its elo snapshots) and return it.

        Recorded matches stay. None if they had no link.
        """
        link = self.get_valorant_link(user_id)
        if link is not None:
            self._conn.execute("DELETE FROM valorant_links WHERE user_id = ?", (user_id,))
        return link

    def update_valorant_identity(self, user_id: int, name: str, tag: str) -> bool:
        """Store a changed Riot name or tag. True if anything changed."""
        cursor = self._conn.execute(
            "UPDATE valorant_links SET name = ?, tag = ?"
            " WHERE user_id = ? AND (name != ? OR tag != ?)",
            (name, tag, user_id, name, tag),
        )
        return cursor.rowcount > 0

    def update_valorant_rank(
        self,
        user_id: int,
        *,
        tier: int | None,
        tier_name: str | None,
        rr: int | None,
        elo: int | None,
        now: int,
        peak_tier_name: str | None = None,
        peak_tier: int | None = None,
    ) -> bool:
        """Store the current rank, and snapshot the elo when it changed.

        A None `peak_tier_name` keeps the stored peak, which also rises to the
        current rank whenever that is higher. Snapshots older than 8
        days are pruned, except each member's newest one before the cutoff.
        Returns True if the displayed rank changed.
        """
        before = self.get_valorant_link(user_id)
        if before is None:
            return False
        if peak_tier_name is not None:
            peak, peak_id = peak_tier_name, peak_tier
        else:
            peak, peak_id = before.peak_tier_name, before.peak_tier
        higher = peak is None or (peak_id is not None and tier is not None and tier > peak_id)
        if tier is not None and tier_name is not None and higher:
            peak, peak_id = tier_name, tier
        self._conn.execute(
            "UPDATE valorant_links SET tier = ?, tier_name = ?, rr = ?, elo = ?,"
            " peak_tier_name = ?, peak_tier = ?, rank_updated_at = ? WHERE user_id = ?",
            (tier, tier_name, rr, elo, peak, peak_id, now, user_id),
        )
        if elo is not None:
            last = self._conn.execute(
                "SELECT elo FROM valorant_elo WHERE user_id = ? ORDER BY at DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if last is None or last["elo"] != elo:
                self._conn.execute(
                    "INSERT OR REPLACE INTO valorant_elo (user_id, at, elo) VALUES (?, ?, ?)",
                    (user_id, now, elo),
                )
        # Each user's newest snapshot before the cutoff stays: it is the baseline
        # for the 7-day change when nothing moved since.
        self._conn.execute(
            "DELETE FROM valorant_elo WHERE at < ? AND at < COALESCE("
            "(SELECT MAX(e.at) FROM valorant_elo e"
            " WHERE e.user_id = valorant_elo.user_id AND e.at < ?), 0)",
            (now - ELO_KEEP_S, now - ELO_KEEP_S),
        )
        return (before.tier, before.tier_name, before.rr, before.peak_tier_name) != (
            tier,
            tier_name,
            rr,
            peak,
        )

    def valorant_elo_change(self, user_id: int, now: int) -> int | None:
        """Elo now minus the latest snapshot at or before 7 days ago.

        A member who linked more recently is compared with their oldest
        snapshot. None when there is no elo to compare.
        """
        link = self.get_valorant_link(user_id)
        if link is None or link.elo is None:
            return None
        base = self._conn.execute(
            "SELECT elo FROM valorant_elo WHERE user_id = ? AND at <= ?"
            " ORDER BY at DESC LIMIT 1",
            (user_id, now - 7 * 24 * 3600),
        ).fetchone()
        if base is None:
            base = self._conn.execute(
                "SELECT elo FROM valorant_elo WHERE user_id = ? ORDER BY at LIMIT 1",
                (user_id,),
            ).fetchone()
        return link.elo - base["elo"] if base is not None else None

    def has_valorant_match(self, match_id: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM valorant_matches WHERE match_id = ?", (match_id,)
            ).fetchone()
            is not None
        )

    def record_valorant_match(self, match_id: str, seen_at: int) -> bool:
        """Mark a match as handled. False if it already was, which is how a
        second linked player in the same match knows the recap is taken."""
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO valorant_matches (match_id, seen_at) VALUES (?, ?)",
            (match_id, seen_at),
        )
        return cursor.rowcount > 0

    def forget_valorant_match(self, match_id: str) -> None:
        """Undo `record_valorant_match` for a recap that could not be posted."""
        self._conn.execute("DELETE FROM valorant_matches WHERE match_id = ?", (match_id,))

    def last_posted_valorant_match(self) -> str | None:
        """The id of the latest match that has a recap: one the API is known to serve."""
        row = self._conn.execute(
            "SELECT match_id FROM valorant_matches WHERE message_id IS NOT NULL "
            "ORDER BY seen_at DESC LIMIT 1"
        ).fetchone()
        return row["match_id"] if row is not None else None

    def set_valorant_match_message(self, match_id: str, message_id: int) -> None:
        self._conn.execute(
            "UPDATE valorant_matches SET message_id = ? WHERE match_id = ?",
            (message_id, match_id),
        )

    def get_valorant_match_message(self, match_id: str) -> int | None:
        row = self._conn.execute(
            "SELECT message_id FROM valorant_matches WHERE match_id = ?", (match_id,)
        ).fetchone()
        return row["message_id"] if row else None

    def add_quote(
        self, *, text: str, quoted_id: int, quoted_name: str, added_by: int, added_at: int
    ) -> int:
        """Save a quote and return its number. Numbers are never reused."""
        cursor = self._conn.execute(
            "INSERT INTO quotes (text, quoted_id, quoted_name, added_by, added_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (text, quoted_id, quoted_name, added_by, added_at),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def get_quote(self, quote_id: int) -> Quote | None:
        row = self._conn.execute("SELECT * FROM quotes WHERE id = ?", (quote_id,)).fetchone()
        return Quote._from_row(row) if row else None

    def quote_ids(self) -> list[int]:
        """The number of every saved quote."""
        return [r["id"] for r in self._conn.execute("SELECT id FROM quotes ORDER BY id")]

    def delete_quote(self, quote_id: int) -> bool:
        """Remove a quote. False if there was no such quote."""
        cursor = self._conn.execute("DELETE FROM quotes WHERE id = ?", (quote_id,))
        return cursor.rowcount > 0

    def update_quote_name(self, quote_id: int, name: str) -> None:
        self._conn.execute("UPDATE quotes SET quoted_name = ? WHERE id = ?", (name, quote_id))

    def claim_quote_month(self, month: str, quote_id: int | None, posted_at: int) -> bool:
        """Record that `month` ('YYYY-MM') has been handled, with its quote or None if
        there was none. False if it was already recorded, which is what stops a second
        post after a restart."""
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO quote_months (month, quote_id, posted_at) VALUES (?, ?, ?)",
            (month, quote_id, posted_at),
        )
        return cursor.rowcount > 0

    def has_quote_month(self, month: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM quote_months WHERE month = ?", (month,)
            ).fetchone()
            is not None
        )

    def set_birthday(self, user_id: int, month: int, day: int, set_at: int) -> None:
        self._conn.execute(
            "INSERT INTO birthdays (user_id, month, day, set_at) VALUES (?, ?, ?, ?) "
            "ON CONFLICT(user_id) DO UPDATE SET month = excluded.month, "
            "day = excluded.day, set_at = excluded.set_at",
            (user_id, month, day, set_at),
        )

    def delete_birthday(self, user_id: int) -> bool:
        cursor = self._conn.execute("DELETE FROM birthdays WHERE user_id = ?", (user_id,))
        return cursor.rowcount > 0

    def get_birthday(self, user_id: int) -> tuple[int, int] | None:
        """(month, day) for `user_id`, or None if they haven't set one."""
        row = self._conn.execute(
            "SELECT month, day FROM birthdays WHERE user_id = ?", (user_id,)
        ).fetchone()
        return (row["month"], row["day"]) if row is not None else None

    def list_birthdays(self) -> list[tuple[int, int, int]]:
        """Every (user_id, month, day), in user id order."""
        rows = self._conn.execute(
            "SELECT user_id, month, day FROM birthdays ORDER BY user_id"
        ).fetchall()
        return [(r["user_id"], r["month"], r["day"]) for r in rows]

    def unclaim_birthday_post(self, celebrated_on: str, user_id: int) -> None:
        """Give back a post that surely was not sent."""
        self._conn.execute(
            "DELETE FROM birthday_posts WHERE celebrated_on = ? AND user_id = ?",
            (celebrated_on, user_id),
        )

    def birthday_set_at(self, user_id: int) -> int | None:
        """When `user_id` last set their birthday (unix seconds)."""
        row = self._conn.execute(
            "SELECT set_at FROM birthdays WHERE user_id = ?", (user_id,)
        ).fetchone()
        return row["set_at"] if row is not None else None

    def claim_welcome(self, user_id: int, joined_at: int, what: str) -> bool:
        """Record that the welcome `what` ('post' or 'gamer') for this join is done or
        being done. False if it already was."""
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO welcomes (user_id, joined_at, what) VALUES (?, ?, ?)",
            (user_id, joined_at, what),
        )
        return cursor.rowcount > 0

    def has_welcome(self, user_id: int, joined_at: int, what: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM welcomes WHERE user_id = ? AND joined_at = ? AND what = ?",
                (user_id, joined_at, what),
            ).fetchone()
            is not None
        )

    def unclaim_welcome(self, user_id: int, joined_at: int, what: str) -> None:
        """Give back a welcome that surely was not sent."""
        self._conn.execute(
            "DELETE FROM welcomes WHERE user_id = ? AND joined_at = ? AND what = ?",
            (user_id, joined_at, what),
        )

    def screening_joiners(self) -> list[tuple[int, int]]:
        """(user id, joined at) of everyone recorded as still owing Gamer once they
        pass membership screening."""
        rows = self._conn.execute(
            "SELECT user_id, joined_at FROM welcomes WHERE what = 'screening' "
            "ORDER BY joined_at, user_id"
        ).fetchall()
        return [(r["user_id"], r["joined_at"]) for r in rows]

    def claim_birthday_post(self, celebrated_on: str, user_id: int, posted_at: int) -> bool:
        """Record that `user_id`'s birthday post for the date `celebrated_on` (ISO
        YYYY-MM-DD) is being sent. False if it was already recorded, which is what stops
        a second post after a restart. Keyed on the date, so a corrected birthday still
        posts on its new date."""
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO birthday_posts (celebrated_on, user_id, posted_at) "
            "VALUES (?, ?, ?)",
            (celebrated_on, user_id, posted_at),
        )
        return cursor.rowcount > 0

    @staticmethod
    def _add_voice_seconds(
        conn: sqlite3.Connection, user_ids: Iterable[int], day: str, seconds: int
    ) -> None:
        for user_id in user_ids:
            conn.execute(
                "INSERT INTO activity_daily (user_id, day, voice_seconds) VALUES (?, ?, ?) "
                "ON CONFLICT (user_id, day) DO UPDATE SET "
                "voice_seconds = voice_seconds + excluded.voice_seconds",
                (user_id, day, seconds),
            )

    def add_voice_seconds(self, user_ids: Iterable[int], day: str, seconds: int) -> None:
        """Add `seconds` of voice time on Pacific `day` (YYYY-MM-DD) to each member, in one go."""
        with self._transaction() as conn:
            self._add_voice_seconds(conn, user_ids, day, seconds)

    def pay_messages(
        self,
        messages: Iterable[tuple[int, int, str, int]],
        *,
        min_gap_s: int,
        pay: StepPay,
        daily: int,
        now: int,
    ) -> int:
        """Count and pay each (message id, user id, Pacific day, sent at), oldest first,
        all or none. Returns how many counted. `pay` gets how many that member already
        had counted that day.

        A message is skipped if it was counted before, or if that member has one
        counted less than `min_gap_s` to either side of it: history read after
        downtime arrives when newer messages may already be in.
        """
        counted = 0
        with self._transaction() as conn:
            for message_id, user_id, day, at in messages:
                if conn.execute(
                    "SELECT 1 FROM bamboo_messages WHERE message_id = ? OR "
                    "(user_id = ? AND at > ? AND at < ?)",
                    (message_id, user_id, at - min_gap_s, at + min_gap_s),
                ).fetchone():
                    continue
                conn.execute(
                    "INSERT INTO bamboo_messages (message_id, user_id, at) VALUES (?, ?, ?)",
                    (message_id, user_id, at),
                )
                before = self._day_activity(conn, user_id, day)[1]
                self._add_message(conn, user_id, day)
                self._claim_daily(conn, user_id, day, daily, now)
                if bamboo := pay(before, 1):
                    self._bamboo_apply(conn, user_id, bamboo, "message", now)
                counted += 1
        return counted

    @staticmethod
    def _day_activity(conn: sqlite3.Connection, user_id: int, day: str) -> tuple[int, int]:
        """(voice seconds, messages) counted for `user_id` on Pacific `day` so far."""
        row = conn.execute(
            "SELECT voice_seconds, messages FROM activity_daily WHERE user_id = ? AND day = ?",
            (user_id, day),
        ).fetchone()
        return (row["voice_seconds"], row["messages"]) if row is not None else (0, 0)

    def _pay_voice(
        self,
        conn: sqlite3.Connection,
        members: list[int],
        day: str,
        minutes: int,
        pay: StepPay,
        daily: int,
        now: int,
    ) -> None:
        for user_id in members:
            before = self._day_activity(conn, user_id, day)[0] // 60
            self._claim_daily(conn, user_id, day, daily, now)
            if bamboo := pay(before, minutes):
                self._bamboo_apply(conn, user_id, bamboo, "voice", now)
        self._add_voice_seconds(conn, members, day, minutes * 60)

    @staticmethod
    def _add_message(conn: sqlite3.Connection, user_id: int, day: str) -> None:
        conn.execute(
            "INSERT INTO activity_daily (user_id, day, messages) VALUES (?, ?, 1) "
            "ON CONFLICT (user_id, day) DO UPDATE SET messages = messages + 1",
            (user_id, day),
        )

    def activity_totals(self, user_id: int) -> tuple[int, int]:
        """(voice seconds, messages) over all time for `user_id`."""
        row = self._conn.execute(
            "SELECT COALESCE(SUM(voice_seconds), 0) AS v, COALESCE(SUM(messages), 0) AS m "
            "FROM activity_daily WHERE user_id = ?",
            (user_id,),
        ).fetchone()
        return row["v"], row["m"]

    def bamboo_balance(self, user_id: int) -> int:
        """`user_id`'s bamboo, zero if they have none."""
        row = self._conn.execute(
            "SELECT balance FROM bamboo_balances WHERE user_id = ?", (user_id,)
        ).fetchone()
        return int(row["balance"]) if row is not None else 0

    def bamboo_balances(self, user_ids: Iterable[int]) -> dict[int, int]:
        """The balance of each of `user_ids`."""
        return {user_id: self.bamboo_balance(user_id) for user_id in user_ids}

    def all_bamboo_balances(self) -> list[tuple[int, int]]:
        """(user_id, balance) for everyone holding any, richest first, ties by lower id."""
        rows = self._conn.execute(
            "SELECT user_id, balance FROM bamboo_balances WHERE balance > 0 "
            "ORDER BY balance DESC, user_id ASC"
        ).fetchall()
        return [(r["user_id"], r["balance"]) for r in rows]

    @staticmethod
    def _plain_amount(amount: object) -> int:
        """`amount` if it is a plain int (not a bool); TypeError otherwise."""
        if type(amount) is not int:
            raise TypeError(f"a bamboo amount must be an int, not {type(amount).__name__}")
        return amount

    @staticmethod
    def _bamboo_apply(
        conn: sqlite3.Connection, user_id: int, delta: int, reason: str, now: int
    ) -> int | None:
        """Change a balance and write the ledger row; None, changing nothing, if it
        would go below zero. Call inside a transaction."""
        row = conn.execute(
            "SELECT balance FROM bamboo_balances WHERE user_id = ?", (user_id,)
        ).fetchone()
        balance = (row["balance"] if row is not None else 0) + delta
        if balance < 0:
            return None
        conn.execute(
            "INSERT INTO bamboo_balances (user_id, balance) VALUES (?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET balance = excluded.balance",
            (user_id, balance),
        )
        written = conn.execute(
            "INSERT INTO bamboo_ledger (user_id, delta, reason, at) VALUES (?, ?, ?, ?)",
            (user_id, delta, reason, now),
        )
        conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?) "
            "ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (OWN_LEDGER_KEY, str(written.lastrowid)),
        )
        return int(balance)

    def bamboo_add(self, user_id: int, amount: int, reason: str, now: int) -> int | None:
        """Add `amount` and return the new balance. A negative `amount` takes away; if it is
        more than they have, nothing changes and the result is None. TypeError unless
        `amount` is a plain int, ValueError for 0."""
        self._plain_amount(amount)
        if amount == 0:
            raise ValueError("an amount must not be zero")
        with self._transaction() as conn:
            return self._bamboo_apply(conn, user_id, amount, reason, now)

    def bamboo_spend(self, user_id: int, amount: int, reason: str, now: int) -> bool:
        """Take `amount` (positive) if they have it, in one transaction so that two spends
        can't both be paid from the same bamboo. False, changing nothing, if they don't.
        TypeError unless `amount` is a plain int, ValueError unless it is positive."""
        self._plain_amount(amount)
        if amount <= 0:
            raise ValueError("a spend must be positive")
        return self.bamboo_add(user_id, -amount, reason, now) is not None

    def bamboo_earn(self, earnings: Iterable[tuple[int, int, str]], now: int) -> None:
        """Credit each (user id, amount, reason), all or none."""
        with self._transaction() as conn:
            for user_id, amount, reason in earnings:
                self._bamboo_apply(conn, user_id, amount, reason, now)

    def _claim_daily(
        self, conn: sqlite3.Connection, user_id: int, day: str, amount: int, now: int
    ) -> bool:
        claimed = conn.execute(
            "INSERT OR IGNORE INTO bamboo_daily (user_id, day) VALUES (?, ?)", (user_id, day)
        ).rowcount
        if not claimed:
            return False
        self._bamboo_apply(conn, user_id, amount, "daily", now)
        return True

    def bamboo_claim_daily(self, user_id: int, day: str, amount: int, now: int) -> bool:
        """Give `amount` as the bonus for Pacific `day` unless it was already given.
        The claim and the credit are one transaction."""
        with self._transaction() as conn:
            return self._claim_daily(conn, user_id, day, amount, now)

    def record_voice_minute(
        self,
        user_ids: Iterable[int],
        day: str,
        pay: StepPay,
        daily: int,
        now: int,
        settings: Mapping[str, str] | None = None,
    ) -> None:
        """For each member: the voice time for the recap, `pay` for the minute and
        the day's `daily` bonus if not yet given, all in one transaction with `settings`."""
        members = list(user_ids)
        with self._transaction() as conn:
            self._pay_voice(conn, members, day, 1, pay, daily, now)
            for key, value in (settings or {}).items():
                self.set_setting(key, value)

    def record_voice_gap(
        self,
        user_ids: Iterable[int],
        days: Iterable[tuple[str, int]],
        *,
        pay: StepPay,
        daily: int,
        now: int,
        settings: Mapping[str, str],
        joined: Iterable[int] = (),
        joined_day: str = "",
    ) -> None:
        """Pay each member the minutes in `days` (Pacific day, minutes), the daily bonus
        of each of those days if not yet given, give `joined` the bonus of `joined_day`
        likewise, and store `settings`, all or none."""
        members = list(user_ids)
        with self._transaction() as conn:
            for day, minutes in days:
                self._pay_voice(conn, members, day, minutes, pay, daily, now)
            for user_id in joined:
                self._claim_daily(conn, user_id, joined_day, daily, now)
            for key, value in settings.items():
                self.set_setting(key, value)

    def add_game_seconds(self, entries: Iterable[tuple[int, str]], day: str, seconds: int) -> None:
        """Add `seconds` on `day` to each (user id, game) in `entries`."""
        with self._transaction() as conn:
            for user_id, game in entries:
                conn.execute(
                    "INSERT INTO game_daily (user_id, game, day, seconds) VALUES (?, ?, ?, ?) "
                    "ON CONFLICT (user_id, game, day) DO UPDATE SET "
                    "seconds = seconds + excluded.seconds",
                    (user_id, game, day, seconds),
                )

    def games_opted_out(self) -> set[int]:
        rows = self._conn.execute("SELECT user_id FROM games_optout").fetchall()
        return {r["user_id"] for r in rows}

    def is_games_opted_out(self, user_id: int) -> bool:
        row = self._conn.execute(
            "SELECT 1 FROM games_optout WHERE user_id = ?", (user_id,)
        ).fetchone()
        return row is not None

    def games_opt_out(self, user_id: int, now: int) -> None:
        """Stop recording `user_id` and delete everything recorded about them."""
        with self._transaction() as conn:
            conn.execute("DELETE FROM game_daily WHERE user_id = ?", (user_id,))
            conn.execute(
                "INSERT INTO games_optout (user_id, at) VALUES (?, ?) "
                "ON CONFLICT (user_id) DO NOTHING",
                (user_id, now),
            )

    def games_opt_in(self, user_id: int) -> None:
        with self._transaction() as conn:
            conn.execute("DELETE FROM games_optout WHERE user_id = ?", (user_id,))

    def top_games(
        self, since_day: str | None, limit: int
    ) -> list[tuple[str, int, int]]:
        """(game, seconds, players) for the most played games on or after `since_day`
        (all time if None), most seconds first, ties by name."""
        rows = self._conn.execute(
            "SELECT game, SUM(seconds) AS s, COUNT(DISTINCT user_id) AS p FROM game_daily "
            "WHERE day >= ? GROUP BY game ORDER BY s DESC, game ASC LIMIT ?",
            (since_day or "", limit),
        ).fetchall()
        return [(r["game"], r["s"], r["p"]) for r in rows]

    def member_games(
        self, user_id: int, since_day: str | None, limit: int
    ) -> list[tuple[str, int]]:
        """(game, seconds) for `user_id`'s most played games on or after `since_day`."""
        rows = self._conn.execute(
            "SELECT game, SUM(seconds) AS s FROM game_daily WHERE user_id = ? AND day >= ? "
            "GROUP BY game ORDER BY s DESC, game ASC LIMIT ?",
            (user_id, since_day or "", limit),
        ).fetchall()
        return [(r["game"], r["s"]) for r in rows]

    def add_reminder(
        self, user_id: int, due_at: int, text: str, created_at: int, limit: int
    ) -> bool:
        """Save a reminder. False, saving nothing, if `user_id` already has `limit` pending."""
        with self._transaction() as conn:
            pending = conn.execute(
                "SELECT COUNT(*) FROM reminders WHERE user_id = ? AND sent_at IS NULL",
                (user_id,),
            ).fetchone()[0]
            if pending >= limit:
                return False
            conn.execute(
                "INSERT INTO reminders (user_id, due_at, text, created_at) VALUES (?, ?, ?, ?)",
                (user_id, due_at, text, created_at),
            )
        return True

    def list_reminders(self, user_id: int) -> list[Reminder]:
        """`user_id`'s pending reminders, soonest first (ties in the order they were made)."""
        rows = self._conn.execute(
            "SELECT id, user_id, due_at, text FROM reminders "
            "WHERE user_id = ? AND sent_at IS NULL ORDER BY due_at, id",
            (user_id,),
        ).fetchall()
        return [Reminder(r["id"], r["user_id"], r["due_at"], r["text"]) for r in rows]

    def cancel_reminder(self, user_id: int, reminder_id: int) -> bool:
        """Delete one of `user_id`'s pending reminders. False if it isn't theirs or has gone."""
        cursor = self._conn.execute(
            "DELETE FROM reminders WHERE id = ? AND user_id = ? AND sent_at IS NULL",
            (reminder_id, user_id),
        )
        return cursor.rowcount > 0

    def next_reminder_due(self) -> int | None:
        """When the earliest unsent reminder is due, or None if there are none."""
        row = self._conn.execute(
            "SELECT MIN(due_at) FROM reminders WHERE sent_at IS NULL"
        ).fetchone()
        return row[0]

    def claim_due_reminder(self, now: int) -> Reminder | None:
        """Mark the earliest reminder due by `now` as sent and return it, or None.

        The mark is written here, before the caller sends anything, so a crash
        between the two can lose a reminder but never repeats one.
        """
        with self._transaction() as conn:
            row = conn.execute(
                "SELECT id, user_id, due_at, text FROM reminders "
                "WHERE sent_at IS NULL AND due_at <= ? ORDER BY due_at, id LIMIT 1",
                (now,),
            ).fetchone()
            if row is None:
                return None
            conn.execute("UPDATE reminders SET sent_at = ? WHERE id = ?", (now, row["id"]))
        return Reminder(row["id"], row["user_id"], row["due_at"], row["text"])

    def unmark_reminder(self, reminder_id: int) -> None:
        """Make a claimed reminder pending again, after a delivery that failed to connect."""
        with self._transaction() as conn:
            conn.execute("UPDATE reminders SET sent_at = NULL WHERE id = ?", (reminder_id,))

    def claim_event_reminder(self, event_id: int, start_at: int, sent_at: int) -> bool:
        """Record that the reminder for this event at this start time (unix seconds) is
        being sent. False if it was already recorded, which is what stops a second
        reminder after a restart."""
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO event_reminders (event_id, start_at, sent_at) VALUES (?, ?, ?)",
            (event_id, start_at, sent_at),
        )
        return cursor.rowcount > 0

    def has_event_reminder(self, event_id: int, start_at: int) -> bool:
        """Whether the reminder for this event at this start time was already recorded."""
        return (
            self._conn.execute(
                "SELECT 1 FROM event_reminders WHERE event_id = ? AND start_at = ?",
                (event_id, start_at),
            ).fetchone()
            is not None
        )

    def unclaim_event_reminder(self, event_id: int, start_at: int) -> None:
        """Give back a reminder that surely reached nobody."""
        self._conn.execute(
            "DELETE FROM event_reminders WHERE event_id = ? AND start_at = ?",
            (event_id, start_at),
        )

    def unclaim_quote_month(self, month: str) -> None:
        """Give back a quote of the month that surely was not sent."""
        self._conn.execute("DELETE FROM quote_months WHERE month = ?", (month,))

    def unclaim_recap_week(self, week: str) -> None:
        """Give back a recap that surely was not sent."""
        self._conn.execute("DELETE FROM recap_weeks WHERE week = ?", (week,))

    def list_quote_months(self) -> dict[str, int | None]:
        """Every recorded month with the quote that was picked for it."""
        return {
            r["month"]: r["quote_id"]
            for r in self._conn.execute("SELECT month, quote_id FROM quote_months")
        }

    def add_sound_click(self, sound_id: int, day: str) -> None:
        """Count one board click on `sound_id` on Pacific `day` (YYYY-MM-DD)."""
        self._conn.execute(
            "INSERT INTO sound_clicks (sound_id, day, clicks) VALUES (?, ?, 1) "
            "ON CONFLICT (sound_id, day) DO UPDATE SET clicks = clicks + 1",
            (sound_id, day),
        )

    def top_sound_between(self, first_day: str, last_day: str) -> tuple[Sound, int] | None:
        """The most-clicked sound that is on a board now, with its clicks on the days
        `first_day` to `last_day` inclusive. Ties go to the older sound. None if there
        were no clicks; clicks on sounds since removed from the board don't count."""
        row = self._conn.execute(
            "SELECT s.*, SUM(c.clicks) AS total FROM sound_clicks c "
            "JOIN sounds s ON s.id = c.sound_id "
            "WHERE s.position IS NOT NULL AND c.day >= ? AND c.day <= ? "
            "GROUP BY s.id ORDER BY total DESC, s.id ASC LIMIT 1",
            (first_day, last_day),
        ).fetchone()
        if row is None:
            return None
        return Sound._from_row(row), row["total"]

    def add_valorant_result(self, match_id: str, user_id: int, won: bool, at: int) -> bool:
        """Record whether `user_id` won `match_id`. False if it was already recorded."""
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO valorant_results (match_id, user_id, won, at) "
            "VALUES (?, ?, ?, ?)",
            (match_id, user_id, int(won), at),
        )
        return cursor.rowcount > 0

    def valorant_wins_between(self, start: int, end: int) -> list[tuple[int, int]]:
        """(user_id, wins) for matches that started in [start, end), most wins first,
        ties by the lower user id. Members with no win are left out."""
        rows = self._conn.execute(
            "SELECT user_id, SUM(won) AS wins FROM valorant_results "
            "WHERE at >= ? AND at < ? GROUP BY user_id HAVING wins > 0 "
            "ORDER BY wins DESC, user_id ASC",
            (start, end),
        ).fetchall()
        return [(r["user_id"], r["wins"]) for r in rows]

    def voice_between(self, first_day: str, last_day: str) -> list[tuple[int, int]]:
        """(user_id, voice seconds) on the days `first_day` to `last_day` inclusive,
        most first, ties by the lower user id. Members with none are left out."""
        rows = self._conn.execute(
            "SELECT user_id, SUM(voice_seconds) AS s FROM activity_daily "
            "WHERE day >= ? AND day <= ? GROUP BY user_id HAVING s > 0 "
            "ORDER BY s DESC, user_id ASC",
            (first_day, last_day),
        ).fetchall()
        return [(r["user_id"], r["s"]) for r in rows]

    def top_game_between(self, first_day: str, last_day: str) -> tuple[str, int] | None:
        """The most-played game and its seconds on the days `first_day` to `last_day`
        inclusive; ties by name. None if nothing was played."""
        row = self._conn.execute(
            "SELECT game, SUM(seconds) AS s FROM game_daily "
            "WHERE day >= ? AND day <= ? GROUP BY game HAVING s > 0 "
            "ORDER BY s DESC, game ASC LIMIT 1",
            (first_day, last_day),
        ).fetchone()
        return (row["game"], row["s"]) if row else None

    def quote_ids_between(self, start: int, end: int) -> list[int]:
        """The number of every quote saved at a unix time in [start, end)."""
        rows = self._conn.execute(
            "SELECT id FROM quotes WHERE added_at >= ? AND added_at < ? ORDER BY id",
            (start, end),
        )
        return [r["id"] for r in rows]

    def claim_recap_week(self, week: str, posted_at: int) -> bool:
        """Record that the recap for the week ending on Sunday `week` ('YYYY-MM-DD') has
        been handled. False if it already was, which stops a second post after a restart."""
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO recap_weeks (week, posted_at) VALUES (?, ?)",
            (week, posted_at),
        )
        return cursor.rowcount > 0

    def has_recap_week(self, week: str) -> bool:
        return (
            self._conn.execute("SELECT 1 FROM recap_weeks WHERE week = ?", (week,)).fetchone()
            is not None
        )

    def bamboo_ranks(self) -> dict[int, str | None]:
        """The name of each member's stored rank, None for no rank."""
        rows = self._conn.execute("SELECT user_id, tier FROM bamboo_ranks")
        return {r["user_id"]: r["tier"] for r in rows}

    def bamboo_totals(self) -> dict[int, int]:
        """Each member's bamboo plus stocks as of the last rank run."""
        rows = self._conn.execute("SELECT user_id, total FROM bamboo_ranks")
        return {r["user_id"]: r["total"] for r in rows}

    def set_bamboo_rank(self, user_id: int, tier: str | None, total: int = 0) -> None:
        self._conn.execute(
            "INSERT INTO bamboo_ranks (user_id, tier, total) VALUES (?, ?, ?) "
            "ON CONFLICT (user_id) DO UPDATE SET tier = excluded.tier, total = excluded.total",
            (user_id, tier, total),
        )

    # Stocks. `StockService` decides; these only read and write.

    def transaction(self) -> AbstractContextManager[sqlite3.Connection]:
        """One write transaction around several of the calls below. It doesn't nest, and
        nothing may be awaited while it is open."""
        return self._transaction()

    @contextmanager
    def savepoint(self) -> Iterator[None]:
        """Inside `transaction`: if the block raises, only its own writes are undone."""
        self._conn.execute("SAVEPOINT part")
        try:
            yield
        except BaseException:
            self._conn.execute("ROLLBACK TO part")
            self._conn.execute("RELEASE part")
            raise
        self._conn.execute("RELEASE part")

    def bamboo_change(self, user_id: int, delta: int, reason: str, now: int) -> int | None:
        """`bamboo_add` for use inside `transaction`."""
        if not self._conn.in_transaction:
            raise RuntimeError("bamboo_change needs a transaction")
        return self._bamboo_apply(self._conn, user_id, self._plain_amount(delta), reason, now)

    def add_stock(
        self,
        *,
        name: str,
        kind: str,
        mystery: bool,
        slot: int,
        price: float,
        state: str,
        listed_at: int,
        buyout_at: int | None,
    ) -> int:
        cursor = self._conn.execute(
            "INSERT INTO stocks (name, kind, mystery, slot, price, state, listed_at, "
            "buyout_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (name, kind, int(mystery), slot, price, state, listed_at, buyout_at),
        )
        assert cursor.lastrowid is not None
        return cursor.lastrowid

    def live_stock_rows(self) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM stocks WHERE ended_at IS NULL ORDER BY slot"
        ).fetchall()

    def stock_row(self, stock_id: int) -> sqlite3.Row | None:
        return self._conn.execute("SELECT * FROM stocks WHERE id = ?", (stock_id,)).fetchone()

    def last_stock_rows(self) -> list[sqlite3.Row]:
        """The newest stock of each slot, live or ended."""
        return self._conn.execute(
            "SELECT * FROM stocks WHERE id IN (SELECT MAX(id) FROM stocks GROUP BY slot) "
            "ORDER BY slot"
        ).fetchall()

    def stock_name_uses(self) -> dict[str, int]:
        """How many stocks have carried each name."""
        rows = self._conn.execute("SELECT name, COUNT(*) AS n FROM stocks GROUP BY name")
        return {r["name"]: r["n"] for r in rows}

    def save_stock(self, stock_id: int, price: float, state: str) -> None:
        self._conn.execute(
            "UPDATE stocks SET price = ?, state = ? WHERE id = ?", (price, state, stock_id)
        )

    def end_stock(self, stock_id: int, price: float, ended_at: int, end_kind: str) -> None:
        self._conn.execute(
            "UPDATE stocks SET price = ?, ended_at = ?, end_kind = ? WHERE id = ?",
            (price, ended_at, end_kind, stock_id),
        )

    def add_stock_price(self, stock_id: int, hour: int, price: float) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO stock_prices (stock_id, hour, price) VALUES (?, ?, ?)",
            (stock_id, hour, price),
        )

    def stock_price_since(self, stock_id: int, hour: int) -> float | None:
        """The oldest price kept from `hour` on."""
        row = self._conn.execute(
            "SELECT price FROM stock_prices WHERE stock_id = ? AND hour >= ? "
            "ORDER BY hour LIMIT 1",
            (stock_id, hour),
        ).fetchone()
        return row["price"] if row is not None else None

    def stock_prices(self, stock_id: int, since_hour: int = 0) -> list[tuple[int, float]]:
        """(hour, price) of every price from `since_hour` on, oldest first."""
        rows = self._conn.execute(
            "SELECT hour, price FROM stock_prices WHERE stock_id = ? AND hour >= ? "
            "ORDER BY hour",
            (stock_id, since_hour),
        )
        return [(r["hour"], r["price"]) for r in rows]

    def stock_holding(self, user_id: int, stock_id: int) -> tuple[float, int] | None:
        """(shares, put in)."""
        row = self._conn.execute(
            "SELECT shares, put_in FROM stock_holdings WHERE user_id = ? AND stock_id = ?",
            (user_id, stock_id),
        ).fetchone()
        return (row["shares"], row["put_in"]) if row is not None else None

    def set_stock_holding(self, user_id: int, stock_id: int, shares: float, put_in: int) -> None:
        self._conn.execute(
            "INSERT INTO stock_holdings (user_id, stock_id, shares, put_in) VALUES (?, ?, ?, ?) "
            "ON CONFLICT (user_id, stock_id) DO UPDATE SET "
            "shares = excluded.shares, put_in = excluded.put_in",
            (user_id, stock_id, shares, put_in),
        )

    def delete_stock_holding(self, user_id: int, stock_id: int) -> None:
        self._conn.execute(
            "DELETE FROM stock_holdings WHERE user_id = ? AND stock_id = ?", (user_id, stock_id)
        )

    def stock_holders(self, stock_id: int) -> list[tuple[int, float]]:
        """(user_id, shares) of everyone holding the stock."""
        rows = self._conn.execute(
            "SELECT user_id, shares FROM stock_holdings WHERE stock_id = ? ORDER BY user_id",
            (stock_id,),
        )
        return [(r["user_id"], r["shares"]) for r in rows]

    def stock_holdings(self, user_id: int | None = None) -> list[sqlite3.Row]:
        """Holdings with their stock's current price, in slot order; one member's or all."""
        where = "" if user_id is None else "WHERE h.user_id = ? "
        return self._conn.execute(
            "SELECT h.user_id, h.stock_id, h.shares, h.put_in, s.price FROM stock_holdings h "
            f"JOIN stocks s ON s.id = h.stock_id {where}ORDER BY s.slot",
            () if user_id is None else (user_id,),
        ).fetchall()

    def add_stock_trade(
        self,
        *,
        user_id: int,
        stock_id: int,
        kind: str,
        bamboo: int,
        shares: float,
        price: float,
        at: int,
        nonce: str | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO stock_trades (user_id, stock_id, kind, bamboo, shares, price, at, "
            "nonce) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (user_id, stock_id, kind, bamboo, shares, price, at, nonce),
        )

    def has_stock_nonce(self, nonce: str) -> bool:
        row = self._conn.execute("SELECT 1 FROM stock_trades WHERE nonce = ?", (nonce,))
        return row.fetchone() is not None

    def stock_cash_flows(self, start: int, end: int) -> dict[int, int]:
        """Each trader's bamboo received less bamboo paid, for trades in [start, end)."""
        rows = self._conn.execute(
            "SELECT user_id, SUM(CASE WHEN kind = 'buy' THEN -bamboo ELSE bamboo END) AS n "
            "FROM stock_trades WHERE at >= ? AND at < ? GROUP BY user_id",
            (start, end),
        )
        return {r["user_id"]: r["n"] for r in rows}

    def set_stock_week_value(self, week: str, user_id: int, value: int) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO stock_week_values (week, user_id, value) VALUES (?, ?, ?)",
            (week, user_id, value),
        )

    def stock_week_values(self, week: str) -> dict[int, int]:
        rows = self._conn.execute(
            "SELECT user_id, value FROM stock_week_values WHERE week = ?", (week,)
        )
        return {r["user_id"]: r["value"] for r in rows}

    def stock_pending(self) -> list[sqlite3.Row]:
        return self._conn.execute("SELECT * FROM stock_pending ORDER BY id").fetchall()

    def replace_stock_pending(
        self, entries: Iterable[tuple[str, int | None, bool | None, int]]
    ) -> None:
        """Store (kind, stock_id, good, due hour) in place of what was waiting."""
        self._conn.execute("DELETE FROM stock_pending")
        self._conn.executemany(
            "INSERT INTO stock_pending (kind, stock_id, good, due_hour) VALUES (?, ?, ?, ?)",
            list(entries),
        )

    # Stock news. `NewsService` decides; these only read and write.

    def add_stock_news(self, day: str | None, text: str, at: int) -> int:
        """Store a message to send. `day` is a paper's Pacific date, one paper each."""
        cursor = self._conn.execute(
            "INSERT INTO stock_news (day, text, at) VALUES (?, ?, ?)", (day, text, at)
        )
        return cursor.lastrowid

    def has_stock_paper(self, day: str) -> bool:
        row = self._conn.execute("SELECT 1 FROM stock_news WHERE day = ?", (day,))
        return row.fetchone() is not None

    def add_stock_event(
        self,
        kind: str,
        stock_id: int | None,
        good: bool | None,
        hour: int,
        paper_id: int | None = None,
    ) -> None:
        self._conn.execute(
            "INSERT INTO stock_events (kind, stock_id, good, hour, paper_id)"
            " VALUES (?, ?, ?, ?, ?)",
            (kind, stock_id, good, hour, paper_id),
        )

    def uncovered_stock_events(self) -> list[sqlite3.Row]:
        """What no paper has told yet, oldest first."""
        return self._conn.execute(
            "SELECT * FROM stock_events WHERE paper_id IS NULL ORDER BY id"
        ).fetchall()

    def cover_stock_events(self, event_ids: list[int], paper_id: int) -> None:
        self._conn.executemany(
            "UPDATE stock_events SET paper_id = ? WHERE id = ?",
            [(paper_id, event_id) for event_id in event_ids],
        )

    def uncover_stock_events(self, paper_id: int) -> None:
        """Leave what a paper covered to the next one, but for its company news."""
        self._conn.execute(
            "UPDATE stock_events SET paper_id = NULL WHERE paper_id = ? AND kind != 'company'",
            (paper_id,),
        )

    def last_paper_companies(self) -> set[int]:
        """The stocks that were company news in the newest paper."""
        rows = self._conn.execute(
            "SELECT stock_id FROM stock_events WHERE kind = 'company' AND paper_id ="
            " (SELECT MAX(id) FROM stock_news WHERE day IS NOT NULL)"
        )
        return {r["stock_id"] for r in rows}

    def unsent_stock_news(self) -> list[sqlite3.Row]:
        return self._conn.execute(
            "SELECT * FROM stock_news WHERE done_at IS NULL ORDER BY id"
        ).fetchall()

    def try_stock_news(self, news_id: int, now: int) -> None:
        """Note, before sending, that a message may be out. Keeps the first time."""
        self._conn.execute(
            "UPDATE stock_news SET tried_at = COALESCE(tried_at, ?) WHERE id = ?", (now, news_id)
        )

    def finish_stock_news(self, news_id: int, now: int) -> None:
        """A message was sent or given up on."""
        self._conn.execute("UPDATE stock_news SET done_at = ? WHERE id = ?", (now, news_id))

    def headline_uses(self) -> dict[str, int]:
        rows = self._conn.execute("SELECT line_key, uses FROM headline_uses")
        return {r["line_key"]: r["uses"] for r in rows}

    def count_headline_use(self, line_key: str) -> None:
        self._conn.execute(
            "INSERT INTO headline_uses (line_key, uses) VALUES (?, 1) "
            "ON CONFLICT (line_key) DO UPDATE SET uses = uses + 1",
            (line_key,),
        )

    # Blackjack. `panda.blackjack` decides; these only read and write. Call the writes
    # inside `transaction`, with the balance change they belong to.

    def blackjack_stake(self, user_id: int) -> tuple[int, int] | None:
        """(stake, first bet) that `user_id` has on the table, or None."""
        row = self._conn.execute(
            "SELECT stake, first_bet FROM blackjack_bets WHERE user_id = ?", (user_id,)
        ).fetchone()
        return (row["stake"], row["first_bet"]) if row is not None else None

    def blackjack_stakes(self) -> list[tuple[int, int]]:
        """(user_id, stake) for every open stake."""
        rows = self._conn.execute("SELECT user_id, stake FROM blackjack_bets ORDER BY user_id")
        return [(r["user_id"], r["stake"]) for r in rows]

    def set_blackjack_stake(self, user_id: int, stake: int, first_bet: int, now: int) -> None:
        self._conn.execute(
            "INSERT OR REPLACE INTO blackjack_bets (user_id, stake, first_bet, placed_at) "
            "VALUES (?, ?, ?, ?)",
            (user_id, stake, first_bet, now),
        )

    def delete_blackjack_stake(self, user_id: int) -> None:
        self._conn.execute("DELETE FROM blackjack_bets WHERE user_id = ?", (user_id,))

    def add_blackjack_result(self, user_id: int, at: int, staked: int, paid: int) -> None:
        self._conn.execute(
            "INSERT INTO blackjack_results (user_id, at, staked, paid) VALUES (?, ?, ?, ?)",
            (user_id, at, staked, paid),
        )

    def blackjack_net(self, start: int, end: int) -> list[tuple[int, int]]:
        """(user_id, won less lost) over the hands finished in [start, end), best first."""
        rows = self._conn.execute(
            "SELECT user_id, SUM(paid - staked) AS n FROM blackjack_results "
            "WHERE at >= ? AND at < ? GROUP BY user_id ORDER BY n DESC, user_id",
            (start, end),
        )
        return [(r["user_id"], r["n"]) for r in rows]

    def get_setting(self, key: str) -> str | None:
        row = self._conn.execute(
            "SELECT value FROM settings WHERE key = ?", (key,)
        ).fetchone()
        return row["value"] if row else None

    def delete_setting(self, key: str) -> None:
        """Remove a setting; nothing happens if it isn't set."""
        self._conn.execute("DELETE FROM settings WHERE key = ?", (key,))

    def set_setting(self, key: str, value: str) -> None:
        self._conn.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
            (key, value),
        )


def _check_board(board: str) -> None:
    if board not in BOARDS:
        raise ValueError(f"unknown board {board!r}")


def _split_sql(script: str) -> list[str]:
    """Split a migration into statements. Migrations must not put `;` in
    string literals or triggers, which keeps this naive split correct."""
    return [s.strip() for s in script.split(";") if s.strip()]
