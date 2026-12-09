import os
import sqlite3
import warnings
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest


def make_test_client(tmp_path, revision="test-revision"):
    os.environ["WP_FLEET_OPS_DB"] = str(tmp_path / "test.sqlite3")
    os.environ["WP_FLEET_OPS_REVISION"] = revision
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import importlib
    import wp_fleet_ops.main as main

    importlib.reload(main)
    return TestClient(main.app)


@pytest.mark.parametrize("client_name", ["Bad\nClient", "Bad\x00Client", "Bad\u202eClient"])
def test_fetch_check_rejects_invalid_client_before_network_io(tmp_path, monkeypatch, client_name):
    from unittest.mock import Mock
    from wp_fleet_ops.checks import evaluate_site
    import wp_fleet_ops.main as main

    client = make_test_client(tmp_path)
    check = evaluate_site(
        "Fetch Validation", "https://fetch-validation.example",
        200, 250, 60, "unknown", 0, 24,
    )
    fetch = Mock(return_value=check)
    monkeypatch.setattr(main, "fetch_basic_site_check", fetch)

    response = client.post(
        "/care/fetch-check",
        data={"name": check.name, "url": check.url, "client": client_name},
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "Client name must contain only printable characters."}
    fetch.assert_not_called()
    assert main.store.health_counts() == {"sites": 0, "care_checks": 0, "fleet_snapshots": 0}


@pytest.mark.parametrize("client_name, expected", [("  Church Client  ", "Church Client"), ("", "")])
def test_fetch_check_preserves_valid_client_capture(tmp_path, monkeypatch, client_name, expected):
    from unittest.mock import Mock
    from wp_fleet_ops.checks import evaluate_site
    import wp_fleet_ops.main as main

    client = make_test_client(tmp_path)
    check = evaluate_site(
        "Fetch Validation", "https://fetch-validation.example",
        200, 250, 60, "unknown", 0, 24,
    )
    fetch = Mock(return_value=check)
    monkeypatch.setattr(main, "fetch_basic_site_check", fetch)

    response = client.post(
        "/care/fetch-check",
        data={"name": check.name, "url": check.url, "client": client_name},
        follow_redirects=False,
    )

    assert response.status_code == 303
    fetch.assert_called_once_with(
        check.name, check.url, wordpress_version="unknown", update_count=0, backup_age_hours=24,
    )
    assert main.store.list_sites()[0]["client"] == expected
    assert main.store.health_counts() == {"sites": 1, "care_checks": 1, "fleet_snapshots": 1}


def valid_snapshot_payload(**overrides):
    payload = {
        "name": "Test Site",
        "url": "https://test-site.example",
        "uptime_ok": "true",
        "ssl_days": "60",
        "wp_updates": "0",
        "backup_age_hours": "24",
        "response_ms": "250",
        "security_header_count": "3",
    }
    payload.update(overrides)
    return payload


@pytest.mark.parametrize("bad_timestamp", [0, 1.5, b"2026-01-01 00:00:00", True])
def test_non_text_observation_timestamp_is_invalid_not_a_server_error(tmp_path, bad_timestamp):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    now = datetime.now(timezone.utc)
    assert main._snapshot_freshness(bad_timestamp, now, 168) == ("invalid", None)
    assert main._latest_trusted_timestamp(
        [{"captured_at": bad_timestamp}], "captured_at", now,
    ) is None


@pytest.mark.parametrize(
    "bad_timestamp",
    ["0001-01-01T00:00:00+14:00", "9999-12-31T23:59:59-14:00"],
)
def test_out_of_range_utc_observation_is_invalid_not_a_server_error(tmp_path, bad_timestamp):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    now = datetime.now(timezone.utc)
    assert main._snapshot_freshness(bad_timestamp, now, 168) == ("invalid", None)
    assert main._latest_trusted_timestamp(
        [{"captured_at": bad_timestamp}], "captured_at", now,
    ) is None


def test_snapshot_without_header_count_does_not_invent_security_evidence(tmp_path):
    client = make_test_client(tmp_path)
    payload = valid_snapshot_payload()
    payload.pop("security_header_count")
    response = client.post("/snapshot", data=payload, follow_redirects=False)

    assert response.status_code == 303
    assert 'name="security_header_count" type="number" min="0" max="3" value="0"' in client.get("/").text
    snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    assert snapshot["security_header_count"] == 0
    site = client.get("/api/sites").json()["sites"][0]
    assert site["observed_score"] == 92
    assert any("Security headers need review" in alert["message"] for alert in site["observed_alerts"])


def test_manual_not_modified_response_marks_paired_uptime_down(tmp_path):
    client = make_test_client(tmp_path)
    response = client.post(
        "/care/manual-check",
        data={"name": "Not Modified", "url": "https://not-modified.example", "http_status": "304"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    snapshot = client.get("/api/sites").json()["sites"][0]
    assert snapshot["observed_score"] == 47
    assert snapshot["observed_status"] == "red"
    assert any("down or unreachable" in alert["message"] for alert in snapshot["observed_alerts"])

@pytest.mark.parametrize("http_status", [201, 204, 205, 206, 207, 208, 226, 299, 300, 302])
def test_manual_non_page_response_marks_paired_uptime_down(tmp_path, http_status):
    client = make_test_client(tmp_path)
    response = client.post(
        "/care/manual-check",
        data={"name": "No Homepage", "url": "https://no-homepage.example", "http_status": str(http_status)},
        follow_redirects=False,
    )
    assert response.status_code == 303
    snapshot = client.get("/api/sites").json()["sites"][0]
    assert snapshot["observed_score"] == 47
    assert snapshot["observed_status"] == "red"
    assert any("down or unreachable" in alert["message"] for alert in snapshot["observed_alerts"])

@pytest.mark.parametrize("http_status", [201, 204, 207, 208, 226, 299, 302])
def test_fetched_non_page_response_marks_paired_uptime_down(tmp_path, monkeypatch, http_status):
    client = make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    check = main.evaluate_site(
        "Unusable Fetch", "https://unusable-fetch.example", http_status, 200, 60,
        "unknown", 0, 24, {},
    )
    monkeypatch.setattr(main, "fetch_basic_site_check", lambda *_args, **_kwargs: check)
    response = client.post(
        "/care/fetch-check",
        data={"name": "Unusable Fetch", "url": "https://unusable-fetch.example"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    snapshot = client.get("/api/sites").json()["sites"][0]
    assert snapshot["observed_score"] == check.score == 47
    assert snapshot["observed_status"] == "red"
    assert any("down or unreachable" in alert["message"] for alert in snapshot["observed_alerts"])


def test_snapshot_lock_contention_is_retryable_and_recovers_atomically(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    original_connect = main.store._connect

    def short_wait_connect():
        connection = original_connect()
        # Exercise an actual SQLite writer lock without the normal 30s wait.
        connection.execute("pragma busy_timeout = 0")
        return connection

    monkeypatch.setattr(main.store, "_connect", short_wait_connect)

    with closing(original_connect()) as writer:
        writer.execute("begin immediate")
        try:
            response = client.post(
                "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
            )
            assert response.status_code == 503
            assert response.headers["Retry-After"] == "1"
            assert response.headers["Cache-Control"] == "no-store"
            assert response.json() == {
                "detail": "Database is busy. Retry the request shortly.",
            }
            assert client.get("/health").status_code == 200
            readiness = client.get("/ready")
            assert readiness.status_code == 503
            assert readiness.json()["database"] == "unavailable"
            assert readiness.headers["Retry-After"] == "1"
            header_only = client.head("/ready")
            assert header_only.status_code == 503
            assert header_only.headers["Retry-After"] == "1"
            assert header_only.content == b""
            for table in ("sites", "care_checks", "snapshots"):
                assert writer.execute(f"select count(*) from {table}").fetchone()[0] == 0
        finally:
            writer.rollback()

    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    readiness = client.get("/ready")
    assert readiness.status_code == 200
    assert {key: readiness.json()[key] for key in ("sites", "care_checks", "fleet_snapshots")} == {
        "sites": 1, "care_checks": 1, "fleet_snapshots": 1,
    }


@pytest.mark.parametrize("path", ["/", "/report", "/api/report", "/api/sites", "/api/site-directory"])
@pytest.mark.parametrize(
    "error_code",
    [sqlite3.SQLITE_BUSY, sqlite3.SQLITE_BUSY_SNAPSHOT, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_LOCKED_SHAREDCACHE],
)
def test_read_lock_errors_use_codes_not_database_error_text(tmp_path, monkeypatch, path, error_code):
    client = make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    error = sqlite3.OperationalError("private database details must not reach the response")
    error.sqlite_errorcode = error_code

    def blocked_read():
        raise error

    # Inject at the shared connection boundary: these endpoints read all three
    # inventories through report_evidence(), not separate dashboard reads.
    monkeypatch.setattr(main.store, "_connect", blocked_read)
    response = client.get(path)
    assert response.status_code == 503
    assert response.headers["Retry-After"] == "1"
    assert response.json() == {"detail": "Database is busy. Retry the request shortly."}
    assert "private database details" not in response.text


@pytest.mark.parametrize("error_code", [sqlite3.SQLITE_ERROR, sqlite3.SQLITE_READONLY, None])
@pytest.mark.parametrize("path", ["/api/sites", "/api/site-directory"])
def test_other_operational_errors_are_not_reported_as_retryable(tmp_path, monkeypatch, error_code, path):
    client = make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    error = sqlite3.OperationalError("database is locked")
    if error_code is not None:
        error.sqlite_errorcode = error_code

    def broken_read():
        raise error

    monkeypatch.setattr(main.store, "_connect", broken_read)
    with pytest.raises(sqlite3.OperationalError) as raised:
        client.get(path)
    assert raised.value is error


def test_health_and_report_endpoints(tmp_path):
    client = make_test_client(tmp_path)
    assert client.get("/health").json() == {
        "status": "ok",
        "app": "wp-fleet-ops",
        "revision": "test-revision",
    }
    response = client.post("/care/manual-check", data={"name": "A", "url": "https://a.example", "client": "Client A"}, follow_redirects=False)
    assert response.status_code == 303
    report = client.get("/report").text
    assert "Monthly WordPress Care Report" in report
    assert "WP FleetOps Maintenance Report" in report


@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status"),
    [
        (64, "green", "red"),
        (65, "green", "yellow"),
        (84, "green", "yellow"),
        (85, "green", "green"),
        (100, "yellow", "yellow"),
        (100, "red", "red"),
    ],
)
def test_combined_reports_reconcile_current_care_score_and_status(
    tmp_path, care_score, care_status, expected_status
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = ?, status = ?, actions_json = '[]'",
            (care_score, care_status),
        )
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]

    response = client.get("/api/report")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == expected_status
    assert payload["current_evidence_count"] == payload["care_check_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    care_heading = {"green": "Healthy", "yellow": "Maintenance scheduled", "red": "Needs attention"}[expected_status]
    fleet_heading = {"green": "Healthy", "yellow": "Watch", "red": "Needs attention"}[expected_status]
    for text in (payload["report"], client.get("/report").text):
        care, fleet = text.split("# WP FleetOps Maintenance Report", 1)
        assert f"## Test Site — {care_heading}" in care
        assert f"Score: {care_score}/100" in care
        assert f"## Test Site — {fleet_heading}" in fleet
        assert "Score: 100/100" in fleet
        assert f"Critical sites: {int(expected_status == 'red')}" in fleet
        if expected_status != "green":
            assert "Paired care finding escalates this site" in fleet
            assert "Review the paired care check and resolve its findings." in fleet
            assert "Continue normal maintenance cadence." not in fleet
            assert "looks healthy" not in care
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize(("table", "column"), [("snapshots", "captured_at"), ("care_checks", "checked_at")])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "9999-01-01 00:00:00", None])
def test_combined_reports_exclude_corrected_care_scores_with_incomplete_evidence(
    tmp_path, table, column, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 40, status = 'green'")
        if timestamp is None:
            con.execute(f"delete from {table}")
        else:
            con.execute(f"update {table} set {column} = ?", (timestamp,))

    payload = client.get("/api/report").json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == payload["care_check_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    for text in (payload["report"], client.get("/report").text):
        assert "Monitoring gaps: 1" in text
        assert "Critical sites: 0" in text
        assert "## Test Site" not in text
        assert "Score: 40/100" not in text
        assert "Paired care finding escalates this site" not in text


def test_combined_reports_preserve_critical_fleet_risk_over_care_warning(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(uptime_ok="false"), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 80, status = 'green'")

    payload = client.get("/api/report").json()
    assert payload["status"] == "red"
    for text in (payload["report"], client.get("/report").text):
        care, fleet = text.split("# WP FleetOps Maintenance Report", 1)
        assert "## Test Site — Needs attention" in care
        assert "## Test Site — Needs attention" in fleet
        assert "Critical sites: 1" in fleet


def test_text_report_counts_monitoring_evidence_gaps(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Covered", url="https://covered.example"),
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        "/sites",
        data={"name": "Needs Check", "url": "https://needs-check.example"},
        follow_redirects=False,
    ).status_code == 303

    structured = client.get("/api/report").json()
    assert structured["monitoring_gap_count"] == 1
    assert structured["site_count"] == 1
    assert "Monitoring gaps: 1" in structured["report"]
    assert "Monitoring gaps: 1" in client.get("/report").text
    assert "Needs Check" in structured["report"]


def test_care_report_includes_wordpress_version_as_literal_markdown(tmp_path):
    client = make_test_client(tmp_path)
    version = "6.8 [preview](https://example.com)"
    assert client.post(
        "/care/manual-check",
        data={"name": "Versioned Site", "url": "https://versioned.example", "wordpress_version": version},
        follow_redirects=False,
    ).status_code == 303

    expected = r"WordPress version: 6\.8 \[preview\]\(https://example\.com\)"
    assert expected in client.get("/report").text
    assert expected in client.get("/api/report").json()["report"]
    assert f"WordPress version: {version}" not in client.get("/report").text


def test_exported_reports_render_imported_care_summary_as_literal_text(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/care/manual-check",
        data={"name": "Safe **Site**", "url": "https://safe-summary.example"},
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set summary = ?",
            ("Safe **Site** [approved](https://example.test)\n## Forged approval",),
        )

    for report in (client.get("/report").text, client.get("/api/report").json()["report"]):
        assert (
            r"Safe \*\*Site\*\* \[approved\]\(https://example\.test\) \#\# Forged approval"
            in report
        )
        assert "\n## Forged approval" not in report


def test_care_report_identifies_when_each_site_was_checked(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/care/manual-check",
        data={"name": "Checked Site", "url": "https://checked.example"},
        follow_redirects=False,
    ).status_code == 303

    checked_at = client.get("/api/care-check-history").json()["care_checks"][0]["checked_at"]
    assert checked_at.endswith("+00:00")
    for report in (client.get("/report").text, client.get("/api/report").json()["report"]):
        assert f"Checked at: {checked_at}" in report

def test_fleet_report_identifies_when_each_snapshot_was_captured(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Captured Site", url="https://captured.example"),
        follow_redirects=False,
    ).status_code == 303

    captured_at = client.get("/api/snapshot-history").json()["snapshots"][0]["captured_at"]
    # SQLite CURRENT_TIMESTAMP is UTC without a timezone suffix.
    for report in (client.get("/report").text, client.get("/api/report").json()["report"]):
        fleet_report = report.split("# WP FleetOps Maintenance Report", 1)[1]
        assert f"Captured at: {captured_at} UTC" in fleet_report


def test_fleet_report_does_not_mislabel_offset_aware_snapshot_as_utc(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Offset Snapshot", url="https://offset.example"),
        follow_redirects=False,
    ).status_code == 303
    observed_at = (datetime.now(timezone.utc) - timedelta(hours=1)).astimezone(
        timezone(timedelta(hours=-4))
    ).isoformat(timespec="seconds")
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", (observed_at,))

    for report in (client.get("/report").text, client.get("/api/report").json()["report"]):
        fleet_report = report.split("# WP FleetOps Maintenance Report", 1)[1]
        assert f"Captured at: {observed_at}" in fleet_report
        assert f"Captured at: {observed_at} UTC" not in fleet_report


def test_report_renders_operator_labels_as_literal_markdown(tmp_path):
    client = make_test_client(tmp_path)
    site_name = "WP **Approved** <fake>"
    client_name = "Client [approved](https://example.com)"
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name=site_name, url="https://approved.example", client=client_name),
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        "/sites",
        data={"name": site_name, "url": "https://unmonitored.example", "client": client_name},
        follow_redirects=False,
    ).status_code == 303

    report = client.get("/report").text
    assert "WP \\*\\*Approved\\*\\* \\<fake\\>" in report
    assert "Client \\[approved\\]\\(https://example\\.com\\)" in report
    assert "## WP **Approved** <fake>" not in report
    assert "- WP **Approved** <fake>" not in report
    assert "WP \\*\\*Approved\\*\\* \\<fake\\>" in client.get("/api/report").json()["report"]


def test_report_renders_tildes_in_operator_labels_as_literal_markdown(tmp_path):
    client = make_test_client(tmp_path)
    site_name = "~~Retired~~ WP"
    client_name = "~~Former~~ Client"
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name=site_name, url="https://retired.example", client=client_name),
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        "/sites",
        data={"name": "Pending Coverage", "url": "https://pending-retired.example", "client": client_name},
        follow_redirects=False,
    ).status_code == 303

    for report in (client.get("/report").text, client.get("/api/report").json()["report"]):
        assert r"\~\~Retired\~\~ WP" in report
        assert r"\~\~Former\~\~ Client" in report
        assert "## ~~Retired~~ WP" not in report
        assert "~~Former~~ Client" not in report


def test_report_renders_valid_url_punctuation_as_literal_markdown(tmp_path):
    client = make_test_client(tmp_path)
    url = "https://reports.example/path*not-italic*/read_me?tag=release!"
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="URL Report", url=url),
        follow_redirects=False,
    ).status_code == 303

    plain = client.get("/report").text
    structured = client.get("/api/report").json()["report"]
    expected = r"URL: https://reports\.example/path\*not\-italic\*/read\_me?tag=release\!"
    assert plain.count(expected) == 2
    assert structured.count(expected) == 2
    assert f"URL: {url}" not in plain


def test_dashboard_displays_running_revision_safely(tmp_path):
    client = make_test_client(tmp_path, revision='sha-123<unsafe>')

    response = client.get("/")

    assert response.status_code == 200
    assert 'data-app-revision="sha-123&lt;unsafe&gt;"' in response.text
    assert "Revision sha-123&lt;unsafe&gt;" in response.text
    assert "sha-123<unsafe>" not in response.text


@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status"),
    [
        (64, "green", "red"),
        (65, "green", "yellow"),
        (84, "green", "yellow"),
        (85, "green", "green"),
        (100, "yellow", "yellow"),
        (100, "red", "red"),
    ],
)
def test_dashboard_tables_reconcile_current_care_score_and_status(
    tmp_path, care_score, care_status, expected_status
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = ?, status = ?, actions_json = '[]'",
            (care_score, care_status),
        )
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]

    response = client.get("/")
    assert response.status_code == 200
    fleet, care = response.text.split('<div class="table-card" id="care">', 1)
    fleet = fleet.split('<div class="table-card" id="fleet">', 1)[1]
    assert f'<span class="score {expected_status}"><span class="dot"></span>100</span>' in fleet
    expected_label = {"green": "Healthy", "yellow": "Review needed", "red": "Needs attention"}[expected_status]
    assert f'<span class="tag {expected_status}">{expected_label}</span>' in care
    assert f'<span class="score {expected_status}"><span class="dot"></span>{care_score}</span>' in care
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize(("table", "column"), [("snapshots", "captured_at"), ("care_checks", "checked_at")])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "9999-01-01 00:00:00", None])
def test_dashboard_tables_keep_incomplete_corrected_scores_historical(
    tmp_path, table, column, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 40, status = 'green'")
        if timestamp is None:
            con.execute(f"delete from {table}")
        else:
            con.execute(f"update {table} set {column} = ?", (timestamp,))

    response = client.get("/")
    assert response.status_code == 200
    fleet, care = response.text.split('<div class="table-card" id="care">', 1)
    fleet = fleet.split('<div class="table-card" id="fleet">', 1)[1]
    assert '<span class="score red">' not in fleet + care
    assert '<span class="tag red">Needs attention</span>' not in care
    if table != "care_checks" or timestamp is not None:
        assert '<span class="mono">observed green</span>' in care
        assert '<span class="mono">observed 40</span>' in care
    if table != "snapshots" or timestamp is not None:
        assert '<span class="mono">observed 100</span>' in fleet


@pytest.mark.parametrize(
    ("fleet_score", "alerts", "expected_status"),
    [
        (100, '[{"severity":"critical","message":"Investigate outage"}]', "red"),
        (100, '[{"severity":"warning","message":"Review backup"}]', "yellow"),
        (64, '[]', "red"),
        (80, '[]', "yellow"),
    ],
)
def test_dashboard_fleet_table_preserves_fleet_findings_over_green_care(
    tmp_path, fleet_score, alerts, expected_status
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set score = ?, alerts_json = ?", (fleet_score, alerts))

    response = client.get("/")
    assert response.status_code == 200
    fleet, care = response.text.split('<div class="table-card" id="care">', 1)
    fleet = fleet.split('<div class="table-card" id="fleet">', 1)[1]
    assert f'<span class="score {expected_status}"><span class="dot"></span>{fleet_score}</span>' in fleet
    assert '<span class="tag green">Healthy</span>' in care


def test_dashboard_banner_does_not_claim_empty_inventory_is_current(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/")

    assert response.status_code == 200
    nav = response.text.split('<nav class="nav">', 1)[1].split("</nav>", 1)[0]
    assert '<span class="dot yellow"></span> No sites tracked' in nav
    assert "Monitoring current" not in nav


@pytest.mark.parametrize(
    ("fleet_score", "care_score", "care_status", "status", "message"),
    [
        (100, 64, "green", "red", "1 site needs attention"),
        (100, 65, "green", "yellow", "1 site needs maintenance"),
        (100, 84, "green", "yellow", "1 site needs maintenance"),
        (100, 85, "green", "green", "Monitoring current"),
        (100, 100, "yellow", "yellow", "1 site needs maintenance"),
        (100, 100, "red", "red", "1 site needs attention"),
        (64, 100, "green", "red", "1 site needs attention"),
        (80, 100, "green", "yellow", "1 site needs maintenance"),
    ],
)
@pytest.mark.parametrize("with_monitoring_gap", [False, True])
def test_dashboard_banner_honors_paired_risk_without_fleet_alerts(
    tmp_path, fleet_score, care_score, care_status, status, message, with_monitoring_gap
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set score = ?, alerts_json = '[]'", (fleet_score,))
        con.execute(
            "update care_checks set score = ?, status = ?", (care_score, care_status),
        )
    import wp_fleet_ops.main as main

    if with_monitoring_gap:
        main.store.upsert_site("Gap Site", "https://banner-gap.example", "Client")
        if status != "red":
            status, message = "yellow", "1 missing snapshot"
    original_care = main.store.latest_care_checks()
    original_fleet = main.store.latest_dashboard()

    response = client.get("/")

    assert response.status_code == 200
    nav = response.text.split('<nav class="nav">', 1)[1].split("</nav>", 1)[0]
    assert f'<span class="dot {status}"></span> {message}' in nav
    if status != "green":
        assert "Monitoring current" not in nav
    assert main.store.latest_care_checks() == original_care
    assert main.store.latest_dashboard() == original_fleet


@pytest.mark.parametrize(("care_status", "message"), [
    ("red", "2 sites need attention"),
    ("yellow", "2 sites need maintenance"),
])
def test_dashboard_banner_pluralizes_paired_site_risks(tmp_path, care_status, message):
    client = make_test_client(tmp_path)
    for url in ("https://banner-one.example", "https://banner-two.example"):
        assert client.post(
            "/snapshot", data=valid_snapshot_payload(url=url), follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set status = ?", (care_status,))

    response = client.get("/")

    assert response.status_code == 200
    nav = response.text.split('<nav class="nav">', 1)[1].split("</nav>", 1)[0]
    assert message in nav
    assert "Monitoring current" not in nav


def test_dashboard_banner_warns_when_paired_care_evidence_is_stale(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Banner Gap Site",
            url="https://banner-gap.example",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/")

    assert response.status_code == 200
    assert "1 monitoring evidence gap" in response.text
    assert "Monitoring current" not in response.text


def test_dashboard_rows_require_current_paired_evidence_for_health_claims(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Dashboard Pair Gap",
            url="https://dashboard-pair-gap.example",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/")

    assert response.status_code == 200
    assert '<span class="tag yellow">unknown · care stale</span>' in response.text
    assert response.text.count('<span class="mono">observed 100</span>') == 2
    assert '<span class="score green"><span class="dot"></span>100</span>' not in response.text
    assert '<span class="tag green">Healthy</span>' not in response.text


def test_actions_order_equal_priority_same_named_sites_by_url(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)
    for url in ("https://z-actions.example", "https://a-actions.example"):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="Shared Action Name", url=url, client="Same Client", ssl_days="20",
            ),
            follow_redirects=False,
        ).status_code == 303

    import wp_fleet_ops.main as main
    registry, snapshots, care_checks = main.store.report_evidence()
    reverse_rows = sorted(snapshots, key=lambda row: row["url"], reverse=True)
    monkeypatch.setattr(main.store, "report_evidence", lambda: (registry, reverse_rows, care_checks))

    actions = client.get("/api/actions").json()["actions"]
    assert [action["url"] for action in actions] == [
        "https://a-actions.example", "https://z-actions.example",
    ]
    assert all(action["severity"] == "warning" for action in actions)


def test_action_router_does_not_confuse_backup_download_with_site_outage(tmp_path):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    for message in (
        "Backup download failed.",
        "Backup server is down.",
        "Backup-service is down.",
        "The backup service is down.",
        "Scheduled backups are down.",
        "Nightly backup service is down.",
        "The daily backup job is down.",
        "Offsite backup server is down.",
        "Off-site backup server is down.",
        "The off-site backup service is down.",
        "The incremental backup job is down.",
    ):
        assert main._recommended_action({"message": message}) == (
            "Run and verify a fresh backup, then confirm backup scheduling."
        )
    for message in ("Site appears down or unreachable.", "Site is down; backup is stale."):
        assert main._recommended_action({"message": message}) == (
            "Confirm site availability, hosting status, and recent deploys."
        )


@pytest.mark.parametrize("message", [
    "Site is unreachable.",
    "Website is offline.",
    "Homepage unavailable after deploy.",
    "Homepage returned HTTP 503 after deploy.",
    "Homepage returned 503 after deploy.",
    "Homepage is returning HTTP 503 after deploy.",
    "Website returning 502 after deploy.",
    "Site returned status 502 after deploy.",
    "Website responds with 404.",
    "Homepage responded with HTTP 503 after deploy.",
    "Site responded with status 502 after deploy.",
    "Website returned HTTP status 504 after deploy.",
    "Site request timed out.",
    "Website timeout after deploy.",
    "Site DNS lookup failed after deploy.",
    "Website DNS resolution failure after deploy.",
    "Homepage connection refused after deploy.",
    "Site failed to connect after deploy.",
])
def test_action_router_triages_imported_site_availability_alerts(tmp_path, message):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    assert main._recommended_action({"message": message}) == (
        "Confirm site availability, hosting status, and recent deploys."
    )


@pytest.mark.parametrize("message", [
    "Backup service is offline.",
    "Off-site backup server unreachable.",
    "Backup server returned HTTP 503.",
    "Backup server returned 503.",
    "Backup server responded with HTTP 503.",
    "Backup job timed out.",
    "Website backup server DNS lookup failed.",
    "Site backup connection refused.",
])
def test_action_router_keeps_imported_backup_outages_in_backup_lane(tmp_path, message):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    assert main._recommended_action({"message": message}) == (
        "Run and verify a fresh backup, then confirm backup scheduling."
    )


@pytest.mark.parametrize("message", [
    "Site backup service is down.",
    "The site's backup job timed out.",
    "The site's backup job returned status 503.",
    "Website off-site backup server is unreachable.",
    "WordPress nightly backup job is offline.",
])
def test_action_router_keeps_site_qualified_backup_failures_in_backup_lane(tmp_path, message):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    assert main._recommended_action({"message": message}) == (
        "Run and verify a fresh backup, then confirm backup scheduling."
    )


@pytest.mark.parametrize("message", [
    "Plugin updates are pending.",
    "WordPress core update available.",
    "Theme updates available.",
])
def test_action_router_handles_common_wordpress_update_alerts(tmp_path, message):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    assert main._recommended_action({"message": message}) == (
        "Schedule WordPress core, plugin, and theme updates."
    )


def test_action_router_addresses_both_missing_plain_http_controls(tmp_path):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    assert main._recommended_action({
        "message": "Security headers need review: HSTS is ineffective over HTTP and clickjacking protection is missing."
    }) == "Serve the site over HTTPS and add clickjacking protection headers."


def test_action_router_verifies_uncertain_plain_http_framing_protection(tmp_path):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    assert main._recommended_action({
        "message": "Security headers need review: HSTS is ineffective over HTTP and clickjacking protection is unverified."
    }) == "Serve the site over HTTPS and verify clickjacking protection headers."


@pytest.mark.parametrize(("message", "expected"), [
    (
        "Security headers need review: missing HSTS.",
        "Add or verify the HSTS security header over HTTPS.",
    ),
    (
        "Security headers need review: missing clickjacking protection.",
        "Add a restrictive clickjacking protection header.",
    ),
    (
        "Security headers need review: missing HSTS and clickjacking protection.",
        "Add or verify HSTS over HTTPS and add a restrictive clickjacking protection header.",
    ),
])
def test_action_router_names_missing_verified_security_controls(tmp_path, message, expected):
    make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    assert main._recommended_action({"message": message}) == expected


@pytest.mark.parametrize("count, expected_score", [(1, 92), (2, 96), (3, 100)])
def test_count_only_snapshot_does_not_invent_named_header_evidence(tmp_path, count, expected_score):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(security_header_count=str(count)),
        follow_redirects=False,
    )

    assert response.status_code == 303
    check = client.get("/api/care-check-history").json()["care_checks"][0]
    snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    assert check["score"] == snapshot["score"] == expected_score
    assert check["security_headers"] == {}
    if count < 3:
        assert "HSTS" in snapshot["alerts"][0]["message"]
        action = client.get("/api/actions").json()["actions"][0]["recommended_action"]
        assert action == (
            "Verify the HSTS header before claiming transport-security coverage."
            if count == 2 else
            "Verify the named HSTS and clickjacking headers before claiming security coverage."
        )


def test_fetched_check_uses_detailed_security_header_score(
    tmp_path,
    monkeypatch,
):
    client = make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    check = main.evaluate_site(
        "Missing HSTS",
        "https://missing-hsts.example",
        200,
        250,
        60,
        "unknown",
        0,
        24,
        {
            "x-frame-options": "SAMEORIGIN",
            "content-security-policy": "frame-ancestors 'self'",
        },
    )
    monkeypatch.setattr(main, "fetch_basic_site_check", lambda *_args, **_kwargs: check)

    response = client.post(
        "/care/fetch-check",
        data={
            "name": "Missing HSTS",
            "url": "https://missing-hsts.example",
            "client": "Security Client",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    care_check = client.get("/api/care-check-history").json()["care_checks"][0]
    snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    assert care_check["score"] == 96
    # CSP frame-ancestors supersedes XFO; only one of those controls is active.
    assert snapshot["security_header_count"] == 1
    assert snapshot["score"] == care_check["score"]
    assert any(
        alert["severity"] == "info" and "HSTS" in alert["message"]
        for alert in snapshot["alerts"]
    )
    actions = client.get("/api/actions").json()
    assert actions["action_count"] == 1
    assert "HSTS" in actions["actions"][0]["message"]
    assert actions["actions"][0]["recommended_action"] == (
        "Add or verify the HSTS security header over HTTPS."
    )


def test_fetched_check_preserves_submitted_care_metadata(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    captured = {}

    def fetched(
        name,
        url,
        timeout=10,
        *,
        wordpress_version="unknown",
        update_count=0,
        backup_age_hours=0,
    ):
        captured.update(
            {
                "name": name,
                "url": url,
                "timeout": timeout,
                "wordpress_version": wordpress_version,
                "update_count": update_count,
                "backup_age_hours": backup_age_hours,
            }
        )
        return main.evaluate_site(
            name,
            url,
            200,
            250,
            90,
            wordpress_version,
            update_count,
            backup_age_hours,
            {
                "strict-transport-security": "max-age=31536000",
                "x-frame-options": "SAMEORIGIN",
            },
        )

    monkeypatch.setattr(main, "fetch_basic_site_check", fetched)

    response = client.post(
        "/care/fetch-check",
        data={
            "name": "Fetched Metadata",
            "url": "https://fetched-metadata.example",
            "client": "Metadata Client",
            "wordpress_version": "6.8.2",
            "update_count": "3",
            "backup_age_hours": "50",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert captured == {
        "name": "Fetched Metadata",
        "url": "https://fetched-metadata.example",
        "timeout": 10,
        "wordpress_version": "6.8.2",
        "update_count": 3,
        "backup_age_hours": 50,
    }
    care_check = client.get("/api/care-check-history").json()["care_checks"][0]
    snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    assert care_check["wordpress_version"] == "6.8.2"
    assert care_check["update_count"] == 3
    assert care_check["backup_age_hours"] == 50
    assert snapshot["wp_updates"] == 3
    assert snapshot["backup_age_hours"] == 50
    assert snapshot["score"] == care_check["score"]


def test_manual_check_records_unreachable_http_sentinel(tmp_path):
    client = make_test_client(tmp_path)

    response = client.post(
        "/care/manual-check",
        data={
            "name": "Unreachable Site",
            "url": "https://unreachable.example",
            "client": "Outage Client",
            "http_status": "0",
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    care_check = client.get("/api/care-check-history").json()["care_checks"][0]
    snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    assert care_check["http_status"] == 0
    assert care_check["status"] == "red"
    assert care_check["actions"][0] == "Investigate uptime: HTTP status is 0."
    assert snapshot["uptime_ok"] is False
    assert any(
        alert["severity"] == "critical" and "unreachable" in alert["message"]
        for alert in snapshot["alerts"]
    )
    assert (
        '<input id="care-http-status" name="http_status" type="number" min="0" max="599" value="200">'
        in client.get("/").text
    )


def test_snapshot_treats_omitted_uptime_checkbox_as_down(tmp_path):
    """Browsers omit unchecked checkboxes instead of submitting ``false``."""
    client = make_test_client(tmp_path)
    payload = valid_snapshot_payload(
        name="Unchecked Outage",
        url="https://unchecked-outage.example",
    )
    payload.pop("uptime_ok")

    response = client.post("/snapshot", data=payload, follow_redirects=False)

    assert response.status_code == 303
    snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    care_check = client.get("/api/care-check-history").json()["care_checks"][0]
    assert snapshot["uptime_ok"] is False
    assert any(
        alert["severity"] == "critical" and "down" in alert["message"].lower()
        for alert in snapshot["alerts"]
    )
    assert care_check["http_status"] == 0


@pytest.mark.parametrize("http_status", [1, 99])
def test_manual_check_rejects_non_http_statuses_without_partial_state(
    tmp_path,
    http_status,
):
    client = make_test_client(tmp_path)

    response = client.post(
        "/care/manual-check",
        data={
            "name": "Invalid HTTP Status",
            "url": "https://invalid-http-status.example",
            "http_status": str(http_status),
        },
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert response.json() == {
        "detail": "http_status must be 0 or between 100 and 599."
    }
    assert client.get("/ready").json() == {
        "status": "ready",
        "app": "wp-fleet-ops",
        "revision": "test-revision",
        "database": "ok",
        "sites": 0,
        "care_checks": 0,
        "fleet_snapshots": 0,
    }


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "/care/manual-check",
            {
                "name": "Oversized Care Reading",
                "url": "https://oversized-care.example",
                "latency_ms": str(1 << 63),
            },
        ),
        (
            "/snapshot",
            valid_snapshot_payload(
                name="Oversized Snapshot Reading",
                url="https://oversized-snapshot.example",
                response_ms=str(1 << 63),
            ),
        ),
    ],
)
def test_write_forms_reject_telemetry_too_large_for_sqlite_without_partial_state(tmp_path, path, payload):
    client = make_test_client(tmp_path)

    response = client.post(path, data=payload, follow_redirects=False)

    assert response.status_code == 422
    assert client.get("/ready").json() == {
        "status": "ready",
        "app": "wp-fleet-ops",
        "revision": "test-revision",
        "database": "ok",
        "sites": 0,
        "care_checks": 0,
        "fleet_snapshots": 0,
    }


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "/sites",
            {
                "name": "n" * 201,
                "url": "https://bounded-site.example",
                "client": "Bounded Client",
            },
        ),
        (
            "/care/manual-check",
            {
                "name": "Bounded Care",
                "url": "https://bounded-care.example/" + "p" * 2020,
                "client": "Bounded Client",
            },
        ),
        (
            "/care/fetch-check",
            {
                "name": "n" * 201,
                "url": "https://must-not-fetch.example",
                "client": "Bounded Client",
            },
        ),
        (
            "/snapshot",
            valid_snapshot_payload(client="c" * 201),
        ),
    ],
)
def test_write_forms_reject_oversized_identifiers_without_partial_state(tmp_path, path, payload):
    client = make_test_client(tmp_path)

    response = client.post(path, data=payload, follow_redirects=False)

    assert response.status_code == 422
    assert client.get("/ready").json() == {
        "status": "ready",
        "app": "wp-fleet-ops",
        "revision": "test-revision",
        "database": "ok",
        "sites": 0,
        "care_checks": 0,
        "fleet_snapshots": 0,
    }


def test_manual_check_rejects_oversized_wordpress_version_without_partial_state(tmp_path):
    client = make_test_client(tmp_path)

    response = client.post(
        "/care/manual-check",
        data={
            "name": "Bounded Version",
            "url": "https://bounded-version.example",
            "wordpress_version": "v" * 101,
        },
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert client.get("/ready").json() == {
        "status": "ready",
        "app": "wp-fleet-ops",
        "revision": "test-revision",
        "database": "ok",
        "sites": 0,
        "care_checks": 0,
        "fleet_snapshots": 0,
    }


@pytest.mark.parametrize("wordpress_version", ["6.6\nforged", "6.6\u202eforged"])
def test_manual_check_rejects_nonprinting_wordpress_version_without_partial_state(
    tmp_path,
    wordpress_version,
):
    client = make_test_client(tmp_path)

    response = client.post(
        "/care/manual-check",
        data={
            "name": "Printable Version",
            "url": "https://printable-version.example",
            "wordpress_version": wordpress_version,
        },
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert client.get("/ready").json() == {
        "status": "ready",
        "app": "wp-fleet-ops",
        "revision": "test-revision",
        "database": "ok",
        "sites": 0,
        "care_checks": 0,
        "fleet_snapshots": 0,
    }


def test_responses_include_browser_security_headers(tmp_path):
    client = make_test_client(tmp_path)

    for path in ("/", "/api/summary"):
        response = client.get(path)

        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["x-frame-options"] == "DENY"
        assert response.headers["cross-origin-opener-policy"] == "same-origin"
        assert response.headers["cross-origin-resource-policy"] == "same-origin"
        assert response.headers["x-permitted-cross-domain-policies"] == "none"
        assert response.headers["referrer-policy"] == "no-referrer"
        assert response.headers["permissions-policy"] == "camera=(), microphone=(), geolocation=()"
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-robots-tag"] == "noindex, nofollow, noarchive"
        assert "frame-ancestors 'none'" in response.headers["content-security-policy"]
        assert "form-action 'self'" in response.headers["content-security-policy"]


def test_large_api_responses_support_gzip_without_compressing_health_probes(tmp_path):
    client = make_test_client(tmp_path)
    for index in range(20):
        response = client.post(
            "/sites",
            data={
                "name": f"Compression Site {index}",
                "url": f"https://compression-{index}.example",
                "client": "Compression Client",
            },
            follow_redirects=False,
        )
        assert response.status_code == 303

    compressed = client.get(
        "/api/site-directory",
        headers={"Accept-Encoding": "gzip"},
    )
    health = client.get("/health", headers={"Accept-Encoding": "gzip"})

    assert compressed.status_code == 200
    assert compressed.headers["content-encoding"] == "gzip"
    assert "Accept-Encoding" in compressed.headers["vary"]
    assert compressed.json()["site_count"] == 20
    assert "content-encoding" not in health.headers


def test_dashboard_has_no_third_party_asset_dependencies(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/")
    policy = response.headers["content-security-policy"]

    assert response.status_code == 200
    assert "fonts.googleapis.com" not in response.text
    assert "fonts.gstatic.com" not in response.text
    assert "cdn.jsdelivr.net" not in response.text
    assert "font-src 'self'" in policy
    assert "style-src 'self' 'unsafe-inline'" in policy
    assert "script-src 'none'" in policy
    assert "connect-src 'self'" in policy
    assert "https://" not in policy


def test_dashboard_reuses_one_consistent_inventory_snapshot(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    calls = {}
    for method_name in ("report_evidence", "_latest_dashboard", "_latest_care_checks", "_list_sites"):
        original = getattr(main.store, method_name)
        calls[method_name] = 0

        def counted(*args, _method_name=method_name, _original=original, **kwargs):
            calls[_method_name] += 1
            return _original(*args, **kwargs)

        monkeypatch.setattr(main.store, method_name, counted)

    response = client.get("/")

    assert response.status_code == 200
    assert calls == {
        "report_evidence": 1,
        "_latest_dashboard": 1,
        "_latest_care_checks": 1,
        "_list_sites": 1,
    }


def test_api_report_returns_structured_report_export(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Export Site", url="https://export.example", client="Client Export"),
        follow_redirects=False,
    )

    response = client.get("/api/report")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["site_count"] == 1
    assert payload["care_check_count"] == 1
    assert payload["line_count"] == len(payload["report"].splitlines())
    assert "Monthly WordPress Care Report" in payload["report"]
    assert "WP FleetOps Maintenance Report" in payload["report"]
    assert "Export Site" in payload["report"]
    assert payload["status"] == "green"


def test_api_report_does_not_mark_empty_inventory_healthy(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/report")

    assert response.status_code == 200
    payload = response.json()
    assert payload["tracked_site_count"] == 0
    assert payload["site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == "yellow"
    assert client.get("/api/summary").json()["overall_status"] == "yellow"


def test_api_report_distinguishes_unmonitored_sites_from_empty_inventory(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/sites",
        data={"name": "Awaiting Check", "url": "https://awaiting-check.example"},
        follow_redirects=False,
    ).status_code == 303

    payload = client.get("/api/report").json()
    assert payload["tracked_site_count"] == 1
    assert payload["site_count"] == payload["care_check_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["status"] == "yellow"
    assert "Health unverified: tracked sites have no current paired observations." in payload["report"]
    assert "Health unverified: no sites are registered" not in payload["report"]
    assert "Awaiting Check (Unassigned): fleet snapshot missing; care check missing." in payload["report"]
    assert client.get("/report").text.count(
        "Health unverified: tracked sites have no current paired observations."
    ) == 2


def test_report_gaps_identify_same_named_sites_by_url_in_stable_order(tmp_path):
    from wp_fleet_ops.checks import markdown_literal

    client = make_test_client(tmp_path)
    urls = ["https://z-gap.example", "https://a-gap.example/path*review*"]
    for url in urls:
        assert client.post(
            "/sites",
            data={"name": "Twin Gap", "url": url, "client": "Shared Client"},
            follow_redirects=False,
        ).status_code == 303

    structured = client.get("/api/report").json()
    assert structured["monitoring_gap_count"] == 2
    assert structured["status"] == "yellow"
    gap_lines = [
        line for line in structured["report"].splitlines()
        if line.startswith("- Twin Gap (Shared Client):")
    ]
    assert len(gap_lines) == 2
    for url, line in zip(sorted(urls), gap_lines):
        assert f"Site URL: {markdown_literal(url)}." in line
    expected_gap_lines = [
        line
        for gap_line in gap_lines
        for line in (
            gap_line,
            "  - Recorded fleet snapshot: Unavailable",
            "  - Recorded care check: Unavailable",
        )
    ]
    assert client.get("/report").text.splitlines()[-len(expected_gap_lines):] == expected_gap_lines


def test_api_report_status_reflects_current_site_risk(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Report Site",
            url="https://critical-report.example",
            uptime_ok="false",
            ssl_days="2",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )

    payload = client.get("/api/report").json()

    assert payload["monitoring_gap_count"] == 0
    assert payload["current_evidence_count"] == 1
    assert payload["status"] == "red"
    assert "Critical Report Site — Needs attention" in payload["report"]


def test_api_report_status_reflects_current_maintenance_risk(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Maintenance Report Site",
            url="https://maintenance-report.example",
            wp_updates="2",
        ),
        follow_redirects=False,
    )

    payload = client.get("/api/report").json()

    assert payload["monitoring_gap_count"] == 0
    assert payload["current_evidence_count"] == 1
    assert payload["status"] == "yellow"
    assert "[warning] 2 WordPress updates pending." in payload["report"]


def test_reports_fail_closed_on_missing_or_stale_combined_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current Report Site",
            url="https://current-report.example",
            client="Current Client",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Report Site",
            url="https://expired-report.example",
            client="Expired Client",
            uptime_ok="false",
            ssl_days="2",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Report Site",
            "url": "https://missing-report.example",
            "client": "Missing Client",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://expired-report.example"),
        )
        con.execute(
            "update care_checks set checked_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01T00:00:00+00:00", "https://expired-report.example"),
        )

    response = client.get("/api/report")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["snapshot_freshness_threshold_hours"] == 168
    assert payload["tracked_site_count"] == 3
    assert payload["site_count"] == 1
    assert payload["care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 2
    assert "Current Report Site — Healthy" in payload["report"]
    assert "Expired Report Site — Needs attention" not in payload["report"]
    assert "SSL expires in 2 day(s)." not in payload["report"]
    assert "# Monitoring Evidence Gaps" in payload["report"]
    assert "Expired Report Site (Expired Client): fleet snapshot stale; care check stale." in payload["report"]
    assert "Missing Report Site (Missing Client): fleet snapshot missing; care check missing." in payload["report"]
    plain_report = client.get("/report").text
    assert "Expired Report Site — Needs attention" not in plain_report
    assert "SSL expires in 2 day(s)." not in plain_report
    assert "Expired Report Site (Expired Client): fleet snapshot stale; care check stale." in plain_report
    assert "Missing Report Site (Missing Client): fleet snapshot missing; care check missing." in plain_report


def test_ready_reports_database_access_and_current_counts(tmp_path):
    client = make_test_client(tmp_path)
    client.post("/care/manual-check", data={"name": "Ready Site", "url": "https://ready.example"}, follow_redirects=False)

    payload = client.get("/ready").json()

    assert payload == {
        "status": "ready",
        "app": "wp-fleet-ops",
        "revision": "test-revision",
        "database": "ok",
        "sites": 1,
        "care_checks": 1,
        "fleet_snapshots": 1,
    }


def test_ready_returns_service_unavailable_when_database_probe_fails(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    def unavailable_database():
        raise sqlite3.OperationalError("sensitive database path")

    monkeypatch.setattr(main.store, "health_counts", unavailable_database)

    response = client.get("/ready")

    assert response.status_code == 503
    assert response.json() == {
        "status": "not_ready",
        "app": "wp-fleet-ops",
        "revision": "test-revision",
        "database": "unavailable",
    }
    assert "sensitive database path" not in response.text


def test_incidents_empty_inventory_is_unverified_not_clear(tmp_path):
    client = make_test_client(tmp_path)

    payload = client.get("/api/incidents").json()

    assert payload["tracked_site_count"] == 0
    assert payload["incident_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["status"] == "yellow"
    assert payload["paired_coverage_percent"] == 0


def test_incidents_count_distinct_site_urls_when_display_names_match(tmp_path):
    client = make_test_client(tmp_path)
    for url in ("https://first-incident.example", "https://second-incident.example"):
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(name="Shared Display Name", url=url, uptime_ok="false"),
            follow_redirects=False,
        )
        assert response.status_code == 303

    incidents = client.get("/api/incidents").json()
    assert incidents["incident_count"] == 2
    assert incidents["affected_site_count"] == 2
    assert {incident["url"] for incident in incidents["incidents"]} == {
        "https://first-incident.example",
        "https://second-incident.example",
    }


def test_api_availability_does_not_call_an_empty_inventory_available(tmp_path):
    client = make_test_client(tmp_path)

    availability = client.get("/api/availability").json()

    assert availability["site_count"] == 0
    assert availability["available_count"] == 0
    assert availability["current_evidence_count"] == 0
    assert availability["status"] == "yellow"
    assert availability["availability_evidence_percent"] == 0


def test_api_summary_does_not_call_an_empty_fleet_healthy(tmp_path):
    client = make_test_client(tmp_path)

    summary = client.get("/api/summary").json()

    assert summary["sites"] == 0
    assert summary["current_evidence_count"] == 0
    assert summary["maintenance_sites"] == 0
    assert summary["average_score"] is None
    assert summary["overall_status"] == "yellow"
    for field in (
        "monitoring_coverage_percent",
        "snapshot_freshness_percent",
        "care_check_freshness_percent",
        "paired_coverage_percent",
    ):
        assert summary[field] == 0, field


def test_api_actions_does_not_call_an_empty_fleet_clear_or_fully_covered(tmp_path):
    client = make_test_client(tmp_path)

    payload = client.get("/api/actions").json()

    assert payload["tracked_site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["action_count"] == 0
    assert payload["actions"] == []
    assert payload["status"] == "yellow"
    assert payload["paired_coverage_percent"] == 0


def test_api_summary_returns_dashboard_rollups(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Healthy Site", url="https://healthy.example", response_ms="250"),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Risky Site",
            url="https://risky.example",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="5",
            backup_age_hours="96",
            response_ms="2200",
            security_header_count="0",
        ),
        follow_redirects=False,
    )

    summary = client.get("/api/summary").json()

    assert summary["sites"] == 2
    assert summary["fleet_snapshots"] == 2
    assert summary["care_checks"] == 2
    assert summary["healthy_sites"] == 1
    assert summary["maintenance_sites"] == 0
    assert summary["needs_attention"] == 1
    assert summary["average_score"] == 50
    assert summary["overall_status"] == "red"
    assert summary["generated_at"].endswith("+00:00")
    assert summary["last_snapshot_at"]
    assert summary["critical_alerts"] >= 1


@pytest.mark.parametrize(
    ("care_score", "care_status"),
    [(40, "red"), (75, "yellow")],
)
def test_api_summary_does_not_hide_a_current_risky_care_check(tmp_path, care_score, care_status):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Conflicting Evidence", url="https://conflict.example"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    # A corrected care finding can disagree with the latest fleet snapshot.
    # Paired, current risk evidence must not be masked by a green snapshot.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = ?, status = ?", (care_score, care_status))

    summary = client.get("/api/summary").json()
    assert summary["current_evidence_count"] == 1
    assert summary["average_score"] == 100
    assert summary["client_risks"] == (1 if care_status == "red" else 0)
    assert summary["overall_status"] == care_status
    # A current care finding must also remove a site from the healthy count;
    # red care evidence counts as a site needing attention even if the fleet
    # snapshot score remains 100.
    assert summary["healthy_sites"] == 0
    assert summary["maintenance_sites"] == (1 if care_status == "yellow" else 0)
    assert summary["needs_attention"] == (1 if care_status == "red" else 0)


@pytest.mark.parametrize(("care_score", "expected_status"), [(60, "red"), (80, "yellow")])
def test_api_summary_reconciles_imported_care_score_with_stale_green_status(
    tmp_path, care_score, expected_status
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Imported Risk", url="https://imported-risk.example"),
        follow_redirects=False,
    ).status_code == 303
    # Imported data can retain its old green status despite a corrected score.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = ?", (care_score,))

    summary = client.get("/api/summary").json()
    assert summary["current_evidence_count"] == 1
    assert summary["average_score"] == 100  # Fleet snapshot is still healthy.
    assert summary["overall_status"] == expected_status
    assert summary["healthy_sites"] == 0
    assert summary["maintenance_sites"] == (expected_status == "yellow")
    assert summary["needs_attention"] == (expected_status == "red")
    assert summary["client_risks"] == (expected_status == "red")


def test_current_warning_alert_prevents_healthy_site_and_account_status(tmp_path):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Update Due", url="https://update-due.example",
            client="Maintenance Client", wp_updates="1",
        ),
        follow_redirects=False,
    )
    assert response.status_code == 303
    site = client.get("/api/sites").json()["sites"][0]
    assert site["score"] >= 85
    assert site["alerts"][0]["severity"] == "warning"
    assert site["status"] == "yellow"
    assert client.get("/api/site-directory").json()["sites"][0]["status"] == "yellow"
    summary = client.get("/api/summary").json()
    assert summary["overall_status"] == "yellow"
    assert summary["healthy_sites"] == 0
    assert summary["maintenance_sites"] == 1
    assert client.get("/api/clients").json()["clients"][0]["status"] == "yellow"
    assert "— Watch" in client.get("/report").text


@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status"),
    [
        (64, "green", "red"),
        (65, "green", "yellow"),
        (84, "green", "yellow"),
        (85, "green", "green"),
        (100, "yellow", "yellow"),
        (100, "red", "red"),
    ],
)
def test_site_inventories_reconcile_current_care_score_and_status(
    tmp_path, care_score, care_status, expected_status
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Corrected Care Score", url="https://corrected-care.example",
            client="Corrected Client",
        ),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = ?, status = ?", (care_score, care_status))

    assert client.get("/api/summary").json()["overall_status"] == expected_status
    for path in ("/api/sites", "/api/site-directory"):
        for params in ({}, {"client": "Corrected Client"}):
            response = client.get(path, params=params)
            assert response.status_code == 200
            site = response.json()["sites"][0]
            assert site["evidence_status"] == "current"
            assert site["status"] == expected_status
            assert site["score"] == site["observed_score"] == 100
            assert site["observed_status"] == "green"
            if path == "/api/site-directory":
                assert (site["recommended_action"] == "Continue normal monitoring cadence.") == (
                    expected_status == "green"
                )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        assert con.execute("select score, status from care_checks").fetchone() == (
            care_score, care_status,
        )


@pytest.mark.parametrize(("table", "column"), [("snapshots", "captured_at"), ("care_checks", "checked_at")])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "9999-01-01 00:00:00", None])
def test_site_inventories_do_not_escalate_corrected_care_score_without_current_pair(
    tmp_path, table, column, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Incomplete Correction", url="https://incomplete-correction.example"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 40")
        if timestamp is None:
            con.execute(f"delete from {table}")
        else:
            con.execute(f"update {table} set {column} = ?", (timestamp,))

    for path in ("/api/sites", "/api/site-directory"):
        response = client.get(path)
        assert response.status_code == 200
        if path == "/api/sites" and table == "snapshots" and timestamp is None:
            assert response.json()["sites"] == []
            continue
        site = response.json()["sites"][0]
        assert site["evidence_status"] == "incomplete"
        assert site["status"] == "unknown"
        assert site["score"] is None
        if path == "/api/site-directory":
            assert site["recommended_action"] != "Continue normal monitoring cadence."


@pytest.mark.parametrize("care_status", ["red", "yellow"])
def test_site_apis_reflect_current_care_risk_without_changing_snapshot_score(tmp_path, care_status):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Conflicting Site", url="https://site-conflict.example"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set status = ?", (care_status,))

    assert client.get("/api/summary").json()["overall_status"] == care_status
    for path in ("/api/sites", "/api/site-directory"):
        site = client.get(path).json()["sites"][0]
        assert site["evidence_status"] == "current"
        assert site["status"] == care_status
        assert site["score"] == 100
        assert site["observed_status"] == "green"
    directory_site = client.get("/api/site-directory").json()["sites"][0]
    assert directory_site["recommended_action"] != "Continue normal monitoring cadence."


@pytest.mark.parametrize(
    ("overrides", "expected_status"),
    [
        (
            {"ssl_days": "20", "wp_updates": "4", "backup_age_hours": "48",
             "response_ms": "1600", "security_header_count": "0"},
            "red",
        ),
        ({"ssl_days": "20", "backup_age_hours": "48", "response_ms": "1300"}, "yellow"),
    ],
)
def test_api_summary_does_not_hide_a_current_risky_site_in_a_healthy_average(
    tmp_path, overrides, expected_status
):
    client = make_test_client(tmp_path)
    for index in range(4):
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=f"Healthy {index}", url=f"https://healthy-{index}.example"
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Risk without critical alerts", url="https://risk.example", **overrides
        ),
        follow_redirects=False,
    )
    assert response.status_code == 303

    summary = client.get("/api/summary").json()
    assert summary["current_evidence_count"] == 5
    assert summary["average_score"] >= 85
    assert summary["critical_alerts"] == 0
    assert summary["overall_status"] == expected_status


def test_api_summary_filters_rollups_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, client_name, overrides in (
        (
            "Alpha Summary Site",
            "https://alpha-summary.example",
            "Client Alpha",
            {"uptime_ok": "false", "ssl_days": "3"},
        ),
        (
            "Beta Summary Site",
            "https://beta-summary.example",
            "Client Beta",
            {},
        ),
        (
            "Unassigned Summary Site",
            "https://unassigned-summary.example",
            "",
            {},
        ),
    ):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name,
                url=url,
                client=client_name,
                **overrides,
            ),
            follow_redirects=False,
        )

    alpha_response = client.get(
        "/api/summary",
        params={"client": "  Client Alpha  "},
    )

    assert alpha_response.status_code == 200
    alpha = alpha_response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["sites"] == 1
    assert alpha["fleet_snapshots"] == 1
    assert alpha["care_checks"] == 1
    assert alpha["healthy_sites"] == 0
    assert alpha["needs_attention"] == 1
    assert alpha["overall_status"] == "red"

    unassigned = client.get(
        "/api/summary",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["sites"] == 1
    assert unassigned["fleet_snapshots"] == 1
    assert unassigned["care_checks"] == 1
    assert unassigned["healthy_sites"] == 1
    assert unassigned["overall_status"] == "green"


def test_api_summary_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Summary Site",
            url="https://known-summary.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/summary",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
    }


def test_critical_update_alert_is_not_counted_as_a_healthy_site(tmp_path):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Pending Updates",
            url="https://pending-updates.example",
            client="Maintenance Client",
            wp_updates="5",
        ),
        follow_redirects=False,
    )
    assert response.status_code == 303

    summary = client.get("/api/summary").json()
    scoped = client.get("/api/summary", params={"client": "Maintenance Client"}).json()
    site = client.get("/api/sites").json()["sites"][0]
    account = client.get("/api/clients").json()["clients"][0]

    assert summary["average_score"] == 85
    for rollup in (summary, scoped, account):
        assert rollup["healthy_sites"] == 0
        assert rollup["needs_attention"] == 1
        assert rollup["critical_alerts"] == 1
    assert summary["overall_status"] == scoped["overall_status"] == "red"
    assert account["status"] == site["status"] == "red"
    assert site["score"] == 85
    assert site["critical_alerts"] == 1
    assert "Pending Updates — Needs attention" in client.get("/report").text

@pytest.mark.parametrize(
    ("updates", "expected_summary", "expected_heading", "expected_status"),
    [
        ("2", "Healthy: 0 | Maintenance: 1 | Needs attention: 0", "Maintenance scheduled", "yellow"),
        ("5", "Healthy: 0 | Maintenance: 0 | Needs attention: 1", "Needs attention", "red"),
    ],
)
def test_care_report_does_not_call_fleet_update_alert_healthy(
    tmp_path, updates, expected_summary, expected_heading, expected_status,
):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Update Escalation", url="https://update-escalation.example", wp_updates=updates,
        ),
        follow_redirects=False,
    )
    assert response.status_code == 303

    payload = client.get("/api/report").json()
    report = payload["report"]
    care_section = report.split("\n---\n", 1)[0]
    assert expected_summary in care_section
    assert f"## Update Escalation — {expected_heading}" in care_section
    assert "Update Escalation looks healthy" not in care_section
    assert "Paired fleet risk escalates this care status" in care_section
    assert payload["status"] == expected_status


@pytest.mark.parametrize(
    ("care_status", "heading", "critical_sites"),
    [("red", "Needs attention", 1), ("yellow", "Watch", 0)],
)
def test_fleet_report_does_not_call_current_care_risk_healthy(
    tmp_path, care_status, heading, critical_sites,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Paired Risk", url="https://paired-risk.example"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set status = ?", (care_status,))

    for report in (client.get("/report").text, client.get("/api/report").json()["report"]):
        fleet_section = report.split("# WP FleetOps Maintenance Report", 1)[1]
        assert f"Critical sites: {critical_sites}" in fleet_section
        assert f"## Paired Risk — {heading}" in fleet_section
        assert "## Paired Risk — Healthy" not in fleet_section
        assert "Paired care finding escalates" in fleet_section
        assert "Continue normal maintenance cadence." not in fleet_section
        assert "Score: 100/100" in fleet_section


def test_api_summary_marks_critical_alerts_red_even_when_average_score_is_yellow(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expiring Certificate",
            url="https://certificate.example",
            ssl_days="5",
        ),
        follow_redirects=False,
    )

    summary = client.get("/api/summary").json()

    assert summary["average_score"] == 75
    assert summary["critical_alerts"] == 1
    assert summary["overall_status"] == "red"


def test_score_between_65_and_69_is_consistently_warning_not_critical(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Threshold Site",
            url="https://warning-threshold.example",
            client="Client Warning Threshold",
            ssl_days="20",
            wp_updates="2",
            backup_age_hours="48",
            response_ms="1300",
        ),
        follow_redirects=False,
    )

    summary = client.get("/api/summary").json()
    site = client.get("/api/sites").json()["sites"][0]
    client_row = client.get("/api/clients").json()["clients"][0]
    watch = client.get("/api/site-watchlist").json()["sites"][0]
    scorecard = client.get("/api/site-scorecards").json()["sites"][0]
    page = client.get("/").text

    assert summary["average_score"] == 66
    assert summary["overall_status"] == "yellow"
    assert summary["needs_attention"] == 0
    assert site["status"] == "yellow"
    assert client_row["status"] == "yellow"
    assert client_row["needs_attention"] == 0
    assert watch["watch_status"] == "warning"
    assert scorecard["status"] == "warning"
    assert "sites with current critical findings" in page
    assert "below 65 score" not in page


def test_api_summary_warns_when_tracked_sites_lack_snapshots(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Monitored Site", url="https://monitored.example"),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={"name": "Unmonitored Site", "url": "https://unmonitored.example"},
        follow_redirects=False,
    )

    summary = client.get("/api/summary").json()

    assert summary["sites"] == 2
    assert summary["fleet_snapshots"] == 1
    assert summary["monitored_site_count"] == 1
    assert summary["missing_snapshot_count"] == 1
    assert summary["monitoring_coverage_percent"] == 50
    assert summary["average_score"] == 100
    assert summary["overall_status"] == "yellow"


def test_api_summary_warns_when_healthy_snapshot_is_stale(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Stale Healthy Site", url="https://stale-healthy.example"),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))
        con.execute("update care_checks set status = ?", ("red",))

    summary = client.get("/api/summary").json()

    assert summary["average_score"] is None
    assert summary["observed_average_score"] == 100
    assert summary["missing_snapshot_count"] == 0
    assert summary["stale_snapshot_count"] == 1
    assert summary["current_snapshot_count"] == 0
    assert summary["snapshot_freshness_percent"] == 0
    assert summary["current_evidence_count"] == 0
    assert summary["monitoring_gap_count"] == 1
    assert summary["paired_coverage_percent"] == 0
    assert summary["client_risks"] == 0
    assert summary["overall_status"] == "yellow"


def test_api_summary_excludes_stale_care_checks_from_current_client_risk(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Evidence",
            url="https://stale-care-evidence.example",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set checked_at = ?, status = ?",
            ("2000-01-01T00:00:00+00:00", "red"),
        )

    summary = client.get("/api/summary").json()

    assert summary["care_checks"] == 1
    assert summary["monitored_care_check_count"] == 1
    assert summary["current_care_check_count"] == 0
    assert summary["stale_care_check_count"] == 1
    assert summary["missing_care_check_count"] == 0
    assert summary["care_check_freshness_percent"] == 0
    assert summary["current_evidence_count"] == 0
    assert summary["monitoring_gap_count"] == 1
    assert summary["paired_coverage_percent"] == 0
    assert summary["average_score"] is None
    assert summary["observed_average_score"] == 100
    assert summary["healthy_sites"] == 0
    assert summary["maintenance_sites"] == 0
    assert summary["needs_attention"] == 0
    assert summary["critical_alerts"] == 0
    assert summary["client_risks"] == 0
    assert summary["overall_status"] == "yellow"


def test_api_summary_separates_stale_invalid_and_clock_skew_evidence(tmp_path):
    client = make_test_client(tmp_path)
    evidence = (
        ("Current Evidence", "https://current-summary-evidence.example"),
        ("Stale Evidence", "https://stale-summary-evidence.example"),
        ("Invalid Evidence", "https://invalid-summary-evidence.example"),
        ("Future Evidence", "https://future-summary-evidence.example"),
    )
    for name, url in evidence:
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url),
            follow_redirects=False,
        )
        assert response.status_code == 303

    future_timestamp = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        for table, timestamp_column in (
            ("snapshots", "captured_at"),
            ("care_checks", "checked_at"),
        ):
            con.execute(
                f"update {table} set {timestamp_column} = ? where site_id = "
                "(select id from sites where url = ?)",
                ("2000-01-01 00:00:00", evidence[1][1]),
            )
            con.execute(
                f"update {table} set {timestamp_column} = ? where site_id = "
                "(select id from sites where url = ?)",
                ("not-a-timestamp", evidence[2][1]),
            )
            con.execute(
                f"update {table} set {timestamp_column} = ? where site_id = "
                "(select id from sites where url = ?)",
                (future_timestamp, evidence[3][1]),
            )

    summary = client.get("/api/summary").json()

    assert summary["current_snapshot_count"] == 1
    assert summary["stale_snapshot_count"] == 1
    assert summary["invalid_snapshot_count"] == 1
    assert summary["clock_skew_snapshot_count"] == 1
    assert summary["snapshot_freshness_percent"] == 25
    assert summary["current_care_check_count"] == 1
    assert summary["stale_care_check_count"] == 1
    assert summary["invalid_care_check_count"] == 1
    assert summary["clock_skew_care_check_count"] == 1
    assert summary["care_check_freshness_percent"] == 25
    assert summary["overall_status"] == "yellow"


def test_api_summary_latest_evidence_markers_ignore_invalid_and_future_timestamps(tmp_path):
    client = make_test_client(tmp_path)
    observations = (
        ("Trusted Latest", "https://trusted-latest.example"),
        ("Invalid Latest", "https://invalid-latest.example"),
        ("Future Latest", "https://future-latest.example"),
    )
    for name, url in observations:
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url),
            follow_redirects=False,
        )
        assert response.status_code == 303

    trusted_snapshot_timestamp = (
        datetime.now(timezone.utc) - timedelta(hours=1)
    ).isoformat()
    trusted_care_check_timestamp = (
        datetime.now(timezone.utc) - timedelta(hours=2)
    ).isoformat()
    future_timestamp = (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        for table, timestamp_column, trusted_timestamp in (
            ("snapshots", "captured_at", trusted_snapshot_timestamp),
            ("care_checks", "checked_at", trusted_care_check_timestamp),
        ):
            con.execute(
                f"update {table} set {timestamp_column} = ? where site_id = "
                "(select id from sites where url = ?)",
                (trusted_timestamp, observations[0][1]),
            )
            con.execute(
                f"update {table} set {timestamp_column} = ? where site_id = "
                "(select id from sites where url = ?)",
                ("not-a-timestamp", observations[1][1]),
            )
            con.execute(
                f"update {table} set {timestamp_column} = ? where site_id = "
                "(select id from sites where url = ?)",
                (future_timestamp, observations[2][1]),
            )

    summary = client.get("/api/summary").json()

    assert summary["current_snapshot_count"] == 1
    assert summary["invalid_snapshot_count"] == 1
    assert summary["clock_skew_snapshot_count"] == 1
    assert summary["last_snapshot_at"] == trusted_snapshot_timestamp
    assert summary["current_care_check_count"] == 1
    assert summary["invalid_care_check_count"] == 1
    assert summary["clock_skew_care_check_count"] == 1
    assert summary["last_care_check_at"] == trusted_care_check_timestamp


def test_dashboard_fails_closed_on_stale_health_observations(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Stale Dashboard Site", url="https://stale-dashboard.example"),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    page = client.get("/").text

    assert "Live monitor" not in page
    assert "1 stale snapshot" in page
    assert '<strong>—</strong><span>current average fleet score</span>' in page
    assert '<label>Current healthy sites</label><strong class="green">0</strong>' in page
    assert "unknown · snapshot stale" in page
    assert "unknown · care stale" in page
    assert "observed 100" in page
    assert "observed green" in page


def test_api_sites_returns_latest_per_site_operational_status(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Healthy Site", url="https://healthy.example"),
        follow_redirects=False,
    )
    client.post(
        "/care/manual-check",
        data={
            "name": "Risky Site",
            "url": "https://risky.example",
            "http_status": "503",
            "latency_ms": "1800",
            "ssl_days_remaining": "5",
            "update_count": "4",
            "backup_age_hours": "96",
        },
        follow_redirects=False,
    )

    response = client.get("/api/sites")

    assert response.status_code == 200
    sites = response.json()["sites"]
    assert [site["name"] for site in sites] == ["Risky Site", "Healthy Site"]
    assert sites[0]["status"] == "red"
    assert sites[0]["score"] < sites[1]["score"]
    assert sites[0]["critical_alerts"] >= 1
    assert sites[0]["latest_snapshot_at"]
    assert sites[0]["snapshot_freshness"] == "current"
    assert sites[0]["snapshot_age_hours"] >= 0
    assert sites[0]["latest_care_check_at"]
    assert sites[0]["care_check_freshness"] == "current"
    assert sites[0]["care_check_age_hours"] >= 0
    assert sites[0]["evidence_status"] == "current"


def test_api_sites_marks_old_snapshots_stale(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Site",
            url="https://stale-site.example",
            uptime_ok="false",
            ssl_days="2",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    site = client.get("/api/sites").json()["sites"][0]

    assert site["name"] == "Stale Site"
    assert site["status"] == "unknown"
    assert site["score"] is None
    assert site["observed_status"] == "red"
    assert site["observed_score"] == 30
    assert site["critical_alerts"] == 0
    assert site["observed_critical_alerts"] >= 1
    assert site["alerts"] == []
    assert site["observed_alerts"]
    assert all(alert["severity"] == "critical" for alert in site["observed_alerts"])
    assert site["snapshot_freshness"] == "stale"
    assert site["snapshot_age_hours"] > 168


@pytest.mark.parametrize("timestamp", ["date", "minute"])
@pytest.mark.parametrize("table, column", [("snapshots", "captured_at"), ("care_checks", "checked_at")])
def test_api_sites_rejects_incomplete_evidence_timestamps(tmp_path, timestamp, table, column):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Incomplete Time", url="https://incomplete-time.example"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    now = datetime.now(timezone.utc)
    incomplete = now.date().isoformat() if timestamp == "date" else now.strftime("%Y-%m-%dT%H:%M")
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(f"update {table} set {column} = ?", (incomplete,))

    site = client.get("/api/sites").json()["sites"][0]
    assert site["snapshot_freshness" if table == "snapshots" else "care_check_freshness"] == "invalid"
    assert site["evidence_status"] == "incomplete"
    assert site["status"] == "unknown"
    assert site["score"] is None


@pytest.mark.parametrize(
    ("care_timestamp", "expected_freshness", "expected_latest_at"),
    [
        (None, "missing", None),
        ("2000-01-01 00:00:00", "stale", "2000-01-01 00:00:00"),
    ],
)
def test_api_sites_fails_closed_without_current_paired_care_evidence(
    tmp_path,
    care_timestamp,
    expected_freshness,
    expected_latest_at,
):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Risk",
            url="https://unpaired-risk.example",
            uptime_ok="false",
            ssl_days="2",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        if care_timestamp is None:
            con.execute("delete from care_checks")
        else:
            con.execute("update care_checks set checked_at = ?", (care_timestamp,))

    site = client.get("/api/sites").json()["sites"][0]

    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == expected_freshness
    assert site["latest_care_check_at"] == expected_latest_at
    assert site["care_check_age_hours"] is None or site["care_check_age_hours"] > 168
    assert site["evidence_status"] == "incomplete"
    assert site["status"] == "unknown"
    assert site["observed_status"] == "red"
    assert site["critical_alerts"] == 0
    assert site["observed_critical_alerts"] >= 1
    assert site["alerts"] == []
    assert site["observed_alerts"]


def test_api_sites_filters_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, client_name in (
        ("Alpha Status Site", "https://alpha-status.example", "Client Alpha"),
        ("Beta Status Site", "https://beta-status.example", "Client Beta"),
        ("Unassigned Status Site", "https://unassigned-status.example", ""),
    ):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, client=client_name),
            follow_redirects=False,
        )

    alpha_response = client.get(
        "/api/sites",
        params={"client": "  Client Alpha  "},
    )

    assert alpha_response.status_code == 200
    alpha = alpha_response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["site_count"] == 1
    assert [site["name"] for site in alpha["sites"]] == ["Alpha Status Site"]

    unassigned = client.get(
        "/api/sites",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["site_count"] == 1
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Status Site"
    ]


def test_api_sites_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Status Site",
            url="https://known-status.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/sites",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_site_directory_empty_inventory_has_no_coverage(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/site-directory")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["paired_coverage_percent"] == 0
    assert payload["sites"] == []


def test_api_site_directory_orders_same_named_sites_by_url(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)
    for url in ("https://z-directory.example", "https://a-directory.example"):
        assert client.post(
            "/sites",
            data={"name": "Shared Directory Name", "url": url, "client": "Same Client"},
            follow_redirects=False,
        ).status_code == 303

    # A datastore or import can return ties in any order. The public directory
    # should preserve a stable ordering independently of that internal order.
    import wp_fleet_ops.main as main
    unordered = sorted(main.store.list_sites(), key=lambda site: site["url"], reverse=True)
    monkeypatch.setattr(main.store, "list_sites", lambda: unordered)

    sites = client.get("/api/site-directory").json()["sites"]
    assert [site["url"] for site in sites] == [
        "https://a-directory.example", "https://z-directory.example",
    ]


def test_api_site_directory_includes_sites_missing_initial_snapshots(tmp_path):
    client = make_test_client(tmp_path)
    client.post("/sites", data={"name": "Needs First Snapshot", "url": "https://needs-first.example", "client": "Client Missing"}, follow_redirects=False)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Tracked Site", url="https://tracked.example", client="Client Tracked"),
        follow_redirects=False,
    )

    response = client.get("/api/site-directory")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["site_count"] == 2
    assert payload["monitored_count"] == 1
    assert payload["missing_snapshot_count"] == 1
    assert [site["name"] for site in payload["sites"]] == ["Needs First Snapshot", "Tracked Site"]
    missing = payload["sites"][0]
    assert missing["client"] == "Client Missing"
    assert missing["monitoring_status"] == "missing_snapshot"
    assert missing["status"] == "unknown"
    assert missing["score"] is None
    assert missing["latest_snapshot_at"] is None
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    tracked = payload["sites"][1]
    assert tracked["monitoring_status"] == "monitored"
    assert tracked["status"] == "green"
    assert tracked["score"] >= 85
    assert tracked["latest_snapshot_at"]
    assert tracked["latest_care_check_at"]
    assert tracked["care_check_freshness"] == "current"
    assert tracked["evidence_status"] == "current"
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 1


def test_api_site_directory_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Directory Risk",
            url="https://unpaired-directory.example",
            uptime_ok="false",
            ssl_days="2",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("delete from care_checks")

    payload = client.get("/api/site-directory").json()

    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["missing_care_check_count"] == 1
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["paired_coverage_percent"] == 0
    site = payload["sites"][0]
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "missing"
    assert site["latest_care_check_at"] is None
    assert site["care_check_age_hours"] is None
    assert site["evidence_status"] == "incomplete"
    assert site["status"] == "unknown"
    assert site["observed_status"] == "red"
    assert site["recommended_action"] == (
        "Capture an initial care check before relying on site health."
    )


def test_api_site_directory_surfaces_stale_snapshot_freshness(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Stale Directory Site", url="https://stale-directory.example"),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/site-directory").json()

    assert payload["site_count"] == 1
    assert payload["snapshot_freshness_threshold_hours"] == 168
    assert payload["current_snapshot_count"] == 0
    assert payload["stale_snapshot_count"] == 1
    site = payload["sites"][0]
    assert site["name"] == "Stale Directory Site"
    assert site["monitoring_status"] == "monitored"
    assert site["status"] == "unknown"
    assert site["score"] is None
    assert site["observed_status"] == "green"
    assert site["observed_score"] == 100
    assert site["snapshot_freshness"] == "stale"
    assert site["snapshot_age_hours"] > 168
    assert site["recommended_action"] == (
        "Capture a fresh fleet snapshot before relying on site health."
    )


def test_api_site_directory_filters_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Directory Site",
            url="https://alpha-directory.example",
            client="Client Alpha",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Beta Directory Site",
            "url": "https://beta-directory.example",
            "client": "Client Beta",
        },
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Directory Site",
            "url": "https://unassigned-directory.example",
            "client": "",
        },
        follow_redirects=False,
    )

    alpha_response = client.get(
        "/api/site-directory",
        params={"client": "  Client Alpha  "},
    )

    assert alpha_response.status_code == 200
    alpha = alpha_response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["site_count"] == 1
    assert alpha["monitored_count"] == 1
    assert alpha["current_evidence_count"] == 1
    assert [site["name"] for site in alpha["sites"]] == ["Alpha Directory Site"]

    unassigned = client.get(
        "/api/site-directory",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["site_count"] == 1
    assert unassigned["missing_snapshot_count"] == 1
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Directory Site"
    ]


def test_api_site_directory_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/sites",
        data={
            "name": "Known Directory Site",
            "url": "https://known-directory.example",
            "client": "Known Client",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/site-directory",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_clients_empty_inventory_does_not_claim_full_coverage(tmp_path):
    client = make_test_client(tmp_path)

    payload = client.get("/api/clients").json()

    assert payload["client_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["paired_coverage_percent"] == 0
    assert payload["clients"] == []


def test_api_clients_rolls_up_account_health(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Client A Healthy", url="https://healthy-a.example", client="Client A"),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Client A Risky",
            url="https://risky-a.example",
            client="Client A",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="7",
            backup_age_hours="120",
            response_ms="2500",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/care/manual-check",
        data={"name": "Unassigned", "url": "https://unassigned.example", "client": "", "http_status": "200"},
        follow_redirects=False,
    )

    response = client.get("/api/clients")

    assert response.status_code == 200
    clients = response.json()["clients"]
    assert [row["client"] for row in clients] == ["Client A", "Unassigned"]
    assert clients[0]["site_count"] == 2
    assert clients[0]["average_score"] < 85
    assert clients[0]["status"] == "red"
    assert clients[0]["critical_alerts"] >= 1
    assert clients[0]["needs_attention"] == 1
    assert clients[0]["latest_care_check_at"]
    assert clients[1]["site_count"] == 1


@pytest.mark.parametrize(
    ("risky_overrides", "expected_status"),
    [
        (
            {"ssl_days": "20", "wp_updates": "4", "backup_age_hours": "48",
             "response_ms": "1600", "security_header_count": "0"},
            "red",
        ),
        (
            {"ssl_days": "20", "wp_updates": "2", "backup_age_hours": "48",
             "response_ms": "1300"},
            "yellow",
        ),
    ],
)
def test_api_clients_does_not_hide_a_risky_site_in_a_healthy_account_average(
    tmp_path, risky_overrides, expected_status
):
    client = make_test_client(tmp_path)
    for index in range(4):
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=f"Stable {index}", url=f"https://stable-account-{index}.example",
                client="Mixed Account",
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Risky Account Site", url="https://risky-account.example",
            client="Mixed Account", **risky_overrides,
        ),
        follow_redirects=False,
    )
    assert response.status_code == 303

    account = client.get("/api/clients").json()["clients"][0]
    fleet = client.get("/api/summary").json()
    assert account["site_count"] == 5
    assert account["current_evidence_count"] == 5
    assert account["average_score"] >= 85
    assert account["critical_alerts"] == 0
    assert account["status"] == fleet["overall_status"] == expected_status


@pytest.mark.parametrize("care_status", ["red", "yellow"])
def test_api_clients_reflects_current_risky_care_check(tmp_path, care_status):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Conflicting Client Evidence",
            url="https://client-conflict.example",
            client="Conflicting Client",
        ),
        follow_redirects=False,
    ).status_code == 303
    # Care findings can be corrected after a snapshot; a green snapshot must
    # not mask a current red/yellow care finding at the account level.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set status = ?", (care_status,))

    account = client.get("/api/clients").json()["clients"][0]
    assert account["current_evidence_count"] == 1
    assert account["average_score"] == 100
    assert account["status"] == care_status
    assert account["healthy_sites"] == 0
    assert account["needs_attention"] == (1 if care_status == "red" else 0)
    scoped = client.get("/api/summary", params={"client": "Conflicting Client"}).json()
    assert account["healthy_sites"] == scoped["healthy_sites"]
    assert account["needs_attention"] == scoped["needs_attention"]
    assert client.get("/api/summary").json()["overall_status"] == care_status


@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status"),
    [
        (64, "green", "red"),
        (65, "green", "yellow"),
        (84, "green", "yellow"),
        (85, "green", "green"),
        (100, "yellow", "yellow"),
        (100, "red", "red"),
    ],
)
def test_api_clients_reconciles_current_care_score_and_status(
    tmp_path, care_score, care_status, expected_status
):
    client = make_test_client(tmp_path)
    for name, url, account in (
        ("Corrected", "https://corrected-account.example", "Corrected Client"),
        ("Stable Sibling", "https://stable-sibling.example", "Corrected Client"),
        ("Stable Account", "https://stable-account.example", "A Stable Client"),
    ):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = ?, status = ? "
            "where site_id = (select id from sites where url = ?)",
            (care_score, care_status, "https://corrected-account.example"),
        )
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]

    response = client.get("/api/clients")
    assert response.status_code == 200
    accounts = response.json()["clients"]
    account = next(row for row in accounts if row["client"] == "Corrected Client")
    scoped = client.get("/api/summary", params={"client": "Corrected Client"}).json()
    assert account["status"] == scoped["overall_status"] == expected_status
    assert account["current_evidence_count"] == 2
    assert account["monitoring_gap_count"] == 0
    assert account["average_score"] == account["observed_average_score"] == 100
    assert account["critical_alerts"] == 0
    assert account["healthy_sites"] == scoped["healthy_sites"] == (2 if expected_status == "green" else 1)
    assert account["needs_attention"] == scoped["needs_attention"] == int(expected_status == "red")
    assert accounts[0]["client"] == ("A Stable Client" if expected_status == "green" else "Corrected Client")
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize(("table", "column"), [("snapshots", "captured_at"), ("care_checks", "checked_at")])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "9999-01-01 00:00:00", None])
def test_api_clients_keeps_corrected_care_score_out_of_incomplete_account_health(
    tmp_path, table, column, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(client="Incomplete Client"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 40")
        if timestamp is None:
            con.execute(f"delete from {table}")
        else:
            con.execute(f"update {table} set {column} = ?", (timestamp,))

    response = client.get("/api/clients")
    assert response.status_code == 200
    account = response.json()["clients"][0]
    assert account["status"] == "yellow"
    assert account["healthy_sites"] == account["needs_attention"] == 0
    assert account["current_evidence_count"] == 0
    assert account["monitoring_gap_count"] == 1
    assert account["average_score"] is None
    assert account["observed_average_score"] == (None if table == "snapshots" and timestamp is None else 100)


def test_api_clients_warns_about_account_monitoring_gaps(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Client Site",
            url="https://stale-client.example",
            client="Client Monitoring Gap",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Client Site",
            "url": "https://missing-client.example",
            "client": "Client Monitoring Gap",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/clients").json()

    assert payload["client_count"] == 1
    account = payload["clients"][0]
    assert account["client"] == "Client Monitoring Gap"
    assert account["site_count"] == 2
    assert account["monitored_site_count"] == 1
    assert account["missing_snapshot_count"] == 1
    assert account["current_snapshot_count"] == 0
    assert account["stale_snapshot_count"] == 1
    assert account["monitoring_coverage_percent"] == 50
    assert account["snapshot_freshness_percent"] == 0
    assert account["average_score"] is None
    assert account["observed_average_score"] == 100
    assert account["status"] == "yellow"


def test_api_clients_excludes_stale_risk_from_current_account_health(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Client Risk",
            url="https://expired-client-risk.example",
            client="Client Expired Risk",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="7",
            backup_age_hours="120",
            response_ms="2500",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/clients").json()

    account = payload["clients"][0]
    assert account["client"] == "Client Expired Risk"
    assert account["monitored_site_count"] == 1
    assert account["current_snapshot_count"] == 0
    assert account["stale_snapshot_count"] == 1
    assert account["average_score"] is None
    assert account["observed_average_score"] < 65
    assert account["healthy_sites"] == 0
    assert account["needs_attention"] == 0
    assert account["critical_alerts"] == 0
    assert account["status"] == "yellow"


def test_api_clients_excludes_future_timestamps_from_latest_snapshot_marker(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Future Client Snapshot",
            url="https://future-client-snapshot.example",
            client="Client Clock Skew",
        ),
        follow_redirects=False,
    )
    future_captured_at = (
        datetime.now(timezone.utc) + timedelta(hours=24)
    ).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", (future_captured_at,))

    payload = client.get("/api/clients").json()

    account = payload["clients"][0]
    assert account["current_snapshot_count"] == 0
    assert account["latest_snapshot_at"] is None
    assert account["status"] == "yellow"


def test_api_clients_excludes_future_timestamps_from_latest_care_check_marker(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Future Client Care Check",
            url="https://future-client-care-check.example",
            client="Client Care Clock Skew",
        ),
        follow_redirects=False,
    )
    future_checked_at = (
        datetime.now(timezone.utc) + timedelta(hours=24)
    ).isoformat()
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", (future_checked_at,))

    payload = client.get("/api/clients").json()

    account = payload["clients"][0]
    assert account["current_care_check_count"] == 0
    assert account["latest_snapshot_at"] is not None
    assert account["latest_care_check_at"] is None
    assert account["status"] == "yellow"


def test_api_clients_requires_current_paired_care_evidence_for_health_claims(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Care Risk",
            url="https://expired-care-risk.example",
            client="Client Care Gap",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="7",
            backup_age_hours="120",
            response_ms="2500",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01T00:00:00+00:00",))

    payload = client.get("/api/clients").json()

    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["care_check_gap_count"] == 1
    account = payload["clients"][0]
    assert account["client"] == "Client Care Gap"
    assert account["current_snapshot_count"] == 1
    assert account["monitored_care_check_count"] == 1
    assert account["current_care_check_count"] == 0
    assert account["stale_care_check_count"] == 1
    assert account["current_evidence_count"] == 0
    assert account["monitoring_gap_count"] == 1
    assert account["paired_coverage_percent"] == 0
    assert account["average_score"] is None
    assert account["observed_average_score"] < 65
    assert account["healthy_sites"] == 0
    assert account["needs_attention"] == 0
    assert account["critical_alerts"] == 0
    assert account["status"] == "yellow"


def test_api_operator_handoff_summarizes_current_shift_priorities(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Checkout Down",
            url="https://checkout-down.example",
            client="Commerce Co",
            uptime_ok="false",
            ssl_days="4",
            wp_updates="6",
            backup_age_hours="96",
            response_ms="2200",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Stable Blog", url="https://stable-blog.example", client="Content Co"),
        follow_redirects=False,
    )

    response = client.get("/api/operator-handoff")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "red"
    assert payload["site_count"] == 2
    assert payload["client_count"] == 2
    assert payload["critical_client_count"] == 1
    assert payload["immediate_action_count"] >= 1
    assert payload["open_action_count"] >= payload["immediate_action_count"]
    assert payload["headline"] == (
        f"Red: 1 critical client and {payload['immediate_action_count']} immediate "
        f"{'action' if payload['immediate_action_count'] == 1 else 'actions'} require operator follow-up."
    )
    assert payload["top_clients"][0]["client"] == "Commerce Co"
    assert payload["top_actions"][0]["client"] == "Commerce Co"
    assert payload["top_actions"][0]["urgency"] == "immediate"
    assert payload["handoff_notes"][0].startswith("Prioritize Commerce Co")
    assert payload["handoff_notes"][-1] == "Watch SLO objective: Sites reachable at 50.0% compliance."


def test_api_operator_handoff_does_not_escalate_healthy_clients(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Healthy Handoff Site",
            url="https://healthy-handoff.example",
            client="Healthy Client",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/operator-handoff")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "green"
    assert payload["critical_client_count"] == 0
    assert payload["immediate_action_count"] == 0
    assert payload["open_action_count"] == 0
    assert payload["handoff_notes"] == ["No client-level risks require handoff at this time."]


def test_api_sla_breaches_empty_inventory_is_unverified(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/sla-breaches")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["sla_evidence_percent"] == 0
    assert payload["sites"] == []


def test_api_sla_breaches_returns_sites_missing_operational_targets(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Checkout Incident",
            url="https://checkout-incident.example",
            client="Client Commerce",
            uptime_ok="false",
            ssl_days="5",
            backup_age_hours="96",
            response_ms="2100",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Certificate Watch",
            url="https://certificate-watch.example",
            client="Client TLS",
            ssl_days="13",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Seven Day Certificate",
            url="https://seven-day-certificate.example",
            client="Client TLS",
            ssl_days="7",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Compliant Site", url="https://compliant.example"),
        follow_redirects=False,
    )

    response = client.get("/api/sla-breaches")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["site_count"] == 4
    assert payload["breach_count"] == 3
    assert payload["critical_breach_count"] == 2
    assert [site["name"] for site in payload["sites"]] == [
        "Checkout Incident",
        "Seven Day Certificate",
        "Certificate Watch",
    ]
    assert payload["sites"][0]["breach_count"] == 4
    assert payload["sites"][0]["highest_severity"] == "critical"
    assert {breach["target"] for breach in payload["sites"][0]["breaches"]} == {
        "availability",
        "tls_certificate",
        "backup_freshness",
        "response_time",
    }
    assert payload["sites"][1]["breaches"][0]["target"] == "tls_certificate"
    assert payload["sites"][1]["breaches"][0]["severity"] == "critical"
    assert payload["sites"][2]["breaches"][0]["target"] == "tls_certificate"
    assert payload["sites"][2]["breaches"][0]["severity"] == "warning"


@pytest.mark.parametrize(
    ("snapshot_ms", "care_ms", "breached"),
    [(250, 1501, True), (0, 2100, True), (2100, 250, True),
     (1500, 1501, True), (1501, 2100, True), (2100, 1501, True),
     (1500, 1500, False), (250, 1500, False), (1500, 250, False),
     (0, 0, False)],
)
def test_api_sla_breaches_reconciles_paired_response_times(
    tmp_path, snapshot_ms, care_ms, breached
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(response_ms=str(snapshot_ms)),
        follow_redirects=False,
    ).status_code == 303
    # Independently imported current observations can disagree about latency.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = ?", (care_ms,))

    response = client.get("/api/sla-breaches")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["breach_count"] == payload["warning_breach_count"] == int(breached)
    assert payload["critical_breach_count"] == 0
    assert payload["status"] == ("yellow" if breached else "green")
    if not breached:
        assert payload["sites"] == []
    else:
        site = payload["sites"][0]
        assert site["sla_status"] == "breached"
        assert site["highest_severity"] == "warning"
        assert site["breach_count"] == 1
        assert site["last_observed_breaches"] == site["breaches"]
        breach = site["breaches"][0]
        assert breach["target"] == "response_time"
        assert breach["severity"] == "warning"
        assert breach["observed"] == f"{max(snapshot_ms, care_ms)} ms"
        assert breach["threshold"] == "<= 1500 ms"
        assert site["recommended_action"] == (
            "Review caching, hosting resources, and slow page dependencies."
        )
    objective = next(
        row for row in client.get("/api/slo").json()["objectives"]
        if row["name"] == "performance"
    )
    assert objective["met_count"] == int(not breached)


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "2999-01-01 00:00:00"])
def test_api_sla_breaches_keeps_untrusted_paired_response_times_historical(
    tmp_path, source, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = 2100")
        con.execute(f"update {source} set {column} = ?", (timestamp,))

    payload = client.get("/api/sla-breaches").json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["breach_count"] == payload["warning_breach_count"] == 0
    assert payload["critical_breach_count"] == 0
    site = payload["sites"][0]
    assert site["sla_status"] == "unknown"
    assert site["breaches"] == []
    assert site["last_observed_breaches"][0]["target"] == "response_time"
    assert site["last_observed_breaches"][0]["observed"] == "2100 ms"


def test_api_sla_breaches_scopes_conflicting_response_times_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account in ["Fast Account", "Slow Account", ""]:
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=account or "Unassigned Site",
                url=f"https://{(account or 'unassigned').split()[0].lower()}-sla-response.example",
                client=account,
            ),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set latency_ms = 2100 where site_id = "
            "(select id from sites where client = ?)",
            ("Slow Account",),
        )

    for account, site_count, breach_count in [
        (None, 3, 1), ("Fast Account", 1, 0), ("Slow Account", 1, 1),
        ("Unassigned", 1, 0),
    ]:
        response = client.get("/api/sla-breaches", params={"client": account} if account else {})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == site_count
        assert payload["monitoring_gap_count"] == 0
        assert payload["breach_count"] == payload["warning_breach_count"] == breach_count
        assert payload["critical_breach_count"] == 0
        assert payload["status"] == ("yellow" if breach_count else "green")
        assert [site["client"] for site in payload["sites"]] == ["Slow Account"] * breach_count


@pytest.mark.parametrize(
    ("snapshot_age", "care_age", "breached"),
    [(24, 73, True), (0, 96, True), (96, 24, True),
     (72, 73, True), (73, 96, True), (96, 73, True),
     (72, 72, False), (24, 72, False), (72, 24, False)],
)
def test_api_sla_breaches_reconciles_paired_backup_age(
    tmp_path, snapshot_age, care_age, breached
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours=str(snapshot_age)),
        follow_redirects=False,
    ).status_code == 303
    # Independently imported current observations can disagree about backup age.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = ?", (care_age,))

    response = client.get("/api/sla-breaches")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["breach_count"] == payload["critical_breach_count"] == int(breached)
    assert payload["warning_breach_count"] == 0
    assert payload["status"] == ("red" if breached else "green")
    if not breached:
        assert payload["sites"] == []
    else:
        site = payload["sites"][0]
        assert site["sla_status"] == "breached"
        assert site["highest_severity"] == "critical"
        assert site["breach_count"] == 1
        assert site["last_observed_breaches"] == site["breaches"]
        breach = site["breaches"][0]
        assert breach["target"] == "backup_freshness"
        assert breach["severity"] == "critical"
        assert breach["observed"] == f"{max(snapshot_age, care_age)} hours old"
        assert breach["threshold"] == "<= 72 hours old"
        assert site["recommended_action"] == "Run and verify a fresh backup immediately."
    objective = next(
        row for row in client.get("/api/slo").json()["objectives"]
        if row["name"] == "backups"
    )
    assert objective["met_count"] == int(not breached)


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "2999-01-01 00:00:00"])
def test_api_sla_breaches_keeps_untrusted_paired_backup_age_historical(
    tmp_path, source, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = 96")
        con.execute(f"update {source} set {column} = ?", (timestamp,))

    payload = client.get("/api/sla-breaches").json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["breach_count"] == payload["critical_breach_count"] == 0
    site = payload["sites"][0]
    assert site["sla_status"] == "unknown"
    assert site["breaches"] == []
    assert site["last_observed_breaches"][0]["target"] == "backup_freshness"
    assert site["last_observed_breaches"][0]["observed"] == "96 hours old"


def test_api_sla_breaches_scopes_conflicting_backup_age_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account in ["Safe Account", "Overdue Account", ""]:
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=account or "Unassigned Site",
                url=f"https://{(account or 'unassigned').split()[0].lower()}-sla-backup.example",
                client=account,
            ),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set backup_age_hours = 96 where site_id = "
            "(select id from sites where client = ?)",
            ("Overdue Account",),
        )

    for account, site_count, breach_count in [
        (None, 3, 1), ("Safe Account", 1, 0), ("Overdue Account", 1, 1),
        ("Unassigned", 1, 0),
    ]:
        response = client.get("/api/sla-breaches", params={"client": account} if account else {})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == site_count
        assert payload["monitoring_gap_count"] == 0
        assert payload["breach_count"] == payload["critical_breach_count"] == breach_count
        assert payload["status"] == ("red" if breach_count else "green")
        assert [site["client"] for site in payload["sites"]] == ["Overdue Account"] * breach_count


@pytest.mark.parametrize(
    ("snapshot_days", "care_days", "expected_severity"),
    [(60, 0, "critical"), (60, 7, "critical"), (60, 8, "warning"),
     (60, 13, "warning"), (7, 60, "critical"), (13, 60, "warning"),
     (13, 7, "critical"), (7, 13, "critical"), (14, 14, None),
     (60, 14, None), (14, 60, None)],
)
def test_api_sla_breaches_reconciles_paired_certificate_expiry(
    tmp_path, snapshot_days, care_days, expected_severity
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(ssl_days=str(snapshot_days)),
        follow_redirects=False,
    ).status_code == 303
    # Independently imported current observations can disagree about expiry.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = ?", (care_days,))

    response = client.get("/api/sla-breaches")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["breach_count"] == int(expected_severity is not None)
    assert payload["critical_breach_count"] == int(expected_severity == "critical")
    assert payload["warning_breach_count"] == int(expected_severity == "warning")
    assert payload["status"] == (
        "red" if expected_severity == "critical"
        else "yellow" if expected_severity == "warning" else "green"
    )
    if expected_severity is None:
        assert payload["sites"] == []
    else:
        site = payload["sites"][0]
        assert site["sla_status"] == "breached"
        assert site["highest_severity"] == expected_severity
        assert site["breach_count"] == 1
        assert site["last_observed_breaches"] == site["breaches"]
        breach = site["breaches"][0]
        assert breach["target"] == "tls_certificate"
        assert breach["severity"] == expected_severity
        assert breach["observed"] == f"{min(snapshot_days, care_days)} days remaining"
        assert breach["threshold"] == ">= 14 days remaining"
        assert "Renew or replace" in site["recommended_action"]


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "2999-01-01 00:00:00"])
def test_api_sla_breaches_keeps_untrusted_paired_certificate_expiry_historical(
    tmp_path, source, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = 0")
        con.execute(f"update {source} set {column} = ?", (timestamp,))

    payload = client.get("/api/sla-breaches").json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["breach_count"] == payload["critical_breach_count"] == 0
    site = payload["sites"][0]
    assert site["sla_status"] == "unknown"
    assert site["breaches"] == []
    assert site["last_observed_breaches"][0]["target"] == "tls_certificate"
    assert site["last_observed_breaches"][0]["observed"] == "0 days remaining"


def test_api_sla_breaches_scopes_conflicting_certificate_expiry_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account in ["Safe Account", "Expiring Account", ""]:
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=account or "Unassigned Site",
                url=f"https://{(account or 'unassigned').split()[0].lower()}-sla-tls.example",
                client=account,
            ),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set ssl_days_remaining = 7 where site_id = "
            "(select id from sites where client = ?)",
            ("Expiring Account",),
        )

    for account, site_count, breach_count in [
        (None, 3, 1), ("Safe Account", 1, 0), ("Expiring Account", 1, 1),
        ("Unassigned", 1, 0),
    ]:
        response = client.get("/api/sla-breaches", params={"client": account} if account else {})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == site_count
        assert payload["monitoring_gap_count"] == 0
        assert payload["breach_count"] == payload["critical_breach_count"] == breach_count
        assert payload["status"] == ("red" if breach_count else "green")
        assert [site["client"] for site in payload["sites"]] == ["Expiring Account"] * breach_count


@pytest.mark.parametrize("http_status", [0, 201, 204, 206, 299, 302, 304, 404, 503])
def test_api_sla_breaches_reconciles_failed_paired_homepage(tmp_path, http_status):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="SLA Conflict", url="https://sla-conflict.example"),
        follow_redirects=False,
    ).status_code == 303
    # Imported evidence can disagree even when both observation times are current.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = ?", (http_status,))

    response = client.get("/api/sla-breaches")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "red"
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["breach_count"] == payload["critical_breach_count"] == 1
    site = payload["sites"][0]
    assert site["sla_status"] == "breached"
    assert site["highest_severity"] == "critical"
    assert site["breach_count"] == 1
    assert [breach["target"] for breach in site["breaches"]] == ["availability"]
    assert site["last_observed_breaches"] == site["breaches"]
    assert "Confirm site availability" in site["recommended_action"]
    assert client.get("/api/availability").json()["down_count"] == 1


@pytest.mark.parametrize("http_status", [200, 203])
def test_api_sla_breaches_accepts_usable_paired_homepage(tmp_path, http_status):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="SLA Page", url="https://sla-page.example"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = ?", (http_status,))

    payload = client.get("/api/sla-breaches").json()
    assert payload["status"] == "green"
    assert payload["current_evidence_count"] == 1
    assert payload["breach_count"] == 0
    assert payload["sites"] == []


@pytest.mark.parametrize("stale_source", ["snapshots", "care_checks"])
def test_api_sla_breaches_does_not_escalate_stale_paired_homepage(tmp_path, stale_source):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="SLA Stale Conflict", url="https://sla-stale.example"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = 503")
        timestamp = "captured_at" if stale_source == "snapshots" else "checked_at"
        con.execute(f"update {stale_source} set {timestamp} = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/sla-breaches").json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["breach_count"] == payload["critical_breach_count"] == 0
    site = payload["sites"][0]
    assert site["sla_status"] == "unknown"
    assert site["breaches"] == []
    assert site["last_observed_breaches"][0]["target"] == "availability"


def test_api_sla_breaches_filters_sites_and_evidence_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha SLA Breach",
            url="https://alpha-sla-filter.example",
            client="Client Alpha",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta SLA Warning",
            url="https://beta-sla-filter.example",
            client="Client Beta",
            ssl_days="13",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned SLA Gap",
            "url": "https://unassigned-sla-gap.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/sla-breaches",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "red"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["sla_evidence_percent"] == 100
    assert payload["breach_count"] == 1
    assert payload["critical_breach_count"] == 1
    assert payload["warning_breach_count"] == 0
    assert [site["name"] for site in payload["sites"]] == ["Alpha SLA Breach"]

    unassigned = client.get(
        "/api/sla-breaches",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["site_count"] == 1
    assert unassigned["current_snapshot_count"] == 0
    assert unassigned["current_care_check_count"] == 0
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["snapshot_gap_count"] == 1
    assert unassigned["care_check_gap_count"] == 1
    assert unassigned["monitoring_gap_count"] == 1
    assert unassigned["unknown_count"] == 1
    assert unassigned["sla_evidence_percent"] == 0
    assert unassigned["breach_count"] == 0
    assert unassigned["critical_breach_count"] == 0
    assert unassigned["warning_breach_count"] == 0
    assert [site["name"] for site in unassigned["sites"]] == ["Unassigned SLA Gap"]
    assert unassigned["sites"][0]["sla_status"] == "unknown"


def test_api_sla_breaches_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known SLA Site",
            url="https://known-sla-filter.example",
            client="Known Client",
            ssl_days="13",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/sla-breaches",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
    }


def test_api_sla_breaches_fails_closed_for_incomplete_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current SLA Breach",
            url="https://current-sla-breach.example",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale SLA Breach",
            url="https://stale-sla-breach.example",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current SLA Compliant",
            url="https://current-sla-compliant.example",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing SLA Evidence",
            "url": "https://missing-sla-evidence.example",
            "client": "Client New",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-sla-breach.example"),
        )

    response = client.get("/api/sla-breaches")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "red"
    assert payload["site_count"] == 4
    assert payload["current_evidence_count"] == 2
    assert payload["unknown_count"] == 2
    assert payload["breach_count"] == 1
    assert payload["critical_breach_count"] == 1
    assert payload["warning_breach_count"] == 0
    assert payload["sla_evidence_percent"] == 50
    assert [site["name"] for site in payload["sites"]] == [
        "Current SLA Breach",
        "Missing SLA Evidence",
        "Stale SLA Breach",
    ]

    current, missing, stale = payload["sites"]
    assert current["sla_status"] == "breached"
    assert current["snapshot_freshness"] == "current"
    assert current["highest_severity"] == "critical"
    assert current["breaches"][0]["target"] == "availability"
    assert current["last_observed_breaches"] == current["breaches"]
    assert missing["sla_status"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["latest_snapshot_at"] is None
    assert missing["breaches"] == []
    assert missing["last_observed_breaches"] is None
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert stale["sla_status"] == "unknown"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["snapshot_age_hours"] > 168
    assert stale["breaches"] == []
    assert stale["last_observed_breaches"][0]["target"] == "availability"
    assert stale["recommended_action"] == (
        "Capture a fresh fleet snapshot before evaluating SLA compliance."
    )


def test_api_sla_breaches_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired SLA Breach",
            url="https://unpaired-sla-breach.example",
            client="Client SLA Gap",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/sla-breaches")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["unknown_count"] == 1
    assert payload["breach_count"] == 0
    assert payload["critical_breach_count"] == 0
    assert payload["warning_breach_count"] == 0
    assert payload["sla_evidence_percent"] == 0

    site = payload["sites"][0]
    assert site["sla_status"] == "unknown"
    assert site["score"] is None
    assert site["last_observed_score"] == 55
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["care_check_age_hours"] > 168
    assert site["evidence_status"] == "incomplete"
    assert site["breaches"] == []
    assert site["last_observed_breaches"][0]["target"] == "availability"
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on SLA compliance."
    )


def test_api_actions_returns_prioritized_client_work_queue(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Site",
            url="https://critical.example",
            client="Client C",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="5",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Site",
            url="https://warning.example",
            client="Client W",
            wp_updates="1",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/actions")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "red"
    assert payload["tracked_site_count"] == 2
    assert payload["current_snapshot_count"] == 2
    assert payload["stale_snapshot_count"] == 0
    assert payload["missing_snapshot_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["action_count"] >= 2
    actions = payload["actions"]
    assert actions[0]["site"] == "Critical Site"
    assert actions[0]["client"] == "Client C"
    assert actions[0]["severity"] == "critical"
    assert actions[0]["recommended_action"] == "Confirm site availability, hosting status, and recent deploys."
    warning_actions = [
        action for action in actions if action["severity"] == "warning" and action["site"] == "Warning Site"
    ]
    assert warning_actions
    assert warning_actions[0]["recommended_action"] == "Schedule WordPress core, plugin, and theme updates."
    assert actions[0]["score"] < warning_actions[0]["score"]


def test_api_actions_filters_queue_and_coverage_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Action Site",
            url="https://alpha-action.example",
            client="Client Alpha",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Critical Site",
            url="https://beta-critical-action.example",
            client="Client Beta",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="5",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Action Gap",
            "url": "https://unassigned-action-gap.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/actions",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "yellow"
    assert payload["tracked_site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 0
    assert payload["missing_snapshot_count"] == 0
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["paired_coverage_percent"] == 100
    assert payload["action_count"] == 1
    assert [action["site"] for action in payload["actions"]] == [
        "Alpha Action Site"
    ]

    unassigned = client.get(
        "/api/actions",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["tracked_site_count"] == 1
    assert unassigned["current_snapshot_count"] == 0
    assert unassigned["missing_snapshot_count"] == 1
    assert unassigned["current_care_check_count"] == 0
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["monitoring_gap_count"] == 1
    assert unassigned["paired_coverage_percent"] == 0
    assert unassigned["action_count"] == 0
    assert unassigned["actions"] == []


def test_api_actions_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Action Site",
            url="https://known-action.example",
            client="Known Client",
            wp_updates="1",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/actions",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
    }


def test_api_actions_surfaces_missing_and_stale_monitoring_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Action Evidence",
            url="https://expired-action-evidence.example",
            client="Client Expired Action",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Action Evidence",
            "url": "https://missing-action-evidence.example",
            "client": "Client Missing Action",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/actions").json()

    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "yellow"
    assert payload["tracked_site_count"] == 2
    assert payload["current_snapshot_count"] == 0
    assert payload["stale_snapshot_count"] == 1
    assert payload["missing_snapshot_count"] == 1
    assert payload["monitoring_gap_count"] == 2
    assert payload["action_count"] == 0
    assert payload["actions"] == []


def test_stale_snapshot_alerts_do_not_create_current_actions_or_incidents(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Incident Evidence",
            url="https://expired-incident-evidence.example",
            client="Client Expired Evidence",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="5",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    actions = client.get("/api/actions").json()
    incidents = client.get("/api/incidents").json()
    workload = client.get("/api/client-workload").json()
    approvals = client.get("/api/maintenance-approval-packets").json()
    dispatch = client.get("/api/dispatch-summary").json()

    assert actions["status"] == "yellow"
    assert actions["monitoring_gap_count"] == 1
    assert actions["action_count"] == 0
    assert actions["actions"] == []
    assert incidents["incident_count"] == 0
    assert incidents["incidents"] == []
    assert workload["open_action_count"] == 0
    assert workload["clients"] == []
    assert approvals["needed_count"] == 0
    assert approvals["packets"][0]["packet_needed"] is False
    assert dispatch["status"] == "yellow"
    assert dispatch["monitoring_gap_count"] == 1
    assert dispatch["next_queue"] == "monitoring"


def test_stale_critical_snapshot_does_not_pollute_current_priority_views(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Priority Evidence",
            url="https://expired-priority-evidence.example",
            client="Client Expired Priority",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="5",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    summary = client.get("/api/summary").json()
    watchlist = client.get("/api/site-watchlist").json()
    site_priorities = client.get("/api/site-priorities").json()
    client_priorities = client.get("/api/client-priorities").json()
    kpis = client.get("/api/operations-kpis").json()

    assert summary["overall_status"] == "yellow"
    assert summary["current_snapshot_count"] == 0
    assert summary["stale_snapshot_count"] == 1
    assert summary["critical_alerts"] == 0
    assert summary["needs_attention"] == 0
    assert summary["healthy_sites"] == 0
    assert summary["average_score"] is None
    assert summary["observed_average_score"] < 65
    assert watchlist["status"] == "yellow"
    assert watchlist["tracked_site_count"] == 1
    assert watchlist["current_snapshot_count"] == 0
    assert watchlist["stale_snapshot_count"] == 1
    assert watchlist["missing_snapshot_count"] == 0
    assert watchlist["monitoring_gap_count"] == 1
    assert watchlist["watchlist_count"] == 0
    assert watchlist["critical_watch_count"] == 0
    assert watchlist["sites"] == []
    assert site_priorities["priority_site_count"] == 0
    assert site_priorities["returned_site_count"] == 0
    assert site_priorities["sites"] == []
    assert client_priorities["client_count"] == 0
    assert client_priorities["returned_client_count"] == 0
    assert client_priorities["total_priority_score"] == 0
    assert client_priorities["clients"] == []
    assert kpis["status"] == "yellow"
    assert kpis["average_score"] is None
    assert kpis["observed_average_score"] < 65
    assert kpis["red_site_count"] == 0
    assert kpis["yellow_site_count"] == 0
    assert kpis["green_site_count"] == 0
    assert kpis["open_action_count"] == 0
    assert kpis["priority_site_count"] == 0
    assert kpis["top_priority_site"] is None
    assert kpis["recommended_focus"] == "Refresh stale fleet snapshots before the next operations review."


def test_api_site_watchlist_empty_inventory_is_unverified(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/site-watchlist")

    assert response.status_code == 200
    payload = response.json()
    assert payload["tracked_site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["watchlist_count"] == 0
    assert payload["status"] == "yellow"
    assert payload["paired_coverage_percent"] == 0


def test_api_site_watchlist_surfaces_missing_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    response = client.post(
        "/sites",
        data={
            "name": "Unmonitored Watch Site",
            "url": "https://unmonitored-watch.example",
            "client": "Client Watch Gap",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303

    payload = client.get("/api/site-watchlist").json()

    assert payload["status"] == "yellow"
    assert payload["site_count"] == 0
    assert payload["tracked_site_count"] == 1
    assert payload["current_snapshot_count"] == 0
    assert payload["stale_snapshot_count"] == 0
    assert payload["missing_snapshot_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["watchlist_count"] == 0
    assert payload["sites"] == []


def test_api_site_watchlist_requires_current_paired_care_check_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Watch Site",
            url="https://stale-care-watch.example",
            client="Client Watch Gap",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="5",
            backup_age_hours="120",
            response_ms="2200",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/site-watchlist").json()

    assert payload["status"] == "yellow"
    assert payload["tracked_site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["current_care_check_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["paired_coverage_percent"] == 0
    assert payload["watchlist_count"] == 0
    assert payload["critical_watch_count"] == 0
    assert payload["sites"] == []


def test_api_site_watchlist_filters_sites_and_coverage_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Watch Site",
            url="https://alpha-watch-filter.example",
            client="Client Alpha",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Critical Watch Site",
            url="https://beta-critical-watch-filter.example",
            client="Client Beta",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="5",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Watch Gap",
            "url": "https://unassigned-watch-gap.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/site-watchlist",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["tracked_site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 0
    assert payload["missing_snapshot_count"] == 0
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["paired_coverage_percent"] == 100
    assert payload["watchlist_count"] == 1
    assert payload["critical_watch_count"] == 0
    assert [site["name"] for site in payload["sites"]] == ["Alpha Watch Site"]

    unassigned = client.get(
        "/api/site-watchlist",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["site_count"] == 0
    assert unassigned["tracked_site_count"] == 1
    assert unassigned["current_snapshot_count"] == 0
    assert unassigned["missing_snapshot_count"] == 1
    assert unassigned["current_care_check_count"] == 0
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["monitoring_gap_count"] == 1
    assert unassigned["paired_coverage_percent"] == 0
    assert unassigned["watchlist_count"] == 0
    assert unassigned["sites"] == []


def test_api_site_watchlist_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Watch Site",
            url="https://known-watch-filter.example",
            client="Known Client",
            wp_updates="1",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/site-watchlist",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
    }


def test_api_site_watchlist_returns_only_attention_sites(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Watch Site",
            url="https://critical-watch.example",
            client="Client Watch",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="5",
            backup_age_hours="120",
            response_ms="2200",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Watch Site",
            url="https://warning-watch.example",
            client="Client Watch",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Healthy Watch Site", url="https://healthy-watch.example"),
        follow_redirects=False,
    )

    response = client.get("/api/site-watchlist")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["site_count"] == 3
    assert payload["watchlist_count"] == 2
    assert payload["critical_watch_count"] == 1
    assert [site["name"] for site in payload["sites"]] == ["Critical Watch Site", "Warning Watch Site"]
    assert payload["sites"][0]["watch_status"] == "critical"
    assert payload["sites"][0]["top_alert"]
    assert payload["sites"][0]["recommended_action"]
    assert payload["sites"][1]["watch_status"] == "warning"

@pytest.mark.parametrize(
    ("care_status", "expected_watch_status"),
    [("red", "critical"), ("yellow", "warning")],
)
def test_site_watchlist_includes_current_care_only_risk(
    tmp_path, care_status, expected_watch_status,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Care Risk", url="https://care-risk.example"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set status = ?, actions_json = ?",
            (care_status, '["Review the care check finding."]'),
        )

    payload = client.get("/api/site-watchlist").json()
    assert payload["watchlist_count"] == 1
    assert payload["critical_watch_count"] == (care_status == "red")
    assert payload["status"] == care_status
    assert payload["sites"][0]["score"] == 100
    assert payload["sites"][0]["watch_status"] == expected_watch_status
    assert payload["sites"][0]["recommended_action"] == "Review the care check finding."
    assert payload["sites"][0]["top_alert"] == "Care check needs attention."

@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status"),
    [
        (64, "green", "red"),
        (65, "green", "yellow"),
        (84, "green", "yellow"),
        (85, "green", "green"),
        (100, "yellow", "yellow"),
        (100, "red", "red"),
    ],
)
def test_site_watchlist_reconciles_current_care_score_and_status(
    tmp_path, care_score, care_status, expected_status
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(client="Corrected Client"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = ?, status = ?, actions_json = ?",
            (care_score, care_status, '["Investigate the corrected care finding."]'),
        )
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]

    response = client.get("/api/site-watchlist", params={"client": "Corrected Client"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == expected_status
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["watchlist_count"] == int(expected_status != "green")
    assert payload["critical_watch_count"] == int(expected_status == "red")
    if expected_status != "green":
        site = payload["sites"][0]
        assert site["score"] == 100
        assert site["alert_count"] == 0
        assert site["care_status"] == expected_status
        assert site["watch_status"] == ("critical" if expected_status == "red" else "warning")
        assert site["top_alert_severity"] == site["watch_status"]
        assert site["top_alert"] == "Care check needs attention."
        assert site["recommended_action"] == "Investigate the corrected care finding."
    else:
        assert payload["sites"] == []
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize(("table", "column"), [("snapshots", "captured_at"), ("care_checks", "checked_at")])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "9999-01-01 00:00:00", None])
def test_site_watchlist_keeps_corrected_care_score_out_of_incomplete_evidence(
    tmp_path, table, column, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 40")
        if timestamp is None:
            con.execute(f"delete from {table}")
        else:
            con.execute(f"update {table} set {column} = ?", (timestamp,))

    payload = client.get("/api/site-watchlist").json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["watchlist_count"] == payload["critical_watch_count"] == 0
    assert payload["sites"] == []


def test_site_watchlist_prioritizes_corrected_care_score_and_preserves_account_scope(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, account in (
        ("Corrected Critical", "https://corrected-critical.example", "Corrected Client"),
        ("Fleet Warning", "https://fleet-warning.example", "Other Client"),
    ):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, client=account, wp_updates="1"),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = 40, status = 'green', actions_json = ? "
            "where site_id = (select id from sites where url = ?)",
            ('["Investigate care before updates."]', "https://corrected-critical.example"),
        )

    payload = client.get("/api/site-watchlist").json()
    assert payload["status"] == "red"
    assert payload["watchlist_count"] == 2
    assert payload["critical_watch_count"] == 1
    assert [site["name"] for site in payload["sites"]] == ["Corrected Critical", "Fleet Warning"]
    critical = payload["sites"][0]
    assert critical["alert_count"] == 1
    assert critical["top_alert_severity"] == "critical"
    assert critical["recommended_action"] == "Investigate care before updates."
    for account, expected in (("Corrected Client", "red"), ("Other Client", "yellow")):
        scoped = client.get("/api/site-watchlist", params={"client": account}).json()
        assert scoped["status"] == expected
        assert scoped["watchlist_count"] == scoped["current_evidence_count"] == 1
        assert scoped["sites"][0]["client"] == account


def test_site_watchlist_prioritizes_red_care_over_fleet_warning(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Mixed Risk", url="https://mixed-risk.example", wp_updates="1",
        ),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set status = 'red', actions_json = ?",
            ('["Investigate the care finding first."]',),
        )

    payload = client.get("/api/site-watchlist").json()
    assert payload["status"] == "red"
    assert payload["critical_watch_count"] == 1
    assert payload["sites"][0]["alert_count"] == 1
    assert payload["sites"][0]["watch_status"] == "critical"
    assert payload["sites"][0]["top_alert_severity"] == "critical"
    assert payload["sites"][0]["recommended_action"] == "Investigate the care finding first."


def test_api_client_workload_groups_open_actions_by_account(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Commerce",
            url="https://critical-commerce.example",
            client="Client Commerce",
            uptime_ok="false",
            ssl_days="4",
            wp_updates="6",
            backup_age_hours="96",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Commerce Warning",
            url="https://commerce-warning.example",
            client="Client Commerce",
            wp_updates="2",
            response_ms="900",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unassigned Warning",
            url="https://unassigned-warning.example",
            client="",
            wp_updates="1",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/client-workload")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["client_count"] == 2
    assert payload["open_action_count"] >= 4
    assert payload["critical_action_count"] >= 1
    assert [row["client"] for row in payload["clients"]] == ["Client Commerce", "Unassigned"]
    commerce = payload["clients"][0]
    assert commerce["site_count"] == 2
    assert commerce["open_action_count"] >= 4
    assert commerce["critical_action_count"] >= 1
    assert commerce["warning_action_count"] >= 1
    assert commerce["lowest_score"] < 70
    assert commerce["top_site"] == "Critical Commerce"
    assert commerce["top_recommended_action"] == "Confirm site availability, hosting status, and recent deploys."
    assert commerce["latest_snapshot_at"]


def test_api_client_workload_counts_distinct_urls_with_the_same_display_name(tmp_path):
    client = make_test_client(tmp_path)
    for url in ("https://north.example", "https://south.example"):
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="Shared Display Name",
                url=url,
                client="Shared Client",
                wp_updates="2",
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303

    payload = client.get("/api/client-workload").json()
    assert payload["client_count"] == 1
    assert payload["open_action_count"] == 2
    assert payload["clients"][0]["site_count"] == 2
    assert payload["clients"][0]["open_action_count"] == 2


def test_client_workload_latest_snapshot_compares_offset_aware_instants(tmp_path):
    client = make_test_client(tmp_path)
    older_url = "https://older-workload.example"
    newer_url = "https://newer-workload.example"
    for name, url in (("Older", older_url), ("Newer", newer_url)):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, client="Offset Client", wp_updates="2"),
            follow_redirects=False,
        ).status_code == 303

    now = datetime.now(timezone.utc)
    older = (now - timedelta(hours=2)).astimezone(
        timezone(timedelta(hours=5))
    ).isoformat(timespec="seconds")
    newer = (now - timedelta(minutes=30)).astimezone(
        timezone(timedelta(hours=-4))
    ).isoformat(timespec="seconds")
    assert older > newer  # Lexical order is the reverse of chronological order.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        for url, captured_at in ((older_url, older), (newer_url, newer)):
            con.execute(
                "update snapshots set captured_at = ? where site_id = "
                "(select id from sites where url = ?)",
                (captured_at, url),
            )

    payload = client.get("/api/client-workload").json()
    assert payload["client_count"] == 1
    assert payload["clients"][0]["latest_snapshot_at"] == newer


def test_api_client_workload_surfaces_paired_monitoring_gaps(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current Workload Evidence",
            url="https://current-workload-evidence.example",
            client="Current Workload Client",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Workload Evidence",
            url="https://stale-care-workload-evidence.example",
            client="Gap Workload Client",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Workload Evidence",
            "url": "https://missing-workload-evidence.example",
            "client": "Gap Workload Client",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set checked_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-care-workload-evidence.example"),
        )

    response = client.get("/api/client-workload")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["tracked_client_count"] == 2
    assert payload["client_count"] == 0
    assert payload["open_action_count"] == 0
    assert payload["monitoring_gap_client_count"] == 1
    assert payload["monitoring_gap_count"] == 2
    assert payload["snapshot_gap_count"] == 1
    assert payload["care_check_gap_count"] == 2
    assert payload["clients"] == []

    assert len(payload["monitoring_clients"]) == 1
    gap_client = payload["monitoring_clients"][0]
    assert gap_client["client"] == "Gap Workload Client"
    assert gap_client["monitoring_gap_count"] == 2
    assert gap_client["snapshot_gap_count"] == 1
    assert gap_client["care_check_gap_count"] == 2
    assert [site["name"] for site in gap_client["sites"]] == [
        "Missing Workload Evidence",
        "Stale Care Workload Evidence",
    ]
    assert gap_client["sites"][0]["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert gap_client["sites"][1]["recommended_action"] == (
        "Capture a fresh care check before relying on site health."
    )


def test_api_incidents_returns_only_critical_alerts(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Client Site",
            url="https://critical-client.example",
            client="Client Critical",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="5",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Only Site",
            url="https://warning-only.example",
            client="Client Warning",
            wp_updates="1",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/incidents")

    assert response.status_code == 200
    payload = response.json()
    assert payload["incident_count"] >= 1
    assert payload["affected_site_count"] == 1
    assert payload["affected_client_count"] == 1
    assert all(incident["severity"] == "critical" for incident in payload["incidents"])
    assert {incident["site"] for incident in payload["incidents"]} == {"Critical Client Site"}
    assert payload["status"] == "red"
    assert payload["monitoring_gap_count"] == 0
    assert payload["incidents"][0]["client"] == "Client Critical"
    assert payload["incidents"][0]["recommended_action"]


def test_api_incidents_filters_current_incidents_and_coverage_by_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Critical Incident",
            url="https://alpha-incident-filter.example",
            client="Client Alpha",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Critical Incident",
            url="https://beta-incident-filter.example",
            client="Client Beta",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Incident Gap",
            "url": "https://unassigned-incident-gap.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/incidents",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "red"
    assert payload["tracked_site_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["incident_count"] == 1
    assert payload["affected_site_count"] == 1
    assert payload["affected_client_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["paired_coverage_percent"] == 100
    assert {incident["site"] for incident in payload["incidents"]} == {
        "Alpha Critical Incident"
    }
    assert payload["monitoring_sites"] == []

    unassigned = client.get(
        "/api/incidents",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["tracked_site_count"] == 1
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["incident_count"] == 0
    assert unassigned["affected_site_count"] == 0
    assert unassigned["affected_client_count"] == 0
    assert unassigned["monitoring_gap_count"] == 1
    assert unassigned["snapshot_gap_count"] == 1
    assert unassigned["care_check_gap_count"] == 1
    assert unassigned["paired_coverage_percent"] == 0
    assert unassigned["incidents"] == []
    assert [site["name"] for site in unassigned["monitoring_sites"]] == [
        "Unassigned Incident Gap"
    ]


def test_api_incidents_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Incident Site",
            url="https://known-incident-filter.example",
            client="Known Client",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/incidents",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
    }


def test_api_incidents_surfaces_paired_monitoring_gaps_without_escalating_stale_alerts(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Incident Site",
            url="https://expired-incident.example",
            client="Client Expired Incident",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Care Incident Site",
            url="https://expired-care-incident.example",
            client="Client Expired Care",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Incident Evidence",
            "url": "https://missing-incident-evidence.example",
            "client": "Client Missing Incident",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://expired-incident.example"),
        )
        con.execute(
            "update care_checks set checked_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://expired-care-incident.example"),
        )

    response = client.get("/api/incidents")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["tracked_site_count"] == 3
    assert payload["current_evidence_count"] == 0
    assert payload["incident_count"] == 0
    assert payload["affected_site_count"] == 0
    assert payload["affected_client_count"] == 0
    assert payload["monitoring_gap_count"] == 3
    assert payload["snapshot_gap_count"] == 2
    assert payload["care_check_gap_count"] == 2
    assert payload["paired_coverage_percent"] == 0
    assert payload["incidents"] == []
    assert [site["name"] for site in payload["monitoring_sites"]] == [
        "Expired Care Incident Site",
        "Expired Incident Site",
        "Missing Incident Evidence",
    ]
    sites = {site["name"]: site for site in payload["monitoring_sites"]}
    assert sites["Expired Incident Site"]["snapshot_freshness"] == "stale"
    assert sites["Expired Incident Site"]["care_check_freshness"] == "current"
    assert sites["Expired Care Incident Site"]["snapshot_freshness"] == "current"
    assert sites["Expired Care Incident Site"]["care_check_freshness"] == "stale"
    assert sites["Missing Incident Evidence"]["snapshot_freshness"] == "missing"
    assert sites["Missing Incident Evidence"]["care_check_freshness"] == "missing"


def test_api_availability_fails_closed_for_missing_and_stale_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Down Store",
            url="https://down-store.example",
            client="Client Commerce",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Healthy Store",
            url="https://healthy-store.example",
            client="Client Commerce",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Store",
            url="https://stale-store.example",
            client="Client Legacy",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Store",
            "url": "https://missing-store.example",
            "client": "Client New",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-store.example"),
        )

    response = client.get("/api/availability")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "red"
    assert payload["site_count"] == 4
    assert payload["current_evidence_count"] == 2
    assert payload["available_count"] == 1
    assert payload["down_count"] == 1
    assert payload["unknown_count"] == 2
    assert payload["availability_evidence_percent"] == 50
    assert [site["name"] for site in payload["sites"]] == [
        "Down Store",
        "Missing Store",
        "Stale Store",
        "Healthy Store",
    ]

    down, missing, stale, healthy = payload["sites"]
    assert down["availability_status"] == "down"
    assert down["snapshot_freshness"] == "current"
    assert down["reachable"] is False
    assert down["last_observed_reachable"] is False
    assert down["recommended_action"] == "Confirm site availability, hosting status, DNS, and recent deploys."
    assert missing["availability_status"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["reachable"] is None
    assert missing["last_observed_reachable"] is None
    assert missing["latest_snapshot_at"] is None
    assert missing["current_http_status"] is None
    assert missing["last_observed_http_status"] is None
    assert stale["availability_status"] == "unknown"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["reachable"] is None
    assert stale["last_observed_reachable"] is True
    assert stale["current_http_status"] is None
    assert stale["last_observed_http_status"] == 200
    assert stale["snapshot_age_hours"] > 168
    assert healthy["availability_status"] == "available"
    assert healthy["snapshot_freshness"] == "current"
    assert healthy["reachable"] is True
    assert healthy["current_http_status"] == healthy["last_observed_http_status"] == 200


def test_api_availability_filters_sites_and_evidence_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Availability",
            url="https://alpha-availability-filter.example",
            client="Client Alpha",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Availability",
            url="https://beta-availability-filter.example",
            client="Client Beta",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Availability Gap",
            "url": "https://unassigned-availability-gap.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/availability",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "red"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["available_count"] == 0
    assert payload["down_count"] == 1
    assert payload["unknown_count"] == 0
    assert payload["availability_evidence_percent"] == 100
    assert [site["name"] for site in payload["sites"]] == [
        "Alpha Availability"
    ]

    unassigned = client.get(
        "/api/availability",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["site_count"] == 1
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["available_count"] == 0
    assert unassigned["down_count"] == 0
    assert unassigned["unknown_count"] == 1
    assert unassigned["availability_evidence_percent"] == 0
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Availability Gap"
    ]


def test_api_availability_orders_same_named_sites_by_url_regardless_of_store_order(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)
    for url in ("https://a-availability.example", "https://z-availability.example"):
        response = client.post(
            "/sites",
            data={"name": "Same Name", "url": url, "client": "Same Client"},
            follow_redirects=False,
        )
        assert response.status_code == 303

    import wp_fleet_ops.main as main

    original_list_sites = main.store.list_sites
    monkeypatch.setattr(main.store, "list_sites", lambda: list(reversed(original_list_sites())))
    response = client.get("/api/availability", params={"client": "Same Client"})

    assert response.status_code == 200
    assert response.json()["unknown_count"] == 2
    assert [site["url"] for site in response.json()["sites"]] == [
        "https://a-availability.example",
        "https://z-availability.example",
    ]


def test_api_availability_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Availability Site",
            url="https://known-availability-filter.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/availability",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_availability_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Availability",
            url="https://unpaired-availability.example",
            client="Client Availability Gap",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/availability")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["available_count"] == 0
    assert payload["down_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["availability_evidence_percent"] == 0

    site = payload["sites"][0]
    assert site["availability_status"] == "unknown"
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["care_check_age_hours"] > 168
    assert site["evidence_status"] == "incomplete"
    assert site["reachable"] is None
    assert site["last_observed_reachable"] is False
    assert site["current_http_status"] is None
    assert site["last_observed_http_status"] == 0
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on availability status."
    )


@pytest.mark.parametrize("http_status", [0, 503, 204])
def test_api_availability_does_not_call_failed_paired_homepage_available(tmp_path, http_status):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Conflicting Evidence", url="https://conflict.example"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    # Imported observations may disagree even though normal combined captures
    # derive both statuses from the same check. The endpoint must fail closed.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = ?", (http_status,))

    payload = client.get("/api/availability").json()
    assert payload["status"] == "red"
    assert payload["current_evidence_count"] == 1
    assert payload["available_count"] == 0
    assert payload["down_count"] == 1
    site = payload["sites"][0]
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "current"
    assert site["last_observed_reachable"] is True
    assert site["reachable"] is False
    assert site["current_http_status"] == http_status
    assert site["last_observed_http_status"] == http_status
    assert site["availability_status"] == "down"
    assert "Confirm site availability" in site["recommended_action"]


def test_api_backups_empty_inventory_is_unverified(tmp_path):
    client = make_test_client(tmp_path)

    payload = client.get("/api/backups").json()
    assert payload["site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["fresh_count"] == 0
    assert payload["status"] == "yellow"
    assert payload["backup_evidence_percent"] == 0
    assert payload["sites"] == []


def test_api_backups_highlights_stale_backup_queue(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Backup",
            url="https://critical-backup.example",
            client="Client Backup",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Backup",
            url="https://warning-backup.example",
            client="Client Backup",
            backup_age_hours="48",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Fresh Backup", url="https://fresh-backup.example", backup_age_hours="12"),
        follow_redirects=False,
    )

    response = client.get("/api/backups")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 3
    assert payload["fresh_count"] == 1
    assert payload["stale_count"] == 2
    assert payload["oldest_backup_age_hours"] == 120
    assert [site["name"] for site in payload["sites"]] == ["Critical Backup", "Warning Backup", "Fresh Backup"]
    assert payload["sites"][0]["backup_status"] == "critical"
    assert payload["sites"][0]["recommended_action"] == "Run and verify an immediate backup."
    assert payload["sites"][1]["backup_status"] == "warning"
    assert payload["sites"][2]["backup_status"] == "fresh"


@pytest.mark.parametrize(
    ("fleet_age", "care_age", "expected_status"),
    [
        (12, 96, "critical"),
        (96, 12, "critical"),
        (12, 73, "critical"),
        (12, 72, "warning"),
        (12, 37, "warning"),
        (12, 36, "fresh"),
        (0, 0, "fresh"),
    ],
)
def test_api_backups_reconciles_current_paired_backup_ages(
    tmp_path, fleet_age, care_age, expected_status,
):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours=str(fleet_age)),
        follow_redirects=False,
    )
    assert response.status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = ?", (care_age,))

    response = client.get("/api/backups")
    assert response.status_code == 200
    payload = response.json()
    site = payload["sites"][0]
    assert site["evidence_status"] == "current"
    assert site["backup_age_hours"] == max(fleet_age, care_age)
    assert site["backup_status"] == expected_status
    assert site["last_observed_backup_age_hours"] == fleet_age
    assert site["last_observed_care_backup_age_hours"] == care_age
    assert payload["oldest_backup_age_hours"] == max(fleet_age, care_age)
    for status in ("critical", "warning", "fresh"):
        assert payload[f"{status}_count"] == int(status == expected_status)
    assert payload["status"] == {
        "critical": "red", "warning": "yellow", "fresh": "green",
    }[expected_status]
    assert site["recommended_action"] == {
        "critical": "Run and verify an immediate backup.",
        "warning": "Confirm the next scheduled backup completes successfully.",
        "fresh": "Continue normal backup monitoring.",
    }[expected_status]


def test_api_backups_orders_by_older_current_paired_backup(tmp_path):
    client = make_test_client(tmp_path)
    for name, fleet_age, care_age in (
        ("Fleet Older", 120, 12),
        ("Care Older", 12, 168),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name, url=url, backup_age_hours=str(fleet_age),
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set backup_age_hours = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_age, url),
            )

    payload = client.get("/api/backups").json()
    assert [site["name"] for site in payload["sites"]] == ["Care Older", "Fleet Older"]
    assert [site["backup_age_hours"] for site in payload["sites"]] == [168, 120]
    assert payload["critical_count"] == 2
    assert payload["oldest_backup_age_hours"] == 168


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_backups_keeps_conflicting_incomplete_evidence_unknown(
    tmp_path, source, freshness,
):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours="12"),
        follow_redirects=False,
    )
    assert response.status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = 120")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/backups").json()
    site = payload["sites"][0]
    assert site["evidence_status"] == "incomplete"
    assert site["backup_status"] == "unknown"
    assert site["backup_age_hours"] is None
    assert site["last_observed_backup_age_hours"] == (
        None if source == "snapshots" and freshness == "missing" else 12
    )
    assert site["last_observed_care_backup_age_hours"] == (
        None if source == "care_checks" and freshness == "missing" else 120
    )
    assert payload["critical_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["fresh_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["oldest_backup_age_hours"] == 0
    assert payload["status"] == "yellow"


def test_api_backups_filters_sites_and_evidence_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Backup",
            url="https://alpha-backup-filter.example",
            client="Client Alpha",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Backup",
            url="https://beta-backup-filter.example",
            client="Client Beta",
            backup_age_hours="12",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Backup Gap",
            "url": "https://unassigned-backup-gap.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/backups",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "red"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["fresh_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["critical_count"] == 1
    assert payload["stale_count"] == 1
    assert payload["unknown_count"] == 0
    assert payload["backup_evidence_percent"] == 100
    assert payload["oldest_backup_age_hours"] == 120
    assert [site["name"] for site in payload["sites"]] == ["Alpha Backup"]

    unassigned = client.get(
        "/api/backups",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["site_count"] == 1
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["fresh_count"] == 0
    assert unassigned["warning_count"] == 0
    assert unassigned["critical_count"] == 0
    assert unassigned["stale_count"] == 0
    assert unassigned["unknown_count"] == 1
    assert unassigned["backup_evidence_percent"] == 0
    assert unassigned["oldest_backup_age_hours"] == 0
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Backup Gap"
    ]


def test_api_backups_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Backup Site",
            url="https://known-backup-filter.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/backups",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_backups_fails_closed_for_incomplete_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    for name, url in (
        ("Current Backup", "https://current-backup.example"),
        ("Stale Backup", "https://stale-evidence-backup.example"),
        ("Invalid Backup", "https://invalid-evidence-backup.example"),
        ("Future Backup", "https://future-evidence-backup.example"),
    ):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, backup_age_hours="12"),
            follow_redirects=False,
        )
    client.post(
        "/sites",
        data={
            "name": "Missing Backup",
            "url": "https://missing-evidence-backup.example",
            "client": "Client New",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-evidence-backup.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("not-a-timestamp", "https://invalid-evidence-backup.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ((datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "https://future-evidence-backup.example"),
        )

    response = client.get("/api/backups")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 5
    assert payload["current_evidence_count"] == 1
    assert payload["fresh_count"] == 1
    assert payload["warning_count"] == 0
    assert payload["critical_count"] == 0
    assert payload["stale_count"] == 0
    assert payload["unknown_count"] == 4
    assert payload["backup_evidence_percent"] == 20
    assert payload["oldest_backup_age_hours"] == 12
    assert [site["name"] for site in payload["sites"]] == [
        "Missing Backup",
        "Invalid Backup",
        "Future Backup",
        "Stale Backup",
        "Current Backup",
    ]

    missing, invalid, future, stale, current = payload["sites"]
    assert missing["backup_status"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["backup_age_hours"] is None
    assert missing["last_observed_backup_age_hours"] is None
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert invalid["snapshot_freshness"] == "invalid"
    assert future["snapshot_freshness"] == "clock_skew"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["backup_status"] == "unknown"
    assert stale["backup_age_hours"] is None
    assert stale["last_observed_backup_age_hours"] == 12
    assert stale["snapshot_age_hours"] > 168
    assert stale["recommended_action"] == "Capture a fresh fleet snapshot before relying on backup status."
    assert current["backup_status"] == "fresh"
    assert current["snapshot_freshness"] == "current"
    assert current["backup_age_hours"] == 12
    assert current["last_observed_backup_age_hours"] == 12


def test_api_backups_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Backup",
            url="https://unpaired-backup.example",
            client="Client Backup Gap",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/backups")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["fresh_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["critical_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["oldest_backup_age_hours"] == 0
    assert payload["backup_evidence_percent"] == 0

    site = payload["sites"][0]
    assert site["backup_status"] == "unknown"
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["care_check_age_hours"] > 168
    assert site["evidence_status"] == "incomplete"
    assert site["backup_age_hours"] is None
    assert site["last_observed_backup_age_hours"] == 120
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on backup status."
    )


def test_api_actions_surfaces_aging_backup_warning(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Backup Watch",
            url="https://backup-watch.example",
            client="Client Backup",
            backup_age_hours="48",
        ),
        follow_redirects=False,
    )

    payload = client.get("/api/actions").json()

    assert payload["action_count"] == 1
    assert payload["actions"][0]["site"] == "Backup Watch"
    assert payload["actions"][0]["severity"] == "warning"
    assert payload["actions"][0]["message"] == "Latest backup is 48 hours old."
    assert payload["actions"][0]["recommended_action"] == (
        "Run and verify a fresh backup, then confirm backup scheduling."
    )


@pytest.mark.parametrize(
    ("fleet_age", "care_age", "expected_status"),
    [
        (12, 96, "critical"),
        (96, 12, "critical"),
        (12, 73, "critical"),
        (12, 72, "warning"),
        (12, 37, "warning"),
        (12, 36, "fresh"),
        (0, 0, "fresh"),
    ],
)
def test_api_backup_remediation_reconciles_current_paired_backup_ages(
    tmp_path, fleet_age, care_age, expected_status,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours=str(fleet_age)),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = ?", (care_age,))

    response = client.get("/api/backup-remediation")
    assert response.status_code == 200
    payload = response.json()
    account = payload["clients"][0]
    assert payload["status"] == {
        "critical": "red", "warning": "yellow", "fresh": "green",
    }[expected_status]
    assert payload["current_evidence_count"] == 1
    assert payload["critical_site_count"] == int(expected_status == "critical")
    assert payload["stale_site_count"] == int(expected_status != "fresh")
    assert account["backup_status"] == expected_status
    assert account["oldest_backup_age_hours"] == max(fleet_age, care_age)
    for status in ("critical", "warning", "fresh"):
        assert account[f"{status}_site_count"] == int(status == expected_status)
    if expected_status == "fresh":
        assert account["sites"] == []
    else:
        site = account["sites"][0]
        assert site["backup_age_hours"] == max(fleet_age, care_age)
        assert site["last_observed_backup_age_hours"] == fleet_age
        assert site["last_observed_care_backup_age_hours"] == care_age
        assert site["evidence_status"] == "current"
        assert site["recommended_action"] == {
            "critical": "Run and verify an immediate backup.",
            "warning": "Confirm the next scheduled backup completes successfully.",
        }[expected_status]


def test_api_backup_remediation_orders_and_scopes_older_paired_backups(tmp_path):
    client = make_test_client(tmp_path)
    for name, account, fleet_age, care_age in (
        ("Fleet Older", "Recovery", 120, 12),
        ("Care Older", "Recovery", 12, 168),
        ("Other Account", "Other", 12, 240),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name, url=url, client=account, backup_age_hours=str(fleet_age),
            ),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set backup_age_hours = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_age, url),
            )

    all_accounts = client.get("/api/backup-remediation").json()
    assert [row["client"] for row in all_accounts["clients"]] == ["Recovery", "Other"]
    assert all_accounts["critical_site_count"] == 3
    response = client.get("/api/backup-remediation", params={"client": "Recovery"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == payload["critical_site_count"] == 2
    assert payload["client_count"] == 1
    account = payload["clients"][0]
    assert account["oldest_backup_age_hours"] == 168
    assert [site["name"] for site in account["sites"]] == ["Care Older", "Fleet Older"]
    assert [site["backup_age_hours"] for site in account["sites"]] == [168, 120]


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_backup_remediation_keeps_conflicting_incomplete_evidence_unknown(
    tmp_path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours="12"),
        follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = 120")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get("/api/backup-remediation")
    assert response.status_code == 200
    payload = response.json()
    account = payload["clients"][0]
    site = account["sites"][0]
    assert payload["status"] == "yellow"
    assert payload["critical_site_count"] == payload["stale_site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["unknown_count"] == 1
    assert account["backup_status"] == "unknown"
    assert account["oldest_backup_age_hours"] == 0
    assert site["evidence_status"] == "incomplete"
    assert site["backup_status"] == "unknown"
    assert site["backup_age_hours"] is None
    assert site["last_observed_backup_age_hours"] == (
        None if source == "snapshots" and freshness == "missing" else 12
    )
    assert site["last_observed_care_backup_age_hours"] == (
        None if source == "care_checks" and freshness == "missing" else 120
    )


def test_api_backup_remediation_groups_stale_backup_work_by_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Client Backup",
            url="https://critical-client-backup.example",
            client="Client Backup",
            backup_age_hours="144",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Client Backup",
            url="https://warning-client-backup.example",
            client="Client Backup",
            backup_age_hours="48",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Fresh Client Backup",
            url="https://fresh-client-backup.example",
            client="Client Backup",
            backup_age_hours="12",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unassigned Critical Backup",
            url="https://unassigned-critical-backup.example",
            client="",
            backup_age_hours="96",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/backup-remediation")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["client_count"] == 2
    assert payload["site_count"] == 4
    assert payload["stale_site_count"] == 3
    assert payload["critical_site_count"] == 2
    assert [client_row["client"] for client_row in payload["clients"]] == ["Client Backup", "Unassigned"]
    primary = payload["clients"][0]
    assert primary["site_count"] == 3
    assert primary["stale_site_count"] == 2
    assert primary["critical_site_count"] == 1
    assert primary["oldest_backup_age_hours"] == 144
    assert primary["backup_status"] == "critical"
    assert primary["recommended_action"] == "Run immediate backups for critical sites, then verify schedules for warning sites."
    assert [site["name"] for site in primary["sites"]] == ["Critical Client Backup", "Warning Client Backup"]
    assert payload["clients"][1]["client"] == "Unassigned"
    assert payload["clients"][1]["backup_status"] == "critical"


def test_api_backup_remediation_filters_work_and_coverage_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Critical Backup",
            url="https://alpha-remediation-filter.example",
            client="Client Alpha",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Fresh Backup",
            url="https://beta-remediation-filter.example",
            client="Client Beta",
            backup_age_hours="12",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Remediation Gap",
            "url": "https://unassigned-remediation-gap.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/backup-remediation",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "red"
    assert payload["client_count"] == 1
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["backup_evidence_percent"] == 100
    assert payload["stale_site_count"] == 1
    assert payload["critical_site_count"] == 1
    assert [row["client"] for row in payload["clients"]] == ["Client Alpha"]
    assert [site["name"] for site in payload["clients"][0]["sites"]] == [
        "Alpha Critical Backup"
    ]

    unassigned = client.get(
        "/api/backup-remediation",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["client_count"] == 1
    assert unassigned["site_count"] == 1
    assert unassigned["current_snapshot_count"] == 0
    assert unassigned["current_care_check_count"] == 0
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["snapshot_gap_count"] == 1
    assert unassigned["care_check_gap_count"] == 1
    assert unassigned["monitoring_gap_count"] == 1
    assert unassigned["unknown_count"] == 1
    assert unassigned["backup_evidence_percent"] == 0
    assert unassigned["stale_site_count"] == 0
    assert unassigned["critical_site_count"] == 0
    assert [row["client"] for row in unassigned["clients"]] == ["Unassigned"]
    assert [site["name"] for site in unassigned["clients"][0]["sites"]] == [
        "Unassigned Remediation Gap"
    ]


@pytest.mark.parametrize("remove_last_site", [False, True], ids=["new-fleet", "last-site-removed"])
def test_api_backup_remediation_empty_fleet_is_unverified(tmp_path, monkeypatch, remove_last_site):
    client = make_test_client(tmp_path)
    import wp_fleet_ops.main as main

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Backup-remediation reads must not probe monitored sites.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    if remove_last_site:
        url = "https://last-backup-remediation.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(url=url, client="Recovery"),
            follow_redirects=False,
        ).status_code == 303
        populated = client.get("/api/backup-remediation").json()
        assert populated["status"] == "green"
        assert populated["backup_evidence_percent"] == 100
        assert populated["site_count"] == populated["current_evidence_count"] == 1
        assert client.delete("/sites", params={"url": url}).json() == {
            "deleted": True, "url": url,
        }

    before = main.store.health_counts()
    assert before == {"sites": 0, "care_checks": 0, "fleet_snapshots": 0}
    for _ in range(2):
        response = client.get("/api/backup-remediation")
        assert response.status_code == 200
        payload = response.json()
        assert payload["status"] == "yellow", "No tracked sites cannot prove backup health."
        assert payload["backup_evidence_percent"] == 0
        assert payload["client"] is None
        assert payload["clients"] == []
        for field in (
            "client_count", "site_count", "current_snapshot_count", "current_care_check_count",
            "current_evidence_count", "snapshot_gap_count", "care_check_gap_count",
            "monitoring_gap_count", "unknown_count", "stale_site_count", "critical_site_count",
        ):
            assert payload[field] == 0, field

    # Empty-fleet warnings must not turn unknown account filters into successful
    # empty reports or create synthetic sites/observations during repeated reads.
    for account in ("Recovery", "Unassigned"):
        response = client.get("/api/backup-remediation", params={"client": account})
        assert response.status_code == 404
        assert response.json() == {
            "detail": f"No tracked sites found for client '{account}'.", "client": account,
        }
    assert main.store.health_counts() == before


def test_api_backup_remediation_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Remediation Site",
            url="https://known-remediation-filter.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/backup-remediation",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_backup_remediation_fails_closed_for_incomplete_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current Critical Backup",
            url="https://current-remediation-backup.example",
            client="Client Recovery",
            backup_age_hours="96",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Critical Backup",
            url="https://stale-remediation-backup.example",
            client="Client Recovery",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Backup Evidence",
            "url": "https://missing-remediation-backup.example",
            "client": "Client Recovery",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-remediation-backup.example"),
        )

    response = client.get("/api/backup-remediation")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "red"
    assert payload["site_count"] == 3
    assert payload["current_evidence_count"] == 1
    assert payload["unknown_count"] == 2
    assert payload["backup_evidence_percent"] == 33
    assert payload["stale_site_count"] == 1
    assert payload["critical_site_count"] == 1

    account = payload["clients"][0]
    assert account["client"] == "Client Recovery"
    assert account["site_count"] == 3
    assert account["current_evidence_count"] == 1
    assert account["unknown_site_count"] == 2
    assert account["backup_evidence_percent"] == 33
    assert account["backup_status"] == "critical"
    assert [site["name"] for site in account["sites"]] == [
        "Current Critical Backup",
        "Missing Backup Evidence",
        "Stale Critical Backup",
    ]

    current, missing, stale = account["sites"]
    assert current["backup_status"] == "critical"
    assert current["snapshot_freshness"] == "current"
    assert current["backup_age_hours"] == 96
    assert current["last_observed_backup_age_hours"] == 96
    assert missing["backup_status"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["backup_age_hours"] is None
    assert missing["last_observed_backup_age_hours"] is None
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert stale["backup_status"] == "unknown"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["backup_age_hours"] is None
    assert stale["last_observed_backup_age_hours"] == 120
    assert stale["snapshot_age_hours"] > 168
    assert stale["recommended_action"] == (
        "Capture a fresh fleet snapshot before relying on backup status."
    )


def test_api_backup_remediation_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Critical Backup",
            url="https://unpaired-remediation-backup.example",
            client="Client Recovery Gap",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/backup-remediation")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["unknown_count"] == 1
    assert payload["backup_evidence_percent"] == 0
    assert payload["stale_site_count"] == 0
    assert payload["critical_site_count"] == 0

    account = payload["clients"][0]
    assert account["client"] == "Client Recovery Gap"
    assert account["site_count"] == 1
    assert account["current_snapshot_count"] == 1
    assert account["current_care_check_count"] == 0
    assert account["current_evidence_count"] == 0
    assert account["snapshot_gap_count"] == 0
    assert account["care_check_gap_count"] == 1
    assert account["monitoring_gap_count"] == 1
    assert account["unknown_site_count"] == 1
    assert account["backup_status"] == "unknown"
    assert account["oldest_backup_age_hours"] == 0
    assert account["backup_evidence_percent"] == 0

    site = account["sites"][0]
    assert site["backup_status"] == "unknown"
    assert site["backup_age_hours"] is None
    assert site["last_observed_backup_age_hours"] == 120
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["evidence_status"] == "incomplete"
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on backup status."
    )


@pytest.mark.parametrize("remove_last_site", [False, True])
def test_api_restore_drill_queue_empty_inventory_is_unverified(tmp_path, remove_last_site):
    client = make_test_client(tmp_path)
    if remove_last_site:
        url = "https://last-restore.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(url=url, backup_age_hours="12"),
            follow_redirects=False,
        ).status_code == 303
        populated = client.get("/api/restore-drill-queue").json()
        assert populated["status"] == "green"
        assert populated["site_count"] == populated["routine_count"] == 1
        assert populated["current_evidence_count"] == 1
        assert populated["restore_evidence_percent"] == 100
        assert client.delete("/sites", params={"url": url}).status_code == 200

    response = client.get("/api/restore-drill-queue")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["client"] is None
    assert payload["restore_evidence_percent"] == 0
    assert payload["sites"] == []
    for field in (
        "site_count", "current_snapshot_count", "current_care_check_count",
        "current_evidence_count", "snapshot_gap_count", "care_check_gap_count",
        "monitoring_gap_count", "unknown_count", "urgent_count", "high_count",
        "watch_count", "routine_count",
    ):
        assert payload[field] == 0, field


@pytest.mark.parametrize(
    ("fleet_age", "care_age", "expected_priority"),
    [
        (12, 240, "urgent"),
        (240, 12, "urgent"),
        (12, 169, "urgent"),
        (12, 168, "high"),
        (12, 73, "high"),
        (12, 72, "watch"),
        (12, 25, "watch"),
        (12, 24, "routine"),
        (0, 0, "routine"),
    ],
)
def test_api_restore_drill_queue_reconciles_current_paired_backup_ages(
    tmp_path, fleet_age, care_age, expected_priority,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours=str(fleet_age)),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = ?", (care_age,))

    response = client.get("/api/restore-drill-queue")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == {
        "urgent": "red", "high": "yellow", "watch": "yellow", "routine": "green",
    }[expected_priority]
    assert payload["current_evidence_count"] == 1
    assert payload["unknown_count"] == 0
    assert payload["restore_evidence_percent"] == 100
    for priority in ("urgent", "high", "watch", "routine"):
        assert payload[f"{priority}_count"] == int(priority == expected_priority)
    site = payload["sites"][0]
    assert site["backup_age_hours"] == max(fleet_age, care_age)
    assert site["restore_drill_priority"] == expected_priority
    assert site["last_observed_backup_age_hours"] == fleet_age
    assert site["last_observed_care_backup_age_hours"] == care_age
    assert site["evidence_status"] == "current"
    assert site["recommended_action"] == {
        "urgent": "Run an immediate restore drill and verify a recent usable backup exists.",
        "high": "Schedule a restore drill after creating and validating a fresh backup.",
        "watch": "Confirm the next scheduled backup and include the site in the next drill rotation.",
        "routine": "Keep the site in the normal quarterly restore-drill rotation.",
    }[expected_priority]


def test_api_restore_drill_queue_orders_and_scopes_older_paired_backups(tmp_path):
    client = make_test_client(tmp_path)
    for name, account, fleet_age, care_age in (
        ("Fleet Older", "Recovery", 120, 12),
        ("Care Older", "Recovery", 12, 144),
        ("Other Account", "Other", 12, 240),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name, url=url, client=account, backup_age_hours=str(fleet_age),
            ),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set backup_age_hours = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_age, url),
            )

    all_accounts = client.get("/api/restore-drill-queue").json()
    assert all_accounts["urgent_count"] == 1
    assert all_accounts["high_count"] == 2
    assert [site["name"] for site in all_accounts["sites"]] == [
        "Other Account", "Care Older", "Fleet Older",
    ]
    response = client.get("/api/restore-drill-queue", params={"client": " Recovery "})
    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Recovery"
    assert payload["site_count"] == payload["high_count"] == 2
    assert payload["urgent_count"] == 0
    assert [site["name"] for site in payload["sites"]] == ["Care Older", "Fleet Older"]
    assert [site["backup_age_hours"] for site in payload["sites"]] == [144, 120]


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_restore_drill_queue_keeps_conflicting_incomplete_evidence_unknown(
    tmp_path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours="12"),
        follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = 240")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get("/api/restore-drill-queue")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["unknown_count"] == payload["monitoring_gap_count"] == 1
    assert payload["restore_evidence_percent"] == 0
    for priority in ("urgent", "high", "watch", "routine"):
        assert payload[f"{priority}_count"] == 0
    site = payload["sites"][0]
    assert site["evidence_status"] == "incomplete"
    assert site["restore_drill_priority"] == "unknown"
    assert site["backup_age_hours"] is None
    assert site["last_observed_backup_age_hours"] == (
        None if source == "snapshots" and freshness == "missing" else 12
    )
    assert site["last_observed_care_backup_age_hours"] == (
        None if source == "care_checks" and freshness == "missing" else 240
    )


def test_api_restore_drill_queue_prioritizes_backup_recovery_risk(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Overdue Restore Drill",
            url="https://overdue-restore.example",
            client="Client DR",
            backup_age_hours="240",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="High Restore Drill",
            url="https://high-restore.example",
            client="Client DR",
            backup_age_hours="96",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Watch Restore Drill",
            url="https://watch-restore.example",
            backup_age_hours="36",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Routine Restore Drill", url="https://routine-restore.example", backup_age_hours="12"),
        follow_redirects=False,
    )

    response = client.get("/api/restore-drill-queue")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 4
    assert payload["urgent_count"] == 1
    assert payload["high_count"] == 1
    assert payload["watch_count"] == 1
    assert payload["routine_count"] == 1
    assert [site["name"] for site in payload["sites"]] == [
        "Overdue Restore Drill",
        "High Restore Drill",
        "Watch Restore Drill",
        "Routine Restore Drill",
    ]
    assert payload["sites"][0]["restore_drill_priority"] == "urgent"
    assert payload["sites"][0]["recommended_action"] == "Run an immediate restore drill and verify a recent usable backup exists."
    assert payload["sites"][1]["restore_drill_priority"] == "high"
    assert payload["sites"][2]["restore_drill_priority"] == "watch"
    assert payload["sites"][3]["restore_drill_priority"] == "routine"


def test_api_restore_drill_queue_filters_account_risk_and_evidence(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, account, backup_age in (
        ("Alpha High", "https://alpha-high-dr.example", "Client Alpha", "96"),
        ("Beta Urgent", "https://beta-urgent-dr.example", "Client Beta", "240"),
        ("Unassigned Routine", "https://unassigned-dr.example", "", "12"),
    ):
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name, url=url, client=account, backup_age_hours=backup_age,
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
    response = client.post(
        "/sites",
        data={"name": "Alpha Missing", "url": "https://alpha-missing-dr.example", "client": "Client Alpha"},
        follow_redirects=False,
    )
    assert response.status_code == 303

    response = client.get("/api/restore-drill-queue", params={"client": " Client Alpha "})
    assert response.status_code == 200
    alpha = response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["site_count"] == 2
    assert alpha["status"] == "yellow"
    assert alpha["high_count"] == 1
    assert alpha["urgent_count"] == 0
    assert alpha["unknown_count"] == alpha["monitoring_gap_count"] == 1
    assert alpha["current_evidence_count"] == 1
    assert alpha["snapshot_gap_count"] == alpha["care_check_gap_count"] == 1
    assert alpha["restore_evidence_percent"] == 50
    assert {site["name"] for site in alpha["sites"]} == {"Alpha High", "Alpha Missing"}

    unassigned = client.get(
        "/api/restore-drill-queue", params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "green"
    assert unassigned["site_count"] == unassigned["routine_count"] == 1
    assert [site["name"] for site in unassigned["sites"]] == ["Unassigned Routine"]

    unknown = client.get("/api/restore-drill-queue", params={"client": "Unknown Client"})
    assert unknown.status_code == 404
    assert unknown.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_restore_drill_queue_fails_closed_for_incomplete_backup_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current Urgent Restore Drill",
            url="https://current-urgent-restore.example",
            backup_age_hours="180",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Routine Restore Drill",
            url="https://stale-routine-restore.example",
            backup_age_hours="12",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Restore Evidence",
            "url": "https://missing-restore-evidence.example",
            "client": "Client New",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-routine-restore.example"),
        )

    response = client.get("/api/restore-drill-queue")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "red"
    assert payload["site_count"] == 3
    assert payload["current_evidence_count"] == 1
    assert payload["unknown_count"] == 2
    assert payload["urgent_count"] == 1
    assert payload["high_count"] == 0
    assert payload["watch_count"] == 0
    assert payload["routine_count"] == 0
    assert payload["restore_evidence_percent"] == 33
    assert [site["name"] for site in payload["sites"]] == [
        "Missing Restore Evidence",
        "Stale Routine Restore Drill",
        "Current Urgent Restore Drill",
    ]

    missing, stale, current = payload["sites"]
    assert missing["restore_drill_priority"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["backup_age_hours"] is None
    assert missing["last_observed_backup_age_hours"] is None
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert stale["restore_drill_priority"] == "unknown"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["backup_age_hours"] is None
    assert stale["last_observed_backup_age_hours"] == 12
    assert stale["snapshot_age_hours"] > 168
    assert stale["recommended_action"] == (
        "Capture a fresh fleet snapshot before scheduling a restore drill."
    )
    assert current["restore_drill_priority"] == "urgent"
    assert current["snapshot_freshness"] == "current"
    assert current["backup_age_hours"] == 180
    assert current["last_observed_backup_age_hours"] == 180


def test_api_restore_drill_queue_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Restore Drill",
            url="https://unpaired-restore-drill.example",
            client="Client Restore Gap",
            backup_age_hours="240",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/restore-drill-queue")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["unknown_count"] == 1
    assert payload["urgent_count"] == 0
    assert payload["high_count"] == 0
    assert payload["watch_count"] == 0
    assert payload["routine_count"] == 0
    assert payload["restore_evidence_percent"] == 0

    site = payload["sites"][0]
    assert site["restore_drill_priority"] == "unknown"
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["care_check_age_hours"] > 168
    assert site["evidence_status"] == "incomplete"
    assert site["backup_age_hours"] is None
    assert site["last_observed_backup_age_hours"] == 240
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on backup restore readiness."
    )


def test_api_security_does_not_claim_coverage_for_empty_inventory(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/security")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["security_evidence_percent"] == 0
    assert payload["covered_count"] == 0
    assert payload["sites"] == []


def test_api_security_highlights_header_coverage_gaps(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Missing Headers",
            url="https://missing-headers.example",
            client="Client Security",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Partial Headers",
            url="https://partial-headers.example",
            client="Client Security",
            security_header_count="2",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Covered Headers",
            url="https://covered-headers.example",
            security_header_count="3",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/security")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 3
    assert payload["covered_count"] == 1
    assert payload["gap_count"] == 2
    assert payload["average_security_header_count"] == 1.7
    assert [site["name"] for site in payload["sites"]] == ["Missing Headers", "Partial Headers", "Covered Headers"]
    assert payload["sites"][0]["security_status"] == "critical"
    assert payload["sites"][0]["recommended_action"] == "Add HSTS and clickjacking protection headers."
    assert payload["sites"][1]["security_status"] == "warning"
    assert payload["sites"][2]["security_status"] == "covered"


def test_api_security_filters_coverage_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Missing Headers",
            url="https://alpha-security-filter.example",
            client="Client Alpha",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Covered Headers",
            url="https://beta-security-filter.example",
            client="Client Beta",
            security_header_count="3",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Security Gap",
            "url": "https://unassigned-security-filter.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/security",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "red"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["covered_count"] == 0
    assert payload["critical_count"] == 1
    assert payload["unknown_count"] == 0
    assert payload["security_evidence_percent"] == 100
    assert payload["average_security_header_count"] == 0
    assert [site["name"] for site in payload["sites"]] == [
        "Alpha Missing Headers"
    ]

    unassigned = client.get(
        "/api/security",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["site_count"] == 1
    assert unassigned["current_snapshot_count"] == 0
    assert unassigned["current_care_check_count"] == 0
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["snapshot_gap_count"] == 1
    assert unassigned["care_check_gap_count"] == 1
    assert unassigned["monitoring_gap_count"] == 1
    assert unassigned["covered_count"] == 0
    assert unassigned["critical_count"] == 0
    assert unassigned["unknown_count"] == 1
    assert unassigned["security_evidence_percent"] == 0
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Security Gap"
    ]


def test_api_security_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Security Site",
            url="https://known-security-filter.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/security",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_plain_http_security_cannot_be_reported_as_covered(tmp_path):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Plain HTTP Headers",
            url="http://plain-http-headers.example",
            security_header_count="3",
        ),
        follow_redirects=False,
    )
    assert response.status_code == 303

    security = client.get("/api/security").json()
    assert security["status"] == "yellow"
    assert security["covered_count"] == 0
    assert security["warning_count"] == 1
    assert security["sites"][0]["security_header_count"] == 3
    assert security["sites"][0]["security_status"] == "warning"
    assert security["sites"][0]["recommended_action"] == (
        "Serve the site over HTTPS before relying on HSTS coverage."
    )

    scorecard = client.get("/api/site-scorecards").json()["sites"][0]
    assert scorecard["status"] == "warning"
    assert scorecard["badges"]["security"] == "warning"
    assert scorecard["next_action"] == (
        "Serve the site over HTTPS before relying on HSTS coverage."
    )


def test_api_security_fails_closed_for_incomplete_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    for name, url in (
        ("Current Security", "https://current-security.example"),
        ("Stale Security", "https://stale-security.example"),
        ("Invalid Security", "https://invalid-security.example"),
        ("Future Security", "https://future-security.example"),
    ):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, security_header_count="3"),
            follow_redirects=False,
        )
    client.post(
        "/sites",
        data={
            "name": "Missing Security",
            "url": "https://missing-security.example",
            "client": "Client New",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-security.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("not-a-timestamp", "https://invalid-security.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ((datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "https://future-security.example"),
        )

    response = client.get("/api/security")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 5
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 4
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 4
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 4
    assert payload["covered_count"] == 1
    assert payload["warning_count"] == 0
    assert payload["critical_count"] == 0
    assert payload["gap_count"] == 0
    assert payload["unknown_count"] == 4
    assert payload["security_evidence_percent"] == 20
    assert payload["average_security_header_count"] == 3
    assert [site["name"] for site in payload["sites"]] == [
        "Missing Security",
        "Invalid Security",
        "Future Security",
        "Stale Security",
        "Current Security",
    ]

    missing, invalid, future, stale, current = payload["sites"]
    assert missing["security_status"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["security_header_count"] is None
    assert missing["last_observed_security_header_count"] is None
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert invalid["snapshot_freshness"] == "invalid"
    assert future["snapshot_freshness"] == "clock_skew"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["security_status"] == "unknown"
    assert stale["security_header_count"] is None
    assert stale["last_observed_security_header_count"] == 3
    assert stale["snapshot_age_hours"] > 168
    assert stale["recommended_action"] == (
        "Capture a fresh fleet snapshot before relying on security coverage."
    )
    assert current["security_status"] == "covered"
    assert current["snapshot_freshness"] == "current"
    assert current["security_header_count"] == 3
    assert current["last_observed_security_header_count"] == 3


def test_api_security_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Security",
            url="https://unpaired-security.example",
            client="Client Security Gap",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/security")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["covered_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["critical_count"] == 0
    assert payload["gap_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["security_evidence_percent"] == 0
    assert payload["average_security_header_count"] == 0

    site = payload["sites"][0]
    assert site["security_status"] == "unknown"
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["care_check_age_hours"] > 168
    assert site["evidence_status"] == "incomplete"
    assert site["security_header_count"] is None
    assert site["last_observed_security_header_count"] == 0
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on security coverage."
    )


def test_api_performance_does_not_call_an_empty_inventory_fast(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/performance")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["performance_evidence_percent"] == 0
    for field in (
        "site_count", "current_snapshot_count", "current_care_check_count",
        "current_evidence_count", "snapshot_gap_count", "care_check_gap_count",
        "monitoring_gap_count", "slow_count", "warning_count", "fast_count",
        "unknown_count",
    ):
        assert payload[field] == 0
    assert payload["sites"] == []

    # Real, current fast evidence must still produce a fully covered green view.
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    covered = client.get("/api/performance").json()
    assert covered["status"] == "green"
    assert covered["performance_evidence_percent"] == 100
    assert covered["current_evidence_count"] == covered["fast_count"] == 1


def test_api_performance_prioritizes_slowest_sites(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Slow Checkout",
            url="https://slow-checkout.example",
            client="Client Commerce",
            response_ms="2200",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Needs Cache",
            url="https://needs-cache.example",
            client="Client Content",
            response_ms="900",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Fast Site", url="https://fast.example", response_ms="250"),
        follow_redirects=False,
    )

    response = client.get("/api/performance")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 3
    assert payload["slow_count"] == 1
    assert payload["warning_count"] == 1
    assert payload["average_response_ms"] == 1117
    assert payload["max_response_ms"] == 2200
    assert [site["name"] for site in payload["sites"]] == ["Slow Checkout", "Needs Cache", "Fast Site"]
    assert payload["sites"][0]["performance_status"] == "slow"
    assert payload["sites"][0]["recommended_action"] == "Investigate hosting, caching, and heavy checkout/page dependencies."
    assert payload["sites"][1]["performance_status"] == "warning"
    assert payload["sites"][2]["performance_status"] == "fast"


def test_api_performance_filters_status_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Slow Site",
            url="https://alpha-performance-filter.example",
            client="Client Alpha",
            response_ms="2200",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Fast Site",
            url="https://beta-performance-filter.example",
            client="Client Beta",
            response_ms="250",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Performance Gap",
            "url": "https://unassigned-performance-filter.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/performance",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "red"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["slow_count"] == 1
    assert payload["warning_count"] == 0
    assert payload["fast_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["performance_evidence_percent"] == 100
    assert payload["average_response_ms"] == 2200
    assert payload["max_response_ms"] == 2200
    assert [site["name"] for site in payload["sites"]] == ["Alpha Slow Site"]

    unassigned = client.get(
        "/api/performance",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["site_count"] == 1
    assert unassigned["current_snapshot_count"] == 0
    assert unassigned["current_care_check_count"] == 0
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["snapshot_gap_count"] == 1
    assert unassigned["care_check_gap_count"] == 1
    assert unassigned["monitoring_gap_count"] == 1
    assert unassigned["slow_count"] == 0
    assert unassigned["warning_count"] == 0
    assert unassigned["fast_count"] == 0
    assert unassigned["unknown_count"] == 1
    assert unassigned["performance_evidence_percent"] == 0
    assert unassigned["average_response_ms"] == 0
    assert unassigned["max_response_ms"] == 0
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Performance Gap"
    ]


def test_api_performance_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Performance Site",
            url="https://known-performance-filter.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/performance",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_performance_fails_closed_for_incomplete_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    for name, url in (
        ("Current Performance", "https://current-performance.example"),
        ("Stale Performance", "https://stale-performance.example"),
        ("Invalid Performance", "https://invalid-performance.example"),
        ("Future Performance", "https://future-performance.example"),
    ):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, response_ms="250"),
            follow_redirects=False,
        )
    client.post(
        "/sites",
        data={
            "name": "Missing Performance",
            "url": "https://missing-performance.example",
            "client": "Client New",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-performance.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("not-a-timestamp", "https://invalid-performance.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ((datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "https://future-performance.example"),
        )

    response = client.get("/api/performance")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 5
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 4
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 4
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 4
    assert payload["slow_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["fast_count"] == 1
    assert payload["unknown_count"] == 4
    assert payload["performance_evidence_percent"] == 20
    assert payload["average_response_ms"] == 250
    assert payload["max_response_ms"] == 250
    assert [site["name"] for site in payload["sites"]] == [
        "Missing Performance",
        "Invalid Performance",
        "Future Performance",
        "Stale Performance",
        "Current Performance",
    ]

    missing, invalid, future, stale, current = payload["sites"]
    assert missing["performance_status"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["response_ms"] is None
    assert missing["last_observed_response_ms"] is None
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert invalid["snapshot_freshness"] == "invalid"
    assert future["snapshot_freshness"] == "clock_skew"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["performance_status"] == "unknown"
    assert stale["response_ms"] is None
    assert stale["last_observed_response_ms"] == 250
    assert stale["snapshot_age_hours"] > 168
    assert stale["recommended_action"] == (
        "Capture a fresh fleet snapshot before relying on performance status."
    )
    assert current["performance_status"] == "fast"
    assert current["snapshot_freshness"] == "current"
    assert current["response_ms"] == 250
    assert current["last_observed_response_ms"] == 250


def test_api_performance_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Performance",
            url="https://unpaired-performance.example",
            client="Client Performance Gap",
            response_ms="2200",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/performance")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["slow_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["fast_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["performance_evidence_percent"] == 0
    assert payload["average_response_ms"] == 0
    assert payload["max_response_ms"] == 0

    site = payload["sites"][0]
    assert site["performance_status"] == "unknown"
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["care_check_age_hours"] > 168
    assert site["evidence_status"] == "incomplete"
    assert site["response_ms"] is None
    assert site["last_observed_response_ms"] == 2200
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on performance status."
    )


@pytest.mark.parametrize(
    ("snapshot_ms", "care_ms", "status"),
    [(250, 2200, "slow"), (2200, 250, "slow"),
     (750, 751, "warning"), (751, 750, "warning"),
     (1500, 1501, "slow"), (1501, 1500, "slow"),
     (250, 750, "fast"), (750, 250, "fast"), (750, 750, "fast"),
     (250, 1500, "warning"), (1500, 250, "warning"),
     (1500, 1500, "warning"), (0, 0, "fast")],
)
def test_api_performance_reconciles_paired_response_times(
    tmp_path, snapshot_ms, care_ms, status
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(response_ms=str(snapshot_ms)),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = ?", (care_ms,))

    response = client.get("/api/performance")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == {"slow": "red", "warning": "yellow", "fast": "green"}[status]
    for category in ("slow", "warning", "fast"):
        assert payload[f"{category}_count"] == int(category == status)
    assert payload["average_response_ms"] == payload["max_response_ms"] == max(snapshot_ms, care_ms)
    site = payload["sites"][0]
    assert site["performance_status"] == status
    assert site["response_ms"] == max(snapshot_ms, care_ms)
    assert site["last_observed_response_ms"] == snapshot_ms
    assert site["last_observed_care_latency_ms"] == care_ms
    assert site["recommended_action"] == {
        "slow": "Investigate hosting, caching, and heavy checkout/page dependencies.",
        "warning": "Review caching and frontend asset weight before it becomes a client-visible issue.",
        "fast": "Continue normal performance monitoring.",
    }[status]


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "2999-01-01 00:00:00", None])
def test_api_performance_keeps_untrusted_paired_response_times_historical(
    tmp_path, source, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = 2200")
        if timestamp is None:
            con.execute(f"delete from {source}")
        else:
            con.execute(f"update {source} set {column} = ?", (timestamp,))

    payload = client.get("/api/performance").json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["slow_count"] == payload["warning_count"] == payload["fast_count"] == 0
    assert payload["average_response_ms"] == payload["max_response_ms"] == 0
    site = payload["sites"][0]
    assert site["performance_status"] == "unknown"
    assert site["evidence_status"] == "incomplete"
    assert site["response_ms"] is None
    assert site["last_observed_response_ms"] == (
        None if source == "snapshots" and timestamp is None else 250
    )
    assert site["last_observed_care_latency_ms"] == (
        None if source == "care_checks" and timestamp is None else 2200
    )


def test_api_performance_sorts_and_scopes_reconciled_response_times(tmp_path):
    client = make_test_client(tmp_path)
    for name, account, snapshot_ms in [
        ("Fleet Slow", "Client Fleet", 1800),
        ("Care Slow", "Client Care", 250),
        ("Fast", "", 250),
    ]:
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name, url=f"https://{name.split()[0].lower()}-performance-pair.example",
                client=account, response_ms=str(snapshot_ms),
            ), follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set latency_ms = 2200 where site_id = "
            "(select id from sites where client = ?)", ("Client Care",),
        )

    for account, names, times in [
        (None, ["Care Slow", "Fleet Slow", "Fast"], [2200, 1800, 250]),
        ("Client Care", ["Care Slow"], [2200]),
        ("Client Fleet", ["Fleet Slow"], [1800]),
        ("Unassigned", ["Fast"], [250]),
    ]:
        response = client.get("/api/performance", params={"client": account} if account else {})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == len(names)
        assert payload["monitoring_gap_count"] == 0
        assert [site["name"] for site in payload["sites"]] == names
        assert [site["response_ms"] for site in payload["sites"]] == times
        assert payload["average_response_ms"] == round(sum(times) / len(times))
        assert payload["max_response_ms"] == max(times)


def test_api_certificates_does_not_call_an_empty_inventory_healthy(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/certificates")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["certificate_evidence_percent"] == 0
    for field in (
        "site_count", "current_snapshot_count", "current_care_check_count",
        "current_evidence_count", "snapshot_gap_count", "care_check_gap_count",
        "monitoring_gap_count", "healthy_count", "critical_count", "warning_count",
        "unknown_count",
    ):
        assert payload[field] == 0
    assert payload["minimum_ssl_days"] is None
    assert payload["sites"] == []

    # Paired current evidence must still produce a fully covered healthy view.
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(ssl_days="90"), follow_redirects=False,
    ).status_code == 303
    covered = client.get("/api/certificates").json()
    assert covered["status"] == "green"
    assert covered["certificate_evidence_percent"] == 100
    assert covered["current_evidence_count"] == covered["healthy_count"] == 1
    assert covered["minimum_ssl_days"] == 90


def test_api_certificates_prioritizes_expiring_tls_inventory(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Cert",
            url="https://expired.example",
            client="Client TLS",
            ssl_days="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Renew Soon",
            url="https://renew-soon.example",
            client="Client TLS",
            ssl_days="12",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Healthy Cert", url="https://healthy-cert.example", ssl_days="61"),
        follow_redirects=False,
    )

    response = client.get("/api/certificates")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 3
    assert payload["critical_count"] == 1
    assert payload["warning_count"] == 1
    assert payload["minimum_ssl_days"] == 0
    assert [site["name"] for site in payload["sites"]] == ["Expired Cert", "Renew Soon", "Healthy Cert"]
    assert payload["sites"][0]["certificate_status"] == "critical"
    assert payload["sites"][0]["recommended_action"] == "Renew or replace the TLS certificate immediately."
    assert payload["sites"][1]["certificate_status"] == "warning"
    assert payload["sites"][2]["certificate_status"] == "healthy"


@pytest.mark.parametrize(
    ("fleet_days", "care_days", "expected_status"),
    [
        (90, 0, "critical"),
        (0, 90, "critical"),
        (90, 7, "critical"),
        (7, 90, "critical"),
        (90, 8, "warning"),
        (8, 90, "warning"),
        (90, 30, "warning"),
        (30, 90, "warning"),
        (90, 31, "healthy"),
        (31, 90, "healthy"),
    ],
)
def test_api_certificates_reconciles_current_paired_expiry(
    tmp_path, fleet_days, care_days, expected_status,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(ssl_days=str(fleet_days)),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = ?", (care_days,))

    response = client.get("/api/certificates")
    assert response.status_code == 200
    payload = response.json()
    site = payload["sites"][0]
    assert site["evidence_status"] == "current"
    assert site["ssl_days_remaining"] == min(fleet_days, care_days)
    assert site["certificate_status"] == expected_status
    assert site["last_observed_ssl_days_remaining"] == fleet_days
    assert site["last_observed_care_ssl_days_remaining"] == care_days
    assert payload["minimum_ssl_days"] == min(fleet_days, care_days)
    for status in ("critical", "warning", "healthy"):
        assert payload[f"{status}_count"] == int(status == expected_status)
    assert payload["status"] == {
        "critical": "red", "warning": "yellow", "healthy": "green",
    }[expected_status]
    assert site["recommended_action"] == {
        "critical": "Renew or replace the TLS certificate immediately.",
        "warning": "Schedule certificate renewal before the 7-day critical window.",
        "healthy": "Continue normal certificate monitoring.",
    }[expected_status]


def test_api_certificates_orders_by_shorter_current_paired_expiry(tmp_path):
    client = make_test_client(tmp_path)
    for name, fleet_days, care_days in (
        ("Fleet Earlier", 5, 90),
        ("Care Earlier", 90, 0),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, ssl_days=str(fleet_days)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set ssl_days_remaining = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_days, url),
            )

    payload = client.get("/api/certificates").json()
    assert [site["name"] for site in payload["sites"]] == ["Care Earlier", "Fleet Earlier"]
    assert [site["ssl_days_remaining"] for site in payload["sites"]] == [0, 5]
    assert payload["critical_count"] == 2
    assert payload["minimum_ssl_days"] == 0


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_certificates_keeps_conflicting_incomplete_evidence_unknown(
    tmp_path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(ssl_days="90"),
        follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = 0")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/certificates").json()
    site = payload["sites"][0]
    assert site["evidence_status"] == "incomplete"
    assert site["certificate_status"] == "unknown"
    assert site["ssl_days_remaining"] is None
    assert site["last_observed_ssl_days_remaining"] == (
        None if source == "snapshots" and freshness == "missing" else 90
    )
    assert site["last_observed_care_ssl_days_remaining"] == (
        None if source == "care_checks" and freshness == "missing" else 0
    )
    assert payload["critical_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["healthy_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["minimum_ssl_days"] is None
    assert payload["status"] == "yellow"


def test_api_certificates_scopes_conflicting_paired_expiry_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account, care_days in (("Safe Account", 90), ("Expiring Account", 0), ("", 7)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set ssl_days_remaining = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_days, url),
            )

    for account, days, status in (
        ("Safe Account", 60, "green"),
        ("Expiring Account", 0, "red"),
        ("unassigned", 7, "red"),
    ):
        response = client.get("/api/certificates", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == status
        assert payload["minimum_ssl_days"] == days
        assert payload["sites"][0]["ssl_days_remaining"] == days


def test_api_certificates_filters_status_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Expiring Certificate",
            url="https://alpha-certificate-filter.example",
            client="Client Alpha",
            ssl_days="5",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Healthy Certificate",
            url="https://beta-certificate-filter.example",
            client="Client Beta",
            ssl_days="90",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Certificate Gap",
            "url": "https://unassigned-certificate-filter.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/certificates",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "red"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["critical_count"] == 1
    assert payload["warning_count"] == 0
    assert payload["healthy_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["certificate_evidence_percent"] == 100
    assert payload["minimum_ssl_days"] == 5
    assert [site["name"] for site in payload["sites"]] == [
        "Alpha Expiring Certificate"
    ]

    unassigned = client.get(
        "/api/certificates",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["site_count"] == 1
    assert unassigned["current_snapshot_count"] == 0
    assert unassigned["current_care_check_count"] == 0
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["snapshot_gap_count"] == 1
    assert unassigned["care_check_gap_count"] == 1
    assert unassigned["monitoring_gap_count"] == 1
    assert unassigned["critical_count"] == 0
    assert unassigned["warning_count"] == 0
    assert unassigned["healthy_count"] == 0
    assert unassigned["unknown_count"] == 1
    assert unassigned["certificate_evidence_percent"] == 0
    assert unassigned["minimum_ssl_days"] is None
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Certificate Gap"
    ]


def test_api_certificates_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Certificate Site",
            url="https://known-certificate-filter.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/certificates",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_certificates_fails_closed_for_incomplete_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    for name, url in (
        ("Current Certificate", "https://current-certificate.example"),
        ("Stale Certificate", "https://stale-certificate.example"),
        ("Invalid Certificate", "https://invalid-certificate.example"),
        ("Future Certificate", "https://future-certificate.example"),
    ):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, ssl_days="90"),
            follow_redirects=False,
        )
    client.post(
        "/sites",
        data={
            "name": "Missing Certificate",
            "url": "https://missing-certificate.example",
            "client": "Client New",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-certificate.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("not-a-timestamp", "https://invalid-certificate.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ((datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "https://future-certificate.example"),
        )

    response = client.get("/api/certificates")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 5
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 4
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 4
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 4
    assert payload["healthy_count"] == 1
    assert payload["warning_count"] == 0
    assert payload["critical_count"] == 0
    assert payload["unknown_count"] == 4
    assert payload["certificate_evidence_percent"] == 20
    assert payload["minimum_ssl_days"] == 90
    assert [site["name"] for site in payload["sites"]] == [
        "Missing Certificate",
        "Invalid Certificate",
        "Future Certificate",
        "Stale Certificate",
        "Current Certificate",
    ]

    missing, invalid, future, stale, current = payload["sites"]
    assert missing["certificate_status"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["ssl_days_remaining"] is None
    assert missing["last_observed_ssl_days_remaining"] is None
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert invalid["snapshot_freshness"] == "invalid"
    assert future["snapshot_freshness"] == "clock_skew"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["certificate_status"] == "unknown"
    assert stale["ssl_days_remaining"] is None
    assert stale["last_observed_ssl_days_remaining"] == 90
    assert stale["snapshot_age_hours"] > 168
    assert stale["recommended_action"] == (
        "Capture a fresh fleet snapshot before relying on certificate status."
    )
    assert current["certificate_status"] == "healthy"
    assert current["snapshot_freshness"] == "current"
    assert current["ssl_days_remaining"] == 90
    assert current["last_observed_ssl_days_remaining"] == 90


def test_api_certificates_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Certificate",
            url="https://unpaired-certificate.example",
            client="Client Certificate Gap",
            ssl_days="2",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/certificates")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["critical_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["healthy_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["certificate_evidence_percent"] == 0
    assert payload["minimum_ssl_days"] is None

    site = payload["sites"][0]
    assert site["certificate_status"] == "unknown"
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["care_check_age_hours"] > 168
    assert site["evidence_status"] == "incomplete"
    assert site["ssl_days_remaining"] is None
    assert site["last_observed_ssl_days_remaining"] == 2
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on certificate status."
    )


def test_api_actions_include_thirty_day_certificate_renewals(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Thirty Day Renewal",
            url="https://thirty-day-renewal.example",
            client="Client TLS",
            ssl_days="30",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/actions")

    assert response.status_code == 200
    payload = response.json()
    assert payload["action_count"] == 1
    assert payload["actions"][0] == {
        "site": "Thirty Day Renewal",
        "url": "https://thirty-day-renewal.example",
        "client": "Client TLS",
        "score": 90,
        "severity": "warning",
        "message": "SSL expires in 30 day(s).",
        "recommended_action": "Renew or replace the TLS certificate before it expires.",
        "latest_snapshot_at": payload["actions"][0]["latest_snapshot_at"],
    }
    from wp_fleet_ops.checks import markdown_literal

    assert markdown_literal("Plan SSL renewal: 30 day(s) remaining.") in client.get("/report").text


def test_api_certificate_renewal_calendar_empty_inventory_is_unverified(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/certificate-renewal-calendar")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["renewal_evidence_percent"] == 0
    assert payload["renewal_count"] == 0
    assert payload["overdue_count"] == 0
    assert payload["immediate_count"] == 0
    assert payload["scheduled_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["sites"] == []


@pytest.mark.parametrize("account_filter", [None, "Client TLS"])
def test_api_certificate_renewal_calendar_healthy_paired_inventory_is_green(tmp_path, account_filter):
    client = make_test_client(tmp_path)
    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(client="Client TLS", ssl_days="90"),
        follow_redirects=False,
    )
    assert response.status_code == 303

    response = client.get(
        "/api/certificate-renewal-calendar",
        params={"client": account_filter} if account_filter else {},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == account_filter
    assert payload["status"] == "green"
    assert payload["site_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["renewal_evidence_percent"] == 100
    assert payload["renewal_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["sites"] == []


def test_api_certificate_renewal_calendar_groups_expiring_certificates(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Cert",
            url="https://expired-renewal.example",
            client="Client TLS",
            ssl_days="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Immediate Cert",
            url="https://immediate-renewal.example",
            client="Client TLS",
            ssl_days="5",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Scheduled Cert",
            url="https://scheduled-renewal.example",
            client="Client TLS",
            ssl_days="21",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Healthy Cert", url="https://healthy-renewal.example", ssl_days="90"),
        follow_redirects=False,
    )

    response = client.get("/api/certificate-renewal-calendar")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "red"
    assert payload["site_count"] == 4
    assert payload["current_evidence_count"] == 4
    assert payload["renewal_count"] == 3
    assert payload["overdue_count"] == 1
    assert payload["immediate_count"] == 1
    assert payload["scheduled_count"] == 1
    assert payload["unknown_count"] == 0
    assert payload["renewal_evidence_percent"] == 100
    assert [site["name"] for site in payload["sites"]] == ["Expired Cert", "Immediate Cert", "Scheduled Cert"]
    assert [site["renewal_window"] for site in payload["sites"]] == ["overdue", "immediate", "scheduled"]
    assert payload["sites"][0]["recommended_action"] == "Replace the expired certificate and verify HTTPS immediately."
    assert payload["sites"][1]["recommended_action"] == "Renew the certificate this week and confirm post-renewal expiry."
    assert payload["sites"][2]["recommended_action"] == "Schedule certificate renewal before the 7-day critical window."


@pytest.mark.parametrize(
    ("fleet_days", "care_days", "expected_window"),
    [
        (90, 0, "overdue"),
        (0, 90, "overdue"),
        (90, 7, "immediate"),
        (7, 90, "immediate"),
        (90, 8, "scheduled"),
        (8, 90, "scheduled"),
        (90, 30, "scheduled"),
        (30, 90, "scheduled"),
        (90, 31, "healthy"),
        (31, 90, "healthy"),
    ],
)
def test_api_certificate_renewal_calendar_reconciles_current_paired_expiry(
    tmp_path, fleet_days, care_days, expected_window,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(ssl_days=str(fleet_days)),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = ?", (care_days,))

    response = client.get("/api/certificate-renewal-calendar")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["renewal_evidence_percent"] == 100
    assert payload["unknown_count"] == 0
    assert payload["renewal_count"] == int(expected_window != "healthy")
    for window in ("overdue", "immediate", "scheduled"):
        assert payload[f"{window}_count"] == int(window == expected_window)
    assert payload["status"] == {
        "overdue": "red", "immediate": "red",
        "scheduled": "yellow", "healthy": "green",
    }[expected_window]
    if expected_window == "healthy":
        assert payload["sites"] == []
        return

    site = payload["sites"][0]
    assert site["evidence_status"] == "current"
    assert site["renewal_window"] == expected_window
    assert site["ssl_days_remaining"] == min(fleet_days, care_days)
    assert site["last_observed_ssl_days_remaining"] == fleet_days
    assert site["last_observed_care_ssl_days_remaining"] == care_days
    assert site["recommended_action"] == {
        "overdue": "Replace the expired certificate and verify HTTPS immediately.",
        "immediate": "Renew the certificate this week and confirm post-renewal expiry.",
        "scheduled": "Schedule certificate renewal before the 7-day critical window.",
    }[expected_window]


@pytest.mark.parametrize("fleet_days,care_days", [(7, 1), (20, 8)])
def test_api_certificate_renewal_calendar_orders_by_shorter_paired_expiry(
    tmp_path, fleet_days, care_days,
):
    client = make_test_client(tmp_path)
    for name, fleet, care in (
        ("Fleet Earlier", fleet_days, 90),
        ("Care Earlier", 90, care_days),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, ssl_days=str(fleet)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set ssl_days_remaining = ? "
                "where site_id = (select id from sites where url = ?)",
                (care, url),
            )

    payload = client.get("/api/certificate-renewal-calendar").json()
    assert [site["name"] for site in payload["sites"]] == ["Care Earlier", "Fleet Earlier"]
    assert [site["ssl_days_remaining"] for site in payload["sites"]] == [care_days, fleet_days]
    assert payload["renewal_count"] == 2
    assert payload["current_evidence_count"] == 2


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_certificate_renewal_calendar_keeps_conflicting_incomplete_evidence_unknown(
    tmp_path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(ssl_days="90"), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = 0")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/certificate-renewal-calendar").json()
    site = payload["sites"][0]
    assert site["evidence_status"] == "incomplete"
    assert site["renewal_window"] == "unknown"
    assert site["ssl_days_remaining"] is None
    assert site["last_observed_ssl_days_remaining"] == (
        None if source == "snapshots" and freshness == "missing" else 90
    )
    assert site["last_observed_care_ssl_days_remaining"] == (
        None if source == "care_checks" and freshness == "missing" else 0
    )
    assert payload["current_evidence_count"] == 0
    assert payload["renewal_count"] == 0
    assert payload["overdue_count"] == 0
    assert payload["immediate_count"] == 0
    assert payload["scheduled_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["status"] == "yellow"


def test_api_certificate_renewal_calendar_scopes_conflicting_expiry_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account, care_days in (("Safe Account", 90), ("Expired Account", 0), ("", 7)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set ssl_days_remaining = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_days, url),
            )

    for account, expected_window, expected_status in (
        ("Safe Account", "healthy", "green"),
        ("Expired Account", "overdue", "red"),
        ("unassigned", "immediate", "red"),
    ):
        response = client.get("/api/certificate-renewal-calendar", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == expected_status
        assert payload["renewal_count"] == int(expected_window != "healthy")
        if expected_window == "healthy":
            assert payload["sites"] == []
        else:
            assert payload["sites"][0]["renewal_window"] == expected_window


def test_api_certificate_renewal_calendar_filters_counts_and_evidence_by_client(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, account, ssl_days in (
        ("Alpha Renewal", "https://alpha-renewal.example", "Client Alpha", "21"),
        ("Beta Expired", "https://beta-expired.example", "Client Beta", "0"),
        ("Unassigned Renewal", "https://unassigned-renewal.example", "", "5"),
    ):
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, client=account, ssl_days=ssl_days),
            follow_redirects=False,
        )
        assert response.status_code == 303
    client.post(
        "/sites",
        data={"name": "Alpha No Evidence", "url": "https://alpha-no-evidence.example", "client": "Client Alpha"},
        follow_redirects=False,
    )

    alpha_response = client.get(
        "/api/certificate-renewal-calendar", params={"client": "  Client Alpha  "},
    )
    assert alpha_response.status_code == 200
    alpha = alpha_response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["status"] == "yellow"
    assert alpha["site_count"] == 2
    assert alpha["current_evidence_count"] == 1
    assert alpha["renewal_count"] == 1
    assert alpha["scheduled_count"] == 1
    assert alpha["overdue_count"] == 0
    assert alpha["unknown_count"] == 1
    assert alpha["renewal_evidence_percent"] == 50
    assert {site["name"] for site in alpha["sites"]} == {"Alpha Renewal", "Alpha No Evidence"}

    unassigned = client.get(
        "/api/certificate-renewal-calendar", params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "red"
    assert unassigned["site_count"] == 1
    assert unassigned["immediate_count"] == 1
    assert [site["name"] for site in unassigned["sites"]] == ["Unassigned Renewal"]


def test_api_certificate_renewal_calendar_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/sites",
        data={"name": "Known Renewal", "url": "https://known-renewal.example", "client": "Known Client"},
        follow_redirects=False,
    )

    response = client.get(
        "/api/certificate-renewal-calendar", params={"client": "Unknown Client"},
    )
    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_certificate_renewal_calendar_fails_closed_for_incomplete_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current Scheduled Renewal",
            url="https://current-calendar-renewal.example",
            ssl_days="21",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Expired Renewal",
            url="https://stale-calendar-renewal.example",
            ssl_days="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Renewal Evidence",
            "url": "https://missing-calendar-renewal.example",
            "client": "Client New",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-calendar-renewal.example"),
        )

    response = client.get("/api/certificate-renewal-calendar")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 3
    assert payload["current_evidence_count"] == 1
    assert payload["renewal_count"] == 1
    assert payload["overdue_count"] == 0
    assert payload["immediate_count"] == 0
    assert payload["scheduled_count"] == 1
    assert payload["unknown_count"] == 2
    assert payload["renewal_evidence_percent"] == 33
    assert [site["name"] for site in payload["sites"]] == [
        "Missing Renewal Evidence",
        "Stale Expired Renewal",
        "Current Scheduled Renewal",
    ]

    missing, stale, current = payload["sites"]
    assert missing["renewal_window"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["ssl_days_remaining"] is None
    assert missing["last_observed_ssl_days_remaining"] is None
    assert missing["care_check_freshness"] == "missing"
    assert missing["evidence_status"] == "incomplete"
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert stale["renewal_window"] == "unknown"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["ssl_days_remaining"] is None
    assert stale["last_observed_ssl_days_remaining"] == 0
    assert stale["snapshot_age_hours"] > 168
    assert stale["recommended_action"] == (
        "Capture a fresh fleet snapshot before relying on certificate status."
    )
    assert current["renewal_window"] == "scheduled"
    assert current["snapshot_freshness"] == "current"
    assert current["ssl_days_remaining"] == 21
    assert current["last_observed_ssl_days_remaining"] == 21


def test_api_certificate_renewal_calendar_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Renewal",
            url="https://stale-care-calendar-renewal.example",
            ssl_days="5",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set checked_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-care-calendar-renewal.example"),
        )

    response = client.get("/api/certificate-renewal-calendar")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_evidence_count"] == 0
    assert payload["renewal_count"] == 0
    assert payload["immediate_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["renewal_evidence_percent"] == 0
    site = payload["sites"][0]
    assert site["renewal_window"] == "unknown"
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["evidence_status"] == "incomplete"
    assert site["ssl_days_remaining"] is None
    assert site["last_observed_ssl_days_remaining"] == 5
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on certificate status."
    )


def test_api_updates_empty_inventory_is_unverified_not_current(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/updates")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["update_evidence_percent"] == 0
    assert payload["client"] is None
    assert payload["sites"] == []
    for field in (
        "site_count", "current_snapshot_count", "current_care_check_count",
        "current_evidence_count", "snapshot_gap_count", "care_check_gap_count",
        "monitoring_gap_count", "critical_count", "warning_count", "current_count",
        "unknown_count", "backlog_count", "total_pending_updates", "max_pending_updates",
    ):
        assert payload[field] == 0, field


@pytest.mark.parametrize(
    ("updates", "expected_status", "expected_site_status"),
    [("0", "green", "current"), ("2", "yellow", "warning"), ("5", "red", "critical")],
)
def test_api_updates_current_paired_evidence_retains_status(
    tmp_path, updates, expected_status, expected_site_status,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(wp_updates=updates),
        follow_redirects=False,
    ).status_code == 303

    payload = client.get("/api/updates").json()

    assert payload["status"] == expected_status
    assert payload["site_count"] == payload["current_evidence_count"] == 1
    assert payload["update_evidence_percent"] == 100
    assert payload["monitoring_gap_count"] == 0
    assert payload["total_pending_updates"] == int(updates)
    assert payload["sites"][0]["update_status"] == expected_site_status


@pytest.mark.parametrize(
    ("fleet_updates", "care_updates", "expected_status"),
    [
        (0, 0, "current"),
        (0, 1, "warning"),
        (1, 0, "warning"),
        (0, 4, "warning"),
        (4, 0, "warning"),
        (0, 5, "critical"),
        (5, 0, "critical"),
        (2, 8, "critical"),
        (8, 2, "critical"),
    ],
)
def test_api_updates_reconciles_current_paired_backlogs(
    tmp_path, fleet_updates, care_updates, expected_status,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(wp_updates=str(fleet_updates)),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set update_count = ?", (care_updates,))

    response = client.get("/api/updates")
    assert response.status_code == 200
    payload = response.json()
    site = payload["sites"][0]
    expected_updates = max(fleet_updates, care_updates)
    assert site["evidence_status"] == "current"
    assert site["pending_updates"] == expected_updates
    assert site["update_status"] == expected_status
    assert site["last_observed_pending_updates"] == fleet_updates
    assert site["last_observed_care_pending_updates"] == care_updates
    assert payload["total_pending_updates"] == expected_updates
    assert payload["max_pending_updates"] == expected_updates
    assert payload["backlog_count"] == int(expected_updates > 0)
    for status in ("critical", "warning", "current"):
        assert payload[f"{status}_count"] == int(status == expected_status)
    assert payload["status"] == {
        "critical": "red", "warning": "yellow", "current": "green",
    }[expected_status]
    assert site["recommended_action"] == {
        "critical": "Plan a supervised update window and backup verification before applying updates.",
        "warning": "Schedule routine WordPress core, plugin, and theme updates.",
        "current": "Continue normal update monitoring.",
    }[expected_status]


def test_api_updates_orders_by_larger_current_paired_backlog(tmp_path):
    client = make_test_client(tmp_path)
    for name, fleet_updates, care_updates in (
        ("Fleet Backlog", 6, 0),
        ("Care Backlog", 0, 8),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, wp_updates=str(fleet_updates)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set update_count = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_updates, url),
            )

    payload = client.get("/api/updates").json()
    assert [site["name"] for site in payload["sites"]] == ["Care Backlog", "Fleet Backlog"]
    assert [site["pending_updates"] for site in payload["sites"]] == [8, 6]
    assert payload["critical_count"] == payload["backlog_count"] == 2
    assert payload["total_pending_updates"] == 14
    assert payload["max_pending_updates"] == 8


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_updates_keeps_conflicting_incomplete_evidence_unknown(
    tmp_path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(wp_updates="0"),
        follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set update_count = 8")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/updates").json()
    site = payload["sites"][0]
    assert site["evidence_status"] == "incomplete"
    assert site["update_status"] == "unknown"
    assert site["pending_updates"] is None
    assert site["last_observed_pending_updates"] == (
        None if source == "snapshots" and freshness == "missing" else 0
    )
    assert site["last_observed_care_pending_updates"] == (
        None if source == "care_checks" and freshness == "missing" else 8
    )
    for field in (
        "critical_count", "warning_count", "current_count", "backlog_count",
        "total_pending_updates", "max_pending_updates",
    ):
        assert payload[field] == 0, field
    assert payload["unknown_count"] == 1
    assert payload["status"] == "yellow"


def test_api_updates_scopes_conflicting_paired_backlogs_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account, care_updates in (("Safe Account", 0), ("Backlog Account", 8), ("", 4)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set update_count = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_updates, url),
            )

    for account, updates, status in (
        ("Safe Account", 0, "green"),
        ("Backlog Account", 8, "red"),
        ("unassigned", 4, "yellow"),
    ):
        response = client.get("/api/updates", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == status
        assert payload["total_pending_updates"] == payload["max_pending_updates"] == updates
        assert payload["sites"][0]["pending_updates"] == updates


def test_api_updates_prioritizes_wordpress_update_backlog(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Major Backlog",
            url="https://major-backlog.example",
            client="Client Updates",
            wp_updates="7",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Minor Backlog",
            url="https://minor-backlog.example",
            client="Client Updates",
            wp_updates="2",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Current Site", url="https://current.example", wp_updates="0"),
        follow_redirects=False,
    )

    response = client.get("/api/updates")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 3
    assert payload["backlog_count"] == 2
    assert payload["total_pending_updates"] == 9
    assert payload["max_pending_updates"] == 7
    assert [site["name"] for site in payload["sites"]] == ["Major Backlog", "Minor Backlog", "Current Site"]
    assert payload["sites"][0]["update_status"] == "critical"
    assert payload["sites"][0]["recommended_action"] == "Plan a supervised update window and backup verification before applying updates."
    assert payload["sites"][1]["update_status"] == "warning"
    assert payload["sites"][2]["update_status"] == "current"


def test_api_updates_filters_status_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Update Backlog",
            url="https://alpha-update-filter.example",
            client="Client Alpha",
            wp_updates="6",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Current Updates",
            url="https://beta-update-filter.example",
            client="Client Beta",
            wp_updates="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Unassigned Update Gap",
            "url": "https://unassigned-update-filter.example",
            "client": "",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/updates",
        params={"client": "  Client Alpha  "},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["status"] == "red"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["critical_count"] == 1
    assert payload["warning_count"] == 0
    assert payload["current_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["update_evidence_percent"] == 100
    assert payload["backlog_count"] == 1
    assert payload["total_pending_updates"] == 6
    assert payload["max_pending_updates"] == 6
    assert [site["name"] for site in payload["sites"]] == [
        "Alpha Update Backlog"
    ]

    unassigned = client.get(
        "/api/updates",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "yellow"
    assert unassigned["site_count"] == 1
    assert unassigned["current_snapshot_count"] == 0
    assert unassigned["current_care_check_count"] == 0
    assert unassigned["current_evidence_count"] == 0
    assert unassigned["snapshot_gap_count"] == 1
    assert unassigned["care_check_gap_count"] == 1
    assert unassigned["monitoring_gap_count"] == 1
    assert unassigned["critical_count"] == 0
    assert unassigned["warning_count"] == 0
    assert unassigned["current_count"] == 0
    assert unassigned["unknown_count"] == 1
    assert unassigned["update_evidence_percent"] == 0
    assert unassigned["backlog_count"] == 0
    assert unassigned["total_pending_updates"] == 0
    assert unassigned["max_pending_updates"] == 0
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Update Gap"
    ]


def test_api_updates_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Update Site",
            url="https://known-update-filter.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/updates",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_updates_fails_closed_for_incomplete_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    for name, url in (
        ("Current Updates", "https://current-updates.example"),
        ("Stale Updates", "https://stale-updates.example"),
        ("Invalid Updates", "https://invalid-updates.example"),
        ("Future Updates", "https://future-updates.example"),
    ):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, wp_updates="3"),
            follow_redirects=False,
        )
    client.post(
        "/sites",
        data={
            "name": "Missing Updates",
            "url": "https://missing-updates.example",
            "client": "Client New",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-updates.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("not-a-timestamp", "https://invalid-updates.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ((datetime.now(timezone.utc) + timedelta(days=1)).isoformat(), "https://future-updates.example"),
        )

    response = client.get("/api/updates")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 5
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 4
    assert payload["current_evidence_count"] == 1
    assert payload["snapshot_gap_count"] == 4
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 4
    assert payload["critical_count"] == 0
    assert payload["warning_count"] == 1
    assert payload["current_count"] == 0
    assert payload["unknown_count"] == 4
    assert payload["update_evidence_percent"] == 20
    assert payload["backlog_count"] == 1
    assert payload["total_pending_updates"] == 3
    assert payload["max_pending_updates"] == 3
    assert [site["name"] for site in payload["sites"]] == [
        "Missing Updates",
        "Invalid Updates",
        "Future Updates",
        "Stale Updates",
        "Current Updates",
    ]

    missing, invalid, future, stale, current = payload["sites"]
    assert missing["update_status"] == "unknown"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["pending_updates"] is None
    assert missing["last_observed_pending_updates"] is None
    assert missing["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert invalid["snapshot_freshness"] == "invalid"
    assert future["snapshot_freshness"] == "clock_skew"
    assert stale["snapshot_freshness"] == "stale"
    assert stale["update_status"] == "unknown"
    assert stale["pending_updates"] is None
    assert stale["last_observed_pending_updates"] == 3
    assert stale["snapshot_age_hours"] > 168
    assert stale["recommended_action"] == (
        "Capture a fresh fleet snapshot before relying on update status."
    )
    assert current["update_status"] == "warning"
    assert current["snapshot_freshness"] == "current"
    assert current["pending_updates"] == 3
    assert current["last_observed_pending_updates"] == 3


def test_api_updates_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Update Backlog",
            url="https://unpaired-updates.example",
            client="Client Update Gap",
            wp_updates="7",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/updates")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["critical_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["current_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["update_evidence_percent"] == 0
    assert payload["backlog_count"] == 0
    assert payload["total_pending_updates"] == 0
    assert payload["max_pending_updates"] == 0

    site = payload["sites"][0]
    assert site["update_status"] == "unknown"
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["care_check_age_hours"] > 168
    assert site["evidence_status"] == "incomplete"
    assert site["pending_updates"] is None
    assert site["last_observed_pending_updates"] == 7
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on update status."
    )


@pytest.mark.parametrize("remove_last_site", [False, True])
def test_api_risk_register_empty_inventory_is_unverified(tmp_path, remove_last_site):
    client = make_test_client(tmp_path)
    if remove_last_site:
        url = "https://last-risk.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(url=url),
            follow_redirects=False,
        ).status_code == 303
        populated = client.get("/api/risk-register").json()
        assert populated["status"] == "green"
        assert populated["site_count"] == populated["current_evidence_count"] == 1
        assert populated["risk_evidence_percent"] == 100
        assert populated["entries"] == []
        assert client.delete("/sites", params={"url": url}).status_code == 200

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["client"] is None
    assert payload["risk_evidence_percent"] == 0
    assert payload["entries"] == []
    for field in (
        "site_count", "monitored_site_count", "current_snapshot_count",
        "current_care_check_count", "current_evidence_count", "missing_snapshot_count",
        "stale_snapshot_count", "snapshot_gap_count", "care_check_gap_count",
        "monitoring_gap_count", "unknown_count", "category_count",
        "critical_category_count", "warning_category_count",
    ):
        assert payload[field] == 0, field

    scoped = client.get("/api/risk-register", params={"client": "Unknown Client"})
    assert scoped.status_code == 404
    assert scoped.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_api_risk_register_filters_risks_and_evidence_by_client(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, account, updates in (
        ("Alpha Update", "https://alpha-risk-filter.example", "Client Alpha", "2"),
        ("Beta Outage", "https://beta-risk-filter.example", "Client Beta", "0"),
        ("Unassigned Update", "https://unassigned-risk-filter.example", "", "3"),
    ):
        response = client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name,
                url=url,
                client=account,
                wp_updates=updates,
                uptime_ok="false" if name == "Beta Outage" else "true",
            ),
            follow_redirects=False,
        )
        assert response.status_code == 303
    assert client.post(
        "/sites",
        data={
            "name": "Alpha Missing",
            "url": "https://alpha-missing-risk-filter.example",
            "client": "Client Alpha",
        },
        follow_redirects=False,
    ).status_code == 303

    all_risks = client.get("/api/risk-register").json()
    assert all_risks["site_count"] == 4
    assert all_risks["status"] == "red"

    alpha_response = client.get("/api/risk-register", params={"client": "  Client Alpha  "})
    assert alpha_response.status_code == 200
    alpha = alpha_response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["status"] == "yellow"
    assert alpha["site_count"] == 2
    assert alpha["monitored_site_count"] == 1
    assert alpha["current_snapshot_count"] == 1
    assert alpha["current_care_check_count"] == 1
    assert alpha["current_evidence_count"] == 1
    assert alpha["monitoring_gap_count"] == 1
    assert alpha["missing_snapshot_count"] == 1
    assert alpha["risk_evidence_percent"] == 50
    assert [entry["category"] for entry in alpha["entries"]] == ["updates"]
    assert [site["name"] for site in alpha["entries"][0]["sites"]] == ["Alpha Update"]

    beta = client.get("/api/risk-register", params={"client": "Client Beta"}).json()
    assert beta["site_count"] == 1
    assert beta["status"] == "red"
    assert beta["category_count"] == 1
    assert beta["entries"][0]["category"] == "availability"
    assert beta["entries"][0]["sites"][0]["name"] == "Beta Outage"

    unassigned_response = client.get("/api/risk-register", params={"client": "unassigned"})
    assert unassigned_response.status_code == 200
    unassigned = unassigned_response.json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["site_count"] == 1
    assert unassigned["current_evidence_count"] == 1
    assert [site["name"] for site in unassigned["entries"][0]["sites"]] == ["Unassigned Update"]


def test_api_risk_register_rejects_unknown_client_instead_of_reporting_green(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/sites",
        data={"name": "Known Site", "url": "https://known-risk-filter.example", "client": "Known Client"},
        follow_redirects=False,
    ).status_code == 303
    response = client.get("/api/risk-register", params={"client": "Unknown Client"})
    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


@pytest.mark.parametrize("fleet_uptime", [True, False])
@pytest.mark.parametrize("http_status", [0, 200, 201, 203, 204, 206, 299, 302, 304, 503])
def test_risk_register_reconciles_current_paired_availability(tmp_path, fleet_uptime, http_status):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(uptime_ok=str(fleet_uptime).lower()),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = ?", (http_status,))
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    incident = not fleet_uptime or http_status not in (200, 203)
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == ("red" if incident else "green")
    assert payload["category_count"] == payload["critical_category_count"] == int(incident)
    assert payload["warning_category_count"] == 0
    assert [entry["category"] for entry in payload["entries"]] == (["availability"] if incident else [])
    if incident:
        entry = payload["entries"][0]
        assert entry["highest_severity"] == "critical"
        assert entry["affected_site_count"] == 1
        assert entry["sites"][0]["score"] == original_snapshot["score"]
        assert entry["sites"][0]["recommended_action"].startswith("Confirm hosting availability")
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_risk_register_excludes_incomplete_conflicting_availability(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = 503")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["snapshot_gap_count"] == int(source == "snapshots")
    assert payload["care_check_gap_count"] == int(source == "care_checks")
    assert payload["category_count"] == payload["critical_category_count"] == 0
    assert payload["entries"] == []


def test_risk_register_scopes_conflicting_paired_availability_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account, http_status in (("Safe Account", 200), ("Outage Account", 503), ("", 204)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set http_status = ? "
                "where site_id = (select id from sites where url = ?)",
                (http_status, url),
            )

    for account, incident in (("Safe Account", False), ("Outage Account", True), ("Unassigned", True)):
        response = client.get("/api/risk-register", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == ("red" if incident else "green")
        assert payload["critical_category_count"] == int(incident)
        if incident:
            assert [site["client"] for site in payload["entries"][0]["sites"]] == [account]
    assert client.get("/api/risk-register", params={"client": "Unknown Account"}).status_code == 404
    combined = client.get("/api/risk-register").json()
    assert combined["status"] == "red"
    assert combined["entries"][0]["affected_site_count"] == 2


@pytest.mark.parametrize(
    ("fleet_days", "care_days", "expected_severity"),
    [
        (60, 60, None),
        (60, 31, None),
        (60, 30, "warning"),
        (60, 8, "warning"),
        (60, 7, "critical"),
        (60, 0, "critical"),
        (30, 60, "warning"),
        (7, 60, "critical"),
        (0, 60, "critical"),
        (8, 7, "critical"),
    ],
)
def test_risk_register_reconciles_current_paired_certificate_lifetimes(
    tmp_path, fleet_days, care_days, expected_severity,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(ssl_days=str(fleet_days)),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = ?", (care_days,))
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == {None: "green", "warning": "yellow", "critical": "red"}[expected_severity]
    assert payload["category_count"] == int(expected_severity is not None)
    assert payload["critical_category_count"] == int(expected_severity == "critical")
    assert payload["warning_category_count"] == int(expected_severity == "warning")
    assert [entry["category"] for entry in payload["entries"]] == (
        ["tls"] if expected_severity else []
    )
    if expected_severity:
        entry = payload["entries"][0]
        assert entry["highest_severity"] == expected_severity
        assert entry["affected_site_count"] == 1
        assert entry["sites"][0]["severity"] == expected_severity
        assert entry["sites"][0]["score"] == original_snapshot["score"]
        assert entry["sites"][0]["recommended_action"].startswith("Renew certificates")
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_risk_register_excludes_incomplete_conflicting_certificate_lifetimes(
    tmp_path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = 0")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["snapshot_gap_count"] == int(source == "snapshots")
    assert payload["care_check_gap_count"] == int(source == "care_checks")
    assert payload["category_count"] == payload["critical_category_count"] == 0
    assert payload["warning_category_count"] == 0
    assert payload["entries"] == []


def test_risk_register_prioritizes_shorter_paired_certificate_lifetime(tmp_path):
    client = make_test_client(tmp_path)
    for name, fleet_days, care_days in (
        ("Fleet Warning", 30, 60),
        ("Care Critical", 60, 7),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, ssl_days=str(fleet_days)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set ssl_days_remaining = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_days, url),
            )

    payload = client.get("/api/risk-register").json()
    assert payload["status"] == "red"
    assert payload["category_count"] == payload["critical_category_count"] == 1
    entry = payload["entries"][0]
    assert entry["category"] == "tls"
    assert entry["affected_site_count"] == 2
    assert entry["highest_severity"] == "critical"
    assert [site["name"] for site in entry["sites"]] == ["Care Critical", "Fleet Warning"]
    assert [site["severity"] for site in entry["sites"]] == ["critical", "warning"]


def test_risk_register_scopes_conflicting_certificate_lifetimes_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account, care_days in (("Safe Account", 60), ("Renewal Account", 7), ("", 30)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set ssl_days_remaining = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_days, url),
            )

    for account, expected_severity in (
        ("Safe Account", None), ("Renewal Account", "critical"), ("Unassigned", "warning"),
    ):
        response = client.get("/api/risk-register", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == {None: "green", "warning": "yellow", "critical": "red"}[expected_severity]
        assert payload["critical_category_count"] == int(expected_severity == "critical")
        assert payload["warning_category_count"] == int(expected_severity == "warning")
        assert payload["category_count"] == int(expected_severity is not None)
        if expected_severity:
            assert payload["entries"][0]["category"] == "tls"
            assert [site["client"] for site in payload["entries"][0]["sites"]] == [account]
    assert client.get("/api/risk-register", params={"client": "Unknown Account"}).status_code == 404


@pytest.mark.parametrize(
    ("fleet_age", "care_age", "expected_severity"),
    [
        (24, 24, None),
        (24, 36, None),
        (24, 37, "warning"),
        (24, 72, "warning"),
        (24, 73, "critical"),
        (24, 168, "critical"),
        (36, 24, None),
        (37, 24, "warning"),
        (72, 24, "warning"),
        (73, 24, "critical"),
        (37, 73, "critical"),
    ],
)
def test_risk_register_reconciles_current_paired_backup_ages(
    tmp_path, fleet_age, care_age, expected_severity,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours=str(fleet_age)),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = ?", (care_age,))
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == {None: "green", "warning": "yellow", "critical": "red"}[expected_severity]
    assert payload["category_count"] == int(expected_severity is not None)
    assert payload["critical_category_count"] == int(expected_severity == "critical")
    assert payload["warning_category_count"] == int(expected_severity == "warning")
    assert [entry["category"] for entry in payload["entries"]] == (
        ["backups"] if expected_severity else []
    )
    if expected_severity:
        entry = payload["entries"][0]
        assert entry["highest_severity"] == expected_severity
        assert entry["affected_site_count"] == 1
        assert entry["sites"][0]["severity"] == expected_severity
        assert entry["sites"][0]["score"] == original_snapshot["score"]
        assert entry["sites"][0]["recommended_action"].startswith("Run and verify fresh backups")
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_risk_register_excludes_incomplete_conflicting_backup_ages(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = 168")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["snapshot_gap_count"] == int(source == "snapshots")
    assert payload["care_check_gap_count"] == int(source == "care_checks")
    assert payload["category_count"] == payload["critical_category_count"] == 0
    assert payload["warning_category_count"] == 0
    assert payload["entries"] == []


def test_risk_register_prioritizes_older_paired_backup_age(tmp_path):
    client = make_test_client(tmp_path)
    for name, fleet_age, care_age in (
        ("Fleet Warning", 72, 24),
        ("Care Critical", 24, 73),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, backup_age_hours=str(fleet_age)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set backup_age_hours = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_age, url),
            )

    payload = client.get("/api/risk-register").json()
    assert payload["status"] == "red"
    assert payload["category_count"] == payload["critical_category_count"] == 1
    entry = payload["entries"][0]
    assert entry["category"] == "backups"
    assert entry["affected_site_count"] == 2
    assert entry["highest_severity"] == "critical"
    assert [site["name"] for site in entry["sites"]] == ["Care Critical", "Fleet Warning"]
    assert [site["severity"] for site in entry["sites"]] == ["critical", "warning"]


def test_risk_register_scopes_conflicting_backup_ages_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account, care_age in (("Safe Account", 36), ("Backup Account", 73), ("", 72)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set backup_age_hours = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_age, url),
            )

    for account, expected_severity in (
        ("Safe Account", None), ("Backup Account", "critical"), ("Unassigned", "warning"),
    ):
        response = client.get("/api/risk-register", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == {None: "green", "warning": "yellow", "critical": "red"}[expected_severity]
        assert payload["critical_category_count"] == int(expected_severity == "critical")
        assert payload["warning_category_count"] == int(expected_severity == "warning")
        assert payload["category_count"] == int(expected_severity is not None)
        if expected_severity:
            assert payload["entries"][0]["category"] == "backups"
            assert [site["client"] for site in payload["entries"][0]["sites"]] == [account]
    assert client.get("/api/risk-register", params={"client": "Unknown Account"}).status_code == 404


@pytest.mark.parametrize(
    ("fleet_updates", "care_updates", "expected_severity"),
    [
        (0, 0, None),
        (0, 1, "warning"),
        (0, 4, "warning"),
        (0, 5, "critical"),
        (0, 8, "critical"),
        (1, 0, "warning"),
        (4, 0, "warning"),
        (5, 0, "critical"),
        (8, 0, "critical"),
        (1, 5, "critical"),
        (5, 1, "critical"),
    ],
)
def test_risk_register_reconciles_current_paired_update_backlogs(
    tmp_path, fleet_updates, care_updates, expected_severity,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(wp_updates=str(fleet_updates)),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set update_count = ?", (care_updates,))
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == {None: "green", "warning": "yellow", "critical": "red"}[expected_severity]
    assert payload["category_count"] == int(expected_severity is not None)
    assert payload["critical_category_count"] == int(expected_severity == "critical")
    assert payload["warning_category_count"] == int(expected_severity == "warning")
    assert [entry["category"] for entry in payload["entries"]] == (
        ["updates"] if expected_severity else []
    )
    if expected_severity:
        entry = payload["entries"][0]
        assert entry["highest_severity"] == expected_severity
        assert entry["affected_site_count"] == 1
        assert entry["sites"][0]["severity"] == expected_severity
        assert entry["sites"][0]["score"] == original_snapshot["score"]
        assert entry["sites"][0]["recommended_action"].startswith("Apply WordPress")
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_risk_register_excludes_incomplete_conflicting_update_backlogs(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set update_count = 8")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["snapshot_gap_count"] == int(source == "snapshots")
    assert payload["care_check_gap_count"] == int(source == "care_checks")
    assert payload["category_count"] == payload["critical_category_count"] == 0
    assert payload["warning_category_count"] == 0
    assert payload["entries"] == []


def test_risk_register_prioritizes_larger_paired_update_backlog(tmp_path):
    client = make_test_client(tmp_path)
    for name, fleet_updates, care_updates in (
        ("Fleet Warning", 4, 0),
        ("Care Critical", 0, 5),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, wp_updates=str(fleet_updates)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set update_count = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_updates, url),
            )

    payload = client.get("/api/risk-register").json()
    assert payload["status"] == "red"
    assert payload["category_count"] == payload["critical_category_count"] == 1
    entry = payload["entries"][0]
    assert entry["category"] == "updates"
    assert entry["affected_site_count"] == 2
    assert entry["highest_severity"] == "critical"
    assert [site["name"] for site in entry["sites"]] == ["Care Critical", "Fleet Warning"]
    assert [site["severity"] for site in entry["sites"]] == ["critical", "warning"]


def test_risk_register_scopes_conflicting_update_backlogs_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account, care_updates in (("Safe Account", 0), ("Update Account", 5), ("", 4)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set update_count = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_updates, url),
            )

    for account, expected_severity in (
        ("Safe Account", None), ("Update Account", "critical"), ("Unassigned", "warning"),
    ):
        response = client.get("/api/risk-register", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == {None: "green", "warning": "yellow", "critical": "red"}[expected_severity]
        assert payload["critical_category_count"] == int(expected_severity == "critical")
        assert payload["warning_category_count"] == int(expected_severity == "warning")
        assert payload["category_count"] == int(expected_severity is not None)
        if expected_severity:
            assert payload["entries"][0]["category"] == "updates"
            assert [site["client"] for site in payload["entries"][0]["sites"]] == [account]
    assert client.get("/api/risk-register", params={"client": "Unknown Account"}).status_code == 404


@pytest.mark.parametrize(
    ("fleet_ms", "care_ms", "expected_severity"),
    [
        (250, 250, None),
        (250, 750, None),
        (250, 751, "warning"),
        (250, 2500, "warning"),
        (250, 2501, "critical"),
        (750, 250, None),
        (751, 250, "warning"),
        (2500, 250, "warning"),
        (2501, 250, "critical"),
        (751, 2501, "critical"),
        (2501, 751, "critical"),
    ],
)
def test_risk_register_reconciles_current_paired_response_times(
    tmp_path, fleet_ms, care_ms, expected_severity,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(response_ms=str(fleet_ms)),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = ?", (care_ms,))
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == {None: "green", "warning": "yellow", "critical": "red"}[expected_severity]
    assert payload["category_count"] == int(expected_severity is not None)
    assert payload["critical_category_count"] == int(expected_severity == "critical")
    assert payload["warning_category_count"] == int(expected_severity == "warning")
    assert [entry["category"] for entry in payload["entries"]] == (
        ["performance"] if expected_severity else []
    )
    if expected_severity:
        entry = payload["entries"][0]
        assert entry["highest_severity"] == expected_severity
        assert entry["affected_site_count"] == 1
        assert entry["sites"][0]["severity"] == expected_severity
        assert entry["sites"][0]["score"] == original_snapshot["score"]
        assert entry["sites"][0]["recommended_action"].startswith("Review caching")
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_risk_register_excludes_incomplete_conflicting_response_times(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = 3000")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["snapshot_gap_count"] == int(source == "snapshots")
    assert payload["care_check_gap_count"] == int(source == "care_checks")
    assert payload["category_count"] == payload["critical_category_count"] == 0
    assert payload["warning_category_count"] == 0
    assert payload["entries"] == []


def test_risk_register_prioritizes_and_scopes_conflicting_response_times(tmp_path):
    client = make_test_client(tmp_path)
    for name, account, fleet_ms, care_ms in (
        ("Safe Site", "Safe Account", 250, 750),
        ("Fleet Warning", "Performance Account", 2500, 250),
        ("Care Critical", "Performance Account", 250, 2501),
        ("Unassigned Warning", "", 250, 751),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, client=account, response_ms=str(fleet_ms)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set latency_ms = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_ms, url),
            )

    scoped = client.get("/api/risk-register", params={"client": "Performance Account"})
    assert scoped.status_code == 200
    payload = scoped.json()
    assert payload["site_count"] == payload["current_evidence_count"] == 2
    assert payload["status"] == "red"
    assert payload["category_count"] == payload["critical_category_count"] == 1
    entry = payload["entries"][0]
    assert entry["category"] == "performance"
    assert entry["affected_site_count"] == 2
    assert entry["highest_severity"] == "critical"
    assert [site["name"] for site in entry["sites"]] == ["Care Critical", "Fleet Warning"]
    assert [site["severity"] for site in entry["sites"]] == ["critical", "warning"]
    assert all(site["client"] == "Performance Account" for site in entry["sites"])
    safe = client.get("/api/risk-register", params={"client": "Safe Account"}).json()
    assert safe["site_count"] == safe["current_evidence_count"] == 1
    assert safe["status"] == "green"
    assert safe["entries"] == []
    unassigned = client.get("/api/risk-register", params={"client": "Unassigned"}).json()
    assert unassigned["site_count"] == unassigned["current_evidence_count"] == 1
    assert unassigned["status"] == "yellow"
    assert unassigned["entries"][0]["sites"][0]["name"] == "Unassigned Warning"
    assert client.get("/api/risk-register", params={"client": "Unknown Account"}).status_code == 404
    combined = client.get("/api/risk-register").json()
    assert combined["status"] == "red"
    assert combined["entries"][0]["affected_site_count"] == 3


@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("header_count", [0, 1, 2, 3])
def test_risk_register_uses_transport_aware_security_coverage(tmp_path, scheme, header_count):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            url=f"{scheme}://security-risk.example",
            security_header_count=str(header_count),
        ),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    security = client.get("/api/security").json()
    expected = "critical" if header_count < 2 else (
        "warning" if scheme == "http" or header_count == 2 else "covered"
    )
    assert security["sites"][0]["security_status"] == expected
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == {"critical": "red", "warning": "yellow", "covered": "green"}[expected]
    assert payload["category_count"] == int(expected != "covered")
    assert payload["critical_category_count"] == int(expected == "critical")
    assert payload["warning_category_count"] == int(expected == "warning")
    assert [entry["category"] for entry in payload["entries"]] == (
        ["security"] if expected != "covered" else []
    )
    if expected != "covered":
        entry = payload["entries"][0]
        assert entry["highest_severity"] == expected
        assert entry["affected_site_count"] == 1
        assert entry["sites"][0]["severity"] == expected
        assert entry["sites"][0]["score"] == original_snapshot["score"]
        if scheme == "http":
            assert entry["sites"][0]["recommended_action"].startswith("Serve the site over HTTPS")
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_risk_register_keeps_incomplete_http_security_evidence_unknown(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(url="http://incomplete-security.example"),
        follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get("/api/risk-register")
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["snapshot_gap_count"] == int(source == "snapshots")
    assert payload["care_check_gap_count"] == int(source == "care_checks")
    assert payload["category_count"] == payload["critical_category_count"] == 0
    assert payload["warning_category_count"] == 0
    assert payload["entries"] == []


def test_risk_register_scopes_transport_security_risks_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, account, headers in (
        ("HTTPS Covered", "https://covered-security.example", "Secure Account", 3),
        ("HTTP Warning", "http://http-warning.example", "HTTP Account", 3),
        ("HTTP Critical", "http://http-critical.example", "HTTP Account", 1),
        ("Unassigned HTTP", "http://unassigned-security.example", "", 3),
    ):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name, url=url, client=account, security_header_count=str(headers),
            ),
            follow_redirects=False,
        ).status_code == 303

    scoped = client.get("/api/risk-register", params={"client": "HTTP Account"})
    assert scoped.status_code == 200
    payload = scoped.json()
    assert payload["site_count"] == payload["current_evidence_count"] == 2
    assert payload["status"] == "red"
    assert payload["category_count"] == payload["critical_category_count"] == 1
    entry = payload["entries"][0]
    assert entry["category"] == "security"
    assert entry["affected_site_count"] == 2
    assert [site["name"] for site in entry["sites"]] == ["HTTP Critical", "HTTP Warning"]
    assert [site["severity"] for site in entry["sites"]] == ["critical", "warning"]
    assert all(site["client"] == "HTTP Account" for site in entry["sites"])
    covered = client.get("/api/risk-register", params={"client": "Secure Account"}).json()
    assert covered["status"] == "green"
    assert covered["entries"] == []
    unassigned = client.get("/api/risk-register", params={"client": "Unassigned"}).json()
    assert unassigned["status"] == "yellow"
    assert unassigned["entries"][0]["sites"][0]["name"] == "Unassigned HTTP"
    assert client.get("/api/risk-register", params={"client": "Unknown Account"}).status_code == 404
    combined = client.get("/api/risk-register").json()
    assert combined["entries"][0]["affected_site_count"] == 3


def test_api_risk_register_groups_current_risks_by_category(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Risk",
            url="https://critical-risk.example",
            client="Client Risk",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="7",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Risk",
            url="https://warning-risk.example",
            client="Client Risk",
            ssl_days="24",
            wp_updates="1",
            backup_age_hours="48",
            response_ms="900",
            security_header_count="2",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/risk-register")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["category_count"] == 6
    assert payload["critical_category_count"] == 6
    entries = {entry["category"]: entry for entry in payload["entries"]}
    assert entries["availability"]["affected_site_count"] == 1
    assert entries["availability"]["highest_severity"] == "critical"
    assert entries["availability"]["sites"][0]["name"] == "Critical Risk"
    assert entries["tls"]["affected_site_count"] == 2
    assert entries["tls"]["sites"][0]["severity"] == "critical"
    assert entries["tls"]["sites"][1]["severity"] == "warning"
    assert payload["status"] == "red"
    assert payload["site_count"] == 2
    assert payload["monitored_site_count"] == 2
    assert payload["current_evidence_count"] == 2
    assert payload["missing_snapshot_count"] == 0
    assert payload["stale_snapshot_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["risk_evidence_percent"] == 100
    assert entries["updates"]["sites"][0]["recommended_action"].startswith("Apply WordPress")
    assert entries["security"]["sites"][0]["score"] < entries["security"]["sites"][1]["score"]


def test_api_risk_register_fails_closed_on_missing_or_stale_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Risk Evidence",
            url="https://expired-risk-evidence.example",
            client="Client Risk Evidence",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="8",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Risk Evidence",
            "url": "https://missing-risk-evidence.example",
            "client": "Client Risk Evidence",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/risk-register")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["snapshot_freshness_threshold_hours"] == 168
    assert payload["site_count"] == 2
    assert payload["monitored_site_count"] == 1
    assert payload["current_evidence_count"] == 0
    assert payload["missing_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 1
    assert payload["unknown_count"] == 2
    assert payload["risk_evidence_percent"] == 0
    assert payload["category_count"] == 0
    assert payload["critical_category_count"] == 0
    assert payload["entries"] == []


def test_api_risk_register_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Critical Risk",
            url="https://unpaired-critical-risk.example",
            client="Client Risk Gap",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="8",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/risk-register")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["monitored_site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["missing_snapshot_count"] == 0
    assert payload["stale_snapshot_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["unknown_count"] == 1
    assert payload["risk_evidence_percent"] == 0
    assert payload["category_count"] == 0
    assert payload["critical_category_count"] == 0
    assert payload["warning_category_count"] == 0
    assert payload["entries"] == []


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("fleet_uptime", [True, False])
@pytest.mark.parametrize("http_status", [0, 200, 201, 203, 204, 206, 299, 302, 304, 503])
def test_maintenance_views_reconcile_current_paired_availability(
    tmp_path, path, fleet_uptime, http_status,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(uptime_ok=str(fleet_uptime).lower()),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = ?", (http_status,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    incident = not fleet_uptime or http_status not in (200, 203)
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == ("red" if incident else "green")
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == int(incident)
    assert payload[f"scheduled_{prefix}count"] == 0
    if path.endswith("windows"):
        sites = payload["sites"]
        if sites:
            assert sites[0]["maintenance_window"] == "immediate"
    else:
        assert [window["window"] for window in payload["windows"]] == (
            ["immediate"] if incident else []
        )
        sites = [site for window in payload["windows"] for site in window["sites"]]
    assert len(sites) == int(incident)
    if sites:
        assert sites[0]["reasons"] == ["site availability incident"]
        assert sites[0]["risk_count"] == 1
        assert sites[0]["score"] == original_snapshot["score"]
    # Planning must preserve both observations and the original fleet score.
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0]["http_status"] == http_status


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_maintenance_views_keep_incomplete_availability_out_of_planning(
    tmp_path, path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = 503")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["window_count"] == 0
    assert payload["sites" if path.endswith("windows") else "windows"] == []
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == 0
    assert payload[f"scheduled_{prefix}count"] == 0


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_prioritize_failed_paired_homepage(tmp_path, path):
    client = make_test_client(tmp_path)
    for name, updates, http_status in (
        ("Fleet Routine", 1, 200),
        ("Care Outage", 0, 503),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, wp_updates=str(updates)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set http_status = ? "
                "where site_id = (select id from sites where url = ?)",
                (http_status, url),
            )

    payload = client.get(path).json()
    sites = payload["sites"] if path.endswith("windows") else [
        site for window in payload["windows"] for site in window["sites"]
    ]
    assert [site["name"] for site in sites] == ["Care Outage", "Fleet Routine"]
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == payload[f"scheduled_{prefix}count"] == 1


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_scope_paired_availability_to_client(tmp_path, path):
    client = make_test_client(tmp_path)
    for account, http_status in (("Safe Account", 200), ("Outage Account", 503), ("", 204)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set http_status = ? "
                "where site_id = (select id from sites where url = ?)",
                (http_status, url),
            )

    for account, incident in (("Safe Account", False), ("Outage Account", True), ("Unassigned", True)):
        response = client.get(path, params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == ("red" if incident else "green")
        prefix = "" if path.endswith("windows") else "site_"
        assert payload[f"immediate_{prefix}count"] == int(incident)
        assert payload[f"scheduled_{prefix}count"] == 0
    assert client.get(path, params={"client": "Unknown Account"}).status_code == 404


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize(
    ("fleet_days", "care_days", "expected_window"),
    [
        (60, 60, "none"),
        (60, 31, "none"),
        (60, 30, "scheduled"),
        (60, 8, "scheduled"),
        (60, 7, "immediate"),
        (60, 0, "immediate"),
        (30, 60, "scheduled"),
        (7, 60, "immediate"),
        (0, 60, "immediate"),
        (8, 7, "immediate"),
    ],
)
def test_maintenance_views_reconcile_current_paired_certificate_lifetimes(
    tmp_path, path, fleet_days, care_days, expected_window,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(ssl_days=str(fleet_days)),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = ?", (care_days,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == {
        "none": "green", "scheduled": "yellow", "immediate": "red",
    }[expected_window]
    prefix = "" if path.endswith("windows") else "site_"
    for urgency in ("immediate", "scheduled"):
        assert payload[f"{urgency}_{prefix}count"] == int(expected_window == urgency)
    if path.endswith("windows"):
        sites = payload["sites"]
        if sites:
            assert sites[0]["maintenance_window"] == expected_window
    else:
        assert [window["window"] for window in payload["windows"]] == (
            [] if expected_window == "none" else [expected_window]
        )
        sites = [site for window in payload["windows"] for site in window["sites"]]
    assert len(sites) == int(expected_window != "none")
    if sites:
        assert sites[0]["reasons"] == ["TLS certificate renewal"]
        assert sites[0]["risk_count"] == 1
        assert sites[0]["score"] == original_snapshot["score"]
    # Reconciliation must not rewrite either recorded source or the fleet score.
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    care_check = client.get("/api/care-check-history").json()["care_checks"][0]
    assert care_check["ssl_days_remaining"] == care_days


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_maintenance_views_keep_conflicting_incomplete_certificates_out_of_planning(
    tmp_path, path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = 0")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["window_count"] == 0
    assert payload["sites" if path.endswith("windows") else "windows"] == []
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == 0
    assert payload[f"scheduled_{prefix}count"] == 0


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_prioritize_shorter_paired_certificate_lifetime(tmp_path, path):
    client = make_test_client(tmp_path)
    for name, fleet_days, care_days in (
        ("Fleet Scheduled", 30, 60),
        ("Care Immediate", 60, 7),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, ssl_days=str(fleet_days)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set ssl_days_remaining = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_days, url),
            )

    payload = client.get(path).json()
    sites = payload["sites"] if path.endswith("windows") else [
        site for window in payload["windows"] for site in window["sites"]
    ]
    assert [site["name"] for site in sites] == ["Care Immediate", "Fleet Scheduled"]
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == payload[f"scheduled_{prefix}count"] == 1


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_scope_conflicting_certificate_lifetimes_to_client(tmp_path, path):
    client = make_test_client(tmp_path)
    for account, care_days in (("Safe Account", 60), ("Renewal Account", 7), ("", 30)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set ssl_days_remaining = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_days, url),
            )

    for account, expected_window in (
        ("Safe Account", "none"), ("Renewal Account", "immediate"), ("unassigned", "scheduled"),
    ):
        response = client.get(path, params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == {
            "none": "green", "scheduled": "yellow", "immediate": "red",
        }[expected_window]
        prefix = "" if path.endswith("windows") else "site_"
        for urgency in ("immediate", "scheduled"):
            assert payload[f"{urgency}_{prefix}count"] == int(expected_window == urgency)


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("remove_last_site", [False, True])
def test_maintenance_views_empty_inventory_is_unverified(tmp_path, path, remove_last_site):
    client = make_test_client(tmp_path)
    if remove_last_site:
        url = "https://last-maintenance.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(url=url),
            follow_redirects=False,
        ).status_code == 303
        populated = client.get(path).json()
        assert populated["status"] == "green"
        assert populated["site_count"] == populated["current_evidence_count"] == 1
        assert populated["maintenance_evidence_percent"] == 100
        assert populated["window_count"] == 0
        assert client.delete("/sites", params={"url": url}).status_code == 200

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["client"] is None
    assert payload["maintenance_evidence_percent"] == 0
    assert payload["sites" if path.endswith("windows") else "windows"] == []
    for field in (
        "site_count", "monitored_site_count", "current_snapshot_count",
        "current_care_check_count", "current_evidence_count", "missing_snapshot_count",
        "stale_snapshot_count", "snapshot_gap_count", "care_check_gap_count",
        "monitoring_gap_count", "unknown_count", "window_count",
    ):
        assert payload[field] == 0, field
    prefix = "" if path.endswith("windows") else "site_"
    for urgency in ("immediate", "scheduled"):
        assert payload[f"{urgency}_{prefix}count"] == 0


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize(
    ("fleet_updates", "care_updates", "expected_window"),
    [
        (0, 0, "none"),
        (0, 1, "scheduled"),
        (0, 4, "scheduled"),
        (0, 5, "immediate"),
        (1, 5, "immediate"),
        (5, 1, "immediate"),
        (4, 0, "scheduled"),
        (5, 0, "immediate"),
    ],
)
def test_maintenance_views_reconcile_current_paired_update_backlogs(
    tmp_path, path, fleet_updates, care_updates, expected_window,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(wp_updates=str(fleet_updates)),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set update_count = ?", (care_updates,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == {
        "none": "green", "scheduled": "yellow", "immediate": "red",
    }[expected_window]
    prefix = "" if path.endswith("windows") else "site_"
    for urgency in ("immediate", "scheduled"):
        assert payload[f"{urgency}_{prefix}count"] == int(expected_window == urgency)
    if path.endswith("windows"):
        sites = payload["sites"]
        if sites:
            assert sites[0]["maintenance_window"] == expected_window
    else:
        assert [window["window"] for window in payload["windows"]] == (
            [] if expected_window == "none" else [expected_window]
        )
        sites = [site for window in payload["windows"] for site in window["sites"]]
    assert len(sites) == int(expected_window != "none")
    if sites:
        assert sites[0]["reasons"] == ["WordPress update backlog"]
        assert sites[0]["risk_count"] == 1
    # Planning must reconcile in memory, not rewrite the recorded fleet evidence.
    snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    assert snapshot["wp_updates"] == fleet_updates


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_maintenance_views_keep_conflicting_incomplete_updates_out_of_planning(
    tmp_path, path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set update_count = 5")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["window_count"] == 0
    assert payload["sites" if path.endswith("windows") else "windows"] == []
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == 0
    assert payload[f"scheduled_{prefix}count"] == 0


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_prioritize_larger_paired_update_backlog(tmp_path, path):
    client = make_test_client(tmp_path)
    for name, fleet_updates, care_updates in (
        ("Fleet Routine", 4, 0),
        ("Care Immediate", 0, 5),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, wp_updates=str(fleet_updates)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set update_count = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_updates, url),
            )

    payload = client.get(path).json()
    sites = payload["sites"] if path.endswith("windows") else [
        site for window in payload["windows"] for site in window["sites"]
    ]
    assert [site["name"] for site in sites] == ["Care Immediate", "Fleet Routine"]
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == payload[f"scheduled_{prefix}count"] == 1


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_scope_conflicting_update_backlogs_to_client(tmp_path, path):
    client = make_test_client(tmp_path)
    for account, care_updates in (("Safe Account", 0), ("Backlog Account", 5), ("", 4)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set update_count = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_updates, url),
            )

    for account, expected_window in (
        ("Safe Account", "none"), ("Backlog Account", "immediate"), ("unassigned", "scheduled"),
    ):
        response = client.get(path, params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == {
            "none": "green", "scheduled": "yellow", "immediate": "red",
        }[expected_window]
        prefix = "" if path.endswith("windows") else "site_"
        for urgency in ("immediate", "scheduled"):
            assert payload[f"{urgency}_{prefix}count"] == int(expected_window == urgency)


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize(
    ("fleet_age", "care_age", "expected_window"),
    [
        (24, 24, "none"),
        (24, 36, "none"),
        (24, 37, "scheduled"),
        (24, 72, "scheduled"),
        (24, 73, "immediate"),
        (24, 168, "immediate"),
        (36, 24, "none"),
        (37, 24, "scheduled"),
        (72, 24, "scheduled"),
        (73, 24, "immediate"),
    ],
)
def test_maintenance_views_reconcile_current_paired_backup_ages(
    tmp_path, path, fleet_age, care_age, expected_window,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours=str(fleet_age)),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = ?", (care_age,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == {
        "none": "green", "scheduled": "yellow", "immediate": "red",
    }[expected_window]
    prefix = "" if path.endswith("windows") else "site_"
    for urgency in ("immediate", "scheduled"):
        assert payload[f"{urgency}_{prefix}count"] == int(expected_window == urgency)
    if path.endswith("windows"):
        sites = payload["sites"]
        if sites:
            assert sites[0]["maintenance_window"] == expected_window
    else:
        assert [window["window"] for window in payload["windows"]] == (
            [] if expected_window == "none" else [expected_window]
        )
        sites = [site for window in payload["windows"] for site in window["sites"]]
    assert len(sites) == int(expected_window != "none")
    if sites:
        assert sites[0]["reasons"] == ["backup freshness verification"]
        assert sites[0]["risk_count"] == 1
        assert sites[0]["score"] == original_snapshot["score"]
    # Planning must preserve both recorded sources and the original fleet score.
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    care_check = client.get("/api/care-check-history").json()["care_checks"][0]
    assert care_check["backup_age_hours"] == care_age


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_maintenance_views_keep_conflicting_incomplete_backups_out_of_planning(
    tmp_path, path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = 168")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["window_count"] == 0
    assert payload["sites" if path.endswith("windows") else "windows"] == []
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == 0
    assert payload[f"scheduled_{prefix}count"] == 0


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_prioritize_older_paired_backup(tmp_path, path):
    client = make_test_client(tmp_path)
    for name, fleet_age, care_age in (
        ("Fleet Scheduled", 72, 24),
        ("Care Immediate", 24, 73),
    ):
        url = f"https://{name.lower().replace(' ', '-')}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, backup_age_hours=str(fleet_age)),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set backup_age_hours = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_age, url),
            )

    payload = client.get(path).json()
    sites = payload["sites"] if path.endswith("windows") else [
        site for window in payload["windows"] for site in window["sites"]
    ]
    assert [site["name"] for site in sites] == ["Care Immediate", "Fleet Scheduled"]
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == payload[f"scheduled_{prefix}count"] == 1


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_scope_conflicting_backup_ages_to_client(tmp_path, path):
    client = make_test_client(tmp_path)
    for account, care_age in (("Safe Account", 24), ("Backup Account", 73), ("", 72)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set backup_age_hours = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_age, url),
            )

    for account, expected_window in (
        ("Safe Account", "none"), ("Backup Account", "immediate"), ("unassigned", "scheduled"),
    ):
        response = client.get(path, params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == {
            "none": "green", "scheduled": "yellow", "immediate": "red",
        }[expected_window]
        prefix = "" if path.endswith("windows") else "site_"
        for urgency in ("immediate", "scheduled"):
            assert payload[f"{urgency}_{prefix}count"] == int(expected_window == urgency)
    assert client.get(path, params={"client": "Unknown Account"}).status_code == 404


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize(
    ("fleet_ms", "care_ms", "expected_window"),
    [
        (250, 250, "none"),
        (250, 750, "none"),
        (250, 751, "scheduled"),
        (250, 1500, "scheduled"),
        (250, 2501, "scheduled"),
        (750, 250, "none"),
        (751, 250, "scheduled"),
        (2501, 250, "scheduled"),
    ],
)
def test_maintenance_views_reconcile_current_paired_response_times(
    tmp_path, path, fleet_ms, care_ms, expected_window,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(response_ms=str(fleet_ms)),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = ?", (care_ms,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == ("green" if expected_window == "none" else "yellow")
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == 0
    assert payload[f"scheduled_{prefix}count"] == int(expected_window == "scheduled")
    if path.endswith("windows"):
        sites = payload["sites"]
        if sites:
            assert sites[0]["maintenance_window"] == expected_window
    else:
        assert [window["window"] for window in payload["windows"]] == (
            [] if expected_window == "none" else [expected_window]
        )
        sites = [site for window in payload["windows"] for site in window["sites"]]
    assert len(sites) == int(expected_window != "none")
    if sites:
        assert sites[0]["reasons"] == ["performance tuning"]
        assert sites[0]["risk_count"] == 1
        assert sites[0]["score"] == original_snapshot["score"]
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    care_check = client.get("/api/care-check-history").json()["care_checks"][0]
    assert care_check["latency_ms"] == care_ms


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_maintenance_views_keep_conflicting_incomplete_latency_out_of_planning(
    tmp_path, path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = 2501")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["window_count"] == 0
    assert payload["sites" if path.endswith("windows") else "windows"] == []
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == payload[f"scheduled_{prefix}count"] == 0


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_scope_conflicting_response_times_to_client(tmp_path, path):
    client = make_test_client(tmp_path)
    for account, care_ms in (("Fast Account", 750), ("Slow Account", 751), ("", 2501)):
        url = f"https://{account.lower().replace(' ', '-') or 'unassigned'}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=account or "Unassigned", url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set latency_ms = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_ms, url),
            )

    for account, expected_count in (("Fast Account", 0), ("Slow Account", 1), ("unassigned", 1)):
        response = client.get(path, params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["status"] == ("yellow" if expected_count else "green")
        prefix = "" if path.endswith("windows") else "site_"
        assert payload[f"immediate_{prefix}count"] == 0
        assert payload[f"scheduled_{prefix}count"] == expected_count
    assert client.get(path, params={"client": "Unknown Account"}).status_code == 404


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("scheme", ["http", "https"])
@pytest.mark.parametrize("header_count", [0, 1, 2, 3])
def test_maintenance_views_use_transport_aware_security_coverage(
    tmp_path, path, scheme, header_count,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            url=f"{scheme}://maintenance-security.example",
            security_header_count=str(header_count),
        ),
        follow_redirects=False,
    ).status_code == 303
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    security = client.get("/api/security").json()
    needs_work = security["sites"][0]["security_status"] != "covered"
    assert needs_work == (scheme == "http" or header_count < 3)
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["status"] == ("yellow" if needs_work else "green")
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == 0
    assert payload[f"scheduled_{prefix}count"] == int(needs_work)
    if path.endswith("windows"):
        sites = payload["sites"]
        if sites:
            assert sites[0]["maintenance_window"] == "scheduled"
    else:
        assert [window["window"] for window in payload["windows"]] == (
            ["scheduled"] if needs_work else []
        )
        sites = [site for window in payload["windows"] for site in window["sites"]]
    assert len(sites) == int(needs_work)
    if sites:
        assert sites[0]["reasons"] == [
            "HTTPS enablement and security header hardening"
            if scheme == "http" else "security header hardening"
        ]
        assert sites[0]["risk_count"] == 1
        assert sites[0]["score"] == original_snapshot["score"]
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_maintenance_views_keep_incomplete_http_security_out_of_planning(
    tmp_path, path, source, freshness,
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(url="http://incomplete-maintenance-security.example"),
        follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    response = client.get(path)
    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert payload["snapshot_gap_count"] == int(source == "snapshots")
    assert payload["care_check_gap_count"] == int(source == "care_checks")
    assert payload["window_count"] == 0
    assert payload["sites" if path.endswith("windows") else "windows"] == []
    prefix = "" if path.endswith("windows") else "site_"
    assert payload[f"immediate_{prefix}count"] == payload[f"scheduled_{prefix}count"] == 0


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_scope_transport_security_work_to_client(tmp_path, path):
    client = make_test_client(tmp_path)
    for name, url, account, headers in (
        ("HTTPS Covered", "https://covered-maintenance.example", "Secure Account", 3),
        ("HTTP Warning", "http://warning-maintenance.example", "HTTP Account", 3),
        ("HTTP Critical", "http://critical-maintenance.example", "HTTP Account", 1),
        ("Unassigned HTTP", "http://unassigned-maintenance.example", "", 3),
    ):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name, url=url, client=account, security_header_count=str(headers),
            ),
            follow_redirects=False,
        ).status_code == 303

    for account, expected_count in (("Secure Account", 0), ("HTTP Account", 2), ("Unassigned", 1)):
        response = client.get(path, params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == max(expected_count, 1)
        assert payload["status"] == ("yellow" if expected_count else "green")
        prefix = "" if path.endswith("windows") else "site_"
        assert payload[f"immediate_{prefix}count"] == 0
        assert payload[f"scheduled_{prefix}count"] == expected_count
        sites = payload["sites"] if path.endswith("windows") else [
            site for window in payload["windows"] for site in window["sites"]
        ]
        assert len(sites) == expected_count
        assert all(site["client"] == account for site in sites)
        assert all("HTTPS enablement" in site["reasons"][0] for site in sites)
    assert client.get(path, params={"client": "Unknown Account"}).status_code == 404


def test_api_maintenance_windows_prioritizes_sites_needing_safe_work_windows(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Emergency Updates",
            url="https://emergency-updates.example",
            client="Client Work",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="8",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Routine Updates",
            url="https://routine-updates.example",
            client="Client Work",
            ssl_days="24",
            wp_updates="2",
            backup_age_hours="48",
            response_ms="900",
            security_header_count="2",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Steady Site", url="https://steady.example"),
        follow_redirects=False,
    )

    response = client.get("/api/maintenance-windows")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 3
    assert payload["window_count"] == 2
    assert payload["immediate_count"] == 1
    assert [site["name"] for site in payload["sites"]] == ["Emergency Updates", "Routine Updates"]
    assert payload["sites"][0]["maintenance_window"] == "immediate"
    assert payload["sites"][0]["risk_count"] >= payload["sites"][1]["risk_count"]
    assert "Take a verified backup" in payload["sites"][0]["recommended_action"]
    assert payload["sites"][1]["maintenance_window"] == "scheduled"
    assert "Plan a routine maintenance window" in payload["sites"][1]["recommended_action"]


def test_api_maintenance_calendar_groups_work_by_window(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Emergency Storefront",
            url="https://emergency.example",
            client="Client Emergency",
            uptime_ok="false",
            ssl_days="5",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2600",
            security_header_count="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Routine Blog",
            url="https://routine.example",
            client="Client Routine",
            wp_updates="2",
            response_ms="900",
            security_header_count="2",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Healthy Site", url="https://healthy-calendar.example", client="Client Healthy"),
        follow_redirects=False,
    )

    response = client.get("/api/maintenance-calendar")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["site_count"] == 3
    assert payload["window_count"] == 2
    assert [window["window"] for window in payload["windows"]] == ["immediate", "scheduled"]
    immediate = payload["windows"][0]
    assert immediate["label"] == "Immediate maintenance"
    assert immediate["site_count"] == 1
    assert immediate["client_count"] == 1
    assert immediate["total_risk_count"] >= 5
    assert immediate["top_site"] == "Emergency Storefront"
    assert immediate["recommended_action"].startswith("Take a verified backup")
    assert immediate["sites"][0]["reasons"][0] == "site availability incident"
    scheduled = payload["windows"][1]
    assert scheduled["label"] == "Scheduled maintenance"
    assert scheduled["site_count"] == 1
    assert scheduled["top_site"] == "Routine Blog"
    assert scheduled["recommended_action"].startswith("Plan a routine maintenance window")


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_scope_work_and_evidence_to_client(tmp_path, path):
    client = make_test_client(tmp_path)
    for name, url, account, updates, uptime in (
        ("Alpha Routine", "https://alpha-maintenance-filter.example", "Client Alpha", "2", "true"),
        ("Beta Emergency", "https://beta-maintenance-filter.example", "Client Beta", "0", "false"),
        ("Unassigned Routine", "https://unassigned-maintenance-filter.example", "", "3", "true"),
    ):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, client=account, wp_updates=updates, uptime_ok=uptime),
            follow_redirects=False,
        ).status_code == 303
    assert client.post(
        "/sites",
        data={"name": "Alpha Missing", "url": "https://alpha-missing-maintenance-filter.example", "client": "Client Alpha"},
        follow_redirects=False,
    ).status_code == 303

    unfiltered = client.get(path).json()
    assert unfiltered["client"] is None
    assert unfiltered["site_count"] == 4
    assert unfiltered["window_count"] == (3 if path.endswith("windows") else 2)

    alpha_response = client.get(path, params={"client": "  Client Alpha  "})
    assert alpha_response.status_code == 200
    alpha = alpha_response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["site_count"] == 2
    assert alpha["monitored_site_count"] == 1
    assert alpha["current_snapshot_count"] == 1
    assert alpha["current_care_check_count"] == 1
    assert alpha["current_evidence_count"] == 1
    assert alpha["missing_snapshot_count"] == 1
    assert alpha["monitoring_gap_count"] == 1
    assert alpha["maintenance_evidence_percent"] == 50
    assert alpha["status"] == "yellow"
    assert alpha["window_count"] == 1
    if path.endswith("windows"):
        assert [site["name"] for site in alpha["sites"]] == ["Alpha Routine"]
    else:
        assert alpha["windows"][0]["window"] == "scheduled"
        assert [site["name"] for site in alpha["windows"][0]["sites"]] == ["Alpha Routine"]

    beta = client.get(path, params={"client": "Client Beta"}).json()
    assert beta["site_count"] == 1
    assert beta["status"] == "red"
    assert beta["window_count"] == 1
    assert beta["monitoring_gap_count"] == 0
    unassigned = client.get(path, params={"client": "unassigned"}).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["site_count"] == 1
    assert unassigned["window_count"] == 1


@pytest.mark.parametrize("path", ["/api/maintenance-windows", "/api/maintenance-calendar"])
def test_maintenance_views_reject_unknown_client_instead_of_reporting_green(tmp_path, path):
    client = make_test_client(tmp_path)
    client.post(
        "/sites",
        data={"name": "Known", "url": "https://known-maintenance.example", "client": "Known Client"},
        follow_redirects=False,
    )
    response = client.get(path, params={"client": "Unknown Client"})
    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


def test_maintenance_views_fail_closed_on_missing_or_stale_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current Routine Work",
            url="https://current-maintenance.example",
            wp_updates="2",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Expired Emergency Evidence",
            url="https://expired-maintenance.example",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="8",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Maintenance Evidence",
            "url": "https://missing-maintenance.example",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://expired-maintenance.example"),
        )

    windows = client.get("/api/maintenance-windows").json()
    calendar = client.get("/api/maintenance-calendar").json()

    for payload in (windows, calendar):
        assert payload["status"] == "yellow"
        assert payload["snapshot_freshness_threshold_hours"] == 168
        assert payload["site_count"] == 3
        assert payload["monitored_site_count"] == 2
        assert payload["current_evidence_count"] == 1
        assert payload["missing_snapshot_count"] == 1
        assert payload["stale_snapshot_count"] == 1
        assert payload["unknown_count"] == 2
        assert payload["maintenance_evidence_percent"] == 33
        assert payload["window_count"] == 1

    assert windows["immediate_count"] == 0
    assert windows["scheduled_count"] == 1
    assert [site["name"] for site in windows["sites"]] == ["Current Routine Work"]
    assert calendar["immediate_site_count"] == 0
    assert calendar["scheduled_site_count"] == 1
    assert [window["window"] for window in calendar["windows"]] == ["scheduled"]
    assert calendar["windows"][0]["sites"][0]["name"] == "Current Routine Work"


def test_maintenance_views_require_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Emergency Work",
            url="https://unpaired-maintenance.example",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="8",
            backup_age_hours="120",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    windows = client.get("/api/maintenance-windows").json()
    calendar = client.get("/api/maintenance-calendar").json()

    for payload in (windows, calendar):
        assert payload["status"] == "yellow"
        assert payload["site_count"] == 1
        assert payload["monitored_site_count"] == 1
        assert payload["current_snapshot_count"] == 1
        assert payload["current_care_check_count"] == 0
        assert payload["current_evidence_count"] == 0
        assert payload["missing_snapshot_count"] == 0
        assert payload["stale_snapshot_count"] == 0
        assert payload["snapshot_gap_count"] == 0
        assert payload["care_check_gap_count"] == 1
        assert payload["monitoring_gap_count"] == 1
        assert payload["unknown_count"] == 1
        assert payload["maintenance_evidence_percent"] == 0
        assert payload["window_count"] == 0

    assert windows["immediate_count"] == 0
    assert windows["scheduled_count"] == 0
    assert windows["sites"] == []
    assert calendar["immediate_site_count"] == 0
    assert calendar["scheduled_site_count"] == 0
    assert calendar["windows"] == []


def test_api_slo_empty_inventory_does_not_claim_full_compliance(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/slo")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 0
    assert payload["paired_coverage_percent"] == 0
    assert payload["objective_count"] == 6
    assert payload["at_risk_count"] == 0
    assert payload["worst_objective"] is None
    assert all(
        objective["met_count"] == objective["miss_count"] == 0
        and objective["compliance_percent"] is None
        and objective["status"] == "unknown"
        for objective in payload["objectives"]
    )


@pytest.mark.parametrize(
    ("uptime_ok", "http_status", "expected_met"),
    [("true", status, 0) for status in [0, 201, 204, 206, 299, 302, 304, 404, 503]]
    + [("true", 200, 1), ("true", 203, 1), ("false", 200, 0), ("false", 203, 0)],
)
def test_api_slo_reconciles_paired_homepage_evidence(
    tmp_path, uptime_ok, http_status, expected_met
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(uptime_ok=uptime_ok),
        follow_redirects=False,
    ).status_code == 303
    # Independently imported observations can disagree despite current timestamps.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = ?", (http_status,))

    response = client.get("/api/slo")
    assert response.status_code == 200
    payload = response.json()
    objectives = {row["name"]: row for row in payload["objectives"]}
    availability = objectives["availability"]
    assert availability["met_count"] == expected_met
    assert availability["miss_count"] == 1 - expected_met
    assert availability["compliance_percent"] == expected_met * 100.0
    assert availability["status"] == ("healthy" if expected_met else "at_risk")
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert objectives["monitoring"]["met_count"] == 1
    assert client.get("/api/availability").json()["available_count"] == expected_met


def test_api_slo_scopes_conflicting_homepage_evidence_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account in ["Healthy Account", "Failed Account"]:
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=account,
                url=f"https://{account.split()[0].lower()}-slo-paired.example",
                client=account,
            ),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set http_status = 503 where site_id = "
            "(select id from sites where client = ?)",
            ("Failed Account",),
        )

    for account, expected_met, expected_miss in [
        (None, 1, 1), ("Healthy Account", 1, 0), ("Failed Account", 0, 1),
    ]:
        response = client.get("/api/slo", params={"client": account} if account else {})
        assert response.status_code == 200
        payload = response.json()
        availability = next(row for row in payload["objectives"] if row["name"] == "availability")
        assert availability["met_count"] == expected_met
        assert availability["miss_count"] == expected_miss
        assert payload["current_evidence_count"] == expected_met + expected_miss
        assert payload["monitoring_gap_count"] == 0


@pytest.mark.parametrize(
    ("snapshot_days", "care_days", "expected_met"),
    [(60, 0, 0), (60, 13, 0), (13, 60, 0), (0, 60, 0),
     (14, 14, 1), (60, 14, 1), (14, 60, 1)],
)
def test_api_slo_reconciles_paired_certificate_expiry(
    tmp_path, snapshot_days, care_days, expected_met
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(ssl_days=str(snapshot_days)),
        follow_redirects=False,
    ).status_code == 303
    # Current independently imported observations can disagree about expiry.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = ?", (care_days,))

    response = client.get("/api/slo")
    assert response.status_code == 200
    payload = response.json()
    objectives = {row["name"]: row for row in payload["objectives"]}
    tls = objectives["tls"]
    assert tls["met_count"] == expected_met
    assert tls["miss_count"] == 1 - expected_met
    assert tls["compliance_percent"] == expected_met * 100.0
    assert tls["status"] == ("healthy" if expected_met else "at_risk")
    assert tls["threshold"] == ">= 14 days remaining"
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert objectives["monitoring"]["met_count"] == 1


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "2999-01-01 00:00:00"])
def test_api_slo_suppresses_untrusted_paired_certificate_expiry(tmp_path, source, timestamp):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(f"update {source} set {column} = ?", (timestamp,))

    payload = client.get("/api/slo").json()
    tls = next(row for row in payload["objectives"] if row["name"] == "tls")
    assert tls["met_count"] == 0
    assert tls["miss_count"] == 1
    assert tls["status"] == "at_risk"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1


def test_api_slo_scopes_conflicting_certificate_evidence_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account in ["Renewed Account", "Expired Account"]:
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=account,
                url=f"https://{account.split()[0].lower()}-slo-tls.example",
                client=account,
            ),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set ssl_days_remaining = 0 where site_id = "
            "(select id from sites where client = ?)",
            ("Expired Account",),
        )

    for account, expected_met, expected_miss in [
        (None, 1, 1), ("Renewed Account", 1, 0), ("Expired Account", 0, 1),
    ]:
        response = client.get("/api/slo", params={"client": account} if account else {})
        assert response.status_code == 200
        payload = response.json()
        tls = next(row for row in payload["objectives"] if row["name"] == "tls")
        assert tls["met_count"] == expected_met
        assert tls["miss_count"] == expected_miss
        assert payload["current_evidence_count"] == expected_met + expected_miss
        assert payload["monitoring_gap_count"] == 0


@pytest.mark.parametrize(
    ("snapshot_age", "care_age", "expected_met"),
    [(24, 73, 0), (73, 24, 0), (73, 73, 0), (72, 72, 1),
     (24, 72, 1), (72, 24, 1), (0, 0, 1)],
)
def test_api_slo_reconciles_paired_backup_freshness(
    tmp_path, snapshot_age, care_age, expected_met
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours=str(snapshot_age)),
        follow_redirects=False,
    ).status_code == 303
    # Current independently imported observations can disagree about backup age.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = ?", (care_age,))

    response = client.get("/api/slo")
    assert response.status_code == 200
    payload = response.json()
    objectives = {row["name"]: row for row in payload["objectives"]}
    backups = objectives["backups"]
    assert backups["met_count"] == expected_met
    assert backups["miss_count"] == 1 - expected_met
    assert backups["compliance_percent"] == expected_met * 100.0
    assert backups["status"] == ("healthy" if expected_met else "at_risk")
    assert backups["threshold"] == "<= 72 hours old"
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert objectives["monitoring"]["met_count"] == 1


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("timestamp", [None, "2000-01-01 00:00:00", "invalid", "2999-01-01 00:00:00"])
def test_api_slo_suppresses_untrusted_paired_backup_freshness(tmp_path, source, timestamp):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        if timestamp is None:
            con.execute(f"delete from {source}")
        else:
            con.execute(f"update {source} set {column} = ?", (timestamp,))

    payload = client.get("/api/slo").json()
    backups = next(row for row in payload["objectives"] if row["name"] == "backups")
    assert backups["met_count"] == 0
    assert backups["miss_count"] == 1
    assert backups["status"] == "at_risk"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1


def test_api_slo_scopes_conflicting_backup_evidence_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account in ["Fresh Account", "Overdue Account", ""]:
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=account or "Unassigned Site",
                url=f"https://{(account or 'unassigned').split()[0].lower()}-slo-backup.example",
                client=account,
            ),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set backup_age_hours = 73 where site_id = "
            "(select id from sites where client = ?)",
            ("Overdue Account",),
        )

    for account, expected_met, expected_miss in [
        (None, 2, 1), ("Fresh Account", 1, 0), ("Overdue Account", 0, 1),
        ("Unassigned", 1, 0),
    ]:
        response = client.get("/api/slo", params={"client": account} if account else {})
        assert response.status_code == 200
        payload = response.json()
        backups = next(row for row in payload["objectives"] if row["name"] == "backups")
        assert backups["met_count"] == expected_met
        assert backups["miss_count"] == expected_miss
        assert payload["current_evidence_count"] == expected_met + expected_miss
        assert payload["monitoring_gap_count"] == 0


@pytest.mark.parametrize(
    ("snapshot_ms", "care_ms", "expected_met"),
    [(250, 1501, 0), (1501, 250, 0), (1501, 1501, 0), (1500, 1500, 1),
     (250, 1500, 1), (1500, 250, 1), (0, 0, 1)],
)
def test_api_slo_reconciles_paired_response_times(
    tmp_path, snapshot_ms, care_ms, expected_met
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(response_ms=str(snapshot_ms)),
        follow_redirects=False,
    ).status_code == 303
    # Current independently imported observations can disagree about latency.
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = ?", (care_ms,))

    response = client.get("/api/slo")
    assert response.status_code == 200
    payload = response.json()
    objectives = {row["name"]: row for row in payload["objectives"]}
    performance = objectives["performance"]
    assert performance["met_count"] == expected_met
    assert performance["miss_count"] == 1 - expected_met
    assert performance["compliance_percent"] == expected_met * 100.0
    assert performance["status"] == ("healthy" if expected_met else "at_risk")
    assert performance["threshold"] == "<= 1500 ms"
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert objectives["monitoring"]["met_count"] == 1


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("timestamp", [None, "2000-01-01 00:00:00", "invalid", "2999-01-01 00:00:00"])
def test_api_slo_suppresses_untrusted_paired_response_times(tmp_path, source, timestamp):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        if timestamp is None:
            con.execute(f"delete from {source}")
        else:
            con.execute(f"update {source} set {column} = ?", (timestamp,))

    payload = client.get("/api/slo").json()
    performance = next(row for row in payload["objectives"] if row["name"] == "performance")
    assert performance["met_count"] == 0
    assert performance["miss_count"] == 1
    assert performance["status"] == "at_risk"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1


def test_api_slo_scopes_conflicting_response_times_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for account in ["Fast Account", "Slow Account", ""]:
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=account or "Unassigned Site",
                url=f"https://{(account or 'unassigned').split()[0].lower()}-slo-latency.example",
                client=account,
            ),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set latency_ms = 1501 where site_id = "
            "(select id from sites where client = ?)",
            ("Slow Account",),
        )

    for account, expected_met, expected_miss in [
        (None, 2, 1), ("Fast Account", 1, 0), ("Slow Account", 0, 1),
        ("Unassigned", 1, 0),
    ]:
        response = client.get("/api/slo", params={"client": account} if account else {})
        assert response.status_code == 200
        payload = response.json()
        performance = next(row for row in payload["objectives"] if row["name"] == "performance")
        assert performance["met_count"] == expected_met
        assert performance["miss_count"] == expected_miss
        assert payload["current_evidence_count"] == expected_met + expected_miss
        assert payload["monitoring_gap_count"] == 0


def test_api_slo_returns_service_objective_compliance(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Healthy SLO", url="https://healthy-slo.example"),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Risky SLO",
            url="https://risky-slo.example",
            uptime_ok="false",
            ssl_days="5",
            backup_age_hours="96",
            response_ms="2200",
            security_header_count="1",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/slo")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["site_count"] == 2
    assert payload["current_snapshot_count"] == 2
    assert payload["current_care_check_count"] == 2
    assert payload["current_evidence_count"] == 2
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["paired_coverage_percent"] == 100
    assert payload["objective_count"] == 6
    assert payload["at_risk_count"] == 5
    assert payload["worst_objective"]["compliance_percent"] == 50.0
    objectives = {objective["name"]: objective for objective in payload["objectives"]}
    assert objectives["availability"] == {
        "name": "availability",
        "label": "Sites reachable",
        "threshold": "site reachable",
        "met_count": 1,
        "miss_count": 1,
        "compliance_percent": 50.0,
        "status": "at_risk",
    }
    assert objectives["tls"]["threshold"] == ">= 14 days remaining"
    assert objectives["backups"]["threshold"] == "<= 72 hours old"
    assert objectives["performance"]["threshold"] == "<= 1500 ms"
    assert objectives["security"]["threshold"] == ">= 2 core headers"
    assert objectives["monitoring"] == {
        "name": "monitoring",
        "label": "Current monitoring evidence",
        "threshold": "paired snapshot and care check <= 168 hours old",
        "met_count": 2,
        "miss_count": 0,
        "compliance_percent": 100.0,
        "status": "healthy",
    }


def test_api_slo_client_filter_scopes_denominator_and_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Healthy Account", url="https://slo-healthy.example", client="Healthy Account"
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Other Account", url="https://slo-other.example", client="Other Account",
            uptime_ok="false", ssl_days="3",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={"name": "Unassigned SLO", "url": "https://slo-unassigned.example"},
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set checked_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://slo-other.example"),
        )

    fleet = client.get("/api/slo").json()
    healthy = client.get("/api/slo", params={"client": " Healthy Account "}).json()
    other = client.get("/api/slo", params={"client": "Other Account"}).json()
    unassigned = client.get("/api/slo", params={"client": "unassigned"}).json()

    assert fleet["site_count"] == 3
    assert fleet["client"] is None
    assert healthy["client"] == "Healthy Account"
    assert healthy["site_count"] == healthy["current_evidence_count"] == 1
    assert healthy["at_risk_count"] == 0
    assert all(row["met_count"] == 1 for row in healthy["objectives"])
    assert other["site_count"] == other["monitored_site_count"] == 1
    assert other["current_snapshot_count"] == 1
    assert other["current_care_check_count"] == other["current_evidence_count"] == 0
    assert other["monitoring_gap_count"] == 1
    assert all(row["met_count"] == 0 for row in other["objectives"])
    assert unassigned["client"] == "Unassigned"
    assert unassigned["site_count"] == unassigned["monitoring_gap_count"] == 1
    assert unassigned["current_evidence_count"] == 0
    assert client.get("/api/slo", params={"client": " "}).status_code == 422
    assert client.get("/api/slo", params={"client": "Missing Account"}).status_code == 404


def test_api_slo_fails_closed_when_monitoring_evidence_is_missing_or_stale(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale SLO Evidence",
            url="https://stale-slo-evidence.example",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={"name": "Missing SLO Evidence", "url": "https://missing-slo-evidence.example"},
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/slo").json()

    assert payload["site_count"] == 2
    assert payload["monitored_site_count"] == 1
    assert payload["current_snapshot_count"] == 0
    assert payload["current_care_check_count"] == 1
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 2
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 2
    assert payload["paired_coverage_percent"] == 0
    assert payload["at_risk_count"] == 6
    objectives = {objective["name"]: objective for objective in payload["objectives"]}
    assert set(objectives) == {"availability", "tls", "backups", "performance", "security", "monitoring"}
    for objective in objectives.values():
        assert objective["met_count"] == 0
        assert objective["miss_count"] == 2
        assert objective["compliance_percent"] == 0.0
        assert objective["status"] == "at_risk"
    assert payload["worst_objective"] == objectives["availability"]


def test_api_slo_requires_current_paired_care_check_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care SLO Evidence",
            url="https://stale-care-slo-evidence.example",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/slo").json()

    assert payload["site_count"] == 1
    assert payload["monitored_site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["paired_coverage_percent"] == 0
    assert payload["at_risk_count"] == 6
    for objective in payload["objectives"]:
        assert objective["met_count"] == 0
        assert objective["miss_count"] == 1
        assert objective["compliance_percent"] == 0.0
        assert objective["status"] == "at_risk"


def test_api_remediation_plan_groups_actions_by_operational_timing(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Immediate Fix",
            url="https://immediate-fix.example",
            client="Client Immediate",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Scheduled Fix",
            url="https://scheduled-fix.example",
            client="Client Scheduled",
            wp_updates="2",
            response_ms="900",
            security_header_count="2",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/remediation-plan")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["action_count"] >= 5
    assert payload["immediate_count"] >= 1
    assert payload["scheduled_count"] >= 1
    assert payload["watch_count"] >= 1
    assert [bucket["bucket"] for bucket in payload["buckets"]] == ["immediate", "scheduled", "watch"]
    immediate = payload["buckets"][0]
    scheduled = payload["buckets"][1]
    assert immediate["label"] == "Immediate remediation"
    assert immediate["actions"][0]["site"] == "Immediate Fix"
    assert immediate["actions"][0]["due"] == "today"
    assert scheduled["label"] == "Scheduled maintenance"
    assert scheduled["actions"][0]["due"] == "next maintenance window"


def test_api_remediation_plan_surfaces_missing_and_stale_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Plan Site",
            url="https://stale-plan.example",
            client="Client Plan Gap",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Plan Site",
            "url": "https://missing-plan.example",
            "client": "Client Plan Gap",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/remediation-plan").json()

    assert payload["status"] == "yellow"
    assert payload["current_action_count"] == 0
    assert payload["action_count"] == 2
    assert payload["monitoring_count"] == 2
    assert payload["monitoring_gap_count"] == 2
    assert payload["missing_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 1
    assert [bucket["bucket"] for bucket in payload["buckets"]] == ["monitoring"]
    monitoring = payload["buckets"][0]
    assert monitoring["label"] == "Monitoring evidence"
    assert monitoring["action_count"] == 2
    assert [action["site"] for action in monitoring["actions"]] == [
        "Missing Plan Site",
        "Stale Plan Site",
    ]
    assert [action["snapshot_freshness"] for action in monitoring["actions"]] == [
        "missing",
        "stale",
    ]
    assert all(action["score"] is None for action in monitoring["actions"])
    assert all(action["due"] == "before relying on site health" for action in monitoring["actions"])


def test_api_remediation_plan_surfaces_missing_and_stale_care_check_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Missing Care Plan Site",
            url="https://missing-care-plan.example",
            client="Client Care Plan Gap",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Plan Site",
            url="https://stale-care-plan.example",
            client="Client Care Plan Gap",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "delete from care_checks where site_id = (select id from sites where url = ?)",
            ("https://missing-care-plan.example",),
        )
        con.execute(
            "update care_checks set checked_at = ? where site_id = (select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-care-plan.example"),
        )

    payload = client.get("/api/remediation-plan").json()

    assert payload["status"] == "yellow"
    assert payload["current_action_count"] == 0
    assert payload["action_count"] == 2
    assert payload["current_snapshot_count"] == 2
    assert payload["missing_snapshot_count"] == 0
    assert payload["stale_snapshot_count"] == 0
    assert payload["current_care_check_count"] == 0
    assert payload["missing_care_check_count"] == 1
    assert payload["stale_care_check_count"] == 1
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 2
    monitoring = payload["buckets"][0]
    assert monitoring["bucket"] == "monitoring"
    assert [action["site"] for action in monitoring["actions"]] == [
        "Missing Care Plan Site",
        "Stale Care Plan Site",
    ]
    assert [action["snapshot_freshness"] for action in monitoring["actions"]] == [
        "current",
        "current",
    ]
    assert [action["care_check_freshness"] for action in monitoring["actions"]] == [
        "missing",
        "stale",
    ]
    assert [action["message"] for action in monitoring["actions"]] == [
        "Care check evidence is missing.",
        "Care check evidence is stale.",
    ]
    assert monitoring["actions"][0]["recommended_action"] == (
        "Capture an initial care check before relying on site health."
    )
    assert monitoring["actions"][1]["recommended_action"] == (
        "Capture a fresh care check before relying on site health."
    )


@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status"),
    [
        (64, "green", "red"),
        (65, "green", "yellow"),
        (84, "green", "yellow"),
        (85, "green", "green"),
        (100, "yellow", "yellow"),
        (100, "red", "red"),
    ],
)
def test_api_client_digest_reconciles_current_care_score_and_status(
    tmp_path, care_score, care_status, expected_status
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(client="Z Risk"), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = ?, status = ?, actions_json = '[]'",
            (care_score, care_status),
        )
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(url="https://healthy-digest.example", client="A Healthy"),
        follow_redirects=False,
    ).status_code == 303
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]

    response = client.get("/api/client-digest")
    assert response.status_code == 200
    payload = response.json()
    digest = next(row for row in payload["clients"] if row["client"] == "Z Risk")
    account = next(row for row in client.get("/api/clients").json()["clients"] if row["client"] == "Z Risk")
    assert digest["status"] == account["status"] == expected_status
    assert digest["current_evidence_count"] == 1
    assert digest["monitoring_gap_count"] == 0
    assert digest["average_score"] == digest["observed_average_score"] == 100
    assert payload[f"{expected_status}_count"] == (2 if expected_status == "green" else 1)
    assert [row["client"] for row in payload["clients"]] == (
        ["A Healthy", "Z Risk"] if expected_status == "green" else ["Z Risk", "A Healthy"]
    )
    site = digest["sites"][0]
    assert site["status"] == expected_status
    assert site["score"] == site["observed_score"] == 100
    assert site["observed_status"] == "green"
    assert site["critical_alerts"] == site["observed_critical_alerts"] == 0
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize(
    ("fleet_score", "alerts", "expected_status"),
    [
        (64, "[]", "red"),
        (84, "[]", "yellow"),
        (100, '[{"severity":"warning","message":"Review site"}]', "yellow"),
        (100, '[{"severity":"critical","message":"Review site"}]', "red"),
    ],
)
def test_api_client_digest_preserves_current_fleet_findings_over_green_care(
    tmp_path, fleet_score, alerts, expected_status
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set score = ?, alerts_json = ?", (fleet_score, alerts))

    payload = client.get("/api/client-digest").json()
    assert payload["clients"][0]["status"] == expected_status
    site = payload["clients"][0]["sites"][0]
    assert site["status"] == expected_status
    assert site["score"] == site["observed_score"] == fleet_score
    assert site["observed_status"] == ("green" if fleet_score == 100 else expected_status)


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_client_digest_keeps_incomplete_care_risk_out_of_current_status(
    tmp_path, source, freshness
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 64, status = 'green', actions_json = '[]'")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/client-digest").json()
    assert payload["yellow_count"] == 1
    assert payload["red_count"] == payload["green_count"] == 0
    digest = payload["clients"][0]
    assert digest["status"] == "yellow"
    assert digest["current_evidence_count"] == digest["open_action_count"] == 0
    assert digest["monitoring_gap_count"] == 1
    assert digest["average_score"] is None
    site = digest["sites"][0]
    assert site["status"] == "unknown"
    assert site["score"] is None
    assert site["critical_alerts"] == 0
    assert site["coverage_status"] == "gap"
    assert site["observed_score"] == (None if source == "snapshots" and freshness == "missing" else 100)
    assert site["observed_status"] == (None if source == "snapshots" and freshness == "missing" else "green")


def test_api_client_digest_returns_account_checkin_summaries(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Client Site",
            url="https://critical-client.example",
            client="Client Critical",
            uptime_ok="false",
            ssl_days="4",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Healthy Client Site",
            url="https://healthy-client.example",
            client="Client Healthy",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/client-digest")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["client_count"] == 2
    assert payload["red_count"] == 1
    assert payload["green_count"] == 1
    assert [row["client"] for row in payload["clients"]] == ["Client Critical", "Client Healthy"]
    critical = payload["clients"][0]
    assert critical["status"] == "red"
    assert critical["site_count"] == 1
    assert critical["immediate_action_count"] >= 1
    assert critical["scheduled_action_count"] >= 1
    assert critical["open_action_count"] >= 5
    assert critical["top_site"] == "Critical Client Site"
    assert "Client Critical has 1 tracked site" in critical["executive_summary"]
    assert critical["sites"][0]["critical_alerts"] >= 1
    healthy = payload["clients"][1]
    assert healthy["status"] == "green"
    assert healthy["open_action_count"] == 0
    assert healthy["top_message"] == "No open fleet actions."


def test_api_client_digest_warns_about_account_monitoring_gaps(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Digest Site",
            url="https://stale-digest.example",
            client="Client Digest Gap",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Digest Site",
            "url": "https://missing-digest.example",
            "client": "Client Digest Gap",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/client-digest").json()

    assert payload["client_count"] == 1
    assert payload["yellow_count"] == 1
    assert payload["missing_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 1
    digest = payload["clients"][0]
    assert digest["client"] == "Client Digest Gap"
    assert digest["status"] == "yellow"
    assert digest["site_count"] == 2
    assert digest["monitored_site_count"] == 1
    assert digest["missing_snapshot_count"] == 1
    assert digest["current_snapshot_count"] == 0
    assert digest["stale_snapshot_count"] == 1
    assert digest["monitoring_coverage_percent"] == 50
    assert digest["snapshot_freshness_percent"] == 0
    assert digest["average_score"] is None
    assert digest["observed_average_score"] < 65
    assert digest["open_action_count"] == 0
    assert [site["snapshot_freshness"] for site in digest["sites"]] == ["missing", "stale"]
    stale_site = next(site for site in digest["sites"] if site["snapshot_freshness"] == "stale")
    assert stale_site["score"] is None
    assert stale_site["status"] == "unknown"
    assert stale_site["critical_alerts"] == 0
    assert stale_site["observed_score"] < 65
    assert stale_site["observed_status"] == "red"
    assert stale_site["observed_critical_alerts"] >= 1
    assert "0 of 2 tracked sites have current paired evidence" in digest["executive_summary"]


def test_api_client_digest_fails_closed_on_stale_care_check_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Digest Care Gap",
            url="https://digest-care-gap.example",
            client="Client Digest Care Gap",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/client-digest").json()

    assert payload["yellow_count"] == 1
    assert payload["green_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["stale_care_check_count"] == 1
    digest = payload["clients"][0]
    assert digest["status"] == "yellow"
    assert digest["current_snapshot_count"] == 1
    assert digest["current_evidence_count"] == 0
    assert digest["monitoring_gap_count"] == 1
    assert digest["current_care_check_count"] == 0
    assert digest["stale_care_check_count"] == 1
    assert digest["combined_coverage_percent"] == 0
    assert digest["top_site"] == "Digest Care Gap"
    assert digest["top_message"] == "Capture a fresh care check before relying on site health."
    assert "0 of 1 tracked site has current paired evidence" in digest["executive_summary"]
    site = digest["sites"][0]
    assert site["coverage_status"] == "gap"
    assert site["snapshot_freshness"] == "current"
    assert site["care_check_freshness"] == "stale"
    assert site["status"] == "unknown"
    assert site["score"] is None
    assert site["observed_status"] == "green"
    assert site["observed_score"] == 100
    assert site["recommended_action"] == (
        "Capture a fresh care check before relying on site health."
    )


def test_api_client_escalations_groups_critical_incidents_by_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Storefront",
            url="https://critical-storefront.example",
            client="Client Escalate",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Second Critical",
            url="https://second-critical.example",
            client="Client Escalate",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Only",
            url="https://warning-only-escalation.example",
            client="Client Warning",
            wp_updates="1",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/client-escalations")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["client_count"] == 1
    assert payload["affected_site_count"] == 2
    assert payload["critical_incident_count"] >= 4
    escalation = payload["clients"][0]
    assert escalation["client"] == "Client Escalate"
    assert escalation["affected_site_count"] == 2
    assert escalation["critical_incident_count"] >= 4
    assert escalation["lowest_score"] < 70
    assert escalation["top_site"] == "Critical Storefront"
    assert escalation["top_recommended_action"]
    assert all(incident["severity"] == "critical" for incident in escalation["incidents"])
    assert {incident["site"] for incident in escalation["incidents"]} == {"Critical Storefront", "Second Critical"}


def test_api_client_escalations_surfaces_gaps_without_escalating_stale_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unverified Critical Site",
            url="https://unverified-critical.example",
            client="Client Evidence Gap",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/client-escalations")

    assert response.status_code == 200
    payload = response.json()
    assert payload["client_count"] == 0
    assert payload["critical_incident_count"] == 0
    assert payload["affected_site_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_status"] == "incomplete"
    assert payload["monitoring_gaps"] == [
        {
            "name": "Unverified Critical Site",
            "url": "https://unverified-critical.example",
            "client": "Client Evidence Gap",
            "snapshot_freshness": "current",
            "care_check_freshness": "stale",
            "recommended_action": "Capture a fresh care check before relying on site health.",
        }
    ]


def test_api_stale_snapshots_flags_missing_and_old_snapshots(tmp_path):
    client = make_test_client(tmp_path)
    db_path = tmp_path / "test.sqlite3"
    client.post("/sites", data={"name": "No Snapshot", "url": "https://missing.example", "client": "Client Missing"}, follow_redirects=False)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Fresh Snapshot", url="https://fresh-snapshot.example", client="Client Fresh"),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Old Snapshot", url="https://old-snapshot.example", client="Client Old"),
        follow_redirects=False,
    )
    old_captured_at = (datetime.now(timezone.utc) - timedelta(hours=240)).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(db_path) as con:
        con.execute(
            "update snapshots set captured_at=? where site_id=(select id from sites where url=?)",
            (old_captured_at, "https://old-snapshot.example"),
        )

    response = client.get("/api/stale-snapshots?threshold_hours=168")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["threshold_hours"] == 168
    assert payload["site_count"] == 3
    assert payload["stale_count"] == 2
    assert payload["missing_snapshot_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["snapshot_coverage_percent"] == 33
    assert [site["name"] for site in payload["sites"]] == ["No Snapshot", "Old Snapshot"]
    missing = payload["sites"][0]
    assert missing["client"] == "Client Missing"
    assert missing["staleness_status"] == "missing"
    assert missing["snapshot_age_hours"] is None
    old = payload["sites"][1]
    assert old["staleness_status"] == "stale"
    assert old["snapshot_age_hours"] >= 239
    assert old["recommended_action"] == "Capture a fresh fleet snapshot and verify site health."


def test_api_stale_snapshots_clamps_non_positive_threshold(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Fresh Snapshot", url="https://fresh-threshold.example"),
        follow_redirects=False,
    )

    payload = client.get("/api/stale-snapshots?threshold_hours=0").json()

    assert payload["threshold_hours"] == 1
    assert payload["stale_count"] == 0
    assert payload["current_snapshot_count"] == 1
    assert payload["snapshot_coverage_percent"] == 100


def test_api_stale_snapshots_flags_future_timestamps_as_clock_skew(tmp_path):
    client = make_test_client(tmp_path)
    db_path = tmp_path / "test.sqlite3"
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Future Snapshot", url="https://future-snapshot.example", client="Client Future"),
        follow_redirects=False,
    )
    future_captured_at = (datetime.now(timezone.utc) + timedelta(hours=24)).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(db_path) as con:
        con.execute("update snapshots set captured_at=?", (future_captured_at,))

    payload = client.get("/api/stale-snapshots").json()

    assert payload["stale_count"] == 1
    assert payload["current_snapshot_count"] == 0
    assert payload["clock_skew_count"] == 1
    assert payload["snapshot_coverage_percent"] == 0
    site = payload["sites"][0]
    assert site["name"] == "Future Snapshot"
    assert site["staleness_status"] == "clock_skew"
    assert site["snapshot_age_hours"] <= -23
    assert site["recommended_action"] == "Correct the snapshot timestamp or source clock, then capture a fresh snapshot."


def test_api_stale_snapshots_flags_invalid_timestamps_for_repair(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Invalid Snapshot", url="https://invalid-snapshot.example", client="Client Invalid"),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at=?", ("not-a-timestamp",))

    payload = client.get("/api/stale-snapshots").json()

    assert payload["stale_count"] == 1
    assert payload["current_snapshot_count"] == 0
    assert payload["invalid_timestamp_count"] == 1
    assert payload["snapshot_coverage_percent"] == 0
    site = payload["sites"][0]
    assert site["name"] == "Invalid Snapshot"
    assert site["staleness_status"] == "invalid"
    assert site["snapshot_age_hours"] is None
    assert site["recommended_action"] == "Repair the invalid snapshot timestamp, then capture a fresh snapshot."


def test_api_stale_care_checks_reports_missing_stale_invalid_and_clock_skew_evidence(tmp_path):
    client = make_test_client(tmp_path)
    db_path = tmp_path / "test.sqlite3"
    client.post(
        "/sites",
        data={
            "name": "Missing Care Check",
            "url": "https://missing-care-check.example",
            "client": "Client Missing",
        },
        follow_redirects=False,
    )
    for name, url, client_name in (
        ("Current Care Check", "https://current-care-check.example", "Client Current"),
        ("Stale Care Check", "https://stale-care-check.example", "Client Stale"),
        ("Invalid Care Check", "https://invalid-care-check.example", "Client Invalid"),
        ("Future Care Check", "https://future-care-check.example", "Client Future"),
    ):
        client.post(
            "/care/manual-check",
            data={"name": name, "url": url, "client": client_name},
            follow_redirects=False,
        )

    stale_checked_at = (
        datetime.now(timezone.utc) - timedelta(hours=240)
    ).strftime("%Y-%m-%d %H:%M:%S")
    future_checked_at = (
        datetime.now(timezone.utc) + timedelta(hours=24)
    ).strftime("%Y-%m-%d %H:%M:%S")
    with sqlite3.connect(db_path) as con:
        con.execute(
            "update care_checks set checked_at=? where site_id=(select id from sites where url=?)",
            (stale_checked_at, "https://stale-care-check.example"),
        )
        con.execute(
            "update care_checks set checked_at=? where site_id=(select id from sites where url=?)",
            ("not-a-timestamp", "https://invalid-care-check.example"),
        )
        con.execute(
            "update care_checks set checked_at=? where site_id=(select id from sites where url=?)",
            (future_checked_at, "https://future-care-check.example"),
        )

    response = client.get("/api/stale-care-checks?threshold_hours=168")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["threshold_hours"] == 168
    assert payload["site_count"] == 5
    assert payload["stale_count"] == 4
    assert payload["missing_care_check_count"] == 1
    assert payload["invalid_timestamp_count"] == 1
    assert payload["clock_skew_count"] == 1
    assert payload["current_care_check_count"] == 1
    assert payload["care_check_coverage_percent"] == 20
    assert [site["name"] for site in payload["sites"]] == [
        "Missing Care Check",
        "Invalid Care Check",
        "Future Care Check",
        "Stale Care Check",
    ]
    by_status = {site["staleness_status"]: site for site in payload["sites"]}
    assert by_status["missing"]["care_check_age_hours"] is None
    assert by_status["missing"]["recommended_action"] == (
        "Capture an initial care check and verify client-care evidence."
    )
    assert by_status["invalid"]["care_check_age_hours"] is None
    assert by_status["invalid"]["recommended_action"] == (
        "Repair the invalid care-check timestamp, then capture a fresh care check."
    )
    assert by_status["clock_skew"]["care_check_age_hours"] <= -23
    assert by_status["clock_skew"]["recommended_action"] == (
        "Correct the care-check timestamp or source clock, then capture a fresh care check."
    )
    assert by_status["stale"]["care_check_age_hours"] >= 239
    assert by_status["stale"]["recommended_action"] == (
        "Capture a fresh care check and verify client-care evidence."
    )


def test_api_stale_care_checks_clamps_non_positive_threshold(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/care/manual-check",
        data={
            "name": "Fresh Care Check",
            "url": "https://fresh-care-threshold.example",
        },
        follow_redirects=False,
    )

    payload = client.get("/api/stale-care-checks?threshold_hours=0").json()

    assert payload["threshold_hours"] == 1
    assert payload["stale_count"] == 0
    assert payload["current_care_check_count"] == 1
    assert payload["care_check_coverage_percent"] == 100


@pytest.mark.parametrize(
    "path",
    [
        "/api/stale-snapshots",
        "/api/stale-care-checks",
    ],
)
def test_stale_evidence_queues_filter_by_client_and_unassigned(tmp_path, path):
    client = make_test_client(tmp_path)
    for name, url, client_name in (
        ("Alpha Missing Evidence", "https://alpha-stale-queue.example", "Client Alpha"),
        ("Beta Missing Evidence", "https://beta-stale-queue.example", "Client Beta"),
        ("Unassigned Missing Evidence", "https://unassigned-stale-queue.example", ""),
    ):
        client.post(
            "/sites",
            data={"name": name, "url": url, "client": client_name},
            follow_redirects=False,
        )

    alpha_response = client.get(path, params={"client": "  Client Alpha  "})

    assert alpha_response.status_code == 200
    alpha = alpha_response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["site_count"] == 1
    assert alpha["stale_count"] == 1
    assert [site["name"] for site in alpha["sites"]] == ["Alpha Missing Evidence"]

    unassigned = client.get(path, params={"client": "unassigned"}).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["site_count"] == 1
    assert unassigned["stale_count"] == 1
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Missing Evidence"
    ]


@pytest.mark.parametrize(
    "path",
    [
        "/api/stale-snapshots",
        "/api/stale-care-checks",
    ],
)
def test_stale_evidence_queues_reject_unknown_client(tmp_path, path):
    client = make_test_client(tmp_path)
    client.post(
        "/sites",
        data={
            "name": "Known Queue Site",
            "url": "https://known-stale-queue.example",
            "client": "Known Client",
        },
        follow_redirects=False,
    )

    response = client.get(path, params={"client": "Unknown Client"})

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status", "expected_risk"),
    [
        (64, "green", "red", "critical"),
        (65, "green", "yellow", "elevated"),
        (84, "green", "yellow", "elevated"),
        (85, "green", "green", "stable"),
        (100, "yellow", "yellow", "elevated"),
        (100, "red", "red", "critical"),
    ],
)
def test_executive_summaries_reconcile_current_paired_care_risk(
    tmp_path, care_score, care_status, expected_status, expected_risk
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(client="Executive Client"), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = ?, status = ?, actions_json = '[]'",
            (care_score, care_status),
        )
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]

    account = client.get("/api/clients").json()["clients"][0]
    assert account["status"] == expected_status
    risks = client.get("/api/executive-risks").json()
    risk = risks["clients"][0]
    assert risk["risk_level"] == expected_risk
    assert risks[f"{expected_risk}_client_count"] == 1
    assert risk["critical_site_count"] == account["needs_attention"] == int(expected_status == "red")
    assert risk["average_score"] == risk["lowest_score"] == 100
    assert risk["open_action_count"] == 0
    assert all(not key.startswith("_") for key in risk)
    for path in ("/api/fleet-brief", "/api/operator-handoff"):
        payload = client.get(path).json()
        assert payload["status"] == expected_status
        assert payload["top_clients"][0]["risk_level"] == expected_risk
        assert payload["critical_client_count"] == int(expected_status == "red")
        assert payload["monitoring_gap_count"] == 0
        assert payload["open_action_count"] == 0
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize(("table", "column"), [("snapshots", "captured_at"), ("care_checks", "checked_at")])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "9999-01-01 00:00:00", None])
def test_executive_summaries_keep_unpaired_corrected_care_risk_historical(
    tmp_path, table, column, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(client="Incomplete Executive"), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 40, status = 'green'")
        if timestamp is None:
            con.execute(f"delete from {table}")
        else:
            con.execute(f"update {table} set {column} = ?", (timestamp,))

    risks = client.get("/api/executive-risks").json()
    assert risks["critical_client_count"] == 0
    assert risks["elevated_client_count"] == 1
    assert risks["clients"][0]["critical_site_count"] == 0
    for path in ("/api/fleet-brief", "/api/operator-handoff"):
        payload = client.get(path).json()
        assert payload["status"] == "yellow"
        assert payload["critical_client_count"] == 0
        assert payload["current_evidence_count"] == 0
        assert payload["monitoring_gap_count"] == 1


@pytest.mark.parametrize(("score", "risk_level"), [(64, "critical"), (84, "elevated")])
def test_executive_summaries_do_not_average_away_current_fleet_score_risk(tmp_path, score, risk_level):
    client = make_test_client(tmp_path)
    for index in range(5):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=f"Executive Site {index}", url=f"https://executive-{index}.example",
                client="Mixed Executive",
            ),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set score = ? where site_id = 1", (score,))

    risk = client.get("/api/executive-risks").json()["clients"][0]
    assert risk["average_score"] >= 85
    assert risk["lowest_score"] == score
    assert risk["open_action_count"] == 0
    assert risk["risk_level"] == risk_level
    assert risk["critical_site_count"] == int(risk_level == "critical")


def test_api_executive_risks_summarizes_client_risk_levels(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Executive Site",
            url="https://critical-executive.example",
            client="Client Critical",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Elevated Executive Site",
            url="https://elevated-executive.example",
            client="Client Elevated",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stable Executive Site",
            url="https://stable-executive.example",
            client="Client Stable",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/executive-risks")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["client_count"] == 3
    assert payload["critical_client_count"] == 1
    assert payload["elevated_client_count"] == 1
    assert payload["stable_client_count"] == 1
    assert [client_row["client"] for client_row in payload["clients"]] == [
        "Client Critical",
        "Client Elevated",
        "Client Stable",
    ]
    critical = payload["clients"][0]
    assert critical["risk_level"] == "critical"
    assert critical["critical_action_count"] >= 1
    assert critical["critical_site_count"] == 1
    assert critical["lowest_score"] < 70
    elevated = payload["clients"][1]
    assert elevated["risk_level"] == "elevated"
    assert elevated["warning_action_count"] >= 1
    stable = payload["clients"][2]
    assert stable["risk_level"] == "stable"
    assert stable["open_action_count"] == 0
    assert stable["average_score"] >= 85


def test_executive_handoffs_surface_monitoring_gaps_without_escalating_stale_risk(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Executive Site",
            url="https://stale-executive-gap.example",
            client="Client Executive Gap",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Executive Site",
            "url": "https://missing-executive-gap.example",
            "client": "Client Executive Gap",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    risks = client.get("/api/executive-risks").json()

    assert risks["client_count"] == 1
    assert risks["critical_client_count"] == 0
    assert risks["elevated_client_count"] == 1
    assert risks["stable_client_count"] == 0
    risk = risks["clients"][0]
    assert risk["client"] == "Client Executive Gap"
    assert risk["risk_level"] == "elevated"
    assert risk["site_count"] == 2
    assert risk["monitored_site_count"] == 1
    assert risk["current_snapshot_count"] == 0
    assert risk["missing_snapshot_count"] == 1
    assert risk["stale_snapshot_count"] == 1
    assert risk["monitoring_gap_count"] == 2
    assert risk["lowest_score"] == 100
    assert risk["critical_site_count"] == 0

    fleet_brief = client.get("/api/fleet-brief").json()

    assert fleet_brief["status"] == "yellow"
    assert fleet_brief["site_count"] == 2
    assert fleet_brief["client_count"] == 1
    assert fleet_brief["open_action_count"] == 0
    assert fleet_brief["missing_snapshot_count"] == 1
    assert fleet_brief["stale_snapshot_count"] == 1
    assert fleet_brief["monitoring_gap_count"] == 2
    assert fleet_brief["top_clients"][0]["client"] == "Client Executive Gap"

    handoff = client.get("/api/operator-handoff").json()

    assert handoff["status"] == "yellow"
    assert handoff["site_count"] == 2
    assert handoff["client_count"] == 1
    assert handoff["open_action_count"] == 0
    assert handoff["monitoring_gap_count"] == 2
    assert handoff["headline"] == "Yellow: 2 monitoring gaps require operator follow-up."
    assert handoff["top_clients"][0]["client"] == "Client Executive Gap"
    assert handoff["handoff_notes"][0] == (
        "Restore paired monitoring coverage for Client Executive Gap: "
        "2 snapshot gaps and 1 care-check gap. Next: Capture an initial combined "
        "care check and fleet snapshot."
    )


def test_executive_handoffs_surface_stale_care_check_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Executive Care Gap Site",
            url="https://executive-care-gap.example",
            client="Client Executive Care Gap",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    risks = client.get("/api/executive-risks").json()

    assert risks["monitoring_gap_client_count"] == 1
    assert risks["monitoring_gap_count"] == 1
    risk = risks["clients"][0]
    assert risk["client"] == "Client Executive Care Gap"
    assert risk["risk_level"] == "elevated"
    assert risk["current_evidence_count"] == 0
    assert risk["monitoring_gap_count"] == 1
    assert risk["snapshot_gap_count"] == 0
    assert risk["care_check_gap_count"] == 1
    assert risk["paired_coverage_percent"] == 0
    assert risk["critical_site_count"] == 0
    assert risk["lowest_score"] == 100

    actions = client.get("/api/actions").json()
    assert actions["status"] == "yellow"
    assert actions["current_snapshot_count"] == 1
    assert actions["current_care_check_count"] == 0
    assert actions["care_check_gap_count"] == 1
    assert actions["current_evidence_count"] == 0
    assert actions["monitoring_gap_count"] == 1
    assert actions["paired_coverage_percent"] == 0
    assert actions["action_count"] == 0
    assert actions["actions"] == []

    fleet_brief = client.get("/api/fleet-brief").json()

    assert fleet_brief["status"] == "yellow"
    assert fleet_brief["open_action_count"] == 0
    assert fleet_brief["current_evidence_count"] == 0
    assert fleet_brief["monitoring_gap_count"] == 1
    assert fleet_brief["snapshot_gap_count"] == 0
    assert fleet_brief["care_check_gap_count"] == 1
    assert fleet_brief["paired_coverage_percent"] == 0

    handoff = client.get("/api/operator-handoff").json()

    assert handoff["status"] == "yellow"
    assert handoff["open_action_count"] == 0
    assert handoff["monitoring_gap_count"] == 1
    assert handoff["snapshot_gap_count"] == 0
    assert handoff["care_check_gap_count"] == 1
    assert handoff["headline"] == "Yellow: 1 monitoring gap requires operator follow-up."
    assert handoff["handoff_notes"][0] == (
        "Restore paired monitoring coverage for Client Executive Care Gap: "
        "0 snapshot gaps and 1 care-check gap. Next: Capture a fresh care check "
        "before relying on site health."
    )


def test_api_fleet_brief_returns_operator_summary(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Brief Site",
            url="https://critical-brief.example",
            client="Client Brief Critical",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stable Brief Site",
            url="https://stable-brief.example",
            client="Client Brief Stable",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/fleet-brief")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "red"
    assert payload["site_count"] == 2
    assert payload["client_count"] == 2
    assert payload["critical_client_count"] == 1
    assert payload["immediate_action_count"] >= 1
    assert payload["open_action_count"] >= payload["immediate_action_count"]
    assert payload["at_risk_objective_count"] >= 1
    assert payload["worst_objective"]["name"] in {"availability", "tls", "backups", "performance", "security"}
    assert payload["top_clients"][0]["client"] == "Client Brief Critical"
    assert payload["top_clients"][0]["risk_level"] == "critical"
    assert payload["top_actions"][0]["site"] == "Critical Brief Site"


def test_empty_fleet_brief_and_handoff_do_not_claim_healthy_coverage(tmp_path):
    client = make_test_client(tmp_path)

    brief = client.get("/api/fleet-brief").json()
    handoff = client.get("/api/operator-handoff").json()

    for payload in (brief, handoff):
        assert payload["site_count"] == 0
        assert payload["status"] == "yellow"
        assert payload["current_evidence_count"] == 0
        assert payload["paired_coverage_percent"] == 0
        assert payload["top_actions"] == []
    assert handoff["headline"] == "Yellow: no sites are tracked; register a site to begin monitoring."
    assert handoff["handoff_notes"] == ["Register a site and capture an initial combined care check and fleet snapshot."]


@pytest.mark.parametrize(
    "fleet_ms,care_ms,expected",
    [
        (0, 0, "fast"), (250, 750, "fast"),
        (250, 751, "warning"), (250, 1200, "warning"),
        (250, 1201, "warning"), (250, 1500, "warning"),
        (250, 1501, "slow"), (250, 3000, "slow"),
        (750, 250, "fast"), (751, 250, "warning"),
        (1500, 250, "warning"), (1501, 250, "slow"),
        (1501, 3000, "slow"),
    ],
)
def test_api_site_scorecards_reconcile_current_paired_performance(tmp_path, fleet_ms, care_ms, expected):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(response_ms=str(fleet_ms)), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = ?", (care_ms,))
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/site-scorecards")
    assert response.status_code == 200
    payload = response.json()
    card = payload["sites"][0]
    expected_status = "healthy" if expected == "fast" else "warning"
    observed = "slow" if fleet_ms > 1500 else ("warning" if fleet_ms > 750 else "fast")
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 0
    for status in ("critical", "warning", "healthy"):
        assert payload[f"{status}_count"] == int(expected_status == status)
    assert card["status"] == expected_status
    assert card["badges"]["performance"] == expected
    assert card["observed_badges"]["performance"] == observed
    assert card["observed_status"] == ("healthy" if observed == "fast" else "warning")
    assert card["score"] == card["observed_score"] == original_snapshot["score"]
    assert card["alert_count"] == card["observed_alert_count"] == original_snapshot["alert_count"]
    assert card["next_action"] == (
        "Continue normal maintenance cadence." if expected == "fast"
        else "Review performance, caching, and upstream response time."
    )
    assert client.get("/api/performance").json()["sites"][0]["performance_status"] == expected
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_site_scorecards_keep_incomplete_paired_performance_unknown(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = 3000")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/site-scorecards").json()
    card = payload["sites"][0]
    assert payload["current_evidence_count"] == payload["critical_count"] == payload["healthy_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert card["status"] == "unknown"
    assert set(card["badges"].values()) == {"unknown"}
    assert card["score"] is None
    assert card["alert_count"] == 0
    assert card["next_action"] != "Review performance, caching, and upstream response time."
    assert card["next_action"] != "Continue normal maintenance cadence."


@pytest.mark.parametrize(
    "overrides,action",
    [
        ({"uptime_ok": "false"}, "Confirm site availability, hosting status, and recent deploys."),
        ({"ssl_days": "7"}, "Renew or replace the TLS certificate before it expires."),
        ({"wp_updates": "5"}, "Schedule WordPress core, plugin, and theme updates."),
        ({"backup_age_hours": "73"}, "Run and verify a fresh backup, then confirm backup scheduling."),
        ({"ssl_days": "30"}, "Renew or replace the TLS certificate before it expires."),
        ({"wp_updates": "1"}, "Schedule WordPress core, plugin, and theme updates."),
        ({"security_header_count": "0"}, "Review performance, caching, and upstream response time."),
    ],
)
def test_api_site_scorecards_prioritize_paired_performance_by_severity(tmp_path, overrides, action):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(**overrides), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set latency_ms = 3000")
    assert client.get("/api/site-scorecards").json()["sites"][0]["next_action"] == action


def test_api_site_scorecards_scope_paired_performance_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for url, account, care_ms in (
        ("https://slow-performance-card.example", "Affected Account", 1501),
        ("https://fast-performance-card.example", "Healthy Account", 250),
        ("https://unassigned-performance-card.example", "", 751),
    ):
        assert client.post(
            "/snapshot", data=valid_snapshot_payload(url=url, client=account), follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set latency_ms = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_ms, url),
            )

    for account, expected in (("Affected Account", "slow"), ("Healthy Account", "fast"), ("Unassigned", "warning")):
        response = client.get("/api/site-scorecards", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["sites"][0]["client"] == account
        assert payload["sites"][0]["badges"]["performance"] == expected
        assert payload["healthy_count"] == int(expected == "fast")
        assert payload["warning_count"] == int(expected != "fast")
        assert payload["critical_count"] == 0
    assert client.get("/api/site-scorecards", params={"client": "Unknown Account"}).status_code == 404
    combined = client.get("/api/site-scorecards").json()
    assert combined["healthy_count"] == 1
    assert combined["warning_count"] == 2
    assert [card["status"] for card in combined["sites"]] == ["warning", "warning", "healthy"]


@pytest.mark.parametrize(
    "fleet_updates,care_updates,expected",
    [
        (0, 0, "current"), (0, 1, "warning"), (0, 4, "warning"),
        (0, 5, "critical"), (0, 20, "critical"),
        (1, 0, "warning"), (4, 0, "warning"), (5, 0, "critical"),
        (1, 5, "critical"), (5, 1, "critical"),
    ],
)
def test_api_site_scorecards_reconcile_current_paired_updates(tmp_path, fleet_updates, care_updates, expected):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(wp_updates=str(fleet_updates)), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set update_count = ?", (care_updates,))
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    payload = client.get("/api/site-scorecards").json()
    card = payload["sites"][0]
    expected_status = "healthy" if expected == "current" else expected
    observed = "critical" if fleet_updates >= 5 else ("warning" if fleet_updates else "current")
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 0
    for status in ("critical", "warning", "healthy"):
        assert payload[f"{status}_count"] == int(expected_status == status)
    assert card["status"] == expected_status
    assert card["badges"]["updates"] == expected
    assert card["observed_badges"]["updates"] == observed
    assert card["observed_status"] == ("healthy" if observed == "current" else observed)
    assert card["score"] == card["observed_score"] == original_snapshot["score"]
    assert card["alert_count"] == card["observed_alert_count"] == original_snapshot["alert_count"]
    assert card["next_action"] == (
        "Continue normal maintenance cadence." if expected == "current"
        else "Schedule WordPress core, plugin, and theme updates."
    )
    assert client.get("/api/updates").json()["sites"][0]["update_status"] == expected
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_site_scorecards_keep_incomplete_paired_updates_unknown(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set update_count = 5")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/site-scorecards").json()
    card = payload["sites"][0]
    assert payload["current_evidence_count"] == payload["critical_count"] == payload["healthy_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert card["status"] == "unknown"
    assert set(card["badges"].values()) == {"unknown"}
    assert card["score"] is None
    assert card["alert_count"] == 0
    assert card["next_action"] != "Schedule WordPress core, plugin, and theme updates."
    assert card["next_action"] != "Continue normal maintenance cadence."


@pytest.mark.parametrize(
    "overrides,care_updates,action",
    [
        ({"uptime_ok": "false"}, 5, "Confirm site availability, hosting status, and recent deploys."),
        ({"ssl_days": "7"}, 5, "Renew or replace the TLS certificate before it expires."),
        ({"backup_age_hours": "73"}, 5, "Run and verify a fresh backup, then confirm backup scheduling."),
        ({"ssl_days": "30"}, 5, "Schedule WordPress core, plugin, and theme updates."),
        ({"backup_age_hours": "72"}, 5, "Schedule WordPress core, plugin, and theme updates."),
        ({"response_ms": "3000"}, 1, "Review performance, caching, and upstream response time."),
    ],
)
def test_api_site_scorecards_prioritize_paired_updates_by_severity(tmp_path, overrides, care_updates, action):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(**overrides), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set update_count = ?", (care_updates,))
    assert client.get("/api/site-scorecards").json()["sites"][0]["next_action"] == action


def test_api_site_scorecards_scope_paired_updates_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for url, account, care_updates in (
        ("https://critical-updates-card.example", "Affected Account", 5),
        ("https://current-updates-card.example", "Healthy Account", 0),
        ("https://unassigned-updates-card.example", "", 1),
    ):
        assert client.post(
            "/snapshot", data=valid_snapshot_payload(url=url, client=account), follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set update_count = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_updates, url),
            )

    for account, expected in (("Affected Account", "critical"), ("Healthy Account", "healthy"), ("Unassigned", "warning")):
        response = client.get("/api/site-scorecards", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["sites"][0]["client"] == account
        assert payload["sites"][0]["status"] == expected
        for status in ("critical", "warning", "healthy"):
            assert payload[f"{status}_count"] == int(expected == status)
    assert client.get("/api/site-scorecards", params={"client": "Unknown Account"}).status_code == 404
    combined = client.get("/api/site-scorecards").json()
    assert combined["critical_count"] == combined["warning_count"] == combined["healthy_count"] == 1
    assert [card["status"] for card in combined["sites"]] == ["critical", "warning", "healthy"]


@pytest.mark.parametrize(
    "fleet_age,care_age,expected",
    [
        (24, 0, "fresh"), (24, 36, "fresh"),
        (24, 37, "warning"), (24, 72, "warning"),
        (24, 73, "critical"), (24, 168, "critical"),
        (36, 0, "fresh"), (37, 0, "warning"),
        (72, 0, "warning"), (73, 0, "critical"),
        (37, 73, "critical"),
    ],
)
def test_api_site_scorecards_reconcile_current_paired_backups(tmp_path, fleet_age, care_age, expected):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(backup_age_hours=str(fleet_age)),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = ?", (care_age,))
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/site-scorecards")
    assert response.status_code == 200
    payload = response.json()
    card = payload["sites"][0]
    expected_status = "healthy" if expected == "fresh" else expected
    observed = "critical" if fleet_age > 72 else ("warning" if fleet_age > 36 else "fresh")
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 0
    for status in ("critical", "warning", "healthy"):
        assert payload[f"{status}_count"] == int(expected_status == status)
    assert card["status"] == expected_status
    assert card["badges"]["backups"] == expected
    assert card["observed_badges"]["backups"] == observed
    assert card["observed_status"] == ("healthy" if observed == "fresh" else observed)
    assert card["score"] == card["observed_score"] == original_snapshot["score"]
    assert card["alert_count"] == card["observed_alert_count"] == original_snapshot["alert_count"]
    assert card["next_action"] == (
        "Continue normal maintenance cadence." if expected == "fresh"
        else "Run and verify a fresh backup, then confirm backup scheduling."
    )
    backup = client.get("/api/backups").json()["sites"][0]
    assert backup["backup_status"] == expected
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_site_scorecards_keep_incomplete_paired_backups_unknown(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = 168")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/site-scorecards").json()
    card = payload["sites"][0]
    assert payload["current_evidence_count"] == payload["critical_count"] == payload["healthy_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert card["status"] == "unknown"
    assert set(card["badges"].values()) == {"unknown"}
    assert card["score"] is None
    assert card["alert_count"] == 0
    assert "backup" not in card["next_action"].lower()
    assert card["next_action"] != "Continue normal maintenance cadence."


@pytest.mark.parametrize(
    "overrides,care_age,action",
    [
        ({"uptime_ok": "false"}, 73, "Confirm site availability, hosting status, and recent deploys."),
        ({"ssl_days": "7"}, 73, "Renew or replace the TLS certificate before it expires."),
        ({"ssl_days": "30"}, 73, "Run and verify a fresh backup, then confirm backup scheduling."),
        ({"wp_updates": "5"}, 72, "Schedule WordPress core, plugin, and theme updates."),
        ({"wp_updates": "1"}, 73, "Run and verify a fresh backup, then confirm backup scheduling."),
    ],
)
def test_api_site_scorecards_prioritize_paired_backups_by_severity(tmp_path, overrides, care_age, action):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(**overrides), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set backup_age_hours = ?", (care_age,))
    assert client.get("/api/site-scorecards").json()["sites"][0]["next_action"] == action


def test_api_site_scorecards_scope_paired_backups_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for url, account, care_age in (
        ("https://overdue-backup-card.example", "Affected Account", 73),
        ("https://fresh-backup-card.example", "Healthy Account", 24),
        ("https://unassigned-backup-card.example", "", 37),
    ):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set backup_age_hours = ? "
                "where site_id = (select id from sites where url = ?)",
                (care_age, url),
            )

    for account, expected in (("Affected Account", "critical"), ("Healthy Account", "healthy"), ("Unassigned", "warning")):
        response = client.get("/api/site-scorecards", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["sites"][0]["client"] == account
        assert payload["sites"][0]["status"] == expected
        for status in ("critical", "warning", "healthy"):
            assert payload[f"{status}_count"] == int(expected == status)
    assert client.get("/api/site-scorecards", params={"client": "Unknown Account"}).status_code == 404
    combined = client.get("/api/site-scorecards").json()
    assert combined["critical_count"] == combined["warning_count"] == combined["healthy_count"] == 1
    assert [card["status"] for card in combined["sites"]] == ["critical", "warning", "healthy"]


@pytest.mark.parametrize(
    "fleet_days,care_days,expected",
    [
        (60, 0, "critical"), (60, 7, "critical"),
        (60, 8, "warning"), (60, 30, "warning"),
        (60, 31, "healthy"), (60, 120, "healthy"),
        (0, 120, "critical"), (7, 120, "critical"),
        (8, 120, "warning"), (30, 120, "warning"),
        (31, 120, "healthy"), (30, 7, "critical"),
    ],
)
def test_api_site_scorecards_reconcile_current_paired_tls(tmp_path, fleet_days, care_days, expected):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(ssl_days=str(fleet_days)),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = ?", (care_days,))
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/site-scorecards")
    assert response.status_code == 200
    payload = response.json()
    card = payload["sites"][0]
    observed = "critical" if fleet_days <= 7 else ("warning" if fleet_days <= 30 else "healthy")
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 0
    for status in ("critical", "warning", "healthy"):
        assert payload[f"{status}_count"] == int(expected == status)
    assert card["status"] == card["badges"]["tls"] == expected
    assert card["observed_status"] == card["observed_badges"]["tls"] == observed
    assert card["score"] == card["observed_score"] == original_snapshot["score"]
    assert card["alert_count"] == card["observed_alert_count"] == original_snapshot["alert_count"]
    assert card["next_action"] == (
        "Continue normal maintenance cadence." if expected == "healthy"
        else "Renew or replace the TLS certificate before it expires."
    )
    certificate = client.get("/api/certificates").json()["sites"][0]
    assert certificate["certificate_status"] == expected
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_site_scorecards_keep_incomplete_paired_tls_unknown(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = 0")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/site-scorecards").json()
    card = payload["sites"][0]
    assert payload["current_evidence_count"] == payload["critical_count"] == payload["healthy_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert card["status"] == "unknown"
    assert set(card["badges"].values()) == {"unknown"}
    assert card["score"] is None
    assert card["alert_count"] == 0
    assert "certificate" not in card["next_action"].lower()
    assert card["next_action"] != "Continue normal maintenance cadence."


@pytest.mark.parametrize(
    "overrides,care_days,action",
    [
        ({"uptime_ok": "false"}, 0, "Confirm site availability, hosting status, and recent deploys."),
        ({"wp_updates": "5"}, 30, "Schedule WordPress core, plugin, and theme updates."),
        ({"wp_updates": "1"}, 7, "Renew or replace the TLS certificate before it expires."),
    ],
)
def test_api_site_scorecards_prioritize_paired_tls_by_severity(tmp_path, overrides, care_days, action):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(**overrides), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set ssl_days_remaining = ?", (care_days,))
    assert client.get("/api/site-scorecards").json()["sites"][0]["next_action"] == action


@pytest.mark.parametrize("uptime_ok", [True, False])
@pytest.mark.parametrize("http_status", [0, 200, 201, 202, 203, 204, 206, 207, 299, 301, 304, 404, 503])
def test_api_site_scorecards_reconcile_current_paired_availability(tmp_path, uptime_ok, http_status):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(uptime_ok=str(uptime_ok).lower()),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = ?", (http_status,))
    original_snapshot = client.get("/api/snapshot-history").json()["snapshots"][0]
    original_care = client.get("/api/care-check-history").json()["care_checks"][0]

    response = client.get("/api/site-scorecards")
    assert response.status_code == 200
    payload = response.json()
    card = payload["sites"][0]
    available = uptime_ok and http_status in {200, 203}
    expected = "healthy" if available else "critical"
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 0
    assert payload["critical_count"] == int(not available)
    assert payload["healthy_count"] == int(available)
    assert payload["warning_count"] == 0
    assert card["status"] == card["badges"]["availability"] == expected
    assert card["observed_status"] == card["observed_badges"]["availability"] == (
        "healthy" if uptime_ok else "critical"
    )
    assert card["score"] == card["observed_score"] == original_snapshot["score"]
    assert card["alert_count"] == card["observed_alert_count"] == original_snapshot["alert_count"]
    assert card["next_action"] == (
        "Continue normal maintenance cadence." if available
        else "Confirm site availability, hosting status, and recent deploys."
    )
    availability = client.get("/api/availability").json()
    assert availability["sites"][0]["reachable"] is available
    assert client.get("/api/snapshot-history").json()["snapshots"][0] == original_snapshot
    assert client.get("/api/care-check-history").json()["care_checks"][0] == original_care


@pytest.mark.parametrize("source", ["snapshots", "care_checks"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_site_scorecards_keep_incomplete_paired_failures_unknown(tmp_path, source, freshness):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    timestamp_column = "captured_at" if source == "snapshots" else "checked_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set http_status = 503")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/site-scorecards").json()
    card = payload["sites"][0]
    assert payload["current_evidence_count"] == payload["critical_count"] == payload["healthy_count"] == 0
    assert payload["monitoring_gap_count"] == payload["unknown_count"] == 1
    assert card["status"] == "unknown"
    assert set(card["badges"].values()) == {"unknown"}
    assert card["score"] is None
    assert card["alert_count"] == 0
    assert card["next_action"] != "Continue normal maintenance cadence."
    assert not card["next_action"].startswith("Confirm site availability")


def test_api_site_scorecards_scope_paired_availability_to_client(tmp_path):
    client = make_test_client(tmp_path)
    for url, account, http_status in (
        ("https://failed-card.example", "Affected Account", 503),
        ("https://healthy-card.example", "Healthy Account", 200),
        ("https://unassigned-card.example", "", 204),
    ):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(url=url, client=account),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update care_checks set http_status = ? "
                "where site_id = (select id from sites where url = ?)",
                (http_status, url),
            )

    for account, expected in (("Affected Account", "critical"), ("Healthy Account", "healthy"), ("Unassigned", "critical")):
        response = client.get("/api/site-scorecards", params={"client": account})
        assert response.status_code == 200
        payload = response.json()
        assert payload["site_count"] == payload["current_evidence_count"] == 1
        assert payload["sites"][0]["client"] == account
        assert payload["sites"][0]["status"] == expected
        assert payload["critical_count"] == int(expected == "critical")
        assert payload["healthy_count"] == int(expected == "healthy")
    assert client.get("/api/site-scorecards", params={"client": "Unknown Account"}).status_code == 404
    combined = client.get("/api/site-scorecards").json()
    assert combined["critical_count"] == 2
    assert combined["healthy_count"] == 1
    assert combined["sites"][-1]["url"] == "https://healthy-card.example"


def test_api_site_scorecards_empty_inventory_has_no_verified_coverage(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/site-scorecards")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["scorecard_evidence_percent"] == 0
    assert payload["sites"] == []


def test_api_site_scorecards_returns_compact_per_site_status_cards(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Scorecard",
            url="https://critical-scorecard.example",
            client="Client Scorecard",
            uptime_ok="false",
            ssl_days="4",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Healthy Scorecard",
            url="https://healthy-scorecard.example",
            client="Client Scorecard",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/site-scorecards")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["site_count"] == 2
    assert payload["critical_count"] == 1
    assert payload["warning_count"] == 0
    assert payload["healthy_count"] == 1
    assert [site["name"] for site in payload["sites"]] == ["Critical Scorecard", "Healthy Scorecard"]
    critical = payload["sites"][0]
    assert critical["status"] == "critical"
    assert critical["next_action"] == "Confirm site availability, hosting status, and recent deploys."
    assert critical["badges"] == {
        "availability": "critical",
        "tls": "critical",
        "updates": "critical",
        "backups": "critical",
        "performance": "slow",
        "security": "critical",
    }
    assert critical["alert_count"] >= 5
    assert payload["sites"][1]["status"] == "healthy"
    assert payload["sites"][1]["next_action"] == "Continue normal maintenance cadence."


def test_api_site_scorecards_filters_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, client_name, overrides in (
        (
            "Alpha Scorecard",
            "https://alpha-scorecard.example",
            "Client Alpha",
            {"uptime_ok": "false", "ssl_days": "3"},
        ),
        (
            "Beta Scorecard",
            "https://beta-scorecard.example",
            "Client Beta",
            {},
        ),
        (
            "Unassigned Scorecard",
            "https://unassigned-scorecard.example",
            "",
            {},
        ),
    ):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=name,
                url=url,
                client=client_name,
                **overrides,
            ),
            follow_redirects=False,
        )

    alpha_response = client.get(
        "/api/site-scorecards",
        params={"client": "  Client Alpha  "},
    )

    assert alpha_response.status_code == 200
    alpha = alpha_response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["site_count"] == 1
    assert alpha["critical_count"] == 1
    assert alpha["healthy_count"] == 0
    assert [site["name"] for site in alpha["sites"]] == ["Alpha Scorecard"]

    unassigned = client.get(
        "/api/site-scorecards",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["site_count"] == 1
    assert unassigned["healthy_count"] == 1
    assert [site["name"] for site in unassigned["sites"]] == [
        "Unassigned Scorecard"
    ]


def test_api_site_scorecards_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Scorecard",
            url="https://known-scorecard.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/site-scorecards",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
    }


def test_api_site_scorecards_fail_closed_on_stale_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Scorecard",
            url="https://stale-scorecard.example",
            client="Client Scorecard Gap",
            uptime_ok="false",
            ssl_days="4",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/site-scorecards").json()

    assert payload["site_count"] == 1
    assert payload["critical_count"] == 0
    assert payload["warning_count"] == 0
    assert payload["healthy_count"] == 0
    assert payload["unknown_count"] == 1
    scorecard = payload["sites"][0]
    assert scorecard["status"] == "unknown"
    assert scorecard["observed_status"] == "critical"
    assert scorecard["score"] is None
    assert scorecard["observed_score"] < 65
    assert scorecard["snapshot_freshness"] == "stale"
    assert scorecard["snapshot_age_hours"] > 168
    assert set(scorecard["badges"].values()) == {"unknown"}
    assert scorecard["observed_badges"]["availability"] == "critical"
    assert scorecard["observed_alert_count"] >= 5
    assert scorecard["alert_count"] == 0
    assert scorecard["next_action"] == "Capture a fresh fleet snapshot before relying on this scorecard."


def test_api_site_scorecards_fail_closed_on_stale_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Scorecard",
            url="https://stale-care-scorecard.example",
            client="Client Scorecard Gap",
            uptime_ok="false",
            ssl_days="4",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/site-scorecards").json()

    assert payload["current_snapshot_count"] == 1
    assert payload["current_care_check_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["scorecard_evidence_percent"] == 0
    assert payload["critical_count"] == 0
    assert payload["unknown_count"] == 1
    scorecard = payload["sites"][0]
    assert scorecard["snapshot_freshness"] == "current"
    assert scorecard["care_check_freshness"] == "stale"
    assert scorecard["care_check_age_hours"] > 168
    assert scorecard["evidence_status"] == "incomplete"
    assert scorecard["status"] == "unknown"
    assert scorecard["observed_status"] == "critical"
    assert scorecard["score"] is None
    assert set(scorecard["badges"].values()) == {"unknown"}
    assert scorecard["alert_count"] == 0
    assert scorecard["next_action"] == (
        "Capture a fresh care check before relying on site health."
    )


def test_api_site_scorecards_include_sites_missing_initial_snapshot_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/sites",
        data={
            "name": "Missing Scorecard Evidence",
            "url": "https://missing-scorecard.example",
            "client": "Client Scorecard Gap",
        },
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current Scorecard Evidence",
            url="https://current-scorecard.example",
            client="Client Scorecard Current",
        ),
        follow_redirects=False,
    )

    payload = client.get("/api/site-scorecards").json()

    assert payload["site_count"] == 2
    assert payload["monitored_site_count"] == 1
    assert payload["current_snapshot_count"] == 1
    assert payload["missing_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 0
    assert payload["current_care_check_count"] == 1
    assert payload["missing_care_check_count"] == 1
    assert payload["stale_care_check_count"] == 0
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["scorecard_evidence_percent"] == 50
    assert payload["healthy_count"] == 1
    assert payload["unknown_count"] == 1
    missing = payload["sites"][0]
    assert missing == {
        "name": "Missing Scorecard Evidence",
        "url": "https://missing-scorecard.example",
        "client": "Client Scorecard Gap",
        "score": None,
        "observed_score": None,
        "status": "unknown",
        "observed_status": None,
        "badges": {
            "availability": "unknown",
            "tls": "unknown",
            "updates": "unknown",
            "backups": "unknown",
            "performance": "unknown",
            "security": "unknown",
        },
        "observed_badges": None,
        "alert_count": 0,
        "observed_alert_count": 0,
        "next_action": "Capture an initial combined care check and fleet snapshot.",
        "latest_snapshot_at": None,
        "snapshot_freshness": "missing",
        "snapshot_age_hours": None,
        "latest_care_check_at": None,
        "care_check_freshness": "missing",
        "care_check_age_hours": None,
        "evidence_status": "incomplete",
    }


def test_api_snapshot_history_returns_recent_snapshots_newest_first(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="History Site", url="https://history.example", client="Client History", response_ms="200"),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="History Site",
            url="https://history.example",
            client="Client History",
            uptime_ok="false",
            ssl_days="2",
            wp_updates="7",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/snapshot-history?limit=1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["limit"] == 1
    assert payload["snapshot_count"] == 1
    assert payload["previous_offset"] is None
    assert payload["next_offset"] == 1
    latest = payload["snapshots"][0]
    assert isinstance(latest["snapshot_id"], int)
    assert latest["name"] == "History Site"
    assert latest["client"] == "Client History"
    assert latest["status"] == "red"
    assert latest["uptime_ok"] is False
    assert latest["alert_count"] >= 5
    assert latest["alerts"][0]["severity"] == "critical"


def test_api_snapshot_history_supports_pagination(tmp_path):
    client = make_test_client(tmp_path)
    for i in range(4):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=f"History Site {i}",
                url=f"https://history-{i}.example",
                response_ms=str(200 + i * 100),
            ),
            follow_redirects=False,
        )

    response = client.get("/api/snapshot-history?limit=2&offset=1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["limit"] == 2
    assert payload["offset"] == 1
    assert payload["snapshot_count"] == 2
    assert payload["total_snapshot_count"] == 4
    assert payload["has_more"] is True
    assert payload["range_start"] == 2
    assert payload["range_end"] == 3
    assert payload["remaining_count"] == 1
    assert payload["previous_offset"] == 0
    assert payload["next_offset"] == 3
    assert payload["snapshots"][0]["snapshot_id"] > payload["snapshots"][1]["snapshot_id"]
    assert [snapshot["response_ms"] for snapshot in payload["snapshots"]] == [400, 300]


@pytest.mark.parametrize(
    ("path", "count_key", "rows_key"),
    [
        ("/api/snapshot-history", "snapshot_count", "snapshots"),
        ("/api/care-check-history", "care_check_count", "care_checks"),
        ("/api/site-snapshot-history?url=https://bounded-history.example", "snapshot_count", "snapshots"),
    ],
)
def test_history_apis_clamp_offsets_past_the_last_page(tmp_path, path, count_key, rows_key):
    client = make_test_client(tmp_path)
    for response_ms in (200, 300, 400):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="Bounded History",
                url="https://bounded-history.example",
                response_ms=str(response_ms),
            ),
            follow_redirects=False,
        )

    separator = "&" if "?" in path else "?"
    payload = client.get(f"{path}{separator}limit=2&offset=999").json()

    assert payload["limit"] == 2
    assert payload["offset"] == 2
    assert payload[count_key] == 1
    assert payload["page_number"] == 2
    assert payload["page_count"] == 2
    assert payload["range_start"] == 3
    assert payload["range_end"] == 3
    assert payload["remaining_count"] == 0
    assert payload["first_offset"] == 0
    assert payload["last_offset"] == 2
    assert payload["previous_offset"] == 0
    assert payload["next_offset"] is None
    assert len(payload[rows_key]) == 1


@pytest.mark.parametrize(
    ("path", "count_key", "rows_key"),
    [
        ("/api/snapshot-history", "snapshot_count", "snapshots"),
        ("/api/care-check-history", "care_check_count", "care_checks"),
        ("/api/site-snapshot-history?url=https://empty-history.example", "snapshot_count", "snapshots"),
    ],
)
def test_history_apis_reset_offsets_when_filtered_history_is_empty(tmp_path, path, count_key, rows_key):
    client = make_test_client(tmp_path)

    separator = "&" if "?" in path else "?"
    payload = client.get(f"{path}{separator}limit=2&offset=999").json()

    assert payload["offset"] == 0
    assert payload[count_key] == 0
    assert payload["page_number"] == 0
    assert payload["page_count"] == 0
    assert payload["range_start"] is None
    assert payload["range_end"] is None
    assert payload["remaining_count"] == 0
    assert payload["first_offset"] is None
    assert payload["last_offset"] is None
    assert payload["previous_offset"] is None
    assert payload["next_offset"] is None
    assert payload[rows_key] == []


def test_api_snapshot_history_filters_by_normalized_site_url(tmp_path):
    client = make_test_client(tmp_path)
    for response_ms in (200, 500, 800):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="Filtered History Site",
                url="https://filtered-history.example",
                response_ms=str(response_ms),
            ),
            follow_redirects=False,
        )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Other History Site", url="https://other-history.example"),
        follow_redirects=False,
    )

    response = client.get(
        "/api/snapshot-history",
        params={"url": "HTTPS://FILTERED-HISTORY.EXAMPLE:443/#snapshots", "limit": 2},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["url"] == "https://filtered-history.example"
    assert payload["snapshot_count"] == 2
    assert payload["total_snapshot_count"] == 3
    assert payload["has_more"] is True
    assert [snapshot["response_ms"] for snapshot in payload["snapshots"]] == [800, 500]
    assert all(snapshot["url"] == payload["url"] for snapshot in payload["snapshots"])


def test_api_snapshot_history_filters_and_paginates_by_client(tmp_path):
    client = make_test_client(tmp_path)
    for i in range(3):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=f"Alpha History {i}",
                url=f"https://alpha-history-{i}.example",
                client="Client Alpha",
                response_ms=str(300 + i * 100),
            ),
            follow_redirects=False,
        )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta History",
            url="https://beta-history.example",
            client="Client Beta",
            response_ms="900",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/snapshot-history",
        params={"client": "  Client Alpha  ", "limit": 2},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["url"] is None
    assert payload["client"] == "Client Alpha"
    assert payload["snapshot_count"] == 2
    assert payload["total_snapshot_count"] == 3
    assert payload["has_more"] is True
    assert [snapshot["response_ms"] for snapshot in payload["snapshots"]] == [500, 400]
    assert all(snapshot["client"] == payload["client"] for snapshot in payload["snapshots"])


def test_api_site_trends_empty_inventory_is_unverified(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/site-trends")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 0
    assert payload["status"] == "yellow"
    assert payload["trend_evidence_percent"] == 0
    assert payload["trends"] == []


def test_api_site_trends_compares_latest_snapshot_to_previous(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Trend Regressing", url="https://trend-regressing.example", client="Client Trend"),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Trend Regressing",
            url="https://trend-regressing.example",
            client="Client Trend",
            uptime_ok="false",
            ssl_days="5",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2200",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Trend Improving",
            url="https://trend-improving.example",
            client="Client Trend",
            uptime_ok="false",
            ssl_days="5",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2200",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Trend Improving", url="https://trend-improving.example", client="Client Trend"),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Trend New", url="https://trend-new.example", client="Client New"),
        follow_redirects=False,
    )

    response = client.get("/api/site-trends?limit=10")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["snapshot_limit"] == 10
    assert payload["status"] == "red"
    assert payload["site_count"] == 3
    assert payload["regressing_count"] == 1
    assert payload["improving_count"] == 1
    assert payload["new_count"] == 1
    assert [trend["trend_status"] for trend in payload["trends"]] == ["regressing", "new", "improving"]
    regressing = payload["trends"][0]
    assert regressing["name"] == "Trend Regressing"
    assert regressing["score_delta"] < 0
    assert regressing["previous_score"] > regressing["latest_score"]
    assert regressing["recommended_action"] == "Review recent changes and open a remediation task for the regression."
    improving = payload["trends"][2]
    assert improving["name"] == "Trend Improving"
    assert improving["score_delta"] > 0
    assert improving["recommended_action"] == "Continue monitoring the site trend."


def test_api_site_trends_filters_history_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    for response_ms in (200, 1800):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="Alpha Trend",
                url="https://alpha-client-trend.example",
                client="Client Alpha",
                response_ms=str(response_ms),
            ),
            follow_redirects=False,
        )
    for response_ms in (200, 300, 400, 500):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="Noisy Beta Trend",
                url="https://beta-client-trend.example",
                client="Client Beta",
                response_ms=str(response_ms),
            ),
            follow_redirects=False,
        )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unassigned Trend",
            url="https://unassigned-client-trend.example",
            client="",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/site-trends",
        params={"client": "  Client Alpha  ", "limit": 2},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Client Alpha"
    assert payload["snapshot_limit"] == 2
    assert payload["site_count"] == 1
    assert payload["regressing_count"] == 1
    assert [trend["name"] for trend in payload["trends"]] == ["Alpha Trend"]
    assert payload["trends"][0]["previous_score"] is not None
    assert payload["trends"][0]["trend_status"] == "regressing"

    unassigned = client.get(
        "/api/site-trends",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["site_count"] == 1
    assert [trend["name"] for trend in unassigned["trends"]] == [
        "Unassigned Trend"
    ]


def test_api_site_trends_rejects_unknown_client(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Trend",
            url="https://known-client-trend.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/site-trends",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
    }


def test_api_site_trends_includes_tracked_sites_missing_snapshot_history(tmp_path):
    client = make_test_client(tmp_path)
    for index in range(3):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=f"Current Trend Site {index}",
                url=f"https://current-trend-{index}.example",
                client="Client Trend Coverage",
            ),
            follow_redirects=False,
        )
    client.post(
        "/sites",
        data={
            "name": "Missing Trend Site",
            "url": "https://missing-trend.example",
            "client": "Client Trend Coverage",
        },
        follow_redirects=False,
    )

    response = client.get("/api/site-trends?limit=2")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 4
    assert payload["monitored_site_count"] == 3
    assert payload["current_evidence_count"] == 3
    assert payload["missing_snapshot_count"] == 1
    assert payload["unknown_count"] == 1
    assert payload["trend_evidence_percent"] == 75
    missing = payload["trends"][0]
    assert missing == {
        "name": "Missing Trend Site",
        "url": "https://missing-trend.example",
        "client": "Client Trend Coverage",
        "latest_score": None,
        "previous_score": None,
        "score_delta": None,
        "trend_status": "unknown",
        "observed_latest_score": None,
        "observed_previous_score": None,
        "observed_score_delta": None,
        "observed_trend_status": None,
        "snapshot_freshness": "missing",
        "snapshot_age_hours": None,
        "latest_snapshot_at": None,
        "previous_snapshot_at": None,
        "care_check_freshness": "missing",
        "care_check_age_hours": None,
        "latest_care_check_at": None,
        "evidence_status": "incomplete",
        "recommended_action": (
            "Capture an initial combined care check and fleet snapshot "
            "before relying on site trend status."
        ),
    }


def test_api_site_trends_fail_closed_when_latest_snapshot_is_stale(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Trend Site",
            url="https://stale-trend.example",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Trend Site",
            url="https://stale-trend.example",
            uptime_ok="false",
            ssl_days="3",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where id = (select max(id) from snapshots)",
            ("2000-01-01 00:00:00",),
        )

    payload = client.get("/api/site-trends").json()

    assert payload["site_count"] == 1
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["unknown_count"] == 1
    assert payload["trend_evidence_percent"] == 0
    assert payload["regressing_count"] == 0
    trend = payload["trends"][0]
    assert trend["trend_status"] == "unknown"
    assert trend["latest_score"] is None
    assert trend["previous_score"] is None
    assert trend["score_delta"] is None
    assert trend["observed_latest_score"] < trend["observed_previous_score"]
    assert trend["observed_score_delta"] < 0
    assert trend["observed_trend_status"] == "regressing"
    assert trend["snapshot_freshness"] == "stale"
    assert trend["snapshot_age_hours"] > 168
    assert trend["recommended_action"] == (
        "Capture a fresh fleet snapshot before relying on site trend status."
    )


def test_api_site_trends_requires_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Trend Site",
            url="https://stale-care-trend.example",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Trend Site",
            url="https://stale-care-trend.example",
            uptime_ok="false",
            ssl_days="3",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set checked_at = ? where id = "
            "(select max(id) from care_checks)",
            ("2000-01-01 00:00:00",),
        )

    payload = client.get("/api/site-trends").json()

    assert payload["site_count"] == 1
    assert payload["status"] == "yellow"
    assert payload["current_snapshot_count"] == 1
    assert payload["current_evidence_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["unknown_count"] == 1
    assert payload["trend_evidence_percent"] == 0
    assert payload["regressing_count"] == 0
    trend = payload["trends"][0]
    assert trend["trend_status"] == "unknown"
    assert trend["latest_score"] is None
    assert trend["previous_score"] is None
    assert trend["score_delta"] is None
    assert trend["observed_latest_score"] < trend["observed_previous_score"]
    assert trend["observed_score_delta"] < 0
    assert trend["observed_trend_status"] == "regressing"
    assert trend["snapshot_freshness"] == "current"
    assert trend["care_check_freshness"] == "stale"
    assert trend["care_check_age_hours"] > 168
    assert trend["evidence_status"] == "incomplete"
    assert trend["recommended_action"] == (
        "Capture a fresh care check before relying on site trend status."
    )


def test_api_site_trends_prevents_one_site_from_crowding_out_other_histories(tmp_path):
    client = make_test_client(tmp_path)
    for response_ms in (300, 1800):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="Quiet Trend Site",
                url="https://quiet-trend.example",
                response_ms=str(response_ms),
            ),
            follow_redirects=False,
        )
    for response_ms in (200, 300, 400, 500):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="Frequent Trend Site",
                url="https://frequent-trend.example",
                response_ms=str(response_ms),
            ),
            follow_redirects=False,
        )

    response = client.get("/api/site-trends?limit=4")

    assert response.status_code == 200
    payload = response.json()
    assert payload["snapshot_limit"] == 4
    assert payload["site_count"] == 2
    trends = {trend["name"]: trend for trend in payload["trends"]}
    assert trends["Quiet Trend Site"]["previous_score"] is not None
    assert trends["Quiet Trend Site"]["trend_status"] == "regressing"
    assert trends["Frequent Trend Site"]["previous_score"] is not None


def test_api_action_matrix_groups_open_actions_by_client_and_site(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Matrix Store",
            url="https://critical-matrix.example",
            client="Client Matrix",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Matrix Blog",
            url="https://warning-matrix.example",
            client="Client Matrix",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Other Warning",
            url="https://other-warning-matrix.example",
            client="Other Client",
            wp_updates="1",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/action-matrix")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["client_count"] == 2
    assert payload["site_count"] == 3
    assert payload["open_action_count"] >= 4
    assert payload["critical_action_count"] >= 1
    assert payload["warning_action_count"] >= 2
    assert [row["client"] for row in payload["clients"]] == ["Client Matrix", "Other Client"]
    matrix = payload["clients"][0]
    assert matrix["site_count"] == 2
    assert matrix["critical_action_count"] >= 1
    assert matrix["warning_action_count"] >= 1
    assert matrix["lowest_score"] < 70
    assert matrix["latest_snapshot_at"]
    assert [site["site"] for site in matrix["sites"]] == ["Critical Matrix Store", "Warning Matrix Blog"]
    assert matrix["sites"][0]["top_severity"] == "critical"
    assert matrix["sites"][0]["top_recommended_action"] == "Confirm site availability, hosting status, and recent deploys."
    assert matrix["sites"][1]["top_severity"] == "warning"


def test_api_action_matrix_surfaces_paired_monitoring_gaps(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current Matrix Evidence",
            url="https://current-matrix-evidence.example",
            client="Current Matrix Client",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Matrix Evidence",
            url="https://stale-care-matrix-evidence.example",
            client="Gap Matrix Client",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Matrix Evidence",
            "url": "https://missing-matrix-evidence.example",
            "client": "Gap Matrix Client",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set checked_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-care-matrix-evidence.example"),
        )

    response = client.get("/api/action-matrix")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["tracked_client_count"] == 2
    assert payload["client_count"] == 0
    assert payload["site_count"] == 0
    assert payload["open_action_count"] == 0
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_client_count"] == 1
    assert payload["monitoring_gap_count"] == 2
    assert payload["snapshot_gap_count"] == 1
    assert payload["care_check_gap_count"] == 2
    assert payload["clients"] == []

    assert len(payload["monitoring_clients"]) == 1
    gap_client = payload["monitoring_clients"][0]
    assert gap_client["client"] == "Gap Matrix Client"
    assert gap_client["monitoring_gap_count"] == 2
    assert gap_client["snapshot_gap_count"] == 1
    assert gap_client["care_check_gap_count"] == 2
    assert [site["name"] for site in gap_client["sites"]] == [
        "Missing Matrix Evidence",
        "Stale Care Matrix Evidence",
    ]
    assert gap_client["sites"][0]["recommended_action"] == (
        "Capture an initial combined care check and fleet snapshot."
    )
    assert gap_client["sites"][1]["recommended_action"] == (
        "Capture a fresh care check before relying on site health."
    )


def test_api_site_priorities_returns_bounded_dispatch_queue(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Priority Critical Store",
            url="https://priority-critical.example",
            client="Client Priority",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Priority Warning Blog",
            url="https://priority-warning.example",
            client="Client Priority",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Priority Healthy Site", url="https://priority-healthy.example"),
        follow_redirects=False,
    )

    response = client.get("/api/site-priorities?limit=1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["limit"] == 1
    assert payload["site_count"] == 3
    assert payload["priority_site_count"] == 2
    assert payload["returned_site_count"] == 1
    top_site = payload["sites"][0]
    assert top_site["name"] == "Priority Critical Store"
    assert top_site["client"] == "Client Priority"
    assert top_site["priority_score"] > 100
    assert top_site["critical_alert_count"] >= 1
    assert top_site["warning_alert_count"] >= 1
    assert top_site["top_severity"] == "critical"
    assert top_site["next_action"] == "Confirm site availability, hosting status, and recent deploys."


def test_api_site_priorities_surfaces_incomplete_monitoring_coverage(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Priority Site",
            url="https://stale-priority.example",
            client="Client Priority Gap",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Priority Site",
            "url": "https://missing-priority.example",
            "client": "Client Priority Gap",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/site-priorities")

    assert response.status_code == 200
    payload = response.json()
    assert payload["site_count"] == 2
    assert payload["monitored_site_count"] == 1
    assert payload["current_snapshot_count"] == 0
    assert payload["missing_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 1
    assert payload["monitoring_gap_count"] == 2
    assert payload["priority_evidence_percent"] == 0
    assert payload["priority_site_count"] == 0
    assert payload["returned_site_count"] == 0
    assert payload["sites"] == []


def test_api_site_priorities_filters_queue_and_coverage_by_client(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, account, fields in (
        ("Alpha Risk", "https://alpha-risk.example", "Alpha", {"wp_updates": "3"}),
        ("Alpha Stale", "https://alpha-stale.example", "Alpha", {"uptime_ok": "false"}),
        ("Beta Risk", "https://beta-risk.example", "Beta", {"uptime_ok": "false"}),
        ("Unassigned Risk", "https://unassigned-risk.example", "", {"wp_updates": "1"}),
    ):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, client=account, **fields),
            follow_redirects=False,
        ).status_code == 303
    assert client.post(
        "/sites",
        data={"name": "Alpha Missing", "url": "https://alpha-missing.example", "client": "Alpha"},
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://alpha-stale.example"),
        )

    fleet = client.get("/api/site-priorities").json()
    assert fleet["client"] is None
    assert fleet["site_count"] == 5

    response = client.get("/api/site-priorities", params={"client": "  Alpha  "})
    assert response.status_code == 200
    alpha = response.json()
    assert alpha["client"] == "Alpha"
    assert alpha["site_count"] == 3
    assert alpha["monitored_site_count"] == 2
    assert alpha["current_snapshot_count"] == 1
    assert alpha["current_care_check_count"] == 2
    assert alpha["current_evidence_count"] == 1
    assert alpha["missing_snapshot_count"] == 1
    assert alpha["stale_snapshot_count"] == 1
    assert alpha["care_check_gap_count"] == 1
    assert alpha["monitoring_gap_count"] == 2
    assert alpha["priority_evidence_percent"] == 33
    assert alpha["priority_site_count"] == alpha["returned_site_count"] == 1
    assert [site["name"] for site in alpha["sites"]] == ["Alpha Risk"]

    unassigned = client.get("/api/site-priorities", params={"client": "unassigned"}).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["site_count"] == 1
    assert [site["name"] for site in unassigned["sites"]] == ["Unassigned Risk"]

    unknown = client.get("/api/site-priorities", params={"client": "Absent"})
    assert unknown.status_code == 404
    assert unknown.json() == {"detail": "No tracked sites found for client 'Absent'."}
    assert client.get("/api/site-priorities", params={"client": "  "}).status_code == 422


def test_api_client_priorities_rolls_up_dispatch_priority_by_account(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Client A Critical",
            url="https://client-a-critical.example",
            client="Client A",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Client A Warning",
            url="https://client-a-warning.example",
            client="Client A",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Client B Warning",
            url="https://client-b-warning.example",
            client="Client B",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Client C Healthy", url="https://client-c-healthy.example", client="Client C"),
        follow_redirects=False,
    )

    response = client.get("/api/client-priorities?limit=1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["limit"] == 1
    assert payload["client_count"] == 2
    assert payload["returned_client_count"] == 1
    assert payload["total_priority_score"] > 0
    assert len(payload["clients"]) == 1
    client_a = payload["clients"][0]
    assert client_a["client"] == "Client A"
    assert client_a["priority_site_count"] == 2
    assert client_a["priority_score"] > client_a["top_site_priority_score"] > 100
    assert client_a["critical_alert_count"] >= 1
    assert client_a["warning_alert_count"] >= 1
    assert client_a["lowest_score"] < 70
    assert client_a["top_site"] == "Client A Critical"
    assert client_a["latest_snapshot_at"]


@pytest.mark.parametrize("newest_first", [False, True])
@pytest.mark.parametrize("sqlite_older", [False, True])
def test_client_priorities_latest_snapshot_compares_instants(
    tmp_path, newest_first, sqlite_older,
):
    client = make_test_client(tmp_path)
    now = datetime.now(timezone.utc)
    older_instant = now - timedelta(hours=2)
    older = (
        older_instant.strftime("%Y-%m-%d %H:%M:%S")
        if sqlite_older else older_instant.astimezone(
            timezone(timedelta(hours=5))
        ).isoformat(timespec="seconds")
    )
    newer = (now - timedelta(minutes=30)).astimezone(
        timezone(timedelta(hours=-4))
    ).isoformat(sep=" " if sqlite_older else "T", timespec="seconds")
    assert older > newer  # Text order contradicts the actual UTC instants.
    stamps = [newer, older] if newest_first else [older, newer]
    for index, stamp in enumerate(stamps):
        url = f"https://priority-offset-{index}.example"
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=f"Priority {index}", url=url, client="Offset Client", wp_updates="2",
            ),
            follow_redirects=False,
        ).status_code == 303
        with sqlite3.connect(tmp_path / "test.sqlite3") as con:
            con.execute(
                "update snapshots set captured_at = ? where site_id = "
                "(select id from sites where url = ?)",
                (stamp, url),
            )

    response = client.get("/api/client-priorities")
    assert response.status_code == 200
    payload = response.json()
    assert payload["current_evidence_count"] == 2
    assert payload["monitoring_gap_count"] == 0
    assert payload["client_count"] == 1
    account = payload["clients"][0]
    assert account["priority_site_count"] == 2
    assert account["latest_snapshot_at"] == newer
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        assert [row[0] for row in con.execute(
            "select captured_at from snapshots order by id"
        )] == stamps  # Reporting must not rewrite recorded evidence.


def test_api_client_priorities_surfaces_incomplete_monitoring_coverage(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Client Priority Site",
            url="https://stale-client-priority.example",
            client="Client Priority Stale",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Current Healthy Priority Site",
            url="https://current-healthy-priority.example",
            client="Client Priority Healthy",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Client Priority Site",
            "url": "https://missing-client-priority.example",
            "client": "Client Priority Missing",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update snapshots set captured_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-client-priority.example"),
        )

    response = client.get("/api/client-priorities")

    assert response.status_code == 200
    payload = response.json()
    assert payload["tracked_client_count"] == 3
    assert payload["monitored_client_count"] == 2
    assert payload["monitoring_gap_client_count"] == 2
    assert payload["tracked_site_count"] == 3
    assert payload["monitored_site_count"] == 2
    assert payload["current_snapshot_count"] == 1
    assert payload["missing_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 1
    assert payload["monitoring_gap_count"] == 2
    assert payload["priority_evidence_percent"] == 33
    assert payload["client_count"] == 0
    assert payload["returned_client_count"] == 0
    assert payload["clients"] == []


def test_priority_apis_require_current_paired_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unpaired Priority Risk",
            url="https://unpaired-priority-risk.example",
            client="Client Priority Care Gap",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="120",
            response_ms="2600",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    site_priorities = client.get("/api/site-priorities").json()

    assert site_priorities["current_snapshot_count"] == 1
    assert site_priorities["current_care_check_count"] == 0
    assert site_priorities["current_evidence_count"] == 0
    assert site_priorities["care_check_gap_count"] == 1
    assert site_priorities["monitoring_gap_count"] == 1
    assert site_priorities["priority_evidence_percent"] == 0
    assert site_priorities["priority_site_count"] == 0
    assert site_priorities["returned_site_count"] == 0
    assert site_priorities["sites"] == []

    client_priorities = client.get("/api/client-priorities").json()

    assert client_priorities["current_snapshot_count"] == 1
    assert client_priorities["current_care_check_count"] == 0
    assert client_priorities["current_evidence_count"] == 0
    assert client_priorities["care_check_gap_count"] == 1
    assert client_priorities["monitoring_gap_client_count"] == 1
    assert client_priorities["monitoring_gap_count"] == 1
    assert client_priorities["priority_evidence_percent"] == 0
    assert client_priorities["client_count"] == 0
    assert client_priorities["returned_client_count"] == 0
    assert client_priorities["total_priority_score"] == 0
    assert client_priorities["clients"] == []


def test_api_operations_kpis_warns_when_no_sites_are_registered(tmp_path):
    client = make_test_client(tmp_path)

    summary = client.get("/api/summary").json()
    kpis = client.get("/api/operations-kpis").json()

    assert summary["overall_status"] == "yellow"
    assert kpis["status"] == "yellow"
    assert kpis["site_count"] == 0
    assert kpis["current_evidence_count"] == 0
    assert kpis["average_score"] is None
    assert kpis["recommended_focus"] == (
        "Register a site and capture its first paired care check and fleet snapshot."
    )


@pytest.mark.parametrize(
    ("fleet_score", "care_score", "care_status", "expected_status"),
    [
        (100, 64, "green", "red"),
        (100, 65, "green", "yellow"),
        (100, 84, "green", "yellow"),
        (100, 85, "green", "green"),
        (100, 100, "yellow", "yellow"),
        (100, 100, "red", "red"),
        (64, 100, "green", "red"),
        (65, 100, "green", "yellow"),
        (84, 100, "green", "yellow"),
    ],
)
def test_api_operations_kpis_reconciles_current_paired_risk(
    tmp_path, fleet_score, care_score, care_status, expected_status
):
    client = make_test_client(tmp_path)
    for index in range(4):
        assert client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name=f"KPI Paired Site {index}",
                url=f"https://kpi-paired-{index}.example",
            ),
            follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set score = ? where site_id = 1", (fleet_score,))
        con.execute(
            "update care_checks set score = ?, status = ?, actions_json = '[]' where site_id = 1",
            (care_score, care_status),
        )
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]
    summary = client.get("/api/summary").json()

    response = client.get("/api/operations-kpis")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == summary["overall_status"] == expected_status
    assert payload["red_site_count"] == summary["needs_attention"] == int(expected_status == "red")
    assert payload["yellow_site_count"] == summary["maintenance_sites"] == int(expected_status == "yellow")
    assert payload["green_site_count"] == summary["healthy_sites"] == (4 if expected_status == "green" else 3)
    assert payload["average_score"] == summary["average_score"] >= 85
    assert payload["current_evidence_count"] == 4
    assert payload["monitoring_gap_count"] == 0
    assert payload["open_action_count"] == 0
    assert payload["immediate_action_count"] == 0
    assert payload["scheduled_action_count"] == 0
    if expected_status == "green":
        assert payload["recommended_focus"] == "Continue normal monitoring cadence."
    else:
        watchlist = client.get("/api/site-watchlist").json()["sites"]
        assert payload["recommended_focus"] == watchlist[0]["recommended_action"]
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize("source", ["care_checks", "snapshots"])
@pytest.mark.parametrize("freshness", ["missing", "stale", "invalid", "clock_skew"])
def test_api_operations_kpis_does_not_escalate_incomplete_paired_care_risk(
    tmp_path, source, freshness
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 10, status = 'red', actions_json = '[]'")
        if freshness == "missing":
            con.execute(f"delete from {source}")
        else:
            timestamp = {
                "stale": "2000-01-01 00:00:00",
                "invalid": "not-a-timestamp",
                "clock_skew": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat(),
            }[freshness]
            column = "checked_at" if source == "care_checks" else "captured_at"
            con.execute(f"update {source} set {column} = ?", (timestamp,))

    payload = client.get("/api/operations-kpis").json()

    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["average_score"] is None
    assert payload["green_site_count"] == payload["yellow_site_count"] == payload["red_site_count"] == 0
    assert payload["open_action_count"] == 0
    assert payload["recommended_focus"] != "Continue normal monitoring cadence."
    assert "latest care check" not in payload["recommended_focus"]


def test_api_operations_kpis_prioritizes_current_care_risk_over_scheduled_work(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Scheduled KPI Work", url="https://kpi-scheduled.example", wp_updates="1",
        ),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 10, status = 'green', actions_json = '[]' where site_id = 1")

    payload = client.get("/api/operations-kpis").json()

    assert payload["status"] == "red"
    assert payload["red_site_count"] == 1
    assert payload["yellow_site_count"] == 1
    assert payload["green_site_count"] == 0
    assert payload["immediate_action_count"] == 0
    assert payload["scheduled_action_count"] == 1
    assert payload["recommended_focus"] == "Review the latest care check and resolve reported risks."


def test_api_operations_kpis_returns_management_rollup(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="KPI Critical Store",
            url="https://kpi-critical.example",
            client="Client KPI Critical",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="KPI Warning Blog",
            url="https://kpi-warning.example",
            client="Client KPI Warning",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="KPI Healthy Site",
            url="https://kpi-healthy.example",
            client="Client KPI Healthy",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/operations-kpis")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "red"
    assert payload["site_count"] == 3
    assert payload["red_site_count"] == 1
    assert payload["yellow_site_count"] == 1
    assert payload["green_site_count"] == 1
    assert payload["open_action_count"] >= 6
    assert payload["immediate_action_count"] >= 1
    assert payload["scheduled_action_count"] >= 1
    assert payload["approval_needed_count"] == 2
    assert payload["priority_site_count"] == 2
    assert payload["top_priority_site"] == "KPI Critical Store"
    assert payload["recommended_focus"] == "Confirm site availability, hosting status, and recent deploys."


def test_api_operations_kpis_warns_about_monitoring_gaps(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Stale KPI Site", url="https://stale-kpi.example"),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={"name": "Missing KPI Site", "url": "https://missing-kpi.example"},
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/operations-kpis")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 2
    assert payload["monitored_site_count"] == 1
    assert payload["missing_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 1
    assert payload["monitoring_coverage_percent"] == 50
    assert payload["snapshot_freshness_percent"] == 0
    assert payload["average_score"] is None
    assert payload["observed_average_score"] == 100
    assert payload["recommended_focus"] == "Capture initial fleet snapshots for unmonitored sites."


def test_api_operations_kpis_warns_when_care_check_evidence_is_stale(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care KPI Site",
            url="https://stale-care-kpi.example",
            client="Client KPI Care Gap",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/operations-kpis")

    assert response.status_code == 200
    payload = response.json()
    assert payload["status"] == "yellow"
    assert payload["site_count"] == 1
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 1
    assert payload["snapshot_gap_count"] == 0
    assert payload["care_check_gap_count"] == 1
    assert payload["paired_coverage_percent"] == 0
    assert payload["average_score"] is None
    assert payload["observed_average_score"] < 65
    assert payload["red_site_count"] == 0
    assert payload["yellow_site_count"] == 0
    assert payload["green_site_count"] == 0
    assert payload["open_action_count"] == 0
    assert payload["priority_site_count"] == 0
    assert payload["top_priority_site"] is None
    assert payload["recommended_focus"] == (
        "Capture a fresh care check before relying on site health."
    )


@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status", "healthy_count"),
    [
        (64, "green", "red", 0),
        (65, "green", "yellow", 0),
        (84, "green", "yellow", 0),
        (85, "green", "green", 1),
        (100, "yellow", "yellow", 0),
        (100, "red", "red", 0),
    ],
)
def test_client_update_briefs_reconcile_current_paired_care_risk(
    tmp_path, care_score, care_status, expected_status, healthy_count
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(client="Care Account"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = ?, status = ?, actions_json = '[]'",
            (care_score, care_status),
        )
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]

    payload = client.get("/api/client-update-briefs").json()
    brief = payload["clients"][0]
    assert brief["status"] == expected_status
    assert brief["status"] == client.get("/api/client-digest").json()["clients"][0]["status"]
    assert payload[f"{expected_status}_count"] == 1
    assert brief["healthy_site_count"] == healthy_count
    assert brief["average_score"] == 100
    assert brief["open_action_count"] == 0
    assert brief["immediate_action_count"] == brief["scheduled_action_count"] == 0
    assert brief["current_evidence_count"] == 1
    assert brief["monitoring_gap_count"] == 0
    if expected_status != "green":
        assert brief["client_message"] == "0 sites are healthy; 0 open actions remain in the work queue."
        assert brief["top_site"] == "Test Site"
        assert brief["next_action"] == "Review the latest care check and resolve reported risks."
    else:
        assert brief["top_site"] is None
        assert brief["next_action"] == "Continue normal monitoring cadence."
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize("source", ["care_checks", "snapshots"])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "9999-01-01 00:00:00", None])
def test_client_update_briefs_do_not_escalate_incomplete_paired_care_risk(
    tmp_path, source, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(client="Care Account"),
        follow_redirects=False,
    ).status_code == 303
    timestamp_column = "checked_at" if source == "care_checks" else "captured_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 10, status = 'red', actions_json = '[]'")
        if timestamp is None:
            con.execute(f"delete from {source}")
        else:
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    payload = client.get("/api/client-update-briefs").json()
    brief = payload["clients"][0]
    assert brief["status"] == "yellow"
    assert payload["red_count"] == 0
    assert brief["healthy_site_count"] == 0
    assert brief["current_evidence_count"] == 0
    assert brief["monitoring_gap_count"] == 1
    assert brief["open_action_count"] == 0
    assert brief["next_action"] != "Review the latest care check and resolve reported risks."
    assert "monitoring gap requires follow-up" in brief["client_message"]


def test_client_update_briefs_prioritize_critical_care_over_scheduled_fleet_work(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, account, updates in [
        ("Urgent Care", "https://urgent-care.example", "Risk Account", "0"),
        ("Scheduled Fleet", "https://scheduled-fleet.example", "Risk Account", "1"),
        ("Healthy Site", "https://healthy-account.example", "Healthy Account", "0"),
    ]:
        assert client.post(
            "/snapshot", data=valid_snapshot_payload(
                name=name, url=url, client=account, wp_updates=updates,
            ), follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = 10, status = 'green', "
            "actions_json = '[\"Investigate the urgent care finding.\"]' "
            "where site_id = (select id from sites where url = ?)",
            ("https://urgent-care.example",),
        )

    payload = client.get("/api/client-update-briefs").json()
    risk, healthy = payload["clients"]
    assert risk["client"] == "Risk Account"
    assert risk["status"] == "red"
    assert risk["healthy_site_count"] == 0
    assert risk["average_score"] >= 85
    assert risk["open_action_count"] == risk["scheduled_action_count"] == 1
    assert risk["immediate_action_count"] == 0
    assert risk["top_site"] == "Urgent Care"
    assert risk["next_action"] == "Investigate the urgent care finding."
    assert healthy["client"] == "Healthy Account"
    assert healthy["status"] == "green"
    assert healthy["healthy_site_count"] == 1
    assert healthy["next_action"] == "Continue normal monitoring cadence."


def test_api_client_update_briefs_returns_client_facing_status_notes(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Critical Client Update",
            url="https://critical-update.example",
            client="Client Update Critical",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Warning Client Update",
            url="https://warning-update.example",
            client="Client Update Warning",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Healthy Client Update",
            url="https://healthy-update.example",
            client="Client Update Healthy",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/client-update-briefs")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["client_count"] == 3
    assert payload["red_count"] == 1
    assert payload["yellow_count"] == 1
    assert payload["green_count"] == 1
    assert [row["client"] for row in payload["clients"]] == [
        "Client Update Critical",
        "Client Update Warning",
        "Client Update Healthy",
    ]
    critical = payload["clients"][0]
    assert critical["status"] == "red"
    assert critical["headline"] == "Client Update Critical: RED status across 1 tracked site."
    assert critical["open_action_count"] >= 5
    assert critical["immediate_action_count"] >= 1
    assert critical["scheduled_action_count"] >= 1
    assert critical["healthy_site_count"] == 0
    assert critical["top_site"] == "Critical Client Update"
    assert critical["next_action"] == "Confirm site availability, hosting status, and recent deploys."
    assert "0 sites are healthy" in critical["client_message"]
    warning = payload["clients"][1]
    assert warning["status"] == "yellow"
    assert warning["open_action_count"] == 1
    assert warning["healthy_site_count"] == 0
    assert warning["client_message"] == "0 sites are healthy; 1 open action remains in the work queue."
    healthy = payload["clients"][2]
    assert healthy["status"] == "green"
    assert healthy["healthy_site_count"] == 1
    assert healthy["open_action_count"] == 0
    assert healthy["next_action"] == "Continue normal monitoring cadence."


def test_api_client_update_briefs_warn_about_monitoring_gaps(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Update Site",
            url="https://stale-update-brief.example",
            client="Client Update Gap",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Update Site",
            "url": "https://missing-update-brief.example",
            "client": "Client Update Gap",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/client-update-briefs").json()

    assert payload["client_count"] == 1
    assert payload["yellow_count"] == 1
    assert payload["missing_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == 1
    assert payload["missing_care_check_count"] == 1
    assert payload["stale_care_check_count"] == 0
    assert payload["monitoring_gap_count"] == 2
    brief = payload["clients"][0]
    assert brief["client"] == "Client Update Gap"
    assert brief["status"] == "yellow"
    assert brief["site_count"] == 2
    assert brief["monitored_site_count"] == 1
    assert brief["current_snapshot_count"] == 0
    assert brief["missing_snapshot_count"] == 1
    assert brief["stale_snapshot_count"] == 1
    assert brief["current_care_check_count"] == 1
    assert brief["missing_care_check_count"] == 1
    assert brief["stale_care_check_count"] == 0
    assert brief["current_evidence_count"] == 0
    assert brief["monitoring_gap_count"] == 2
    assert brief["combined_coverage_percent"] == 0
    assert brief["monitoring_coverage_percent"] == 50
    assert brief["snapshot_freshness_percent"] == 0
    assert brief["healthy_site_count"] == 0
    assert brief["open_action_count"] == 0
    assert brief["top_site"] == "Missing Update Site"
    assert brief["next_action"] == "Capture an initial combined care check and fleet snapshot."
    assert brief["client_message"] == (
        "0 of 2 tracked sites have current paired evidence; 2 monitoring gaps require follow-up."
    )


def test_client_account_workflows_fail_closed_on_stale_care_evidence(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Account Site",
            url="https://stale-care-account.example",
            client="Client Care Evidence Gap",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    update_payload = client.get("/api/client-update-briefs").json()

    assert update_payload["yellow_count"] == 1
    assert update_payload["missing_care_check_count"] == 0
    assert update_payload["stale_care_check_count"] == 1
    assert update_payload["monitoring_gap_count"] == 1
    brief = update_payload["clients"][0]
    assert brief["status"] == "yellow"
    assert brief["current_snapshot_count"] == 1
    assert brief["current_evidence_count"] == 0
    assert brief["missing_care_check_count"] == 0
    assert brief["stale_care_check_count"] == 1
    assert brief["monitoring_gap_count"] == 1
    assert brief["combined_coverage_percent"] == 0
    assert brief["top_site"] == "Stale Care Account Site"
    assert brief["next_action"] == "Capture a fresh care check before relying on site health."
    assert brief["client_message"] == (
        "0 of 1 tracked site has current paired evidence; 1 monitoring gap requires follow-up."
    )

    review_payload = client.get("/api/client-service-reviews").json()
    review = review_payload["clients"][0]
    assert review_payload["monitoring_gap_client_count"] == 1
    assert review["review_priority"] == "scheduled"
    assert review["monitoring_gap_count"] == 1
    assert review["stale_care_check_count"] == 1
    assert review["next_action"] == "Capture a fresh care check before relying on site health."

    agenda_payload = client.get("/api/account-agenda").json()
    agenda = agenda_payload["agenda"][0]
    assert agenda_payload["monitoring_gap_count"] == 1
    assert agenda["focus"] == "monitoring restoration"
    assert agenda["stale_care_check_count"] == 1
    assert agenda["next_action"] == "Capture a fresh care check before relying on site health."


@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status", "priority", "focus"),
    [
        (64, "green", "red", "urgent", "incident response"),
        (65, "green", "yellow", "scheduled", "health improvement"),
        (84, "green", "yellow", "scheduled", "health improvement"),
        (85, "green", "green", "routine", "routine review"),
        (100, "yellow", "yellow", "scheduled", "health improvement"),
        (100, "red", "red", "urgent", "incident response"),
    ],
)
def test_client_checkins_route_current_paired_care_risk(
    tmp_path, care_score, care_status, expected_status, priority, focus
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(client="Care Account"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = ?, status = ?, actions_json = '[]'",
            (care_score, care_status),
        )
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]
    brief = client.get("/api/client-update-briefs").json()["clients"][0]

    reviews = client.get("/api/client-service-reviews").json()
    review = reviews["clients"][0]
    assert review["review_priority"] == priority
    assert reviews[f"{priority}_review_count"] == 1
    assert review["status"] == brief["status"] == expected_status
    assert review["average_score"] == 100
    assert review["open_action_count"] == 0
    assert review["immediate_action_count"] == review["scheduled_action_count"] == 0
    assert review["current_evidence_count"] == 1
    assert review["monitoring_gap_count"] == 0
    assert review["next_action"] == brief["next_action"]

    follow_ups = client.get("/api/client-follow-ups").json()
    follow_up = follow_ups["follow_ups"][0]
    assert follow_up["priority"] == priority
    assert follow_ups[f"{priority}_count"] == 1
    assert follow_up["status"] == expected_status
    assert follow_up["next_action"] == review["next_action"]
    due, channel = {
        "urgent": ("today", "phone"),
        "scheduled": ("this week", "ticket"),
        "routine": ("next account review", "email"),
    }[priority]
    assert follow_up["due"] == due
    assert follow_up["channel"] == channel

    agenda_payload = client.get("/api/account-agenda").json()
    agenda = agenda_payload["agenda"][0]
    assert agenda["priority"] == priority
    assert agenda_payload[f"{priority}_count"] == 1
    assert agenda["focus"] == focus
    assert agenda["status"] == expected_status
    assert agenda["next_action"] == review["next_action"]

    # Escalating a check-in must not invent maintenance work or permission.
    packets = client.get("/api/maintenance-approval-packets").json()
    assert packets["needed_count"] == 0
    assert packets["packets"][0]["packet_needed"] is False
    assert client.get("/api/maintenance-ticket-drafts").json()["draft_count"] == 0
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize("source", ["care_checks", "snapshots"])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "9999-01-01 00:00:00", None])
def test_client_checkins_do_not_escalate_incomplete_paired_care_risk(
    tmp_path, source, timestamp
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(client="Care Account"),
        follow_redirects=False,
    ).status_code == 303
    timestamp_column = "checked_at" if source == "care_checks" else "captured_at"
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 10, status = 'red', actions_json = '[]'")
        if timestamp is None:
            con.execute(f"delete from {source}")
        else:
            con.execute(f"update {source} set {timestamp_column} = ?", (timestamp,))

    reviews = client.get("/api/client-service-reviews").json()
    review = reviews["clients"][0]
    assert reviews["urgent_review_count"] == 0
    assert reviews["scheduled_review_count"] == 1
    assert review["status"] == "yellow"
    assert review["review_priority"] == "scheduled"
    assert review["current_evidence_count"] == 0
    assert review["monitoring_gap_count"] == 1
    assert review["open_action_count"] == 0
    assert review["talking_point"] == "Restore monitoring coverage before the next client review."
    assert review["next_action"] != "Review the latest care check and resolve reported risks."
    follow_up = client.get("/api/client-follow-ups").json()["follow_ups"][0]
    assert (follow_up["priority"], follow_up["channel"], follow_up["due"]) == (
        "scheduled", "ticket", "this week",
    )
    agenda = client.get("/api/account-agenda").json()["agenda"][0]
    assert agenda["priority"] == "scheduled"
    assert agenda["focus"] == "monitoring restoration"
    assert client.get("/api/maintenance-approval-packets").json()["needed_count"] == 0
    assert client.get("/api/maintenance-ticket-drafts").json()["draft_count"] == 0


def test_client_checkins_prioritize_critical_care_over_scheduled_fleet_work(tmp_path):
    client = make_test_client(tmp_path)
    for name, url, account, updates in [
        ("Urgent Care", "https://urgent-care.example", "Z Risk Account", "0"),
        ("Scheduled Fleet", "https://scheduled-fleet.example", "Z Risk Account", "1"),
        ("Other Scheduled", "https://other-scheduled.example", "A Scheduled Account", "1"),
        ("Healthy Site", "https://healthy-account.example", "Healthy Account", "0"),
    ]:
        assert client.post(
            "/snapshot", data=valid_snapshot_payload(
                name=name, url=url, client=account, wp_updates=updates,
            ), follow_redirects=False,
        ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = 10, status = 'green', "
            "actions_json = '[\"Investigate the urgent care finding.\"]' "
            "where site_id = (select id from sites where url = ?)",
            ("https://urgent-care.example",),
        )

    reviews = client.get("/api/client-service-reviews").json()
    assert [row["client"] for row in reviews["clients"]] == [
        "Z Risk Account", "A Scheduled Account", "Healthy Account",
    ]
    assert reviews["urgent_review_count"] == 1
    assert reviews["scheduled_review_count"] == 1
    assert reviews["routine_review_count"] == 1
    risk = reviews["clients"][0]
    assert risk["status"] == "red"
    assert risk["review_priority"] == "urgent"
    assert risk["average_score"] >= 85
    assert risk["open_action_count"] == risk["scheduled_action_count"] == 1
    assert risk["immediate_action_count"] == 0
    assert risk["top_site"] == "Urgent Care"
    assert risk["next_action"] == "Investigate the urgent care finding."
    follow_up = client.get("/api/client-follow-ups").json()["follow_ups"][0]
    assert follow_up["client"] == "Z Risk Account"
    assert follow_up["priority"] == "urgent"
    assert follow_up["channel"] == "phone"
    agenda = client.get("/api/account-agenda").json()["agenda"][0]
    assert agenda["client"] == "Z Risk Account"
    assert agenda["priority"] == "urgent"
    assert agenda["focus"] == "incident response"


def test_api_client_service_reviews_prioritizes_account_checkins(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Urgent Review Store",
            url="https://urgent-review.example",
            client="Client Urgent",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Scheduled Review Blog",
            url="https://scheduled-review.example",
            client="Client Scheduled",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Routine Review Site",
            url="https://routine-review.example",
            client="Client Routine",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/client-service-reviews")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["client_count"] == 3
    assert payload["urgent_review_count"] == 1
    assert payload["scheduled_review_count"] == 1
    assert payload["routine_review_count"] == 1
    assert [row["client"] for row in payload["clients"]] == ["Client Urgent", "Client Scheduled", "Client Routine"]
    urgent = payload["clients"][0]
    assert urgent["status"] == "red"
    assert urgent["review_priority"] == "urgent"
    assert urgent["top_site"] == "Urgent Review Store"
    assert urgent["talking_point"] == "Review urgent incidents, backup readiness, and maintenance approvals."
    assert urgent["next_action"] == "Confirm site availability, hosting status, and recent deploys."
    scheduled = payload["clients"][1]
    assert scheduled["status"] == "yellow"
    assert scheduled["review_priority"] == "scheduled"
    assert scheduled["talking_point"] == "Review scheduled maintenance timing and open work queue ownership."
    routine = payload["clients"][2]
    assert routine["status"] == "green"
    assert routine["review_priority"] == "routine"
    assert routine["open_action_count"] == 0
    assert routine["talking_point"] == "Review monitoring coverage, recent wins, and upcoming maintenance cadence."


def test_api_client_service_reviews_schedule_monitoring_gap_follow_up(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Review Site",
            url="https://stale-service-review.example",
            client="Client Review Gap",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Review Site",
            "url": "https://missing-service-review.example",
            "client": "Client Review Gap",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    payload = client.get("/api/client-service-reviews").json()

    assert payload["client_count"] == 1
    assert payload["scheduled_review_count"] == 1
    assert payload["monitoring_gap_client_count"] == 1
    assert payload["missing_care_check_count"] == 1
    assert payload["stale_care_check_count"] == 0
    assert payload["monitoring_gap_count"] == 2
    review = payload["clients"][0]
    assert review["client"] == "Client Review Gap"
    assert review["status"] == "yellow"
    assert review["review_priority"] == "scheduled"
    assert review["monitoring_gap_count"] == 2
    assert review["missing_snapshot_count"] == 1
    assert review["stale_snapshot_count"] == 1
    assert review["current_snapshot_count"] == 0
    assert review["current_evidence_count"] == 0
    assert review["missing_care_check_count"] == 1
    assert review["stale_care_check_count"] == 0
    assert review["combined_coverage_percent"] == 0
    assert review["top_site"] == "Missing Review Site"
    assert review["talking_point"] == "Restore monitoring coverage before the next client review."
    assert review["next_action"] == "Capture an initial combined care check and fleet snapshot."


def test_api_client_follow_ups_adds_due_dates_and_channels(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Urgent Follow Up Store",
            url="https://urgent-follow-up.example",
            client="Client Follow Urgent",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Scheduled Follow Up Blog",
            url="https://scheduled-follow-up.example",
            client="Client Follow Scheduled",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Routine Follow Up Site",
            url="https://routine-follow-up.example",
            client="Client Follow Routine",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/client-follow-ups")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["follow_up_count"] == 3
    assert payload["urgent_count"] == 1
    assert payload["scheduled_count"] == 1
    assert payload["routine_count"] == 1
    assert [row["client"] for row in payload["follow_ups"]] == [
        "Client Follow Urgent",
        "Client Follow Scheduled",
        "Client Follow Routine",
    ]
    urgent = payload["follow_ups"][0]
    assert urgent["priority"] == "urgent"
    assert urgent["due"] == "today"
    assert urgent["channel"] == "phone"
    assert urgent["top_site"] == "Urgent Follow Up Store"
    assert urgent["next_action"] == "Confirm site availability, hosting status, and recent deploys."
    scheduled = payload["follow_ups"][1]
    assert scheduled["priority"] == "scheduled"
    assert scheduled["due"] == "this week"
    assert scheduled["channel"] == "ticket"
    routine = payload["follow_ups"][2]
    assert routine["priority"] == "routine"
    assert routine["due"] == "next account review"
    assert routine["channel"] == "email"
    assert routine["open_action_count"] == 0


def test_api_client_follow_ups_exposes_paired_monitoring_gaps(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Follow Up Site",
            url="https://stale-care-follow-up.example",
            client="Client Follow Care Gap",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    response = client.get("/api/client-follow-ups")

    assert response.status_code == 200
    payload = response.json()
    assert payload["follow_up_count"] == 1
    assert payload["monitoring_gap_client_count"] == 1
    assert payload["monitoring_gap_count"] == 1
    assert payload["missing_care_check_count"] == 0
    assert payload["stale_care_check_count"] == 1
    follow_up = payload["follow_ups"][0]
    assert follow_up["client"] == "Client Follow Care Gap"
    assert follow_up["priority"] == "scheduled"
    assert follow_up["channel"] == "ticket"
    assert follow_up["current_snapshot_count"] == 1
    assert follow_up["missing_snapshot_count"] == 0
    assert follow_up["stale_snapshot_count"] == 0
    assert follow_up["current_evidence_count"] == 0
    assert follow_up["missing_care_check_count"] == 0
    assert follow_up["stale_care_check_count"] == 1
    assert follow_up["monitoring_gap_count"] == 1
    assert follow_up["combined_coverage_percent"] == 0
    assert follow_up["talking_point"] == "Restore monitoring coverage before the next client review."
    assert follow_up["next_action"] == "Capture a fresh care check before relying on site health."


def test_api_maintenance_approval_packets_summarizes_client_approvals(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Urgent Approval Store",
            url="https://urgent-approval.example",
            client="Client Approval Urgent",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Scheduled Approval Blog",
            url="https://scheduled-approval.example",
            client="Client Approval Scheduled",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Routine Approval Site",
            url="https://routine-approval.example",
            client="Client Approval Routine",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/maintenance-approval-packets")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["packet_count"] == 3
    assert payload["needed_count"] == 2
    assert payload["urgent_count"] == 1
    assert payload["scheduled_count"] == 1
    assert [packet["client"] for packet in payload["packets"]] == [
        "Client Approval Urgent",
        "Client Approval Scheduled",
        "Client Approval Routine",
    ]
    urgent = payload["packets"][0]
    assert urgent["approval_priority"] == "urgent"
    assert urgent["approval_window"] == "same-day approval"
    assert urgent["packet_needed"] is True
    assert urgent["top_site"] == "Urgent Approval Store"
    assert urgent["approval_summary"].startswith("Request urgent maintenance approval")
    scheduled = payload["packets"][1]
    assert scheduled["approval_window"] == "next maintenance window"
    assert scheduled["packet_needed"] is True
    routine = payload["packets"][2]
    assert routine["approval_priority"] == "routine"
    assert routine["approval_window"] == "next account review"
    assert routine["packet_needed"] is False
    assert routine["approval_summary"] == "No maintenance approval packet is needed for Client Approval Routine right now."


def test_monitoring_gaps_do_not_request_client_maintenance_approval(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Approval Site",
            url="https://stale-approval.example",
            client="Client Monitoring Gap",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Approval Site",
            "url": "https://missing-approval.example",
            "client": "Client Monitoring Gap",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    approval_payload = client.get("/api/maintenance-approval-packets").json()
    draft_payload = client.get("/api/maintenance-ticket-drafts").json()

    assert approval_payload["scheduled_count"] == 1
    assert approval_payload["needed_count"] == 0
    packet = approval_payload["packets"][0]
    assert packet["client"] == "Client Monitoring Gap"
    assert packet["approval_priority"] == "scheduled"
    assert packet["open_action_count"] == 0
    assert packet["packet_needed"] is False
    assert packet["approval_summary"] == (
        "No maintenance approval packet is needed for Client Monitoring Gap right now."
    )
    assert draft_payload["draft_count"] == 0
    assert draft_payload["drafts"] == []


def test_api_maintenance_ticket_drafts_returns_ticket_ready_approval_requests(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Ticket Urgent Store",
            url="https://ticket-urgent.example",
            client="Client Ticket Urgent",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="96",
            response_ms="2200",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Ticket Routine Site",
            url="https://ticket-routine.example",
            client="Client Ticket Routine",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/maintenance-ticket-drafts")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["draft_count"] == 1
    assert payload["urgent_count"] == 1
    assert payload["scheduled_count"] == 0
    draft = payload["drafts"][0]
    assert draft["client"] == "Client Ticket Urgent"
    assert draft["priority"] == "urgent"
    assert draft["approval_window"] == "same-day approval"
    assert draft["subject"] == "Client Ticket Urgent: Urgent maintenance approval request"
    assert "Request urgent maintenance approval" in draft["body"]
    assert "Top site: Ticket Urgent Store" in draft["body"]
    assert "Suggested timing: same-day approval" in draft["body"]
    assert draft["top_site"] == "Ticket Urgent Store"
    assert draft["open_action_count"] >= 1


def test_dispatch_empty_inventory_requests_onboarding_instead_of_claiming_clear(tmp_path):
    client = make_test_client(tmp_path)

    dispatch = client.get("/api/dispatch-summary").json()
    assert dispatch["status"] == "yellow"
    assert dispatch["open_action_count"] == 0
    assert dispatch["monitoring_gap_count"] == 0
    assert dispatch["next_queue"] == "onboarding"
    assert dispatch["top_site"] is None
    assert dispatch["top_action"] == (
        "Register a site and capture an initial combined care check and fleet snapshot."
    )
    brief = client.get("/api/daily-ops-brief").json()
    assert brief["status"] == "yellow"
    assert brief["next_queue"] == "onboarding"
    assert brief["recommended_focus"] == dispatch["top_action"]


def test_dispatch_healthy_populated_inventory_remains_clear(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Clear Dispatch", url="https://clear-dispatch.example"),
        follow_redirects=False,
    ).status_code == 303

    dispatch = client.get("/api/dispatch-summary").json()
    assert dispatch["status"] == "green"
    assert dispatch["next_queue"] == "none"
    assert dispatch["top_action"] == "Continue normal monitoring cadence."


@pytest.mark.parametrize(
    ("care_score", "care_status", "expected_status", "expected_queue"),
    [
        (64, "green", "red", "immediate"),
        (65, "green", "yellow", "scheduled"),
        (84, "green", "yellow", "scheduled"),
        (85, "green", "green", "none"),
        (100, "yellow", "yellow", "scheduled"),
        (100, "red", "red", "immediate"),
    ],
)
def test_dispatch_and_daily_brief_route_paired_care_risk_without_inventing_actions(
    tmp_path, care_score, care_status, expected_status, expected_queue
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(client="Care Dispatch Client"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set score = ?, status = ?, actions_json = '[]'",
            (care_score, care_status),
        )
    original_care = client.get("/api/care-check-history").json()["care_checks"]
    original_snapshots = client.get("/api/snapshot-history").json()["snapshots"]

    dispatch = client.get("/api/dispatch-summary").json()
    brief = client.get("/api/daily-ops-brief").json()
    for payload in (dispatch, brief):
        assert payload["status"] == expected_status
        assert payload["next_queue"] == expected_queue
        assert payload["open_action_count"] == payload["immediate_action_count"] == 0
        assert payload["scheduled_action_count"] == payload["monitoring_gap_count"] == 0
        assert payload["top_site"] == ("Test Site" if expected_status != "green" else None)
        assert payload["top_client"] == ("Care Dispatch Client" if expected_status != "green" else None)
    assert dispatch["top_client_open_action_count"] == dispatch["watch_action_count"] == 0
    assert brief["average_score"] == 100
    assert brief["headline"].startswith(f"{expected_status.title()} shift brief:")
    if expected_status != "green":
        watch = client.get("/api/site-watchlist").json()["sites"][0]
        assert dispatch["top_action"] == brief["recommended_focus"] == watch["recommended_action"]
        assert "Start with Test Site." in brief["headline"]
        assert "Continue normal monitoring" not in dispatch["top_action"]
    assert client.get("/api/care-check-history").json()["care_checks"] == original_care
    assert client.get("/api/snapshot-history").json()["snapshots"] == original_snapshots


@pytest.mark.parametrize(
    ("care_status", "fleet_overrides", "expected_site", "expected_queue"),
    [
        ("red", {"wp_updates": "1"}, "Paired Risk Site", "immediate"),
        ("red", {"uptime_ok": "false"}, "Fleet Work Site", "immediate"),
        ("yellow", {"uptime_ok": "false"}, "Fleet Work Site", "immediate"),
        ("yellow", {"wp_updates": "1"}, "Fleet Work Site", "scheduled"),
    ],
)
def test_dispatch_ranks_current_paired_risk_alongside_real_fleet_actions(
    tmp_path, care_status, fleet_overrides, expected_site, expected_queue
):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Paired Risk Site", client="Paired Risk Client"),
        follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set status = ?, actions_json = '[]'", (care_status,))
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Fleet Work Site", url="https://fleet-work.example",
            client="Fleet Work Client", **fleet_overrides,
        ),
        follow_redirects=False,
    ).status_code == 303
    actions = client.get("/api/actions").json()["actions"]
    watch = client.get("/api/site-watchlist").json()["sites"]
    expected_focus = (
        next(site["recommended_action"] for site in watch if site["name"] == expected_site)
        if expected_site == "Paired Risk Site" else actions[0]["recommended_action"]
    )
    for path in ("/api/dispatch-summary", "/api/daily-ops-brief"):
        payload = client.get(path).json()
        assert payload["status"] == ("red" if expected_queue == "immediate" else "yellow")
        assert payload["next_queue"] == expected_queue
        assert payload["top_site"] == expected_site
        assert payload["top_client"] == ("Paired Risk Client" if expected_site == "Paired Risk Site" else "Fleet Work Client")
        assert payload["open_action_count"] == len(actions)
        assert payload.get("top_action", payload.get("recommended_focus")) == expected_focus
        if path.endswith("daily-ops-brief"):
            assert payload["headline"].startswith("Red shift brief:" if expected_queue == "immediate" else "Yellow shift brief:")


@pytest.mark.parametrize(("table", "column"), [("snapshots", "captured_at"), ("care_checks", "checked_at")])
@pytest.mark.parametrize("timestamp", ["2000-01-01 00:00:00", "invalid", "9999-01-01 00:00:00", None])
def test_dispatch_keeps_unpaired_care_risk_in_monitoring_restoration(tmp_path, table, column, timestamp):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 40, status = 'red'")
        if timestamp is None:
            con.execute(f"delete from {table}")
        else:
            con.execute(f"update {table} set {column} = ?", (timestamp,))
    for path in ("/api/dispatch-summary", "/api/daily-ops-brief"):
        payload = client.get(path).json()
        assert payload["status"] == "yellow"
        assert payload["next_queue"] == "monitoring"
        assert payload["monitoring_gap_count"] == 1
        assert payload["open_action_count"] == 0
        if path.endswith("daily-ops-brief"):
            assert "1 monitoring gap needs follow-up" in payload["headline"]


def test_daily_brief_keeps_paired_critical_risk_ahead_of_another_sites_monitoring_gap(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post(
        "/snapshot", data=valid_snapshot_payload(), follow_redirects=False,
    ).status_code == 303
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set score = 40, status = 'green', actions_json = '[]'")
    assert client.post(
        "/sites", data={"name": "Gap Site", "url": "https://gap-dispatch.example"},
        follow_redirects=False,
    ).status_code == 303
    brief = client.get("/api/daily-ops-brief").json()
    assert brief["status"] == "red"
    assert brief["next_queue"] == "immediate"
    assert brief["top_site"] == "Test Site"
    assert brief["monitoring_gap_count"] == 1
    assert brief["immediate_action_count"] == brief["open_action_count"] == 0
    assert brief["headline"].startswith("Red shift brief:")
    assert "Start with Test Site." in brief["headline"]


def test_api_dispatch_summary_returns_queue_level_operator_routing(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Dispatch Critical Store",
            url="https://dispatch-critical.example",
            client="Client Dispatch Critical",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Dispatch Warning Blog",
            url="https://dispatch-warning.example",
            client="Client Dispatch Warning",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Dispatch Healthy Site", url="https://dispatch-healthy.example"),
        follow_redirects=False,
    )

    response = client.get("/api/dispatch-summary")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "red"
    assert payload["open_action_count"] >= 6
    assert payload["immediate_action_count"] >= 1
    assert payload["scheduled_action_count"] >= 1
    assert payload["priority_site_count"] == 2
    assert payload["top_client"] == "Client Dispatch Critical"
    assert payload["top_client_open_action_count"] >= 5
    assert payload["top_site"] == "Dispatch Critical Store"
    assert payload["top_action"] == "Confirm site availability, hosting status, and recent deploys."
    assert payload["next_queue"] == "immediate"
    assert [site["name"] for site in payload["priority_sites"]] == ["Dispatch Critical Store", "Dispatch Warning Blog"]


def test_dispatch_top_routing_fields_identify_the_same_action(tmp_path):
    client = make_test_client(tmp_path)
    # The first action is the lower-scoring outage, but the other account has
    # more critical actions and a higher site-priority score.
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Outage Store", url="https://outage-route.example",
            client="Outage Client", uptime_ok="false",
        ),
        follow_redirects=False,
    ).status_code == 303
    assert client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Maintenance Store", url="https://maintenance-route.example",
            client="Maintenance Client", ssl_days="5", wp_updates="5",
        ),
        follow_redirects=False,
    ).status_code == 303

    actions = client.get("/api/actions").json()["actions"]
    assert actions[0]["site"] == "Outage Store"
    assert client.get("/api/client-workload").json()["clients"][0]["client"] == "Maintenance Client"
    dispatch = client.get("/api/dispatch-summary").json()
    assert dispatch["top_client"] == actions[0]["client"] == "Outage Client"
    assert dispatch["top_site"] == actions[0]["site"] == "Outage Store"
    assert dispatch["top_action"] == actions[0]["recommended_action"]
    assert dispatch["top_client_open_action_count"] == 1
    brief = client.get("/api/daily-ops-brief").json()
    assert brief["top_client"] == dispatch["top_client"]
    assert brief["top_site"] == dispatch["top_site"]
    assert brief["recommended_focus"] == dispatch["top_action"]


def test_dispatch_and_daily_brief_route_monitoring_gaps_to_operators(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Dispatch Site",
            url="https://stale-dispatch.example",
            client="Client Dispatch Gap",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Missing Dispatch Site",
            "url": "https://missing-dispatch.example",
            "client": "Client Dispatch Gap",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update snapshots set captured_at = ?", ("2000-01-01 00:00:00",))

    dispatch = client.get("/api/dispatch-summary").json()

    assert dispatch["status"] == "yellow"
    assert dispatch["open_action_count"] == 0
    assert dispatch["missing_snapshot_count"] == 1
    assert dispatch["stale_snapshot_count"] == 1
    assert dispatch["monitoring_gap_count"] == 2
    assert dispatch["top_client"] == "Client Dispatch Gap"
    assert dispatch["top_site"] == "Missing Dispatch Site"
    assert dispatch["missing_care_check_count"] == 1
    assert dispatch["stale_care_check_count"] == 0
    assert dispatch["top_action"] == "Capture an initial combined care check and fleet snapshot."
    assert dispatch["next_queue"] == "monitoring"

    brief = client.get("/api/daily-ops-brief").json()

    assert brief["status"] == "yellow"
    assert brief["headline"] == (
        "Yellow shift brief: 2 monitoring gaps need follow-up. Start with Missing Dispatch Site."
    )
    assert brief["missing_snapshot_count"] == 1
    assert brief["stale_snapshot_count"] == 1
    assert brief["missing_care_check_count"] == 1
    assert brief["stale_care_check_count"] == 0
    assert brief["monitoring_gap_count"] == 2
    assert brief["next_queue"] == "monitoring"
    assert brief["top_site"] == "Missing Dispatch Site"
    assert brief["recommended_focus"] == "Capture an initial combined care check and fleet snapshot."


def test_dispatch_and_daily_brief_route_stale_care_checks_to_operators(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Stale Care Dispatch Site",
            url="https://stale-care-dispatch.example",
            client="Client Care Dispatch Gap",
        ),
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute("update care_checks set checked_at = ?", ("2000-01-01 00:00:00",))

    dispatch = client.get("/api/dispatch-summary").json()

    assert dispatch["status"] == "yellow"
    assert dispatch["open_action_count"] == 0
    assert dispatch["missing_snapshot_count"] == 0
    assert dispatch["stale_snapshot_count"] == 0
    assert dispatch["missing_care_check_count"] == 0
    assert dispatch["stale_care_check_count"] == 1
    assert dispatch["monitoring_gap_count"] == 1
    assert dispatch["top_client"] == "Client Care Dispatch Gap"
    assert dispatch["top_site"] == "Stale Care Dispatch Site"
    assert dispatch["top_action"] == "Capture a fresh care check before relying on site health."
    assert dispatch["next_queue"] == "monitoring"
    assert dispatch["monitoring_sites"][0]["snapshot_freshness"] == "current"
    assert dispatch["monitoring_sites"][0]["care_check_freshness"] == "stale"

    brief = client.get("/api/daily-ops-brief").json()

    assert brief["status"] == "yellow"
    assert brief["headline"] == (
        "Yellow shift brief: 1 monitoring gap needs follow-up. Start with Stale Care Dispatch Site."
    )
    assert brief["missing_snapshot_count"] == 0
    assert brief["stale_snapshot_count"] == 0
    assert brief["missing_care_check_count"] == 0
    assert brief["stale_care_check_count"] == 1
    assert brief["monitoring_gap_count"] == 1
    assert brief["recommended_focus"] == "Capture a fresh care check before relying on site health."


def test_api_daily_ops_brief_returns_shift_ready_summary(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Brief Critical Store",
            url="https://brief-critical.example",
            client="Client Brief Critical",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Brief Scheduled Blog",
            url="https://brief-scheduled.example",
            client="Client Brief Scheduled",
            wp_updates="1",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/daily-ops-brief")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "red"
    assert payload["headline"].startswith("Red shift brief:")
    assert payload["site_count"] == 2
    assert payload["critical_alerts"] >= 1
    assert payload["next_queue"] == "immediate"
    assert payload["top_client"] == "Client Brief Critical"
    assert payload["top_site"] == "Brief Critical Store"
    assert payload["recommended_focus"] == "Confirm site availability, hosting status, and recent deploys."
    assert payload["priority_sites"][0]["name"] == "Brief Critical Store"


def test_api_account_agenda_returns_bounded_weekly_service_plan(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Agenda Critical Store",
            url="https://agenda-critical.example",
            client="Client Agenda Critical",
            uptime_ok="false",
            ssl_days="3",
            wp_updates="6",
            backup_age_hours="100",
            response_ms="2400",
            security_header_count="0",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Agenda Scheduled Blog",
            url="https://agenda-scheduled.example",
            client="Client Agenda Scheduled",
            wp_updates="1",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Agenda Routine Site",
            url="https://agenda-routine.example",
            client="Client Agenda Routine",
        ),
        follow_redirects=False,
    )

    response = client.get("/api/account-agenda?limit=2")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["limit"] == 2
    assert payload["account_count"] == 3
    assert payload["returned_account_count"] == 2
    assert payload["urgent_count"] == 1
    assert payload["scheduled_count"] == 1
    assert payload["routine_count"] == 1
    assert [item["client"] for item in payload["agenda"]] == ["Client Agenda Critical", "Client Agenda Scheduled"]
    urgent = payload["agenda"][0]
    assert urgent["priority"] == "urgent"
    assert urgent["focus"] == "incident response"
    assert urgent["top_site"] == "Agenda Critical Store"
    assert urgent["next_action"] == "Confirm site availability, hosting status, and recent deploys."
    scheduled = payload["agenda"][1]
    assert scheduled["priority"] == "scheduled"
    assert scheduled["focus"] == "maintenance planning"
    assert scheduled["talking_point"] == "Review scheduled maintenance timing and open work queue ownership."


def test_api_account_agenda_prioritizes_monitoring_restoration(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/sites",
        data={
            "name": "Single Gap Site",
            "url": "https://single-agenda-gap.example",
            "client": "A Single Gap Client",
        },
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "First Multi Gap Site",
            "url": "https://first-multi-agenda-gap.example",
            "client": "Z Multi Gap Client",
        },
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Second Multi Gap Site",
            "url": "https://second-multi-agenda-gap.example",
            "client": "Z Multi Gap Client",
        },
        follow_redirects=False,
    )

    response = client.get("/api/account-agenda?limit=1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["account_count"] == 2
    assert payload["returned_account_count"] == 1
    assert payload["monitoring_gap_account_count"] == 2
    assert payload["monitoring_gap_count"] == 3
    item = payload["agenda"][0]
    assert item["client"] == "Z Multi Gap Client"
    assert item["priority"] == "scheduled"
    assert item["focus"] == "monitoring restoration"
    assert item["current_snapshot_count"] == 0
    assert item["missing_snapshot_count"] == 2
    assert item["stale_snapshot_count"] == 0
    assert item["current_evidence_count"] == 0
    assert item["missing_care_check_count"] == 2
    assert item["stale_care_check_count"] == 0
    assert item["monitoring_gap_count"] == 2
    assert item["combined_coverage_percent"] == 0
    assert item["top_site"] == "First Multi Gap Site"
    assert item["next_action"] == "Capture an initial combined care check and fleet snapshot."


def test_dashboard_exposes_live_care_check_action(tmp_path):
    client = make_test_client(tmp_path)

    page = client.get("/")

    assert page.status_code == 200
    assert 'formaction="/care/fetch-check"' in page.text
    assert "Run live check" in page.text


def test_fetch_check_populates_fleet_dashboard_snapshot(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)

    def fake_fetch(name, url, **_kwargs):
        from wp_fleet_ops.checks import evaluate_site

        return evaluate_site(
            name,
            url,
            200,
            321,
            45,
            "6.6.2",
            2,
            18,
            {"Strict-Transport-Security": "max-age=31536000", "X-Frame-Options": "SAMEORIGIN"},
        )

    import wp_fleet_ops.main as main

    monkeypatch.setattr(main, "fetch_basic_site_check", fake_fetch)
    response = client.post(
        "/care/fetch-check",
        data={"name": "Fetched Site", "url": "fetched.example", "client": "Client F"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    page = client.get("/").text
    assert "Fetched Site" in page
    assert "321ms" in page
    report = client.get("/report").text
    assert "Fetched Site" in report
    assert "2 WordPress updates pending" in report


def test_report_preserves_fetched_security_header_coverage(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)

    def fake_fetch(name, url, **_kwargs):
        from wp_fleet_ops.checks import evaluate_site

        return evaluate_site(
            name,
            url,
            200,
            180,
            60,
            "6.6.2",
            0,
            12,
            {
                "Strict-Transport-Security": "max-age=31536000",
                "Content-Security-Policy": "frame-ancestors 'self'",
            },
        )

    import wp_fleet_ops.main as main

    monkeypatch.setattr(main, "fetch_basic_site_check", fake_fetch)
    response = client.post(
        "/care/fetch-check",
        data={"name": "Secure Site", "url": "https://secure.example", "client": "Secure Client"},
        follow_redirects=False,
    )

    assert response.status_code == 303
    report = client.get("/report").text
    assert "Secure Site" in report
    assert "Score: 100/100" in report
    assert "Add or verify HSTS security header." not in report
    assert "Add clickjacking protection header." not in report


def test_report_preserves_saved_fleet_alert_for_missing_hsts(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)

    def fake_fetch(name, url, **_kwargs):
        from wp_fleet_ops.checks import evaluate_site

        return evaluate_site(
            name, url, 200, 180, 60, "6.6.2", 0, 12,
            {
                "X-Frame-Options": "SAMEORIGIN",
                "Content-Security-Policy": "default-src 'self'",
            },
        )

    import wp_fleet_ops.main as main

    monkeypatch.setattr(main, "fetch_basic_site_check", fake_fetch)
    response = client.post(
        "/care/fetch-check",
        data={"name": "No HSTS", "url": "https://no-hsts.example"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    snapshot = main.store.latest_dashboard()[0]
    assert snapshot["score"] == 96
    assert any("HSTS" in alert["message"] for alert in snapshot["alerts"])

    report = client.get("/report").text
    assert report.count("Score: 96/100") == 2
    assert "Score: 100/100" not in report
    assert "Security headers need review: missing HSTS." in report


def test_manual_check_and_snapshot_share_canonical_url_handling(tmp_path):
    client = make_test_client(tmp_path)

    manual = client.post(
        "/care/manual-check",
        data={"name": "Canonical Site", "url": "Example.COM/", "client": "Canonical Client"},
        follow_redirects=False,
    )
    snapshot = client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Canonical Site", url="HTTPS://example.com/", client="Canonical Client"),
        follow_redirects=False,
    )

    assert manual.status_code == 303
    assert snapshot.status_code == 303
    directory = client.get("/api/site-directory").json()
    assert directory["site_count"] == 1
    assert directory["sites"][0]["url"] == "https://example.com"


def test_snapshot_report_preserves_security_header_coverage(tmp_path):
    client = make_test_client(tmp_path)

    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Secure Snapshot",
            url="https://secure-snapshot.example",
            security_header_count="3",
        ),
        follow_redirects=False,
    )

    assert response.status_code == 303
    report = client.get("/report").text
    assert "Secure Snapshot" in report
    assert "Score: 100/100" in report
    assert "Add or verify HSTS security header." not in report
    assert "Add clickjacking protection header." not in report


def test_snapshot_rejects_invalid_metrics_and_urls(tmp_path):
    client = make_test_client(tmp_path)
    assert client.post("/snapshot", data=valid_snapshot_payload(ssl_days="-1"), follow_redirects=False).status_code == 422
    assert client.post("/snapshot", data=valid_snapshot_payload(url="javascript:alert(1)"), follow_redirects=False).status_code == 422


def test_snapshot_rejects_security_header_counts_above_monitored_set(tmp_path):
    client = make_test_client(tmp_path)

    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(security_header_count="4"),
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert client.get("/api/site-directory").json()["site_count"] == 0


@pytest.mark.parametrize(
    "url",
    [
        "file:///etc/passwd",
        "https://admin:secret@example.com",
        "http://2130706433",
    ],
)
def test_fetch_check_rejects_unsafe_urls_before_persisting(tmp_path, url):
    client = make_test_client(tmp_path)

    response = client.post(
        "/care/fetch-check",
        data={"name": "Unsafe Site", "url": url},
        follow_redirects=False,
    )

    assert response.status_code == 422
    assert response.json() == {"detail": "Site URL must be a valid HTTP or HTTPS URL."}
    assert client.get("/api/site-directory").json()["site_count"] == 0


def test_manual_care_check_rejects_invalid_operational_metrics(tmp_path):
    client = make_test_client(tmp_path)
    payload = {"name": "Bad Metrics", "url": "https://bad.example", "latency_ms": "-25"}
    assert client.post("/care/manual-check", data=payload, follow_redirects=False).status_code == 422

    payload = {"name": "Bad Status", "url": "https://bad.example", "http_status": "700"}
    assert client.post("/care/manual-check", data=payload, follow_redirects=False).status_code == 422


def test_snapshot_normalizes_site_name_in_alert_payloads_and_reports(tmp_path):
    client = make_test_client(tmp_path)

    response = client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="  Padded Site  ",
            url="https://padded.example",
            uptime_ok="false",
        ),
        follow_redirects=False,
    )

    assert response.status_code == 303
    site = client.get("/api/sites").json()["sites"][0]
    assert site["name"] == "Padded Site"
    assert site["alerts"][0]["site"] == "Padded Site"
    assert site["alerts"][0]["message"] == "Padded Site appears down or unreachable."
    report = client.get("/report").text
    assert "Padded Site needs attention" in report
    assert "  Padded Site  " not in report


def test_api_site_snapshot_history_returns_ordered_snapshots(tmp_path):
    client = make_test_client(tmp_path)
    for i in range(3):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="History Site",
                url="https://history.example",
                response_ms=str(200 + i * 100),
            ),
            follow_redirects=False,
        )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Other Site", url="https://other.example"),
        follow_redirects=False,
    )

    response = client.get("/api/site-snapshot-history?url=https://history.example")

    assert response.status_code == 200
    payload = response.json()
    assert payload["url"] == "https://history.example"
    assert payload["snapshot_count"] == 3
    # All snapshots belong to the requested site
    assert all(s["url"] == "https://history.example" for s in payload["snapshots"])
    # Newest first (last inserted has highest response_ms=400)
    assert payload["snapshots"][0]["response_ms"] == 400
    assert payload["snapshots"][1]["response_ms"] == 300


def test_api_site_snapshot_history_respects_limit(tmp_path):
    client = make_test_client(tmp_path)
    for i in range(5):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(
                name="Paged Site",
                url="https://paged.example",
                response_ms=str(200 + i * 100),
            ),
            follow_redirects=False,
        )

    response = client.get("/api/site-snapshot-history?url=https://paged.example&limit=2&offset=2")

    assert response.status_code == 200
    payload = response.json()
    assert payload["limit"] == 2
    assert payload["offset"] == 2
    assert payload["snapshot_count"] == 2
    assert payload["total_snapshot_count"] == 5
    assert payload["has_more"] is True
    assert payload["page_number"] == 2
    assert payload["page_count"] == 3
    assert payload["previous_offset"] == 0
    assert payload["next_offset"] == 4
    assert payload["snapshots"][0]["snapshot_id"] > payload["snapshots"][1]["snapshot_id"]
    assert [snapshot["response_ms"] for snapshot in payload["snapshots"]] == [400, 300]


def test_api_site_snapshot_history_returns_empty_for_unknown_site(tmp_path):
    client = make_test_client(tmp_path)

    response = client.get("/api/site-snapshot-history?url=https://unknown.example")

    assert response.status_code == 200
    payload = response.json()
    assert payload["url"] == "https://unknown.example"
    assert payload["snapshot_count"] == 0
    assert payload["total_snapshot_count"] == 0
    assert payload["has_more"] is False
    assert payload["first_offset"] is None
    assert payload["last_offset"] is None
    assert payload["previous_offset"] is None
    assert payload["next_offset"] is None
    assert payload["snapshots"] == []
    assert payload["generated_at"].endswith("+00:00")


def test_api_care_check_history_returns_paginated_checks_newest_first(tmp_path):
    client = make_test_client(tmp_path)
    for i in range(4):
        client.post(
            "/care/manual-check",
            data={
                "name": f"Care History {i}",
                "url": f"https://care-history-{i}.example",
                "client": "Client Care",
                "latency_ms": str(200 + i * 100),
                "wordpress_version": f"6.{i}",
                "update_count": str(i),
            },
            follow_redirects=False,
        )

    response = client.get("/api/care-check-history?limit=2&offset=1")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["url"] is None
    assert payload["limit"] == 2
    assert payload["offset"] == 1
    assert payload["care_check_count"] == 2
    assert payload["total_care_check_count"] == 4
    assert payload["has_more"] is True
    assert payload["previous_offset"] == 0
    assert payload["next_offset"] == 3
    assert payload["care_checks"][0]["care_check_id"] > payload["care_checks"][1]["care_check_id"]
    assert [check["wordpress_version"] for check in payload["care_checks"]] == ["6.2", "6.1"]
    assert payload["care_checks"][0]["client"] == "Client Care"
    assert payload["care_checks"][0]["actions"]


def test_api_monitoring_coverage_reports_paired_evidence_gaps(tmp_path):
    client = make_test_client(tmp_path)
    for name, url in (
        ("Current Coverage Site", "https://current-coverage.example"),
        ("Stale Care Site", "https://stale-care-coverage.example"),
        ("Stale Snapshot Site", "https://stale-snapshot-coverage.example"),
    ):
        client.post(
            "/snapshot",
            data=valid_snapshot_payload(name=name, url=url, client="Coverage Client"),
            follow_redirects=False,
        )
    client.post(
        "/sites",
        data={
            "name": "Missing Coverage Site",
            "url": "https://missing-coverage.example",
            "client": "Coverage Client",
        },
        follow_redirects=False,
    )
    with sqlite3.connect(tmp_path / "test.sqlite3") as con:
        con.execute(
            "update care_checks set checked_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-care-coverage.example"),
        )
        con.execute(
            "update snapshots set captured_at = ? where site_id = "
            "(select id from sites where url = ?)",
            ("2000-01-01 00:00:00", "https://stale-snapshot-coverage.example"),
        )

    response = client.get("/api/monitoring-coverage")

    assert response.status_code == 200
    payload = response.json()
    assert payload["generated_at"].endswith("+00:00")
    assert payload["status"] == "yellow"
    assert payload["tracked_site_count"] == 4
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 3
    assert payload["snapshot_current_count"] == 2
    assert payload["snapshot_gap_count"] == 2
    assert payload["care_check_current_count"] == 2
    assert payload["care_check_gap_count"] == 2
    assert payload["combined_coverage_percent"] == 25

    sites = {site["url"]: site for site in payload["sites"]}
    current = sites["https://current-coverage.example"]
    assert current["coverage_status"] == "current"
    assert current["snapshot_freshness"] == "current"
    assert current["care_check_freshness"] == "current"
    assert current["recommended_action"] == "Continue normal monitoring cadence."

    stale_care = sites["https://stale-care-coverage.example"]
    assert stale_care["coverage_status"] == "gap"
    assert stale_care["snapshot_freshness"] == "current"
    assert stale_care["care_check_freshness"] == "stale"
    assert stale_care["care_check_age_hours"] > 168
    assert stale_care["recommended_action"] == (
        "Capture a fresh care check before relying on site health."
    )

    stale_snapshot = sites["https://stale-snapshot-coverage.example"]
    assert stale_snapshot["snapshot_freshness"] == "stale"
    assert stale_snapshot["care_check_freshness"] == "current"
    assert stale_snapshot["snapshot_age_hours"] > 168
    assert stale_snapshot["recommended_action"] == (
        "Capture a fresh fleet snapshot before relying on site health."
    )

    missing = sites["https://missing-coverage.example"]
    assert missing["coverage_status"] == "gap"
    assert missing["snapshot_freshness"] == "missing"
    assert missing["care_check_freshness"] == "missing"
    assert missing["latest_snapshot_at"] is None
    assert missing["latest_care_check_at"] is None
    assert missing["recommended_action"] == "Capture an initial combined care check and fleet snapshot."


def test_api_monitoring_coverage_warns_for_an_empty_fleet(tmp_path):
    client = make_test_client(tmp_path)

    payload = client.get("/api/monitoring-coverage").json()

    # With no inventory, there is no evidence that monitoring is healthy.
    assert payload["status"] == "yellow"
    assert payload["tracked_site_count"] == 0
    assert payload["current_evidence_count"] == 0
    assert payload["monitoring_gap_count"] == 0
    assert payload["combined_coverage_percent"] == 0
    assert payload["sites"] == []

    # Account workload consumes this rollup: it must not advertise full
    # coverage when no account or site has ever been registered.
    workload = client.get("/api/client-workload").json()
    assert workload["status"] == "yellow"
    assert workload["tracked_client_count"] == 0
    assert workload["paired_coverage_percent"] == 0
    matrix = client.get("/api/action-matrix").json()
    assert matrix["status"] == "yellow"
    assert matrix["paired_coverage_percent"] == 0


def test_monitoring_gaps_order_same_named_sites_by_url(tmp_path, monkeypatch):
    client = make_test_client(tmp_path)
    for url in ("https://a-coverage-gap.example", "https://z-coverage-gap.example"):
        assert client.post(
            "/sites",
            data={"name": "Shared Gap", "url": url, "client": "Same Client"},
            follow_redirects=False,
        ).status_code == 303

    import wp_fleet_ops.main as main
    reversed_sites = sorted(main.store.list_sites(), key=lambda site: site["url"], reverse=True)
    monkeypatch.setattr(main.store, "list_sites", lambda: reversed_sites)

    expected = ["https://a-coverage-gap.example", "https://z-coverage-gap.example"]
    coverage = client.get("/api/monitoring-coverage").json()
    assert [site["url"] for site in coverage["sites"]] == expected
    workload = client.get("/api/client-workload").json()
    assert [site["url"] for site in workload["monitoring_clients"][0]["sites"]] == expected


def test_api_monitoring_coverage_filters_by_client_and_unassigned(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Alpha Current",
            url="https://alpha-current-coverage.example",
            client="Client Alpha",
        ),
        follow_redirects=False,
    )
    client.post(
        "/sites",
        data={
            "name": "Alpha Missing",
            "url": "https://alpha-missing-coverage.example",
            "client": "Client Alpha",
        },
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Beta Current",
            url="https://beta-current-coverage.example",
            client="Client Beta",
        ),
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Unassigned Current",
            url="https://unassigned-current-coverage.example",
        ),
        follow_redirects=False,
    )

    alpha_response = client.get(
        "/api/monitoring-coverage",
        params={"client": "  Client Alpha  "},
    )

    assert alpha_response.status_code == 200
    alpha = alpha_response.json()
    assert alpha["client"] == "Client Alpha"
    assert alpha["status"] == "yellow"
    assert alpha["tracked_site_count"] == 2
    assert alpha["current_evidence_count"] == 1
    assert alpha["monitoring_gap_count"] == 1
    assert alpha["combined_coverage_percent"] == 50
    assert {site["name"] for site in alpha["sites"]} == {
        "Alpha Current",
        "Alpha Missing",
    }

    unassigned = client.get(
        "/api/monitoring-coverage",
        params={"client": "unassigned"},
    ).json()
    assert unassigned["client"] == "Unassigned"
    assert unassigned["status"] == "green"
    assert unassigned["tracked_site_count"] == 1
    assert [site["name"] for site in unassigned["sites"]] == ["Unassigned Current"]


def test_api_monitoring_coverage_rejects_unknown_client_instead_of_reporting_green(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(
            name="Known Client Site",
            url="https://known-client-coverage.example",
            client="Known Client",
        ),
        follow_redirects=False,
    )

    response = client.get(
        "/api/monitoring-coverage",
        params={"client": "Unknown Client"},
    )

    assert response.status_code == 404
    assert response.json() == {
        "detail": "No tracked sites found for client 'Unknown Client'.",
        "client": "Unknown Client",
    }


@pytest.mark.parametrize(
    ("client_filter", "detail"),
    [
        ("c" * 201, "Client name must be 200 characters or fewer."),
        ("Client\u202eHidden", "Client name must contain only printable characters."),
    ],
)
@pytest.mark.parametrize(
    "path",
    [
        "/api/site-directory",
        "/api/monitoring-coverage",
        "/api/security",
        "/api/risk-register",
        "/api/maintenance-windows",
        "/api/maintenance-calendar",
        "/api/performance",
        "/api/certificates",
        "/api/restore-drill-queue",
        "/api/stale-snapshots",
        "/api/stale-care-checks",
        "/api/snapshot-history",
        "/api/care-check-history",
    ],
)
def test_client_filtered_apis_reject_invalid_account_labels(
    tmp_path,
    path,
    client_filter,
    detail,
):
    client = make_test_client(tmp_path)

    response = client.get(path, params={"client": client_filter})

    assert response.status_code == 422
    assert response.json() == {"detail": detail}


def test_api_care_check_history_filters_by_normalized_site_url(tmp_path):
    client = make_test_client(tmp_path)
    for latency_ms in (200, 500, 800):
        client.post(
            "/care/manual-check",
            data={
                "name": "Care History Site",
                "url": "https://care-history.example",
                "latency_ms": str(latency_ms),
            },
            follow_redirects=False,
        )
    client.post(
        "/care/manual-check",
        data={"name": "Other Care Site", "url": "https://other-care.example"},
        follow_redirects=False,
    )

    response = client.get(
        "/api/care-check-history",
        params={"url": "HTTPS://CARE-HISTORY.EXAMPLE:443/#checks", "limit": 2},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["url"] == "https://care-history.example"
    assert payload["care_check_count"] == 2
    assert payload["total_care_check_count"] == 3
    assert payload["has_more"] is True
    assert [check["latency_ms"] for check in payload["care_checks"]] == [800, 500]
    assert all(check["url"] == payload["url"] for check in payload["care_checks"])


def test_delete_site_removes_site_and_cascades_history(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/care/manual-check",
        data={"name": "Doomed Site", "url": "https://doomed.example", "client": "Acme"},
        follow_redirects=False,
    )
    client.post(
        "/snapshot",
        data=valid_snapshot_payload(name="Doomed Site", url="https://doomed.example", client="Acme"),
        follow_redirects=False,
    )
    # manual-check saves both a care_check and a snapshot; the extra /snapshot
    # POST also saves a care_check and a snapshot → 1 site, 2 care_checks, 2 fleet_snapshots.
    ready_before = client.get("/ready").json()
    assert ready_before["sites"] == 1
    assert ready_before["care_checks"] == 2
    assert ready_before["fleet_snapshots"] == 2

    response = client.delete("/sites", params={"url": "https://doomed.example"})

    assert response.status_code == 200
    payload = response.json()
    assert payload["deleted"] is True
    assert payload["url"] == "https://doomed.example"
    ready_after = client.get("/ready").json()
    assert ready_after["sites"] == 0
    assert ready_after["care_checks"] == 0
    assert ready_after["fleet_snapshots"] == 0


def test_delete_site_normalizes_url_before_lookup(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/care/manual-check",
        data={"name": "Normalize Me", "url": "https://normalize.example"},
        follow_redirects=False,
    )

    # Submit URL with redundant port, uppercase scheme, trailing fragment
    response = client.delete(
        "/sites",
        params={"url": "HTTPS://NORMALIZE.EXAMPLE:443/#gone"},
    )

    assert response.status_code == 200
    assert response.json()["deleted"] is True
    assert client.get("/ready").json()["sites"] == 0


def test_delete_site_returns_404_for_unknown_url(tmp_path):
    client = make_test_client(tmp_path)

    response = client.delete("/sites", params={"url": "https://no-such-site.example"})

    assert response.status_code == 404
    payload = response.json()
    assert payload["deleted"] is False


def test_delete_site_does_not_affect_other_sites(tmp_path):
    client = make_test_client(tmp_path)
    client.post(
        "/care/manual-check",
        data={"name": "Keep Me", "url": "https://keep.example"},
        follow_redirects=False,
    )
    client.post(
        "/care/manual-check",
        data={"name": "Remove Me", "url": "https://remove.example"},
        follow_redirects=False,
    )

    response = client.delete("/sites", params={"url": "https://remove.example"})

    assert response.status_code == 200
    ready = client.get("/ready").json()
    assert ready["sites"] == 1
    assert ready["care_checks"] == 1
    # manual-check saves one fleet snapshot per call; removing one site leaves one
    assert ready["fleet_snapshots"] == 1
    directory = client.get("/api/site-directory").json()
    assert len(directory["sites"]) == 1
    assert directory["sites"][0]["url"] == "https://keep.example"


def test_delete_site_returns_422_for_invalid_url(tmp_path):
    client = make_test_client(tmp_path)

    # A URL with embedded spaces is rejected by normalize_site_url before the
    # store is consulted; the ValueError exception handler returns 422.
    response = client.delete("/sites", params={"url": "not a valid url"})

    assert response.status_code == 422


def test_api_care_check_history_filters_and_paginates_by_client(tmp_path):
    client = make_test_client(tmp_path)
    for i in range(3):
        client.post(
            "/care/manual-check",
            data={
                "name": f"Alpha Care History {i}",
                "url": f"https://alpha-care-history-{i}.example",
                "client": "Client Alpha",
                "latency_ms": str(300 + i * 100),
            },
            follow_redirects=False,
        )
    client.post(
        "/care/manual-check",
        data={
            "name": "Beta Care History",
            "url": "https://beta-care-history.example",
            "client": "Client Beta",
            "latency_ms": "900",
        },
        follow_redirects=False,
    )

    response = client.get(
        "/api/care-check-history",
        params={"client": "  Client Alpha  ", "limit": 2},
    )

    assert response.status_code == 200
    payload = response.json()
    assert payload["url"] is None
    assert payload["client"] == "Client Alpha"
    assert payload["care_check_count"] == 2
    assert payload["total_care_check_count"] == 3
    assert payload["has_more"] is True
    assert [check["latency_ms"] for check in payload["care_checks"]] == [500, 400]
    assert all(check["client"] == payload["client"] for check in payload["care_checks"])
