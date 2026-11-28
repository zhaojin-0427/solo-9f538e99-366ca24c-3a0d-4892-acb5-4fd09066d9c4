"""SQLite persistence layer for the check-in service.

Tables
------
settings
    Singleton row: the standard answers, the number of seats and how many
    contestants currently hold a seat.

contestants
    One immutable-for-checked-in row per registration number.  ``code`` is the
    6-bit encoding of the three raw answers (each letter -> 2 bits).  It does
    **not** depend on the standard answers, which is what allows an answer-key
    correction to be a single-row update.

checkins
    Seat ledger.  A row means the contestant holds a seat.  Rows are never
    deleted, so a later answer-key correction cannot revoke a seat.

rest_fenwick
    Pre-saved population summary #1.  For every answer code, a Fenwick tree
    over the reversed rest score (0..100), counting only contestants that are
    **not** checked in yet.

cell_regno_fenwick
    Pre-saved population summary #2.  For every (answer code, rest score) cell,
    a Fenwick tree over the registration number.  This provides the
    registration-number tie-break without scanning contestants.

Only these summaries plus the singleton settings row and the queried
contestant's own row are used when deciding eligibility or checking in.
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

DEFAULT_DB_PATH = "data/checkin.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    id               INTEGER PRIMARY KEY CHECK (id = 1),
    answer1          TEXT NOT NULL CHECK (answer1 IN ('A','B','C','D')),
    answer2          TEXT NOT NULL CHECK (answer2 IN ('A','B','C','D')),
    answer3          TEXT NOT NULL CHECK (answer3 IN ('A','B','C','D')),
    seats            INTEGER NOT NULL CHECK (seats BETWEEN 0 AND 8192),
    checked_in_count INTEGER NOT NULL DEFAULT 0 CHECK (checked_in_count >= 0),
    updated_at       TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS contestants (
    regno      INTEGER PRIMARY KEY CHECK (regno BETWEEN 1 AND 8192),
    answer1    TEXT NOT NULL CHECK (answer1 IN ('A','B','C','D')),
    answer2    TEXT NOT NULL CHECK (answer2 IN ('A','B','C','D')),
    answer3    TEXT NOT NULL CHECK (answer3 IN ('A','B','C','D')),
    code       INTEGER NOT NULL CHECK (code BETWEEN 0 AND 63),
    rest_score INTEGER NOT NULL CHECK (rest_score BETWEEN 0 AND 100),
    entered_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS checkins (
    regno             INTEGER PRIMARY KEY REFERENCES contestants(regno)
                          ON DELETE RESTRICT,
    seat_no           INTEGER NOT NULL UNIQUE CHECK (seat_no >= 1),
    rank_at_checkin   INTEGER NOT NULL CHECK (rank_at_checkin >= 1),
    total_at_checkin  INTEGER NOT NULL CHECK (total_at_checkin BETWEEN 0 AND 103),
    checked_in_at     TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS code_totals (
    code INTEGER PRIMARY KEY CHECK (code BETWEEN 0 AND 63),
    cnt  INTEGER NOT NULL CHECK (cnt >= 0)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS rest_fenwick (
    code INTEGER NOT NULL CHECK (code BETWEEN 0 AND 63),
    node INTEGER NOT NULL CHECK (node BETWEEN 1 AND 101),
    cnt  INTEGER NOT NULL CHECK (cnt >= 0),
    PRIMARY KEY (code, node)
) WITHOUT ROWID;

CREATE TABLE IF NOT EXISTS cell_regno_fenwick (
    code INTEGER NOT NULL CHECK (code BETWEEN 0 AND 63),
    rest INTEGER NOT NULL CHECK (rest BETWEEN 0 AND 100),
    node INTEGER NOT NULL CHECK (node BETWEEN 1 AND 8192),
    cnt  INTEGER NOT NULL CHECK (cnt >= 0),
    PRIMARY KEY (code, rest, node)
) WITHOUT ROWID;
"""


def resolve_db_path(db_path: str | None = None) -> Path:
    return Path(db_path or os.environ.get("DB_PATH") or DEFAULT_DB_PATH)


def connect(db_path: str | Path) -> sqlite3.Connection:
    """Open one connection for one request (autocommit; explicit BEGIN)."""
    conn = sqlite3.connect(
        str(db_path),
        timeout=30,
        isolation_level=None,
        check_same_thread=False,
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA synchronous = FULL")
    return conn


def init_db(db_path: str | Path) -> None:
    """Create the schema and the singleton settings row if missing.

    Idempotent: existing contestants, seats and summaries are preserved, so a
    restart continues exactly where the service stopped.
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(path), timeout=60, isolation_level=None)
    try:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("PRAGMA synchronous = FULL")
        conn.executescript(SCHEMA)
        conn.execute(
            """
            INSERT OR IGNORE INTO settings
                (id, answer1, answer2, answer3, seats, checked_in_count, updated_at)
            VALUES (1, 'A', 'A', 'A', 0, 0, datetime('now'))
            """
        )
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    finally:
        conn.close()
