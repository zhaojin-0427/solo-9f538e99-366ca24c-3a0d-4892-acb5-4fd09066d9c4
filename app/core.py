"""Domain logic for the check-in (检录) service.

Design constraints that drive this module
-----------------------------------------
1. Eligibility = rank among *not yet checked-in* contestants ordered by
   ``total`` descending then ``regno`` ascending; rank must be within the
   remaining seats.
2. ``total = correct_questions + rest_score``.  Standard answers may be
   corrected at any time.  A correction must not read or write contestants or
   check-in rows one by one.  Therefore every population summary below is
   keyed by the *raw answer code* and the *rest score* -- never by the derived
   total.  A correction is then a single update of the ``settings`` row.
3. Eligibility / check-in queries may only use the settings row, the queried
   contestant's own row, and pre-saved summaries.  They never scan contestants
   or check-ins.
4. Each eligibility / check-in call reads at most ``MAX_COUNTER_READS``
   summary counters and reports how many it actually read.

Summaries
---------
* ``code_totals``          - unchecked contestants per answer code.
* ``rest_fenwick``         - unchecked contestants per (code, rest) with a
                             Fenwick tree over rest.
* ``cell_regno_fenwick``   - unchecked contestants per (code, rest) with a
                             Fenwick tree over regno (tie-break).

Reading one Fenwick prefix costs O(log n) counters: at most 7 for rest
(size 101) and 13 for regno (size 8192).  For one query we touch at most 64
codes, so the worst case is 64 + 64 * (7 + 13) = 1344 counters, below the
1536 limit.
"""

from __future__ import annotations

import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Iterator, Sequence

ANSWER_LETTERS = "ABCD"
LETTER_TO_CODE = {"A": 0, "B": 1, "C": 2, "D": 3}
REGNO_MIN = 1
REGNO_MAX = 8192
REST_MAX = 100
REST_TREE_SIZE = REST_MAX + 1  # Fenwick index = rest + 1, 1..101
REGNO_TREE_SIZE = REGNO_MAX    # Fenwick index = regno, 1..8192
CODE_COUNT = 64
MAX_SEATS = 8192
MAX_COUNTER_READS = 1536
TOTAL_MAX = 3 + REST_MAX


class ServiceError(Exception):
    """Domain error that maps to an HTTP 4xx/5xx response."""

    def __init__(self, status_code: int, message: str):
        super().__init__(message)
        self.status_code = status_code
        self.message = message


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


# ---------------------------------------------------------------------------
# Encoding helpers
# ---------------------------------------------------------------------------


def encode_answers(a1: str, a2: str, a3: str) -> int:
    """Pack three answer letters into a 6-bit code (2 bits each)."""
    return (
        LETTER_TO_CODE[a1]
        | (LETTER_TO_CODE[a2] << 2)
        | (LETTER_TO_CODE[a3] << 4)
    )


def decode_answers(code: int) -> tuple[str, str, str]:
    return (
        ANSWER_LETTERS[code & 3],
        ANSWER_LETTERS[(code >> 2) & 3],
        ANSWER_LETTERS[(code >> 4) & 3],
    )


def question_score(code: int, std_code: int) -> int:
    """Number of questions whose answer matches the standard (0..3)."""
    score = 0
    for shift in (0, 2, 4):
        if ((code >> shift) & 3) == ((std_code >> shift) & 3):
            score += 1
    return score


# ---------------------------------------------------------------------------
# Fenwick helpers (pure, over 1-based sizes)
# ---------------------------------------------------------------------------


def fenwick_update_nodes(index: int, size: int) -> list[int]:
    nodes = []
    while index <= size:
        nodes.append(index)
        index += index & -index
    return nodes


def fenwick_prefix_nodes(index: int) -> list[int]:
    nodes = []
    while index > 0:
        nodes.append(index)
        index -= index & -index
    return nodes


# ---------------------------------------------------------------------------
# Read counter
# ---------------------------------------------------------------------------


