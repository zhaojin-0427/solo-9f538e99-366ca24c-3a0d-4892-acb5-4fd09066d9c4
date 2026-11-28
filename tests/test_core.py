"""Core logic tests, including a brute-force differential check."""

from __future__ import annotations

import itertools
import random

import pytest

from app import core


def make(code_answers: tuple[str, str, str], rest: int, regno: int) -> core.ContestantInput:
    a1, a2, a3 = code_answers
    return core.ContestantInput(regno, a1, a2, a3, rest)


def brute_rank(
    contestants: dict[int, tuple[str, str, str, int]],
    checked_in: set[int],
    std: tuple[str, str, str],
    regno: int,
) -> tuple[int, int]:
    """Reference ranking: (rank, total) among unchecked contestants."""
    def total(rec):
        a1, a2, a3, rest = rec
        return sum(a == s for a, s in zip((a1, a2, a3), std)) + rest

    pool = [(r, rec) for r, rec in contestants.items() if r not in checked_in]
    pool.sort(key=lambda item: (-total(item[1]), item[0]))
    for idx, (r, _) in enumerate(pool, start=1):
        if r == regno:
            return idx, total(contestants[regno])
    raise AssertionError("regno not in pool")


# ---------------------------------------------------------------------------
# Encoding
# ---------------------------------------------------------------------------


def test_encode_decode_roundtrip():
    for letters in itertools.product("ABCD", repeat=3):
        code = core.encode_answers(*letters)
        assert 0 <= code <= 63
        assert core.decode_answers(code) == letters


def test_question_score_edges():
    std = core.encode_answers("A", "B", "C")
    assert core.question_score(core.encode_answers("A", "B", "C"), std) == 3
    assert core.question_score(core.encode_answers("D", "D", "D"), std) == 0
    assert core.question_score(core.encode_answers("A", "D", "C"), std) == 2


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------


def test_bulk_ingest_and_idempotent_retry(conn):
    recs = [make(("A", "A", "A"), 10, r) for r in range(1, 11)]
    out = core.ingest_contestants(conn, recs, False)
    assert (out.inserted, out.updated, out.unchanged) == (10, 0, 0)

    again = core.ingest_contestants(conn, recs, False)
    assert (again.inserted, again.updated, again.unchanged) == (0, 0, 10)


def test_bulk_ingest_max_size(conn):
    recs = [make(("A", "B", "C"), r % 101, r) for r in range(1, 8193)]
    out = core.ingest_contestants(conn, recs, False)
    assert out.inserted == 8192


def test_duplicate_regno_in_batch_rejected(conn):
    recs = [make(("A", "A", "A"), 1, 5), make(("B", "B", "B"), 2, 5)]
    with pytest.raises(core.ServiceError) as exc:
        core.ingest_contestants(conn, recs, False)
    assert exc.value.status_code == 422


def test_batch_over_limit_rejected(conn):
    with pytest.raises(core.ServiceError) as exc:
        core.ingest_contestants(conn, [make(("A", "A", "A"), 0, 1)] * 8193, False)
    assert exc.value.status_code == 422


def test_conflicting_existing_requires_replace(conn):
    core.ingest_contestants(conn, [make(("A", "A", "A"), 10, 1)], False)
    with pytest.raises(core.ServiceError) as exc:
        core.ingest_contestants(conn, [make(("B", "B", "B"), 20, 1)], False)
    assert exc.value.status_code == 409

    out = core.ingest_contestants(conn, [make(("B", "B", "B"), 20, 1)], True)
    assert out.updated == 1
    got = core.read_contestant(conn, 1)
    assert (got.answer1, got.rest_score) == ("B", 20)


def test_checked_in_contestant_cannot_be_replaced(conn):
    core.correct_settings(conn, "A", "A", "A", 10)
    core.ingest_contestants(conn, [make(("A", "A", "A"), 50, 1)], False)
    core.check_in(conn, 1)
    with pytest.raises(core.ServiceError) as exc:
        core.ingest_contestants(conn, [make(("D", "D", "D"), 90, 1)], True)
    assert exc.value.status_code == 409
    got = core.read_contestant(conn, 1)
    assert (got.answer1, got.rest_score) == ("A", 50)


