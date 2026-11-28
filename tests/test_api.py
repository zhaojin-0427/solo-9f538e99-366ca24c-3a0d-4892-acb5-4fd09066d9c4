"""HTTP API tests using FastAPI's TestClient."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app import main


@pytest.fixture()
def client(db_path):
    app = main.create_app(str(db_path))
    with TestClient(app) as c:
        yield c


def bulk(client, records, replace=False):
    return client.post(
        "/contestants/bulk",
        params={"replace_existing": str(replace).lower()},
        json={"contestants": records},
    )


def rec(regno, a1="A", a2="A", a3="A", rest=0):
    return {
        "regno": regno,
        "answer1": a1,
        "answer2": a2,
        "answer3": a3,
        "rest_score": rest,
    }


def test_docs_available(client):
    assert client.get("/docs").status_code == 200
    assert client.get("/openapi.json").status_code == 200


def test_settings_roundtrip(client):
    r = client.put("/settings", json={"answer1": "B", "answer2": "C", "answer3": "D", "seats": 10})
    assert r.status_code == 200
    body = r.json()
    assert body == {
        "answer1": "B", "answer2": "C", "answer3": "D",
        "seats": 10, "checked_in_count": 0, "remaining_seats": 10,
    }


def test_settings_rejects_empty_and_bad_values(client):
    assert client.put("/settings", json={}).status_code == 422
    assert client.put("/settings", json={"answer1": "E"}).status_code == 422
    assert client.put("/settings", json={"seats": -1}).status_code == 422
    assert client.put("/settings", json={"seats": 8193}).status_code == 422


def test_bulk_validation(client):
    assert bulk(client, []).status_code == 422
    assert bulk(client, [rec(0)]).status_code == 422
    assert bulk(client, [rec(8193)]).status_code == 422
    assert bulk(client, [rec(1, a1="Z")]).status_code == 422
    assert bulk(client, [rec(1, rest=101)]).status_code == 422
    assert bulk(client, [rec(1, rest=-1)]).status_code == 422
    assert bulk(client, [rec(1, rest=1.5)]).status_code == 422
    assert bulk(client, [rec(1), rec(1)]).status_code == 422


def test_bulk_accepts_8192(client):
    records = [rec(r, "A", "B", "C", r % 101) for r in range(1, 8193)]
    r = bulk(client, records)
    assert r.status_code == 200
    assert r.json()["inserted"] == 8192

    again = bulk(client, records)
    assert again.status_code == 200
    assert again.json()["unchanged"] == 8192


def test_eligibility_and_checkin_flow(client):
    client.put("/settings", json={"answer1": "A", "answer2": "B", "answer3": "C", "seats": 2})
    bulk(client, [
        rec(1, "A", "B", "C", 70),
        rec(2, "A", "B", "C", 60),
        rec(3, "A", "B", "C", 50),
    ])
    e = client.get("/contestants/1/eligibility").json()
    assert e["rank"] == 1 and e["qualified"] is True
    assert e["total"] == 73
    assert e["counters_read"] <= 1536
    assert client.get("/contestants/3/eligibility").json()["qualified"] is False

    c1 = client.post("/contestants/1/checkin").json()
    assert c1["seat_no"] == 1 and c1["already_checked_in"] is False
    c1b = client.post("/contestants/1/checkin").json()
    assert c1b["already_checked_in"] is True and c1b["seat_no"] == 1

    c2 = client.post("/contestants/2/checkin").json()
    assert c2["seat_no"] == 2
    assert client.post("/contestants/3/checkin").status_code == 409


def test_not_found_and_bad_regno(client):
    assert client.get("/contestants/5/eligibility").status_code == 404
    assert client.post("/contestants/5/checkin").status_code == 404
    assert client.get("/contestants/0/eligibility").status_code == 422
    assert client.get("/contestants/99999/eligibility").status_code == 422


def test_conflict_returns_detail(client):
    bulk(client, [rec(1, "A", "A", "A", 1)])
    r = bulk(client, [rec(1, "B", "B", "B", 2)])
    assert r.status_code == 409
    assert "already exists" in r.json()["detail"]


def test_correction_via_api(client):
    client.put("/settings", json={"answer1": "A", "answer2": "A", "answer3": "A", "seats": 1})
    bulk(client, [rec(1, "A", "A", "A", 0), rec(2, "D", "D", "D", 2)])
    assert client.get("/contestants/1/eligibility").json()["qualified"] is True
    client.put("/settings", json={"answer3": "D"})
    # Standard is now A,A,D: regno 1 scores 2, regno 2 scores 1.
    # regno 2 had 2 rest + 1 correct = 3 > regno 1's 2. Ranking unchanged here.
    client.put("/settings", json={"answer1": "D", "answer2": "D"})
    # Standard D,D,D: regno 2 scores 3 + 2 rest = 5; regno 1 scores 0 + 0 = 0.
    assert client.get("/contestants/1/eligibility").json()["qualified"] is False
    assert client.get("/contestants/2/eligibility").json()["qualified"] is True


def test_health(client):
    client.put("/settings", json={"seats": 4})
    h = client.get("/health").json()
    assert h["status"] == "ok" and h["remaining_seats"] == 4


def test_restart_persistence(db_path):
    app1 = main.create_app(str(db_path))
    with TestClient(app1) as c1:
        c1.put("/settings", json={"answer1": "B", "seats": 3})
        bulk(c1, [rec(1, "B", "B", "B", 90)])
        c1.post("/contestants/1/checkin")
    app2 = main.create_app(str(db_path))
    with TestClient(app2) as c2:
        s = c2.get("/settings").json()
        assert s["checked_in_count"] == 1 and s["answer1"] == "B"
        e = c2.get("/contestants/1/eligibility").json()
        assert e["checked_in"] is True and e["seat_no"] == 1


def test_lifespan_reconcile_runs(db_path):
    app = main.create_app(str(db_path))
    with TestClient(app) as c:
        info = c.app.state.reconcile
        assert info["checked_in_count"] == 0
        assert info["repaired_checked_in_count"] is False