class ReadCounter:
    """Counts summary counters actually read by one request."""

    __slots__ = ("total",)

    def __init__(self) -> None:
        self.total = 0

    def add(self, n: int) -> None:
        self.total += n
        if self.total > MAX_COUNTER_READS:
            raise ServiceError(
                500,
                f"counter read budget exceeded: {self.total} > {MAX_COUNTER_READS}",
            )

    def guard(self, worst_case: int) -> None:
        if worst_case > MAX_COUNTER_READS:
            raise ServiceError(
                500,
                f"query would read {worst_case} counters, limit is {MAX_COUNTER_READS}",
            )


# ---------------------------------------------------------------------------
# Settings and own-row reads (not population counters)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Settings:
    answer1: str
    answer2: str
    answer3: str
    seats: int
    checked_in_count: int

    @property
    def std_code(self) -> int:
        return encode_answers(self.answer1, self.answer2, self.answer3)

    @property
    def remaining_seats(self) -> int:
        return max(0, self.seats - self.checked_in_count)


@dataclass(frozen=True)
class Contestant:
    regno: int
    answer1: str
    answer2: str
    answer3: str
    code: int
    rest_score: int
    entered_at: str
    updated_at: str


@dataclass(frozen=True)
class Checkin:
    regno: int
    seat_no: int
    rank_at_checkin: int
    total_at_checkin: int
    checked_in_at: str


def read_settings(conn: sqlite3.Connection) -> Settings:
    row = conn.execute(
        "SELECT answer1, answer2, answer3, seats, checked_in_count "
        "FROM settings WHERE id = 1"
    ).fetchone()
    if row is None:
        raise ServiceError(500, "settings row is missing")
    return Settings(
        answer1=row["answer1"],
        answer2=row["answer2"],
        answer3=row["answer3"],
        seats=row["seats"],
        checked_in_count=row["checked_in_count"],
    )


def read_contestant(conn: sqlite3.Connection, regno: int) -> Contestant | None:
    row = conn.execute(
        "SELECT regno, answer1, answer2, answer3, code, rest_score, "
        "entered_at, updated_at FROM contestants WHERE regno = ?",
        (regno,),
    ).fetchone()
    if row is None:
        return None
    return Contestant(
        regno=row["regno"],
        answer1=row["answer1"],
        answer2=row["answer2"],
        answer3=row["answer3"],
        code=row["code"],
        rest_score=row["rest_score"],
        entered_at=row["entered_at"],
        updated_at=row["updated_at"],
    )


def read_checkin(conn: sqlite3.Connection, regno: int) -> Checkin | None:
    row = conn.execute(
        "SELECT regno, seat_no, rank_at_checkin, total_at_checkin, checked_in_at "
        "FROM checkins WHERE regno = ?",
        (regno,),
    ).fetchone()
    if row is None:
        return None
    return Checkin(
        regno=row["regno"],
        seat_no=row["seat_no"],
        rank_at_checkin=row["rank_at_checkin"],
        total_at_checkin=row["total_at_checkin"],
        checked_in_at=row["checked_in_at"],
    )


# ---------------------------------------------------------------------------
# Summary reads (counted)
# ---------------------------------------------------------------------------


def read_code_totals(
    conn: sqlite3.Connection, counter: ReadCounter
) -> dict[int, int]:
    rows = conn.execute(
        "SELECT code, cnt FROM code_totals WHERE code BETWEEN 0 AND 63"
    ).fetchall()
    counter.add(len(rows))
    return {row["code"]: row["cnt"] for row in rows}


def _read_tree_prefix(
    conn: sqlite3.Connection,
    table: str,
    where: str,
    params: Sequence[object],
    index: int,
    counter: ReadCounter,
) -> int:
    nodes = fenwick_prefix_nodes(index)
    if not nodes:
        return 0
    placeholders = ",".join("?" for _ in nodes)
    rows = conn.execute(
        f"SELECT cnt FROM {table} WHERE {where} AND node IN ({placeholders})",
        [*params, *nodes],
    ).fetchall()
    counter.add(len(rows))
    return sum(row["cnt"] for row in rows)


def read_rest_prefix(
    conn: sqlite3.Connection, code: int, max_rest: int, counter: ReadCounter
) -> int:
    """Count unchecked contestants of ``code`` with rest <= max_rest."""
    return _read_tree_prefix(
        conn,
        "rest_fenwick",
        "code = ?",
        (code,),
        max_rest + 1,  # rest 0 -> Fenwick index 1
        counter,
    )


