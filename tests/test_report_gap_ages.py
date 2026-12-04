"""Structured report gaps expose source ages from the report's evaluation clock."""
import importlib
import warnings
from contextlib import closing
from datetime import datetime, timezone

import pytest


@pytest.fixture
def report_age_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "report-gap-ages.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    instant = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)

    class FixedClock(datetime):
        calls = 0

        @classmethod
        def now(cls, tz=None):
            cls.calls += 1
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FixedClock)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Report ages must not run site checks.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    with TestClient(main.app) as client:
        yield client, main, FixedClock


def saved_evidence(main):
    return (main.store.list_sites(), main.store.recent_snapshots(100),
            main.store.recent_care_checks(100), main.store.health_counts())


@pytest.mark.parametrize("snapshot_at,care_at,snapshot_age,care_age,snapshot_state,care_state", [
    ("2026-11-27T02:00:00Z", "2026-12-03T22:00:00-05:00", 169.0, 0.0, "stale", "current"),
    ("2026-12-04 03:00:00", "2026-11-27 01:00:00", 0.0, 170.0, "current", "stale"),
    ("2026-11-27T02:59:59.999999Z", "2026-11-27T03:00:00Z", 168.0, 168.0, "stale", "current"),
    ("2026-12-04T01:54:00Z", None, 1.1, None, "current", "missing"),
    (None, "2026-12-04T02:48:00Z", None, 0.2, "missing", "current"),
    ("bad timestamp", "2026-12-04 03:00:00", None, 0.0, "invalid", "current"),
    ("2026-12-04 03:00:00", "", 0.0, None, "current", "invalid"),
    (b"imported invalid time", None, None, None, "invalid", "missing"),
    ("2026-12-04T04:00:00Z", "2026-12-04T05:00:00Z", -1.0, -2.0, "clock_skew", "clock_skew"),
    (None, None, None, None, "missing", "missing"),
], ids=["stale-fleet", "stale-care", "unrounded-boundary", "missing-care", "missing-fleet",
        "invalid-fleet", "blank-care", "imported-blob", "future", "registry-only"])
def test_report_gap_ages_match_coverage_without_writes(
    report_age_client, snapshot_at, care_at, snapshot_age, care_age, snapshot_state, care_state,
):
    client, main, clock = report_age_client
    account = "Église & Mission / 東京"
    for name, url, owner in (("Gap Site", "https://gap-age.example", account),
                             ("Outside Site", "https://outside-age.example", "Outside")):
        assert client.post("/snapshot", data={
            "name": name, "url": url, "client": owner,
            "uptime_ok": "true", "ssl_days": 90, "wp_updates": 0,
            "backup_age_hours": 12, "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False).status_code == 303
    with closing(main.store._connect()) as connection, connection:
        for table, column, value in (("snapshots", "captured_at", snapshot_at),
                                     ("care_checks", "checked_at", care_at)):
            if value is None:
                connection.execute(f"delete from {table}")
            else:
                connection.execute(f"update {table} set {column}=?", (value,))
    before = saved_evidence(main)

    for scope in ({}, {"client": account}):
        coverage = client.get("/api/monitoring-coverage", params=scope).json()
        for download in (False, True):
            previous_calls = clock.calls
            response = client.get("/api/report", params={**scope, "download": str(download).lower()})
            assert response.status_code == 200
            payload = response.json()
            assert clock.calls == previous_calls + 1
            assert payload["generated_at"] == "2026-12-04T03:00:00+00:00"
            assert payload["current_evidence_count"] == 0
            assert payload["status"] == "yellow"
            assert payload["monitoring_gap_count"] == len(payload["monitoring_gaps"]) == (1 if scope else 2)
            assert payload["line_count"] == len(payload["report"].splitlines())
            for gap in payload["monitoring_gaps"]:
                counterpart = next(site for site in coverage["sites"] if site["url"] == gap["url"])
                assert gap["snapshot_age_hours"] == counterpart["snapshot_age_hours"] == snapshot_age
                assert gap["care_check_age_hours"] == counterpart["care_check_age_hours"] == care_age
                assert gap["snapshot_freshness"] == snapshot_state
                assert gap["care_check_freshness"] == care_state
            if scope:
                assert payload["monitoring_gaps"][0]["client"] == account
                assert "Outside Site" not in payload["report"]
            assert ("content-disposition" in response.headers) == download
    assert saved_evidence(main) == before


@pytest.mark.parametrize("populated", [False, True])
def test_complete_and_empty_reports_do_not_invent_gap_ages(report_age_client, populated):
    client, main, _clock = report_age_client
    if populated:
        assert client.post("/snapshot", data={
            "name": "Current Site", "url": "https://current-age.example",
            "uptime_ok": "true", "ssl_days": 90, "wp_updates": 0,
            "backup_age_hours": 12, "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False).status_code == 303
        with closing(main.store._connect()) as connection, connection:
            connection.execute("update snapshots set captured_at='2026-12-04 03:00:00'")
            connection.execute("update care_checks set checked_at='2026-12-04 03:00:00'")
    before = saved_evidence(main)
    for download in (False, True):
        payload = client.get("/api/report", params={"download": str(download).lower()}).json()
        assert payload["monitoring_gaps"] == []
        assert payload["monitoring_gap_count"] == 0
        assert payload["current_evidence_count"] == int(populated)
        assert payload["status"] == ("green" if populated else "yellow")
    assert saved_evidence(main) == before
