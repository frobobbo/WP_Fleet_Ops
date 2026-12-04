"""Monitoring-gap exports retain both recorded source times without health claims."""
import importlib
import warnings
from contextlib import closing
from datetime import datetime, timezone

import pytest

from wp_fleet_ops.checks import markdown_literal


@pytest.fixture
def report_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "gap-timestamps.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    instant = datetime(2026, 12, 4, 3, 0, tzinfo=timezone.utc)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FixedClock)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Report timestamps must not run site checks.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    with TestClient(main.app) as client:
        yield client, main


def saved_evidence(main):
    return (main.store.list_sites(), main.store.recent_snapshots(100),
            main.store.recent_care_checks(100), main.store.health_counts())


@pytest.mark.parametrize("snapshot_at,care_at", [
    ("2000-01-01 00:00:00", "2026-12-03T22:00:00-05:00"),
    ("2026-12-04 03:00:00", "2000-01-02T01:02:03+02:00"),
    ("2000-01-01 00:00:00", "2000-01-02T01:02:03+02:00"),
    ("bad [timestamp](https://example.invalid)\n# Forged", "2026-12-04 03:00:00"),
    ("2026-12-04 03:00:00", "bad <timestamp>\r\n- Forged"),
    ("2027-01-01T00:00:00Z", "2027-01-02T00:00:00Z"),
    ("", " \t "),
    (None, "2026-12-04 03:00:00"),
    ("2026-12-04 03:00:00", None),
    (None, None),
], ids=["stale-fleet", "stale-care", "both-stale", "invalid-fleet", "invalid-care",
        "future", "blank", "missing-fleet", "missing-care", "registry-only"])
def test_gap_exports_show_both_recorded_times_without_writes(report_client, snapshot_at, care_at):
    client, main = report_client
    account = "Église & Mission / 東京"
    assert client.post("/snapshot", data={
        "name": "Gap Site", "url": "https://gap-time.example", "client": account,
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
        for download in (False, True):
            params = {**scope, "download": str(download).lower()}
            markdown = client.get("/report", params=params)
            structured = client.get("/api/report", params=params)
            assert markdown.status_code == structured.status_code == 200
            payload = structured.json()
            assert payload["status"] == "yellow"
            assert payload["current_evidence_count"] == 0
            assert payload["monitoring_gap_count"] == 1
            assert payload["line_count"] == len(payload["report"].splitlines())
            assert payload["report"] == markdown.text
            for label, timestamp in (("Recorded fleet snapshot", snapshot_at),
                                     ("Recorded care check", care_at)):
                display = " ".join(str(timestamp).split()) if timestamp is not None else ""
                expected = f"  - {label}: {markdown_literal(display or 'Unavailable')}"
                assert expected in markdown.text.splitlines()
            assert "\n# Forged" not in markdown.text
            assert "\n- Forged" not in markdown.text
    assert saved_evidence(main) == before


def test_gap_timestamps_stay_account_scoped_and_out_of_current_reports(report_client):
    client, main = report_client
    for account, name in (("Selected", "Selected Site"), ("Outside", "Outside Site")):
        assert client.post("/snapshot", data={
            "name": name, "url": f"https://{account.lower()}.example", "client": account,
            "uptime_ok": "true", "ssl_days": 90, "wp_updates": 0,
            "backup_age_hours": 12, "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False).status_code == 303
    with closing(main.store._connect()) as connection, connection:
        connection.execute("update snapshots set captured_at='2001-02-03 04:05:06'")
        connection.execute("update care_checks set checked_at='2026-12-04 03:00:00'")
        connection.execute(
            "update snapshots set captured_at='2002-03-04 05:06:07' "
            "where site_id=(select id from sites where client='Outside')"
        )
    before = saved_evidence(main)
    scoped = client.get("/api/report", params={"client": "Selected"}).json()
    assert "Recorded fleet snapshot: 2001\\-02\\-03 04:05:06" in scoped["report"]
    assert "2002\\-03\\-04 05:06:07" not in scoped["report"]
    assert "Outside Site" not in scoped["report"]
    assert scoped["monitoring_gap_count"] == 1
    assert saved_evidence(main) == before

    with closing(main.store._connect()) as connection, connection:
        connection.execute("update snapshots set captured_at='2026-12-04 03:00:00'")
    before = saved_evidence(main)
    current = client.get("/api/report").json()
    assert current["current_evidence_count"] == 2
    assert current["monitoring_gap_count"] == 0
    assert "Recorded fleet snapshot:" not in current["report"]
    assert "Recorded care check:" not in current["report"]
    assert saved_evidence(main) == before