def read_cell_regno_prefix(
    conn: sqlite3.Connection,
    code: int,
    rest: int,
    max_regno: int,
    counter: ReadCounter,
) -> int:
    """Count unchecked contestants of (code, rest) with regno <= max_regno."""
    return _read_tree_prefix(
        conn,
        "cell_regno_fenwick",
        "code = ? AND rest = ?",
        (code, rest),
        max_regno,
        counter,
    )


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Ranking:
    total: int
    question_score: int
    rank: int          # 1-based rank among unchecked contestants
    ahead: int
    counters_read: int


def compute_ranking(
    conn: sqlite3.Connection,
    own: Contestant,
    settings: Settings,
    counter: ReadCounter,
) -> Ranking:
    """Rank ``own`` among the unchecked pool using only summary counters."""
    std = settings.std_code
    qscore_own = question_score(own.code, std)
    total_own = qscore_own + own.rest_score

    # Worst case: 64 code counters + per code a rest prefix (<=7) and a
    # regno prefix (<=13).
    counter.guard(CODE_COUNT + CODE_COUNT * (7 + 13))

    code_totals = read_code_totals(conn, counter)

    ahead = 0
    for code, population in code_totals.items():
        if population <= 0:
            continue
        q = question_score(code, std)
        threshold_rest = total_own - q  # rest needed to tie total_own

        if threshold_rest < 0:
            # Even rest = 0 gives total > total_own.
            ahead += population
            continue
        if threshold_rest > REST_MAX:
            # Even rest = 100 gives total < total_own: none ahead.
            continue

        # total > total_own: rest > threshold_rest.
        if threshold_rest < REST_MAX:
            rest_le = read_rest_prefix(conn, code, threshold_rest, counter)
            ahead += population - rest_le
        # total == total_own and regno < own.regno.
        if own.regno > REGNO_MIN:
            ahead += read_cell_regno_prefix(
                conn, code, threshold_rest, own.regno - 1, counter
            )

    return Ranking(
        total=total_own,
        question_score=qscore_own,
        rank=ahead + 1,
        ahead=ahead,
        counters_read=counter.total,
    )


# ---------------------------------------------------------------------------
# Transactions
# ---------------------------------------------------------------------------


@contextmanager
def transaction(conn: sqlite3.Connection, immediate: bool = False) -> Iterator[None]:
    conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")


# ---------------------------------------------------------------------------
# Summary maintenance
# ---------------------------------------------------------------------------


def _apply_deltas(
    conn: sqlite3.Connection,
    code_delta: dict[int, int],
    rest_delta: dict[tuple[int, int], int],
    cell_delta: dict[tuple[int, int, int], int],
) -> None:
    """Apply aggregated summary deltas.

    Rows are created at 0 first and then updated, instead of using an upsert:
    SQLite evaluates ``CHECK (cnt >= 0)`` on the candidate row *before*
    resolving the upsert conflict, so a negative delta would be rejected even
    when the final value is still non-negative.
    """
    if code_delta:
        conn.executemany(
            "INSERT OR IGNORE INTO code_totals (code, cnt) VALUES (?, 0)",
            [(c,) for c in code_delta],
        )
        conn.executemany(
            "UPDATE code_totals SET cnt = cnt + ? WHERE code = ?",
            [(d, c) for c, d in code_delta.items()],
        )
    if rest_delta:
        conn.executemany(
            "INSERT OR IGNORE INTO rest_fenwick (code, node, cnt) VALUES (?, ?, 0)",
            [(c, n) for c, n in rest_delta],
        )
        conn.executemany(
            "UPDATE rest_fenwick SET cnt = cnt + ? WHERE code = ? AND node = ?",
            [(d, c, n) for (c, n), d in rest_delta.items()],
        )
    if cell_delta:
        conn.executemany(
            "INSERT OR IGNORE INTO cell_regno_fenwick (code, rest, node, cnt) "
            "VALUES (?, ?, ?, 0)",
            [(c, r, n) for c, r, n in cell_delta],
        )
        conn.executemany(
            "UPDATE cell_regno_fenwick SET cnt = cnt + ? "
            "WHERE code = ? AND rest = ? AND node = ?",
            [(d, c, r, n) for (c, r, n), d in cell_delta.items()],
        )


