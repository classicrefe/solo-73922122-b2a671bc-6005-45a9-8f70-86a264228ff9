"""Regression tests for atomic passage entry with inline wait points.

Covers:
- omitted wait-point ids always create new points and avoid collisions with
  existing ids and ids explicitly filled in the same request;
- explicitly numbered points keep the original upsert rules;
- malformed inline wait points reject the whole request with a 4xx and leave
  points, passages and auto-number counters untouched;
- a failed entry can no longer flip a non-waitable corridor midpoint and
  thereby change closure impact assessment.
"""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.store import store


@pytest.fixture
def client():
    store.reset()
    with TestClient(app) as test_client:
        yield test_client


def point_ids(client: TestClient) -> set[str]:
    return {point["id"] for point in client.get("/api/points").json()}


def make_endpoints(client: TestClient) -> None:
    for pid in ("a", "b"):
        resp = client.post("/api/points", json={"id": pid, "name": pid})
        assert resp.status_code == 200, resp.text


# ---------- omitted ids must be new and collision-free ----------


def test_omitted_id_avoids_existing_pt0001_and_never_overwrites(
    client: TestClient,
) -> None:
    blocker = client.post(
        "/api/points",
        json={"id": "PT-0001", "name": "不可停留连廊中段", "can_wait": False},
    )
    assert blocker.status_code == 200, blocker.text
    make_endpoints(client)

    resp = client.post(
        "/api/passages",
        json={
            "id": "p",
            "from_point_id": "a",
            "to_point_id": "b",
            "minutes": 3,
            "wait_points": [{"name": "新增等候点"}],
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["wait_point_ids"] == ["PT-0002"]

    old = client.get("/api/points/PT-0001").json()
    assert old["can_wait"] is False
    assert old["name"] == "不可停留连廊中段"

    new = client.get("/api/points/PT-0002").json()
    assert new["can_wait"] is True
    assert new["name"] == "新增等候点"


def test_two_omitted_ids_in_one_request_are_distinct(client: TestClient) -> None:
    make_endpoints(client)
    resp = client.post(
        "/api/passages",
        json={
            "id": "p",
            "from_point_id": "a",
            "to_point_id": "b",
            "minutes": 3,
            "wait_points": [{"name": "等候点甲"}, {"name": "等候点乙"}],
        },
    )
    assert resp.status_code == 200, resp.text
    ids = resp.json()["wait_point_ids"]
    assert ids == ["PT-0001", "PT-0002"]
    assert len(set(ids)) == 2
    assert client.get("/api/points/PT-0001").json()["name"] == "等候点甲"
    assert client.get("/api/points/PT-0002").json()["name"] == "等候点乙"


def test_auto_id_avoids_explicit_id_in_same_request(client: TestClient) -> None:
    make_endpoints(client)
    for ordering in (
        [{"name": "自动点"}, {"id": "PT-0001", "name": "明确点"}],
        [{"id": "PT-0001", "name": "明确点"}, {"name": "自动点"}],
    ):
        store.reset()
        make_endpoints(client)
        resp = client.post(
            "/api/passages",
            json={
                "id": "p",
                "from_point_id": "a",
                "to_point_id": "b",
                "minutes": 3,
                "wait_points": ordering,
            },
        )
        assert resp.status_code == 200, resp.text
        ids = resp.json()["wait_point_ids"]
        assert len(ids) == 2
        assert len(set(ids)) == 2
        assert "PT-0001" in ids
        assert "PT-0002" in ids
        # Explicit point kept its own name; auto point is separate.
        assert client.get("/api/points/PT-0001").json()["name"] == "明确点"
        assert client.get("/api/points/PT-0002").json()["name"] == "自动点"


def test_auto_id_avoids_explicit_wait_point_id_string(client: TestClient) -> None:
    make_endpoints(client)
    resp = client.post(
        "/api/passages",
        json={
            "id": "p",
            "from_point_id": "a",
            "to_point_id": "b",
            "minutes": 3,
            "wait_point_ids": ["PT-0001"],
            "wait_points": [{"name": "自动点"}],
        },
    )
    assert resp.status_code == 200, resp.text
    assert resp.json()["wait_point_ids"] == ["PT-0001", "PT-0002"]


# ---------- explicit ids keep original registration rules ----------


def test_explicit_string_id_marks_existing_waitable_without_rename(
    client: TestClient,
) -> None:
    client.post(
        "/api/points",
        json={"id": "mid", "name": "原名", "can_wait": False},
    )
    make_endpoints(client)
    resp = client.post(
        "/api/passages",
        json={
            "id": "p",
            "from_point_id": "a",
            "to_point_id": "b",
            "minutes": 3,
            "wait_point_ids": ["mid"],
        },
    )
    assert resp.status_code == 200, resp.text
    point = client.get("/api/points/mid").json()
    assert point["can_wait"] is True
    assert point["name"] == "原名"


def test_explicit_dict_id_creates_named_wait_point(client: TestClient) -> None:
    make_endpoints(client)
    resp = client.post(
        "/api/passages",
        json={
            "id": "p",
            "from_point_id": "a",
            "to_point_id": "b",
            "minutes": 3,
            "wait_points": [{"id": "cafe", "name": "咖啡角"}],
        },
    )
    assert resp.status_code == 200, resp.text
    point = client.get("/api/points/cafe").json()
    assert point["can_wait"] is True
    assert point["name"] == "咖啡角"


# ---------- atomic rejection of malformed requests ----------


@pytest.mark.parametrize(
    "bad_point",
    [
        {"id": {"not": "a string"}},
        {"id": ["list-id"]},
        {"name": 12345},
        ["unexpected", "list"],
        None,
    ],
)
def test_malformed_later_wait_point_rejects_everything(
    client: TestClient, bad_point
) -> None:
    # Existing non-waitable point that the first entry would flip.
    client.post(
        "/api/points",
        json={"id": "mid", "name": "连廊中段", "can_wait": False},
    )
    make_endpoints(client)
    before_points = point_ids(client)

    resp = client.post(
        "/api/passages",
        json={
            # omitted passage id would consume PS-0001 if not rolled back
            "from_point_id": "a",
            "to_point_id": "b",
            "minutes": 3,
            "wait_points": [
                "mid",
                {"name": "新增但应回滚"},
                bad_point,
            ],
        },
    )
    assert 400 <= resp.status_code < 500, resp.text

    # No passage created.
    assert client.get("/api/passages").json() == []
    # Point set unchanged (the omitted new point is gone).
    assert point_ids(client) == before_points
    # In-place wait flag edit rolled back.
    assert client.get("/api/points/mid").json()["can_wait"] is False

    # Next auto numbers are exactly what they were before the failed call.
    next_point = client.post("/api/points", json={"name": "下一个"})
    assert next_point.status_code == 200
    assert next_point.json()["id"] == "PT-0001"

    next_passage = client.post(
        "/api/passages",
        json={"from_point_id": "a", "to_point_id": "b", "minutes": 2},
    )
    assert next_passage.status_code == 200, next_passage.text
    assert next_passage.json()["id"] == "PS-0001"


def test_failed_request_restores_passage_counter_after_missing_endpoint(
    client: TestClient,
) -> None:
    client.post("/api/points", json={"id": "a"})
    resp = client.post(
        "/api/passages",
        json={
            "from_point_id": "a",
            "to_point_id": "ghost",
            "minutes": 3,
            "wait_points": [{"name": "x"}],
        },
    )
    assert resp.status_code == 404

    client.post("/api/points", json={"id": "b"})
    ok = client.post(
        "/api/passages",
        json={"from_point_id": "a", "to_point_id": "b", "minutes": 3},
    )
    assert ok.status_code == 200, ok.text
    assert ok.json()["id"] == "PS-0001"
    # The rolled-back wait point must not linger either.
    assert "PT-0001" not in point_ids(client)


# ---------- closure assessment must not see leaked wait flags ----------


def _build_mid_corridor(client: TestClient) -> str:
    for pid, waitable in (
        ("gate", False),
        ("mid", False),
        ("hall", False),
    ):
        client.post(
            "/api/points",
            json={"id": pid, "can_wait": waitable},
        )
    client.post(
        "/api/passages",
        json={"id": "g_m", "from_point_id": "gate", "to_point_id": "mid", "minutes": 5},
    )
    client.post(
        "/api/passages",
        json={"id": "m_h", "from_point_id": "mid", "to_point_id": "hall", "minutes": 5},
    )
    order = client.post(
        "/api/guide-orders",
        json={
            "start_point_id": "gate",
            "departure_minute": 0,
            "destination_point_id": "hall",
            "deadline_minute": 30,
        },
    ).json()
    oid = order["id"]
    check_in = client.post(
        f"/api/guide-orders/{oid}/check-ins",
        json={"point_id": "mid", "minute": 5},
    )
    assert check_in.status_code == 200, check_in.text
    return oid


def test_failed_entry_does_not_change_closure_assessment(
    client: TestClient,
) -> None:
    oid = _build_mid_corridor(client)

    bad = client.post(
        "/api/passages",
        json={
            "id": "bogus",
            "from_point_id": "gate",
            "to_point_id": "hall",
            "minutes": 1,
            "wait_points": ["mid", {"id": ["malformed"]}],
        },
    )
    assert 400 <= bad.status_code < 500

    assert client.get("/api/points/mid").json()["can_wait"] is False

    closure = client.post(
        "/api/closures",
        json={"passage_id": "m_h", "start_minute": 5, "end_minute": 20},
    )
    assert closure.status_code == 409, closure.text
    assert closure.json()["blocked_order_ids"] == [oid]
    assert client.get("/api/closures").json() == []


def test_valid_explicit_wait_point_still_allows_waiting_and_closure(
    client: TestClient,
) -> None:
    oid = _build_mid_corridor(client)

    ok = client.post(
        "/api/passages",
        json={
            "id": "designate_mid_wait",
            "from_point_id": "gate",
            "to_point_id": "hall",
            "minutes": 9,
            "wait_point_ids": ["mid"],
        },
    )
    assert ok.status_code == 200, ok.text
    assert client.get("/api/points/mid").json()["can_wait"] is True

    closure = client.post(
        "/api/closures",
        json={"passage_id": "m_h", "start_minute": 5, "end_minute": 20},
    )
    assert closure.status_code == 200, closure.text
    order = client.get(f"/api/guide-orders/{oid}").json()
    assert order["current_route"]["waits"][0]["point_id"] == "mid"