def test_failed_batch_is_atomic(conn):
    core.ingest_contestants(conn, [make(("A", "A", "A"), 10, 1)], False)
    # regno 2 is new, regno 1 conflicts: the whole batch must roll back.
    with pytest.raises(core.ServiceError):
        core.ingest_contestants(
            conn, [make(("A", "A", "A"), 10, 2), make(("B", "B", "B"), 10, 1)], False
        )
    assert core.read_contestant(conn, 2) is None
    assert core.read_contestant(conn, 1).answer1 == "A"


# ---------------------------------------------------------------------------
# Ranking
# ---------------------------------------------------------------------------


def test_tie_break_by_regno(conn):
    core.correct_settings(conn, "A", "A", "A", 10)
    # Same total (3+0 and 0+3 and 2+1): ordered by regno.
    core.ingest_contestants(
        conn,
        [
            make(("A", "A", "A"), 0, 30),
            make(("D", "D", "D"), 3, 10),
            make(("A", "A", "D"), 1, 20),
        ],
        False,
    )
    assert core.check_eligibility(conn, 10).rank == 1
    assert core.check_eligibility(conn, 20).rank == 2
    assert core.check_eligibility(conn, 30).rank == 3


def test_checked_in_leaves_ranking_pool(conn):
    core.correct_settings(conn, "A", "A", "A", 10)
    core.ingest_contestants(
        conn,
        [
            make(("A", "A", "A"), 90, 1),
            make(("A", "A", "A"), 80, 2),
            make(("A", "A", "A"), 70, 3),
        ],
        False,
    )
    assert core.check_eligibility(conn, 3).rank == 3
    core.check_in(conn, 1)
    assert core.check_eligibility(conn, 3).rank == 2
    core.check_in(conn, 2)
    assert core.check_eligibility(conn, 3).rank == 1
    assert core.check_eligibility(conn, 3).qualified is True


def test_seat_boundary(conn):
    core.correct_settings(conn, "A", "A", "A", 2)
    core.ingest_contestants(
        conn,
        [make(("A", "A", "A"), 100 - r, r) for r in range(1, 6)],
        False,
    )
    assert core.check_eligibility(conn, 1).qualified is True
    assert core.check_eligibility(conn, 2).qualified is True
    assert core.check_eligibility(conn, 3).qualified is False

    core.check_in(conn, 1)
    assert core.check_eligibility(conn, 2).qualified is True
    # After one check-in the pool shrinks: 3 is now rank 2 among {2,3,4,5}
    # and remaining seats = 1, so rank 2 > 1 -> not qualified.
    assert core.check_eligibility(conn, 3).qualified is False


def test_zero_seats(conn):
    core.correct_settings(conn, "A", "A", "A", 0)
    core.ingest_contestants(conn, [make(("A", "A", "A"), 100, 1)], False)
    assert core.check_eligibility(conn, 1).qualified is False
    with pytest.raises(core.ServiceError) as exc:
        core.check_in(conn, 1)
    assert exc.value.status_code == 409


# ---------------------------------------------------------------------------
# Correction semantics
# ---------------------------------------------------------------------------


def test_correction_changes_ranking_without_touching_rows(conn):
    core.correct_settings(conn, "A", "A", "A", 1)
    core.ingest_contestants(
        conn,
        [
            make(("A", "A", "A"), 0, 1),   # 3 points under the old key
            make(("D", "D", "D"), 2, 2),   # 0 points under the old key
        ],
        False,
    )
    assert core.check_eligibility(conn, 1).qualified is True
    before = {r: dict(core.read_contestant(conn, r).__dict__) for r in (1, 2)}

    core.correct_settings(conn, "D", "D", "D", None)
    assert core.check_eligibility(conn, 2).qualified is True
    assert core.check_eligibility(conn, 1).qualified is False

    after = {r: dict(core.read_contestant(conn, r).__dict__) for r in (1, 2)}
    # Contestant rows are byte-for-byte unchanged: only derived scores differ.
    for regno in (1, 2):
        assert before[regno] == after[regno]