def _accumulate_delta(
    code_delta: dict[int, int],
    rest_delta: dict[tuple[int, int], int],
    cell_delta: dict[tuple[int, int, int], int],
    code: int,
    rest: int,
    regno: int,
    sign: int,
) -> None:
    code_delta[code] = code_delta.get(code, 0) + sign
    for node in fenwick_update_nodes(rest + 1, REST_TREE_SIZE):
        key = (code, node)
        rest_delta[key] = rest_delta.get(key, 0) + sign
    for node in fenwick_update_nodes(regno, REGNO_TREE_SIZE):
        key = (code, rest, node)
        cell_delta[key] = cell_delta.get(key, 0) + sign


# ---------------------------------------------------------------------------
# Bulk ingestion
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ContestantInput:
    regno: int
    answer1: str
    answer2: str
    answer3: str
    rest_score: int

    @property
    def code(self) -> int:
        return encode_answers(self.answer1, self.answer2, self.answer3)


@dataclass(frozen=True)
class IngestResult:
    inserted: int
    updated: int
    unchanged: int
    total_in_batch: int


def ingest_contestants(
    conn: sqlite3.Connection,
    records: Sequence[ContestantInput],
    replace_existing: bool,
) -> IngestResult:
    """Insert a batch atomically.  Up to 8192 records in one call.

    * New regno -> inserted.
    * Existing, identical data -> unchanged (idempotent retry).
    * Existing, different data, not checked in -> updated only when
      ``replace_existing`` is true; otherwise 409.
    * Existing and checked in with different data -> always 409: the seat was
      granted on the original submission and must not be invalidated.
    """
    if not records:
        raise ServiceError(422, "batch is empty")
    if len(records) > REGNO_MAX:
        raise ServiceError(422, f"batch has {len(records)} records; max is {REGNO_MAX}")

    seen: set[int] = set()
    for rec in records:
        if not REGNO_MIN <= rec.regno <= REGNO_MAX:
            raise ServiceError(422, f"regno {rec.regno} out of range")
        if rec.regno in seen:
            raise ServiceError(422, f"duplicate regno {rec.regno} in batch")
        seen.add(rec.regno)
        if not 0 <= rec.rest_score <= REST_MAX:
            raise ServiceError(422, f"rest_score out of range for regno {rec.regno}")

    result = {"inserted": 0, "updated": 0, "unchanged": 0}

    with transaction(conn, immediate=True):
        existing: dict[int, sqlite3.Row] = {}
        regnos = list(seen)
        # Chunk to stay well below SQLite's variable limit.
        for start in range(0, len(regnos), 500):
            chunk = regnos[start : start + 500]
            placeholders = ",".join("?" for _ in chunk)
            rows = conn.execute(
                "SELECT c.regno, c.answer1, c.answer2, c.answer3, c.code, "
                "c.rest_score, (k.regno IS NOT NULL) AS checked_in "
                "FROM contestants c LEFT JOIN checkins k ON k.regno = c.regno "
                f"WHERE c.regno IN ({placeholders})",
                chunk,
            ).fetchall()
            for row in rows:
                existing[row["regno"]] = row

        code_delta: dict[int, int] = {}
        rest_delta: dict[tuple[int, int], int] = {}
        cell_delta: dict[tuple[int, int, int], int] = {}
        now = utcnow()
        inserts: list[tuple] = []
        updates: list[tuple] = []

        for rec in records:
            row = existing.get(rec.regno)
            if row is None:
                inserts.append(
                    (
                        rec.regno,
                        rec.answer1,
                        rec.answer2,
                        rec.answer3,
                        rec.code,
                        rec.rest_score,
                        now,
                        now,
                    )
                )
                _accumulate_delta(
                    code_delta, rest_delta, cell_delta,
                    rec.code, rec.rest_score, rec.regno, +1,
                )
                result["inserted"] += 1
                continue

            same = (
                row["answer1"] == rec.answer1
                and row["answer2"] == rec.answer2
                and row["answer3"] == rec.answer3
                and row["rest_score"] == rec.rest_score
            )
            if same:
                result["unchanged"] += 1
                continue
            if row["checked_in"]:
                raise ServiceError(
                    409,
                    f"regno {rec.regno} is already checked in; "
                    "its submission cannot be changed",
                )
            if not replace_existing:
                raise ServiceError(
                    409,
                    f"regno {rec.regno} already exists with different data",
                )

            # Replace: move the summary contribution from old to new cell.
            _accumulate_delta(
                code_delta, rest_delta, cell_delta,
                row["code"], row["rest_score"], rec.regno, -1,
            )
            _accumulate_delta(
                code_delta, rest_delta, cell_delta,
                rec.code, rec.rest_score, rec.regno, +1,
            )
            updates.append(
                (
                    rec.answer1,
                    rec.answer2,
                    rec.answer3,
                    rec.code,
                    rec.rest_score,
                    now,
                    rec.regno,
                )
            )
            result["updated"] += 1

        if inserts:
            conn.executemany(
                "INSERT INTO contestants "
                "(regno, answer1, answer2, answer3, code, rest_score, "
                "entered_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                inserts,
            )
        if updates:
            conn.executemany(
                "UPDATE contestants SET answer1 = ?, answer2 = ?, answer3 = ?, "
                "code = ?, rest_score = ?, updated_at = ? WHERE regno = ?",
                updates,
            )
        _apply_deltas(conn, code_delta, rest_delta, cell_delta)

    return IngestResult(
        inserted=result["inserted"],
        updated=result["updated"],
        unchanged=result["unchanged"],
        total_in_batch=len(records),
    )


