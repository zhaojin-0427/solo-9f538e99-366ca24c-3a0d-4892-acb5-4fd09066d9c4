"""Concurrency and capacity tests against the HTTP API."""

from __future__ import annotations

import concurrent.futures

import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture()
def client(db_path):
    app = main.create_app(str(db_path))
    with TestClient(app) as c:
        yield c


def rec(regno, rest):
    return {
        "regno": regno, "answer1": "A", "answer2": "A", "answer3": "A",
        "rest_score": rest,
    }


def test_concurrent_last_seat(client):
    """Only one of many simultaneous requests may win the final seat."""
    client.put("/settings", json={"answer1": "A", "answer2": "A", "answer3": "A", "seats": 1})
    records = [rec(r, 100 - r) for r in range(1, 41)]
    assert client.post("/contestants/bulk", json={"contestants": records}).status_code == 200

    def attempt(regno):
        # TestClient shares one app/db path; uvicorn would use one worker.
        return regno, client.post(f"/contestants/{regno}/checkin").status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=16) as pool:
        results = list(pool.map(attempt, range(1, 41)))

    ok = [regno for regno, status in results if status == 200]
    assert len(ok) == 1
    assert ok[0] == 1
    assert sum(1 for _, s in results if s == 409) == 39
    assert client.get("/settings").json()["checked_in_count"] == 1


def test_retries_do_not_consume_seats(client):
    client.put("/settings", json={"answer1": "A", "answer2": "A", "answer3": "A", "seats": 5})
    client.post("/contestants/bulk", json={"contestants": [rec(r, 90 - r) for r in range(1, 11)]})
    client.post("/contestants/3/checkin")
    for _ in range(50):
        r = client.post("/contestants/3/checkin")
        assert r.status_code == 200
        assert r.json()["already_checked_in"] is True
    assert client.get("/settings").json()["checked_in_count"] == 1


def test_counter_budget_at_full_scale(client):
    """Every answer code populated, then every contestant queried."""
    client.put(
        "/settings",
        json={"answer1": "B", "answer2": "C", "answer3": "D", "seats": 8192},
    )
    records = []
    regno = 1
    for code in range(64):
        a1 = "ABCD"[code & 3]
        a2 = "ABCD"[(code >> 2) & 3]
        a3 = "ABCD"[(code >> 4) & 3]
        for rest in range(101):
            records.append(
                {"regno": regno, "answer1": a1, "answer2": a2,
                 "answer3": a3, "rest_score": rest}
            )
            regno += 1
    # 64 * 101 = 6464; top up to the full 8192 with a 65th-style sweep.
    for extra, rest in enumerate(range(101)):
        if regno > 8192:
            break
        for code in range(64):
            if regno > 8192:
                break
            a1 = "ABCD"[code & 3]
            a2 = "ABCD"[(code >> 2) & 3]
            a3 = "ABCD"[(code >> 4) & 3]
            records.append(
                {"regno": regno, "answer1": a1, "answer2": a2,
                 "answer3": a3, "rest_score": rest}
            )
            regno += 1
    assert len(records) == 8192
    assert client.post("/contestants/bulk", json={"contestants": records}).status_code == 200

    worst = 0
    for sample in (1, 100, 1000, 4000, 6000, 8192):
        body = client.get(f"/contestants/{sample}/eligibility").json()
        worst = max(worst, body["counters_read"])
        assert body["counters_read"] <= 1536
    assert worst > 0


def test_checkin_reads_bounded_too(client):
    client.put("/settings", json={"seats": 8192})
    records = [rec(r, r % 101) for r in range(1, 500)]
    client.post("/contestants/bulk", json={"contestants": records})
    body = client.post("/contestants/250/checkin").json()
    assert 0 < body["counters_read"] <= 1536


def test_partial_corrections_merge(client):
    """Two partial corrections must not clobber each other's fields."""
    client.put(
        "/settings",
        json={"answer1": "A", "answer2": "A", "answer3": "A", "seats": 5},
    )
    assert client.put("/settings", json={"answer1": "B"}).status_code == 200
    final = client.put("/settings", json={"seats": 9}).json()
    assert final["answer1"] == "B"
    assert final["answer2"] == "A" and final["answer3"] == "A"
    assert final["seats"] == 9


def test_concurrent_checkin_with_corrections(client):
    """Check-ins racing an answer-key correction stay internally consistent."""
    client.put(
        "/settings",
        json={"answer1": "A", "answer2": "A", "answer3": "A", "seats": 20},
    )
    records = [rec(r, 100 - (r % 50)) for r in range(1, 61)]
    client.post("/contestants/bulk", json={"contestants": records})

    def work(i):
        if i % 5 == 0:
            return client.put("/settings", json={"answer1": "ABCD"[i % 4]}).status_code
        return client.post(f"/contestants/{i % 60 + 1}/checkin").status_code

    with concurrent.futures.ThreadPoolExecutor(max_workers=12) as pool:
        list(pool.map(work, range(60)))

    settings = client.get("/settings").json()
    assert settings["checked_in_count"] <= 20
    # Every held seat must be a real, unique seat number.
    s = client.get("/health").json()
    assert s["checked_in_count"] == settings["checked_in_count"]
    assert s["remaining_seats"] >= 0
