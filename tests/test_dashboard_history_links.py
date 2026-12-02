"""Observation history shortcuts preserve exact site identity and saved evidence."""
import importlib
import warnings
from contextlib import closing
from html.parser import HTMLParser
from urllib.parse import parse_qs, urlsplit

import pytest


@pytest.fixture
def history_link_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "history-links.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        yield client, main


class HistoryLinkParser(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.links = []
        self.tags = []
        self._table_heading = None
        self._link = None

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        self.tags.append(tag)
        if tag == "table":
            self._table_heading = attrs.get("aria-labelledby")
        elif tag == "a" and "table-history-link" in (attrs.get("class") or "").split():
            self._link = {"attrs": attrs, "text": "", "table_heading": self._table_heading}
            self.links.append(self._link)

    def handle_data(self, data):
        if self._link is not None:
            self._link["text"] += data

    def handle_endtag(self, tag):
        if tag == "a":
            self._link = None
        elif tag == "table":
            self._table_heading = None


def saved_evidence(main):
    return (
        main.store.list_sites(),
        main.store.recent_snapshots(100),
        main.store.recent_care_checks(100),
        main.store.health_counts(),
    )


@pytest.mark.parametrize("state", ["current", "stale_snapshot", "stale_care"])
def test_history_shortcuts_open_only_the_matching_site_without_changing_evidence(
    history_link_client, monkeypatch, state,
):
    client, main = history_link_client
    name = 'Église & "Care" <ops>'
    urls = (
        "https://history-link.example/path?client=Church+Care&view=%22audit%22&empty=",
        "https://other-history-link.example",
    )
    for url in urls:
        for response_ms in (100, 140):
            response = client.post("/snapshot", data={
                "name": name, "url": url, "client": "History Client", "uptime_ok": "true",
                "ssl_days": 90, "wp_updates": 0, "backup_age_hours": 12,
                "response_ms": response_ms, "security_header_count": 3,
            }, follow_redirects=False)
            assert response.status_code == 303
    main.store.upsert_site("Registry Only", "https://registry-history-link.example", "History Client")
    if state != "current":
        table, timestamp = (("snapshots", "captured_at") if state == "stale_snapshot"
                            else ("care_checks", "checked_at"))
        with closing(main.store._connect()) as connection, connection:
            connection.execute(f"update {table} set {timestamp} = '2000-01-01 00:00:00'")
    before = saved_evidence(main)
    summary = client.get("/api/summary").json()

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Opening saved history must not run site checks.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    response = client.get("/")
    assert response.status_code == 200
    parser = HistoryLinkParser()
    parser.feed(response.text)
    assert len(parser.links) == 4, "Each observed site needs one history link in each table."
    assert "ops" not in parser.tags and name not in response.text
    assert "&lt;ops&gt;" in response.text
    expected = {
        "fleet-table-heading": ("/api/site-snapshot-history", "snapshots", "Snapshot history (JSON)", "snapshot"),
        "care-table-heading": ("/api/care-check-history", "care_checks", "Care history (JSON)", "care"),
    }
    for heading, (path, rows_key, label, kind) in expected.items():
        links = [link for link in parser.links if link["table_heading"] == heading]
        assert len(links) == 2
        targets = []
        for link in links:
            attrs = link["attrs"]
            target = urlsplit(attrs["href"])
            assert not target.scheme and not target.netloc and not target.fragment
            assert target.path == path
            params = parse_qs(target.query, strict_parsing=True)
            assert set(params) == {"url"} and len(params["url"]) == 1
            url = params["url"][0]
            assert url in urls
            targets.append(url)
            assert link["text"] == label
            assert attrs.get("aria-label") == f"View {kind} history (JSON) for {name} ({url})"
            assert "target" not in attrs and "onclick" not in attrs
            history = client.get(attrs["href"])
            assert history.status_code == 200
            payload = history.json()
            assert payload["url"] == url
            assert len(payload[rows_key]) == 2
            assert {row["url"] for row in payload[rows_key]} == {url}
        assert set(targets) == set(urls)
    assert saved_evidence(main) == before
    after = client.get("/api/summary").json()
    assert {key: value for key, value in after.items() if key != "generated_at"} == {
        key: value for key, value in summary.items() if key != "generated_at"
    }


@pytest.mark.parametrize("registered", [False, True], ids=["empty", "registry_only"])
def test_unobserved_sites_do_not_offer_observation_history_links(history_link_client, registered):
    client, main = history_link_client
    if registered:
        main.store.upsert_site("Registry Only", "https://registry-history-link.example", "History Client")
    before = saved_evidence(main)
    response = client.get("/")
    assert response.status_code == 200
    parser = HistoryLinkParser()
    parser.feed(response.text)
    assert parser.links == []
    assert "No fleet snapshots yet." in response.text
    assert "No care checks yet." in response.text
    assert saved_evidence(main) == before
