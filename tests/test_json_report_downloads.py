"""Structured report downloads retain account scope and paired-evidence gates."""
import importlib
import warnings
from contextlib import closing
from datetime import datetime, timezone
from html.parser import HTMLParser

import pytest


@pytest.fixture
def download_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "json-downloads.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        yield client, main


def saved_evidence(main):
    return (main.store.list_sites(), main.store.recent_snapshots(100),
            main.store.recent_care_checks(100), main.store.health_counts())


@pytest.mark.parametrize("account", [None, 'Église & "Mission" / 東京', "", "  uNaSsIgNeD  "])
@pytest.mark.parametrize("state", ["current", "stale_snapshot", "stale_care", "registry_only"])
def test_json_download_preserves_inline_payload_scope_and_evidence(
    download_client, monkeypatch, account, state,
):
    client, main = download_client
    label = 'Église & "Mission" / 東京' if account is None else account.strip()
    if label.casefold() == "unassigned":
        label = ""
    url = "https://json-download.example"
    if state == "registry_only":
        main.store.upsert_site("Download Site", url, label)
    else:
        assert client.post("/snapshot", data={
            "name": "Download Site", "url": url, "client": label, "uptime_ok": "true",
            "ssl_days": 90, "wp_updates": 0, "backup_age_hours": 12,
            "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False).status_code == 303
        if state != "current":
            table, timestamp = (("snapshots", "captured_at") if state == "stale_snapshot"
                                else ("care_checks", "checked_at"))
            with closing(main.store._connect()) as connection, connection:
                connection.execute(f"update {table} set {timestamp} = '2000-01-01 00:00:00'")
    main.store.upsert_site("Outside Site", "https://outside-download.example", "Outside Account")
    before = saved_evidence(main)

    observed_at = datetime.now(timezone.utc)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed_at.astimezone(tz)

    monkeypatch.setattr(main, "datetime", FixedClock)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Downloading saved reports must not run site checks.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    # Empty persisted clients are selected using the public Unassigned label.
    params = {} if account is None else {"client": account or "Unassigned"}
    inline = client.get("/api/report", params=params)
    explicit_inline = client.get("/api/report", params={**params, "download": "false"})
    download = client.get("/api/report", params={**params, "download": "true"})
    assert inline.status_code == explicit_inline.status_code == download.status_code == 200
    assert download.json() == explicit_inline.json() == inline.json()
    assert "content-disposition" not in inline.headers
    assert "content-disposition" not in explicit_inline.headers
    filename = "wp-fleetops-report.json" if account is None else "wp-fleetops-client-report.json"
    assert download.headers["content-disposition"] == f'attachment; filename="{filename}"'
    assert download.headers["content-type"] == "application/json"
    assert download.headers["cache-control"] == "no-store"
    assert download.headers["x-content-type-options"] == "nosniff"
    payload = download.json()
    assert payload["client"] == (None if account is None else label or "Unassigned")
    assert payload["tracked_site_count"] == (2 if account is None else 1)
    assert payload["current_evidence_count"] == int(state == "current")
    assert payload["monitoring_gap_count"] == payload["tracked_site_count"] - int(state == "current")
    assert payload["line_count"] == len(payload["report"].splitlines())
    assert ("Outside Site" in payload["report"]) == (account is None)
    assert saved_evidence(main) == before


@pytest.mark.parametrize("params, status", [
    ({"client": "Missing Account", "download": "true"}, 404),
    ({"client": "", "download": "true"}, 422),
    ({"client": "Bad\nAccount", "download": "true"}, 422),
    ({"download": "not-a-boolean"}, 422),
])
def test_invalid_json_downloads_are_not_attachments(download_client, params, status):
    client, main = download_client
    before = saved_evidence(main)
    response = client.get("/api/report", params=params)
    assert response.status_code == status
    assert "content-disposition" not in response.headers
    assert saved_evidence(main) == before


def test_empty_fleet_json_download_remains_unverified(download_client):
    client, main = download_client
    before = saved_evidence(main)
    response = client.get("/api/report?download=true")
    assert response.status_code == 200
    assert response.headers["content-disposition"] == 'attachment; filename="wp-fleetops-report.json"'
    assert response.json()["status"] == "yellow"
    assert response.json()["tracked_site_count"] == response.json()["current_evidence_count"] == 0
    assert saved_evidence(main) == before


class DownloadControls(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.buttons = []
        self.links = []
        self.in_report_form = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if tag == "form":
            self.in_report_form = attrs.get("id") == "client-report-form"
        elif tag == "button" and self.in_report_form:
            self.buttons.append(attrs)
        elif tag == "a":
            self.links.append(attrs)

    def handle_endtag(self, tag):
        if tag == "form":
            self.in_report_form = False


@pytest.mark.parametrize("registered", [False, True])
def test_dashboard_offers_explicit_same_origin_json_downloads(download_client, registered):
    client, main = download_client
    if registered:
        main.store.upsert_site("Registry Site", "https://download-controls.example", "Download Account")
    before = saved_evidence(main)
    response = client.get("/")
    assert response.status_code == 200
    controls = DownloadControls()
    controls.feed(response.text)
    buttons = [button for button in controls.buttons
               if button.get("formaction") == "/api/report" and button.get("name") == "download"]
    assert len(buttons) == int(registered)
    if buttons:
        assert buttons[0] == {"class": "secondary", "type": "submit", "formaction": "/api/report",
                              "name": "download", "value": "true"}
    assert len([link for link in controls.links if link.get("href") == "/api/report?download=true"]) == 1
    assert saved_evidence(main) == before