def test_correction_keeps_seats(conn):
    core.correct_settings(conn, "A", "A", "A", 2)
    core.ingest_contestants(
        conn,
        [make(("A", "A", "A"), 50, 1), make(("D", "D", "D"), 100, 2)],
        False,
    )
    first = core.check_in(conn, 1)
    assert first.seat_no == 1

    # Key correction would otherwise demote regno 1 behind regno 2.
    core.correct_settings(conn, "D", "D", "D", None)
    assert core.check_eligibility(conn, 1).checked_in is True
    assert core.check_eligibility(conn, 1).qualified is True
    # One seat is still free, so regno 2 can take it; its rank is now 1.
    assert core.check_in(conn, 2).seat_no == 2
    assert core.read_settings(conn).checked_in_count == 2
    # The corrected key gave regno 1's seat no special ranking power: it was
    # granted before the correction and is retained regardless.
    assert core.check_eligibility(conn, 1).seat_no == 1


def test_correction_cannot_revoke_a_full_house(conn):
    core.correct_settings(conn, "A", "A", "A", 1)
    core.ingest_contestants(
        conn,
        [make(("A", "A", "A"), 100, 1), make(("D", "D", "D"), 100, 2)],
        False,
    )
    assert core.check_eligibility(conn, 1).rank == 1
    core.check_in(conn, 1)
    core.correct_settings(conn, "D", "D", "D", None)  # regno 2 would now lead
    assert core.check_eligibility(conn, 1).checked_in is True
    assert core.check_eligibility(conn, 2).qualified is False
    with pytest.raises(core.ServiceError) as exc:
        core.check_in(conn, 2)
    assert exc.value.status_code == 409


def test_correction_does_not_resurrect_checked_in(conn):
    core.correct_settings(conn, "A", "A", "A", 3)
    core.ingest_contestants(
        conn, [make(("A", "A", "A"), 10, r) for r in (1, 2, 3)], False
    )
    core.check_in(conn, 1)
    # Correcting the key must not add the checked-in person back into the pool.
    core.correct_settings(conn, "B", "B", "B", None)
    assert core.check_eligibility(conn, 2).rank == 1
    total_checked = conn.execute("SELECT COUNT(*) FROM checkins").fetchone()[0]
    assert total_checked == 1


def test_correction_reads_no_contestant_rows(db_path):
    """A correction must not read or write contestants / checkins."""
    import sqlite3

    from app import db

    conn = db.connect(db_path)
    core.correct_settings(conn, "A", "A", "A", 8192)
    core.ingest_contestants(
        conn, [make(("A", "B", "C"), r % 101, r) for r in range(1, 101)], False
    )
    core.check_in(conn, 1)

    touched: list[tuple[int, str | None, str | None]] = []

    def authorizer(action, arg1, arg2, _dbname, _trigger):
        if arg1 in ("contestants", "checkins"):
            touched.append((action, arg1, arg2))
        return sqlite3.SQLITE_OK

    conn.set_authorizer(authorizer)
    try:
        core.correct_settings(conn, "B", "C", "D", 50)
    finally:
        conn.set_authorizer(None)
    assert touched == [], f"correction touched contestant/checkin tables: {touched}"
    conn.close()


# ---------------------------------------------------------------------------
# Differential test against brute force
# ---------------------------------------------------------------------------


def test_differential_random(conn):
    rng = random.Random(20261128)
    letters = "ABCD"

    for trial in range(40):
        regs = rng.sample(range(1, 300), rng.randint(1, 60))
        records = {}
        for r in regs:
            answers = (rng.choice(letters), rng.choice(letters), rng.choice(letters))
            records[r] = (*answers, rng.randint(0, 100))
        recs = [core.ContestantInput(r, *records[r]) for r in regs]
        # Fresh DB per trial.
        conn.execute("DELETE FROM checkins")
        conn.execute("DELETE FROM contestants")
        conn.execute("DELETE FROM code_totals")
        conn.execute("DELETE FROM rest_fenwick")
        conn.execute("DELETE FROM cell_regno_fenwick")
        conn.execute("UPDATE settings SET checked_in_count = 0, seats = 0")
        core.ingest_contestants(conn, recs, True)

        std = (rng.choice(letters), rng.choice(letters), rng.choice(letters))
        seats = rng.randint(0, max(1, len(regs) + 2))
        core.correct_settings(conn, *std, seats)

        checked_in: set[int] = set()
        # Query a sample of contestants before and after random check-ins.
        order = rng.sample(regs, len(regs))
        for step, regno in enumerate(order):
            expected_rank, expected_total = brute_rank(records, checked_in, std, regno)
            result = core.check_eligibility(conn, regno)
            assert result.rank == expected_rank, (trial, regno, result.rank, expected_rank)
            assert result.total == expected_total
            remaining = seats - len(checked_in)
            assert result.qualified == (expected_rank <= remaining)

            if rng.random() < 0.5 and expected_rank <= remaining:
                core.check_in(conn, regno)
                checked_in.add(regno)
            # Occasionally correct the key mid-stream.
            if step == len(order) // 2:
                std = (rng.choice(letters), rng.choice(letters), rng.choice(letters))
                core.correct_settings(conn, *std, None)
                # Checked-in seats survive a key correction.
                settings = core.read_settings(conn)
                assert settings.checked_in_count == len(checked_in)