# ---------------------------------------------------------------------------
# Settings correction
# ---------------------------------------------------------------------------


def correct_settings(
    conn: sqlite3.Connection,
    answer1: str | None,
    answer2: str | None,
    answer3: str | None,
    seats: int | None,
) -> Settings:
    """Correct standard answers and/or the seat count in one row update.

    Contestants, check-ins and summaries are untouched: summaries are keyed by
    raw answer codes, and the total is derived at query time.  The read-merge-
    write happens under one ``BEGIN IMMEDIATE``, so two concurrent partial
    corrections cannot clobber each other, and a failure leaves everything as
    it was.
    """
    for letter in (answer1, answer2, answer3):
        if letter is not None and letter not in ANSWER_LETTERS:
            raise ServiceError(422, f"invalid answer {letter!r}")
    if seats is not None and not 0 <= seats <= MAX_SEATS:
        raise ServiceError(422, f"seats must be between 0 and {MAX_SEATS}")

    with transaction(conn, immediate=True):
        current = read_settings(conn)
        new_answers = (
            answer1 if answer1 is not None else current.answer1,
            answer2 if answer2 is not None else current.answer2,
            answer3 if answer3 is not None else current.answer3,
        )
        new_seats = current.seats if seats is None else seats
        conn.execute(
            "UPDATE settings SET answer1 = ?, answer2 = ?, answer3 = ?, "
            "seats = ?, updated_at = ? WHERE id = 1",
            (*new_answers, new_seats, utcnow()),
        )

    return read_settings(conn)


# ---------------------------------------------------------------------------
# Eligibility and check-in
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EligibilityResult:
    regno: int
    checked_in: bool
    qualified: bool
    rank: int | None
    total: int
    question_score: int
    rest_score: int
    seats: int
    checked_in_count: int
    remaining_seats: int
    seat_no: int | None
    rank_at_checkin: int | None
    total_at_checkin: int | None
    checked_in_at: str | None
    standard_answers: tuple[str, str, str]
    counters_read: int
    reason: str


