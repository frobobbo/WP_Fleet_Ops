"""JSON exports expose the same scoped evidence gaps as the Markdown report."""
import importlib
import warnings
from contextlib import closing
from datetime import datetime, timezone

import pytest


CURRENT = "2026-12-04 10:00:00"
STALE = "2000-01-01 00:00:00"
FUTURE = "2027-01-01T00:00:00Z"


@pytest.fixture
def report_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "structured-gaps.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    instant = datetime(2026, 12, 4, 10, 0, tzinfo=timezone.utc)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FixedClock)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Exporting structured gaps must not run site checks.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    with TestClient(main.app) as client:
        yield client, main


def saved_evidence(main):
    return (main.store.list_sites(), main.store.recent_snapshots(100),
            main.store.recent_care_checks(100), main.store.health_counts())


def save_site(client, name="Gap Site", url="https://structured-gap.example", account="Selected"):
    assert client.post("/snapshot", data={
        "name": name, "url": url, "client": account, "uptime_ok": "true",
        "ssl_days": 90, "wp_updates": 0, "backup_age_hours": 12,
        "response_ms": 100, "security_header_count": 3,
    }, follow_redirects=False).status_code == 303


@pytest.mark.parametrize("snapshot_at,care_at,snapshot_state,care_state", [
    (STALE, CURRENT, "stale", "current"),
    (CURRENT, STALE, "current", "stale"),
    (STALE, STALE, "stale", "stale"),
    (None, CURRENT, "missing", "current"),
    (CURRENT, None, "current", "missing"),
    (None, None, "missing", "missing"),
    ("bad <timestamp>\n# Forged", CURRENT, "invalid", "current"),
    (CURRENT, " \t ", "current", "invalid"),
    (123, CURRENT, "invalid", "current"),
    (CURRENT, b"\xff<timestamp>", "current", "invalid"),
    (FUTURE, CURRENT, "clock_skew", "current"),
    (CURRENT, FUTURE, "current", "clock_skew"),
    (CURRENT, "2026-12-04T05:00:00-05:00", "current", "current"),
])
def test_structured_gaps_match_freshness_recorded_times_and_markdown(
    report_client, snapshot_at, care_at, snapshot_state, care_state,
):
    client, main = report_client
    save_site(client)
    with closing(main.store._connect()) as connection, connection:
        for table, column, value in (("snapshots", "captured_at", snapshot_at),
                                     ("care_checks", "checked_at", care_at)):
            if value is None:
                connection.execute(f"delete from {table}")
            else:
                connection.execute(f"update {table} set {column}=?", (value,))
    before = saved_evidence(main)
    current = snapshot_state == care_state == "current"
    evaluated_at = datetime.fromisoformat(CURRENT).replace(tzinfo=timezone.utc)
    age_by_state = {
        "current": 0.0,
        "stale": round((evaluated_at - datetime.fromisoformat(STALE).replace(tzinfo=timezone.utc)).total_seconds() / 3600, 1),
        "clock_skew": round((evaluated_at - datetime.fromisoformat(FUTURE)).total_seconds() / 3600, 1),
        "missing": None,
        "invalid": None,
    }
    expected = [] if current else [{
        "name": "Gap Site", "url": "https://structured-gap.example", "client": "Selected",
        "snapshot_freshness": snapshot_state, "care_check_freshness": care_state,
        "snapshot_age_hours": age_by_state[snapshot_state],
        "care_check_age_hours": age_by_state[care_state],
        "recommended_action": main._monitoring_coverage_action(snapshot_state, care_state),
        "latest_snapshot_at": str(snapshot_at) if snapshot_at is not None else None,
        "latest_care_check_at": str(care_at) if care_at is not None else None,
    }]

    for scope in ({}, {"client": "Selected"}):
        inline = client.get("/api/report", params=scope)
        download = client.get("/api/report", params={**scope, "download": "true"})
        assert inline.status_code == download.status_code == 200
        assert inline.json() == download.json()
        payload = inline.json()
        assert payload["monitoring_gaps"] == expected
        assert payload["monitoring_gap_count"] == len(expected)
        assert payload["current_evidence_count"] == int(current)
        assert payload["status"] == ("green" if current else "yellow")
        assert payload["report"] == client.get("/report", params=scope).text
        if not current:
            assert f"fleet snapshot {snapshot_state}; care check {care_state}." in payload["report"]
        head = client.head("/api/report", params={**scope, "download": "true"})
        assert head.status_code == 200
        assert head.content == b""
        assert dict(head.headers) == dict(download.headers)
    assert saved_evidence(main) == before


