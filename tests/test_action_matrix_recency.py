"""Action-matrix account recency follows UTC instants, not timestamp text."""
from datetime import datetime, timezone
import importlib
import sqlite3
import warnings

import pytest


@pytest.fixture
def matrix_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "matrix-recency.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = cls(2026, 12, 13, 9, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FrozenDatetime)
    with TestClient(main.app) as client:
        yield client, main.store


def capture(client, store, name, captured_at, account):
    url = f"https://matrix-recency.example/{name.lower()}"
    response = client.post("/snapshot", data={
        "name": name,
        "url": url,
        "client": account,
        "uptime_ok": "false",
        "ssl_days": "7",
        "wp_updates": "0",
        "backup_age_hours": "12",
        "response_ms": "100",
        "security_header_count": "3",
    }, follow_redirects=False)
    assert response.status_code == 303
    with sqlite3.connect(store.path) as con:
        con.execute(
            "update snapshots set captured_at=? where site_id=(select id from sites where url=?)",
            (captured_at, url),
        )
        con.execute("update care_checks set checked_at='2026-12-13T08:00:00Z'")
    return url


@pytest.mark.parametrize("account", ["Church", ""])
@pytest.mark.parametrize("reverse_order", [False, True])
@pytest.mark.parametrize("older,newer", [
    ("2026-12-12T08:00:00-04:00", "2026-12-12 13:00:00"),
    ("2026-12-12T15:00:00+05:00", "2026-12-12T11:00:00Z"),
    ("2026-12-12T12:00:00Z", "2026-12-12T12:00:00.500000+00:00"),
    ("2026-12-12T01:00:00+02:00", "2026-12-11T23:30:00Z"),
    ("2026-12-12T11:59:59Z", "2026-12-12T12:00:00Z"),
])
def test_matrix_selects_latest_instant_without_rewriting_evidence(
    matrix_client, account, reverse_order, older, newer,
):
    client, store = matrix_client
    timestamps = [newer, older] if reverse_order else [older, newer]
    urls = [capture(client, store, name, timestamp, account)
            for name, timestamp in zip(("Alpha", "Beta"), timestamps)]
    before = store.health_counts()

    response = client.get("/api/action-matrix")
    assert response.status_code == 200
    payload = response.json()
    assert payload["client_count"] == 1
    assert payload["site_count"] == payload["current_evidence_count"] == 2
    assert payload["open_action_count"] == payload["critical_action_count"] == 4
    assert payload["monitoring_gap_count"] == 0
    row = payload["clients"][0]
    assert row["client"] == (account or "Unassigned")
    assert row["latest_snapshot_at"] == newer
    assert {site["url"] for site in row["sites"]} == set(urls)
    assert not any(key.startswith("_") for key in row)
    assert store.health_counts() == before
    with sqlite3.connect(store.path) as con:
        assert [saved[0] for saved in con.execute(
            "select captured_at from snapshots order by id"
        )] == timestamps


@pytest.mark.parametrize("include_current", [False, True])
@pytest.mark.parametrize("untrusted,freshness", [
    ("not-a-timestamp", "invalid"),
    ("2026-12-14T00:00:00Z", "clock_skew"),
    ("2026-12-01T00:00:00Z", "stale"),
])
def test_matrix_recency_keeps_untrusted_observations_out_of_actions(
    matrix_client, include_current, untrusted, freshness,
):
    client, store = matrix_client
    current = "2026-12-12T12:00:00Z"
    if include_current:
        capture(client, store, "Current", current, "Church")
    excluded_url = capture(client, store, "Untrusted", untrusted, "Church")
    before = store.health_counts()

    payload = client.get("/api/action-matrix").json()
    assert payload["client_count"] == payload["site_count"] == int(include_current)
    assert payload["open_action_count"] == 2 * int(include_current)
    if include_current:
        assert payload["clients"][0]["latest_snapshot_at"] == current
    else:
        assert payload["clients"] == []
    assert payload["monitoring_gap_count"] == 1
    gap = payload["monitoring_clients"][0]["sites"][0]
    assert gap["url"] == excluded_url
    assert gap["snapshot_freshness"] == freshness
    assert store.health_counts() == before


def test_matrix_recency_stays_independent_per_account(matrix_client):
    client, store = matrix_client
    for name, stamp, account in [
        ("FirstOld", "2026-12-12T15:00:00+05:00", "First Church"),
        ("FirstNew", "2026-12-12T11:00:00Z", "First Church"),
        ("Second", "2026-12-12 18:00:00", "Second Church"),
        ("Unassigned", "2026-12-12T14:00:00-05:00", ""),
    ]:
        capture(client, store, name, stamp, account)
    before = store.health_counts()

    payload = client.get("/api/action-matrix").json()
    assert {row["client"]: row["latest_snapshot_at"] for row in payload["clients"]} == {
        "First Church": "2026-12-12T11:00:00Z",
        "Second Church": "2026-12-12 18:00:00",
        "Unassigned": "2026-12-12T14:00:00-05:00",
    }
    assert payload["client_count"] == 3
    assert payload["site_count"] == payload["current_evidence_count"] == 4
    assert payload["open_action_count"] == 8
    assert payload["monitoring_gap_count"] == 0
    assert store.health_counts() == before