def check_eligibility(conn: sqlite3.Connection, regno: int) -> EligibilityResult:
    if not REGNO_MIN <= regno <= REGNO_MAX:
        raise ServiceError(422, f"regno must be between {REGNO_MIN} and {REGNO_MAX}")

    with transaction(conn):
        settings = read_settings(conn)
        own = read_contestant(conn, regno)
        if own is None:
            raise ServiceError(404, f"regno {regno} not found")
        checkin = read_checkin(conn, regno)

        counter = ReadCounter()
        if checkin is not None:
            # A seat is already held; report it without consuming another.
            qscore = question_score(own.code, settings.std_code)
            return EligibilityResult(
                regno=regno,
                checked_in=True,
                qualified=True,
                rank=checkin.rank_at_checkin,
                total=qscore + own.rest_score,
                question_score=qscore,
                rest_score=own.rest_score,
                seats=settings.seats,
                checked_in_count=settings.checked_in_count,
                remaining_seats=settings.remaining_seats,
                seat_no=checkin.seat_no,
                rank_at_checkin=checkin.rank_at_checkin,
                total_at_checkin=checkin.total_at_checkin,
                checked_in_at=checkin.checked_in_at,
                standard_answers=(settings.answer1, settings.answer2, settings.answer3),
                counters_read=0,
                reason="already checked in; seat is retained",
            )

        ranking = compute_ranking(conn, own, settings, counter)
        remaining = settings.remaining_seats
        qualified = ranking.rank <= remaining
        reason = (
            f"rank {ranking.rank} within {remaining} remaining seat(s)"
            if qualified
            else f"rank {ranking.rank} exceeds {remaining} remaining seat(s)"
        )
        return EligibilityResult(
            regno=regno,
            checked_in=False,
            qualified=qualified,
            rank=ranking.rank,
            total=ranking.total,
            question_score=ranking.question_score,
            rest_score=own.rest_score,
            seats=settings.seats,
            checked_in_count=settings.checked_in_count,
            remaining_seats=remaining,
            seat_no=None,
            rank_at_checkin=None,
            total_at_checkin=None,
            checked_in_at=None,
            standard_answers=(settings.answer1, settings.answer2, settings.answer3),
            counters_read=counter.total,
            reason=reason,
        )


@dataclass(frozen=True)
class CheckinResult:
    regno: int
    already_checked_in: bool
    seat_no: int
    rank_at_checkin: int
    total_at_checkin: int
    checked_in_at: str
    seats: int
    checked_in_count: int
    remaining_seats: int
    counters_read: int


def check_in(conn: sqlite3.Connection, regno: int) -> CheckinResult:
    """Atomically grant a seat if eligible at this instant.

    The write lock is taken before reading settings, so two concurrent
    requests cannot both claim the last seat.  A retry by an already checked-in
    contestant returns the existing seat and never increments the count.
    """
    if not REGNO_MIN <= regno <= REGNO_MAX:
        raise ServiceError(422, f"regno must be between {REGNO_MIN} and {REGNO_MAX}")

    with transaction(conn, immediate=True):
        settings = read_settings(conn)
        own = read_contestant(conn, regno)
        if own is None:
            raise ServiceError(404, f"regno {regno} not found")

        existing = read_checkin(conn, regno)
        if existing is not None:
            return CheckinResult(
                regno=regno,
                already_checked_in=True,
                seat_no=existing.seat_no,
                rank_at_checkin=existing.rank_at_checkin,
                total_at_checkin=existing.total_at_checkin,
                checked_in_at=existing.checked_in_at,
                seats=settings.seats,
                checked_in_count=settings.checked_in_count,
                remaining_seats=settings.remaining_seats,
                counters_read=0,
            )

        counter = ReadCounter()
        ranking = compute_ranking(conn, own, settings, counter)
        if ranking.rank > settings.remaining_seats:
            raise ServiceError(
                409,
                f"regno {regno} is not eligible: rank {ranking.rank} exceeds "
                f"{settings.remaining_seats} remaining seat(s)",
            )

        seat_no = settings.checked_in_count + 1
        checked_in_at = utcnow()
        conn.execute(
            "INSERT INTO checkins "
            "(regno, seat_no, rank_at_checkin, total_at_checkin, checked_in_at) "
            "VALUES (?, ?, ?, ?, ?)",
            (regno, seat_no, ranking.rank, ranking.total, checked_in_at),
        )
        conn.execute(
            "UPDATE settings SET checked_in_count = checked_in_count + 1, "
            "updated_at = ? WHERE id = 1",
            (checked_in_at,),
        )

        # Remove the new seat holder from the unchecked population summaries.
        code_delta: dict[int, int] = {}
        rest_delta: dict[tuple[int, int], int] = {}
        cell_delta: dict[tuple[int, int, int], int] = {}
        _accumulate_delta(
            code_delta, rest_delta, cell_delta,
            own.code, own.rest_score, regno, -1,
        )
        _apply_deltas(conn, code_delta, rest_delta, cell_delta)

        new_count = settings.checked_in_count + 1
        return CheckinResult(
            regno=regno,
            already_checked_in=False,
            seat_no=seat_no,
            rank_at_checkin=ranking.rank,
            total_at_checkin=ranking.total,
            checked_in_at=checked_in_at,
            seats=settings.seats,
            checked_in_count=new_count,
            remaining_seats=max(0, settings.seats - new_count),
            counters_read=counter.total,
        )