@pytest.mark.parametrize("snapshot_at,care_at,expected_action", [
    (STALE, CURRENT, "Capture a fresh fleet snapshot before relying on site health."),
    (CURRENT, STALE, "Capture a fresh care check before relying on site health."),
    (None, CURRENT, "Capture an initial fleet snapshot before relying on site health."),
    (CURRENT, None, "Capture an initial care check before relying on site health."),
    (None, None, "Capture an initial combined care check and fleet snapshot."),
    (STALE, STALE, "Capture a fresh fleet snapshot and a fresh care check before relying on site health."),
    (None, STALE, "Capture an initial fleet snapshot and a fresh care check before relying on site health."),
    (STALE, None, "Capture a fresh fleet snapshot and an initial care check before relying on site health."),
    ("invalid", CURRENT, "Capture a fresh fleet snapshot before relying on site health."),
    (CURRENT, FUTURE, "Capture a fresh care check before relying on site health."),
])
def test_report_gap_repair_guidance_requests_only_noncurrent_sources(
    report_client, snapshot_at, care_at, expected_action,
):
    client, main = report_client
    save_site(client)
    with closing(main.store._connect()) as connection, connection:
        for table, column, value in (("snapshots", "captured_at", snapshot_at),
                                     ("care_checks", "checked_at", care_at)):
            if value is None:
                connection.execute(f"delete from {table}")
            else:
                connection.execute(f"update {table} set {column}=?", (value,))
    before = saved_evidence(main)
    for scope in ({}, {"client": "Selected"}):
        coverage = client.get("/api/monitoring-coverage", params=scope).json()
        for download in (False, True):
            params = {**scope, "download": str(download).lower()}
            response = client.get("/api/report", params=params)
            assert response.status_code == 200
            payload = response.json()
            assert payload["status"] == "yellow"
            assert payload["current_evidence_count"] == 0
            assert payload["monitoring_gap_count"] == len(payload["monitoring_gaps"]) == 1
            gap = payload["monitoring_gaps"][0]
            assert gap["recommended_action"] == expected_action
            assert gap["recommended_action"] == coverage["sites"][0]["recommended_action"]
            assert expected_action in payload["report"]
            assert "until both monitoring sources are refreshed" not in payload["report"]
            assert "Capture a fresh combined check before publishing site health." not in payload["report"]
            markdown = client.get("/report", params=params)
            assert markdown.status_code == 200
            assert markdown.text == payload["report"]
    assert saved_evidence(main) == before


def test_structured_gaps_preserve_account_scope_and_deterministic_order(report_client):
    client, main = report_client
    account = "Église & Mission / 東京"
    for url, label in (("https://z-gap.example", account), ("https://a-gap.example", account),
                       ("https://outside-gap.example", "Outside"),
                       ("https://unassigned-gap.example", "")):
        main.store.upsert_site("Same <Site>", url, label)
    before = saved_evidence(main)
    full = client.get("/api/report").json()
    assert full["monitoring_gap_count"] == len(full["monitoring_gaps"]) == 4
    assert full["monitoring_gaps"] == sorted(
        full["monitoring_gaps"], key=lambda row: (row["client"].lower(), row["name"].lower(), row["url"]),
    )
    scoped = client.get("/api/report", params={"client": f"  {account}  "}).json()
    assert scoped["client"] == account
    assert scoped["monitoring_gap_count"] == len(scoped["monitoring_gaps"]) == 2
    assert [row["url"] for row in scoped["monitoring_gaps"]] == [
        "https://a-gap.example", "https://z-gap.example",
    ]
    assert all(row["client"] == account and row["name"] == "Same <Site>"
               for row in scoped["monitoring_gaps"])
    unassigned = client.get("/api/report", params={"client": " uNaSsIgNeD "}).json()
    assert unassigned["monitoring_gap_count"] == len(unassigned["monitoring_gaps"]) == 1
    assert unassigned["monitoring_gaps"][0]["client"] == "Unassigned"
    assert unassigned["monitoring_gaps"][0]["url"] == "https://unassigned-gap.example"
    assert saved_evidence(main) == before


def test_empty_fleet_exports_empty_structured_gaps_without_claiming_health(report_client):
    client, main = report_client
    before = saved_evidence(main)
    response = client.get("/api/report?download=true")
    assert response.status_code == 200
    payload = response.json()
    assert payload["monitoring_gaps"] == []
    assert payload["monitoring_gap_count"] == payload["current_evidence_count"] == 0
    assert payload["status"] == "yellow"
    assert saved_evidence(main) == before
