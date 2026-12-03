"""The client selector can open structured reports without changing evidence."""
import importlib
import warnings
from contextlib import closing
from html.parser import HTMLParser
from urllib.parse import urlencode, urlsplit

import pytest


@pytest.fixture
def json_report_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "json-reports.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        yield client, main


class ReportFormParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.form = None
        self.select = None
        self.options = []
        self.buttons = []
        self.tags = []
        self._in_form = False
        self._button = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append(tag)
        if tag == "form" and attrs.get("id") == "client-report-form":
            self.form = attrs
            self._in_form = True
        if not self._in_form:
            return
        if tag == "select":
            self.select = attrs
        elif tag == "option":
            self.options.append(attrs)
        elif tag == "button":
            self._button = {"attrs": attrs, "text": ""}
            self.buttons.append(self._button)

    def handle_data(self, data):
        if self._button is not None:
            self._button["text"] += data

    def handle_endtag(self, tag):
        if tag == "form":
            self._in_form = False
        elif tag == "button":
            self._button = None


def saved_evidence(main):
    return (main.store.list_sites(), main.store.recent_snapshots(100),
            main.store.recent_care_checks(100), main.store.health_counts())


@pytest.mark.parametrize("account", ['Church & Mission + /? #1 = "Care" <ops>', "Église 東京", ""])
@pytest.mark.parametrize("state", ["current", "stale_snapshot", "stale_care", "registry_only"])
def test_json_report_button_preserves_selected_account_and_paired_evidence(
    json_report_client, monkeypatch, account, state,
):
    client, main = json_report_client
    url = "https://json-report.example"
    if state == "registry_only":
        main.store.upsert_site("Selected Site", url, account)
    else:
        assert client.post("/snapshot", data={
            "name": "Selected Site", "url": url, "client": account, "uptime_ok": "true",
            "ssl_days": 90, "wp_updates": 0, "backup_age_hours": 12,
            "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False).status_code == 303
        if state != "current":
            table, timestamp = (("snapshots", "captured_at") if state == "stale_snapshot"
                                else ("care_checks", "checked_at"))
            with closing(main.store._connect()) as connection, connection:
                connection.execute(f"update {table} set {timestamp} = '2000-01-01 00:00:00'")
    main.store.upsert_site("Outside Site", "https://outside-json-report.example", "Outside Client")
    before = saved_evidence(main)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Report navigation must not run site checks.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    dashboard = client.get("/", params={"site": url})
    assert dashboard.status_code == 200
    form = ReportFormParser()
    form.feed(dashboard.text)
    assert form.form is not None and form.select is not None
    assert form.form["method"] == "get" and form.form["action"] == "/report"
    assert form.select["name"] == "client" and "required" in form.select
    label = account or "Unassigned"
    assert [option["value"] for option in form.options if "selected" in option] == [label]
    buttons = [button for button in form.buttons
               if button["attrs"].get("formaction") == "/api/report"
               and button["attrs"].get("name") != "download"]
    assert len(buttons) == 1, "The account selector needs one explicit JSON report action."
    button = buttons[0]
    assert button["text"] == "Open client JSON report"
    attrs = button["attrs"]
    assert attrs["type"] == "submit"
    assert not {"name", "value", "formmethod", "formtarget", "formnovalidate", "onclick"} & attrs.keys()
    target = urlsplit(attrs["formaction"])
    assert not target.scheme and not target.netloc and not target.query and not target.fragment
    assert "ops" not in form.tags and "script" not in form.tags
    assert any(b["attrs"].get("name") == "download" for b in form.buttons)
    assert any(b["text"] == "Open client Markdown report" for b in form.buttons)

    # Match a browser GET submission: the selected option is URL-encoded once,
    # and the JSON button contributes no download or measurement parameters.
    response = client.get(f"{attrs['formaction']}?{urlencode({form.select['name']: label})}")
    assert response.status_code == 200
    assert response.headers["content-type"] == "application/json"
    assert response.headers["cache-control"] == "no-store"
    assert "content-disposition" not in response.headers
    payload = response.json()
    assert payload["client"] == label
    assert payload["tracked_site_count"] == 1
    assert payload["current_evidence_count"] == payload["site_count"] == payload["care_check_count"] == int(state == "current")
    assert payload["monitoring_gap_count"] == int(state != "current")
    assert payload["status"] == ("green" if state == "current" else "yellow")
    assert payload["line_count"] == len(payload["report"].splitlines())
    assert "Selected Site" in payload["report"] and "Outside Site" not in payload["report"]
    assert saved_evidence(main) == before


def test_empty_registry_omits_json_report_selector(json_report_client):
    client, main = json_report_client
    before = saved_evidence(main)
    response = client.get("/")
    assert response.status_code == 200
    form = ReportFormParser()
    form.feed(response.text)
    assert form.form is None and form.buttons == []
    assert 'href="/report"' in response.text
    assert saved_evidence(main) == before