# ---------------------------------------------------------------------------
# Counter read budget
# ---------------------------------------------------------------------------


def test_counter_reads_within_budget(conn):
    core.correct_settings(conn, "A", "B", "C", 8192)
    # Fill every answer code and a spread of rest scores.
    recs = []
    regno = 1
    for code in range(64):
        a1 = "ABCD"[code & 3]
        a2 = "ABCD"[(code >> 2) & 3]
        a3 = "ABCD"[(code >> 4) & 3]
        for rest in range(0, 101):
            if regno > 8192:
                break
            recs.append(core.ContestantInput(regno, a1, a2, a3, rest))
            regno += 1
    assert regno > 4000
    core.ingest_contestants(conn, recs, False)

    result = core.check_eligibility(conn, 4000)
    assert result.counters_read <= core.MAX_COUNTER_READS
    assert result.counters_read > 0

    # The worst-case guard must be inside the limit.
    assert core.CODE_COUNT + core.CODE_COUNT * (7 + 13) <= core.MAX_COUNTER_READS


def test_counter_reads_reported_for_checkin(conn):
    core.correct_settings(conn, "A", "A", "A", 10)
    core.ingest_contestants(
        conn, [make(("A", "A", "A"), 50, r) for r in range(1, 20)], False
    )
    result = core.check_in(conn, 5)
    assert 0 < result.counters_read <= core.MAX_COUNTER_READS
    retry = core.check_in(conn, 5)
    assert retry.already_checked_in is True
    assert retry.counters_read == 0


# ---------------------------------------------------------------------------
# Persistence / restart
# ---------------------------------------------------------------------------


def test_restart_preserves_state(db_path):
    from app import db

    conn = db.connect(db_path)
    core.correct_settings(conn, "A", "B", "C", 2)
    core.ingest_contestants(
        conn,
        [make(("A", "B", "C"), 70, 1), make(("A", "B", "C"), 60, 2)],
        False,
    )
    core.check_in(conn, 1)
    conn.close()

    db.init_db(db_path)  # simulate restart
    conn2 = db.connect(db_path)
    info = core.reconcile_state(conn2)
    assert info["checked_in_count"] == 1
    assert info["repaired_checked_in_count"] is False
    assert core.read_settings(conn2).checked_in_count == 1
    c = core.read_checkin(conn2, 1)
    assert c is not None and c.seat_no == 1
    assert core.check_eligibility(conn2, 2).rank == 1
    assert core.check_in(conn2, 2).seat_no == 2
    conn2.close()


def test_reconcile_repairs_tampered_count(conn):
    core.correct_settings(conn, "A", "A", "A", 2)
    core.ingest_contestants(
        conn, [make(("A", "A", "A"), 50, r) for r in (1, 2)], False
    )
    core.check_in(conn, 1)
    conn.execute("UPDATE settings SET checked_in_count = 7 WHERE id = 1")
    info = core.reconcile_state(conn)
    assert info["repaired_checked_in_count"] is True
    assert core.read_settings(conn).checked_in_count == 1


def test_summary_rebuild_is_equivalent(conn):
    core.correct_settings(conn, "A", "C", "D", 8192)
    recs = [make(("A", "B", "C"), (r * 7) % 101, r) for r in range(1, 200)]
    core.ingest_contestants(conn, recs, False)
    for r in range(1, 40, 3):
        core.check_in(conn, r)

    sample = [r for r in range(40, 200, 7)]
    before = {r: (core.check_eligibility(conn, r).rank,
                  core.check_eligibility(conn, r).total) for r in sample}
    core.rebuild_summaries(conn)
    after = {r: (core.check_eligibility(conn, r).rank,
                 core.check_eligibility(conn, r).total) for r in sample}
    assert before == after
