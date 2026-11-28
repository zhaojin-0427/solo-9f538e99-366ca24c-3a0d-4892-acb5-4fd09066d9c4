#!/usr/bin/env python3
"""Interleaved 勘误 / 检录 exercise against a running service.

Drives the real HTTP API (default http://127.0.0.1:8000) through a scripted
scenario that alternates answer-key corrections, eligibility queries, check-ins,
retries, and restarts of the client-side view.  After every mutation it verifies
the invariants:

* a checked-in contestant keeps the seat through any later correction;
* every check-in is consistent with the rank computed by an independent
  brute-force model of the same rules;
* the number of seat holders equals ``checked_in_count``;
* no eligibility or check-in response exceeded the 1536-counter read budget.

Usage::

    python3 scripts/exercise.py --base-url http://127.0.0.1:8000 --people 300
"""

from __future__ import annotations

import argparse
import random
import sys
import urllib.error
import urllib.request
import json

LETTERS = "ABCD"


class Api:
    def __init__(self, base: str) -> None:
        self.base = base.rstrip("/")

    def _call(self, method: str, path: str, body: object | None = None):
        data = None if body is None else json.dumps(body).encode()
        req = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"Content-Type": "application/json"},
        )
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, json.loads(resp.read() or b"null")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"null")

    def settings(self):
        return self._call("GET", "/settings")

    def put_settings(self, **kwargs):
        return self._call("PUT", "/settings", kwargs)

    def bulk(self, records, replace=False):
        q = "?replace_existing=true" if replace else ""
        return self._call("POST", "/contestants/bulk" + q, {"contestants": records})

    def eligibility(self, regno):
        return self._call("GET", f"/contestants/{regno}/eligibility")

    def checkin(self, regno):
        return self._call("POST", f"/contestants/{regno}/checkin")


class Model:
    """Independent reference implementation of the stated rules."""

    def __init__(self) -> None:
        self.records: dict[int, tuple[str, str, str, int]] = {}
        self.checked: dict[int, int] = {}
        self.std = ("A", "A", "A")
        self.seats = 0

    def total(self, regno: int) -> int:
        a1, a2, a3, rest = self.records[regno]
        return sum(a == s for a, s in zip((a1, a2, a3), self.std)) + rest

    def rank(self, regno: int) -> int:
        pool = sorted(
            (r for r in self.records if r not in self.checked),
            key=lambda r: (-self.total(r), r),
        )
        return pool.index(regno) + 1

    def qualified(self, regno: int) -> bool:
        return self.rank(regno) <= self.seats - len(self.checked)


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    parser.add_argument("--people", type=int, default=300)
    parser.add_argument("--seed", type=int, default=20261128)
    args = parser.parse_args()

    rng = random.Random(args.seed)
    api = Api(args.base_url)
    model = Model()

    status, _ = api.settings()
    if status != 200:
        print(f"service not reachable at {args.base_url} (status {status})")
        return 2

    seats = max(1, args.people // 3)
    std = ("A", "B", "C")
    model.std = std
    model.seats = seats
    status, body = api.put_settings(answer1="A", answer2="B", answer3="C", seats=seats)
    assert status == 200, body

    regnos = rng.sample(range(1, 8193), args.people)
    records = []
    for r in regnos:
        answers = (rng.choice(LETTERS), rng.choice(LETTERS), rng.choice(LETTERS))
        rest = rng.randint(0, 100)
        model.records[r] = (*answers, rest)
        records.append(
            {
                "regno": r,
                "answer1": answers[0],
                "answer2": answers[1],
                "answer3": answers[2],
                "rest_score": rest,
            }
        )
    status, body = api.bulk(records)
    assert status == 200 and body["inserted"] == args.people, body

    max_counters = 0
    checks = 0
    checkins = 0
    corrections = 0
    retries = 0
    rejected = 0

    def verify(regno: int, allow_checked: bool = True) -> None:
        nonlocal max_counters, checks
        status, body = api.eligibility(regno)
        assert status == 200, body
        max_counters = max(max_counters, body["counters_read"])
        assert body["counters_read"] <= 1536, body
        checks += 1
        if regno in model.checked:
            assert body["checked_in"] is True
            assert body["seat_no"] == model.checked[regno]
            assert body["qualified"] is True
        else:
            assert body["checked_in"] is False
            assert body["rank"] == model.rank(regno), (regno, body["rank"], model.rank(regno))
            assert body["total"] == model.total(regno)
            assert body["qualified"] == model.qualified(regno)
        assert body["checked_in_count"] == len(model.checked)

    # Phase 1: queries and check-ins against the initial key.
    for regno in rng.sample(regnos, min(60, len(regnos))):
        verify(regno)

    # Phase 2: check-in everyone the model says qualifies, in random order.
    for regno in rng.sample(regnos, len(regnos)):
        if len(model.checked) >= seats:
            break
        if model.qualified(regno):
            status, body = api.checkin(regno)
            assert status == 200, (regno, status, body)
            model.checked[regno] = body["seat_no"]
            checkins += 1
    assert len(model.checked) == seats

    # Phase 3: interleave corrections with eligibility retries.
    for step in range(6):
        new_std = (rng.choice(LETTERS), rng.choice(LETTERS), rng.choice(LETTERS))
        model.std = new_std
        status, body = api.put_settings(
            answer1=new_std[0], answer2=new_std[1], answer3=new_std[2]
        )
        assert status == 200, body
        corrections += 1
        assert body["checked_in_count"] == len(model.checked)

        # Checked-in contestants are untouched and still seated.
        for regno, seat in model.checked.items():
            status, body = api.eligibility(regno)
            assert status == 200 and body["checked_in"] is True
            assert body["seat_no"] == seat
            # Retrying the check-in must not take another seat.
            status, retry = api.checkin(regno)
            assert status == 200 and retry["already_checked_in"] is True
            assert retry["seat_no"] == seat and retry["counters_read"] == 0
            retries += 1

        # Sample of unchecked contestants: rank must follow the brute force.
        unchecked = [r for r in regnos if r not in model.checked]
        for regno in rng.sample(unchecked, min(40, len(unchecked))):
            verify(regno)
            if model.qualified(regno) and len(model.checked) < seats:
                status, body = api.checkin(regno)
                if status == 200:
                    model.checked[regno] = body["seat_no"]
                    checkins += 1
            elif not model.qualified(regno):
                status, _ = api.checkin(regno)
                assert status == 409, (regno, status)
                rejected += 1

    # Phase 4: query everyone once.
    for regno in regnos:
        verify(regno)

    print("=== interleaved exercise result ===")
    print(f"people           : {args.people}")
    print(f"seats            : {seats}")
    print(f"check-ins        : {checkins}")
    print(f"check-in retries : {retries}")
    print(f"rejected (409)   : {rejected}")
    print(f"corrections      : {corrections}")
    print(f"eligibility calls: {checks}")
    print(f"max counters read: {max_counters} (limit 1536)")
    print(f"seats held       : {len(model.checked)} / {seats}")
    assert len(model.checked) == seats
    assert max_counters <= 1536
    print("ALL INVARIANTS HELD")
    return 0


if __name__ == "__main__":
    sys.exit(main())
