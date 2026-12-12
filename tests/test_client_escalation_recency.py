"""Escalation recency compares UTC instants without rewriting saved evidence."""
from datetime import datetime, timezone
import importlib
import sqlite3
import warnings

import pytest


@pytest.fixture
def escalation_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "escalation-recency.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = cls(2026, 12, 12, 20, tzinfo=timezone.utc)
            return fixed.astimezone(tz) if tz is not None else fixed.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FrozenDatetime)
    with TestClient(main.app) as client:
        yield client, main.store


def capture(client, store, name, captured_at, account):
    url = f"https://escalation-recency.example/{name.lower()}"
    response = client.post("/snapshot", data={
        "name": name,
        "url": url,
        "client": account,
        "uptime_ok": "false",
        "ssl_days": "90",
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
        con.execute("update care_checks set checked_at='2026-12-12T19:00:00Z'")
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
def test_escalations_choose_latest_instant_and_preserve_timestamp_text(
    escalation_client, account, reverse_order, older, newer,
):
    client, store = escalation_client
    timestamps = [newer, older] if reverse_order else [older, newer]
    urls = [capture(client, store, name, timestamp, account)
            for name, timestamp in zip(("Alpha", "Beta"), timestamps)]
    before = store.health_counts()

    response = client.get("/api/client-escalations")
    assert response.status_code == 200
    payload = response.json()
    assert payload["client_count"] == 1
    assert payload["critical_incident_count"] == payload["affected_site_count"] == 2
    assert payload["monitoring_gap_count"] == 0
    row = payload["clients"][0]
    assert row["client"] == (account or "Unassigned")
    assert row["latest_snapshot_at"] == newer
    assert {incident["latest_snapshot_at"] for incident in row["incidents"]} == {older, newer}
    assert {incident["url"] for incident in row["incidents"]} == set(urls)
    assert not any(key.startswith("_") for key in row)
    assert store.health_counts() == before
    with sqlite3.connect(store.path) as con:
        assert [row[0] for row in con.execute(
            "select captured_at from snapshots order by id"
        )] == timestamps


@pytest.mark.parametrize("untrusted,freshness", [
    ("not-a-timestamp", "invalid"),
    ("2026-12-13T00:00:00Z", "clock_skew"),
    ("2026-12-01T00:00:00Z", "stale"),
])
def test_escalation_recency_excludes_untrusted_incidents(escalation_client, untrusted, freshness):
    client, store = escalation_client
    current = "2026-12-12T12:00:00Z"
    capture(client, store, "Current", current, "Church")
    excluded_url = capture(client, store, "Untrusted", untrusted, "Church")
    before = store.health_counts()

    payload = client.get("/api/client-escalations").json()
    assert payload["client_count"] == 1
    assert payload["critical_incident_count"] == payload["affected_site_count"] == 1
    assert payload["clients"][0]["latest_snapshot_at"] == current
    assert payload["monitoring_gap_count"] == 1
    assert payload["monitoring_gaps"][0]["url"] == excluded_url
    assert payload["monitoring_gaps"][0]["snapshot_freshness"] == freshness
    assert store.health_counts() == before