# ---------------------------------------------------------------------------
# Startup reconciliation (maintenance only, never used by queries)
# ---------------------------------------------------------------------------


def rebuild_summaries(conn: sqlite3.Connection) -> int:
    """Recompute all summaries from scratch.  Returns unchecked count.

    Maintenance/repair path only; never referenced by eligibility or check-in.
    """
    with transaction(conn, immediate=True):
        conn.execute("DELETE FROM code_totals")
        conn.execute("DELETE FROM rest_fenwick")
        conn.execute("DELETE FROM cell_regno_fenwick")

        code_delta: dict[int, int] = {}
        rest_delta: dict[tuple[int, int], int] = {}
        cell_delta: dict[tuple[int, int, int], int] = {}
        unchecked = 0
        rows = conn.execute(
            "SELECT c.code, c.rest_score, c.regno FROM contestants c "
            "WHERE NOT EXISTS (SELECT 1 FROM checkins k WHERE k.regno = c.regno)"
        ).fetchall()
        for row in rows:
            _accumulate_delta(
                code_delta, rest_delta, cell_delta,
                row["code"], row["rest_score"], row["regno"], +1,
            )
            unchecked += 1
        _apply_deltas(conn, code_delta, rest_delta, cell_delta)
    return unchecked


def reconcile_state(conn: sqlite3.Connection) -> dict[str, object]:
    """Startup consistency check using aggregate SQL only.

    Verifies three things against the authoritative tables:

    1. ``settings.checked_in_count`` equals the ledger size.
    2. the summed ``code_totals`` equals the real unchecked count;
    3. every ``code_totals`` row equals its group-by count.

    Under normal operation (atomic transactions) all match.  If any mismatch is
    found (e.g. manual DB tampering) the summaries are rebuilt once here; no
    eligibility or check-in request ever triggers a repair.  These checks use
    ``COUNT(*)``/``GROUP BY`` aggregates, never per-contestant row access on the
    query path.
    """
    with transaction(conn):
        actual_count = conn.execute("SELECT COUNT(*) FROM checkins").fetchone()[0]
        settings = read_settings(conn)
        unchecked = conn.execute(
            "SELECT COUNT(*) FROM contestants c WHERE NOT EXISTS "
            "(SELECT 1 FROM checkins k WHERE k.regno = c.regno)"
        ).fetchone()[0]
        summary_sum = conn.execute(
            "SELECT COALESCE(SUM(cnt), 0) FROM code_totals"
        ).fetchone()[0]
        mismatch = conn.execute(
            "SELECT COUNT(*) FROM ("
            "  SELECT c.code AS code, COUNT(*) AS real_cnt FROM contestants c "
            "  WHERE NOT EXISTS (SELECT 1 FROM checkins k WHERE k.regno = c.regno) "
            "  GROUP BY c.code"
            ") r LEFT JOIN code_totals t ON t.code = r.code "
            "WHERE COALESCE(t.cnt, 0) <> r.real_cnt"
        ).fetchone()[0]

    repaired_count = False
    if settings.checked_in_count != actual_count:
        with transaction(conn, immediate=True):
            conn.execute(
                "UPDATE settings SET checked_in_count = ?, updated_at = ? WHERE id = 1",
                (actual_count, utcnow()),
            )
        repaired_count = True

    repaired_summaries = False
    if summary_sum != unchecked or mismatch:
        rebuild_summaries(conn)
        repaired_summaries = True

    return {
        "checked_in_count": actual_count,
        "unchecked_count": unchecked,
        "repaired_checked_in_count": repaired_count,
        "rebuilt_summaries": repaired_summaries,
    }
