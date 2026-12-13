"""Dispatch groups belong to registered endpoints, not nonunique site labels."""
from collections import Counter
import importlib
import sqlite3
import warnings

import pytest


@pytest.fixture
def matrix_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "action-matrix.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        yield client, main.store


def capture(client, url, account, **overrides):
    payload = {
        "name": "Shared site name",
        "url": url,
        "client": account,
        "uptime_ok": "false",
        "ssl_days": "90",
        "wp_updates": "0",
        "backup_age_hours": "12",
        "response_ms": "100",
        "security_header_count": "3",
    }
    payload.update(overrides)
    response = client.post("/snapshot", data=payload, follow_redirects=False)
    assert response.status_code == 303


def assert_account_rows(row, actions):
    urls = {action["url"] for action in actions}
    assert row["site_count"] == len(row["sites"]) == len(urls)
    assert {site["url"] for site in row["sites"]} == urls
    assert row["open_action_count"] == sum(site["open_action_count"] for site in row["sites"]) == len(actions)
    severity_rank = {"critical": 0, "warning": 1, "info": 2}
    for site in row["sites"]:
        own_actions = [action for action in actions if action["url"] == site["url"]]
        severities = Counter(action["severity"] for action in own_actions)
        assert site["site"] == "Shared site name"
        assert site["score"] == own_actions[0]["score"]
        assert site["open_action_count"] == len(own_actions)
        for severity in severity_rank:
            assert site[f"{severity}_action_count"] == severities[severity]
        top = min(own_actions, key=lambda action: severity_rank[action["severity"]])
        assert site["top_severity"] == top["severity"]
        assert site["top_message"] == top["message"]
        assert site["top_recommended_action"] == top["recommended_action"]
    for severity in severity_rank:
        assert row[f"{severity}_action_count"] == sum(action["severity"] == severity for action in actions)


@pytest.mark.parametrize("account", ["Church", ""])
@pytest.mark.parametrize("site_count", [1, 2, 3])
@pytest.mark.parametrize("multiple_actions", [False, True])
def test_action_matrix_keeps_same_name_urls_separate(matrix_client, account, site_count, multiple_actions):
    client, store = matrix_client
    urls = [f"https://matrix-identity.example/site-{index}" for index in range(site_count)]
    # Reverse insertion order so URL ordering does not depend on registration.
    for url in reversed(urls):
        capture(client, url, account, **({"ssl_days": "7", "wp_updates": "2"} if multiple_actions else {}))
    capture(client, "https://matrix-identity.example/healthy", account, uptime_ok="true")
    store.upsert_site("Shared site name", "https://matrix-identity.example/missing", account)
    before = store.health_counts()

    response = client.get("/api/action-matrix")
    assert response.status_code == 200
    payload = response.json()
    actions = client.get("/api/actions").json()["actions"]
    assert payload["client_count"] == 1
    assert payload["site_count"] == site_count
    assert payload["open_action_count"] == len(actions)
    assert payload["monitoring_gap_count"] == 1
    assert payload["current_evidence_count"] == site_count + 1
    row = payload["clients"][0]
    assert row["client"] == (account or "Unassigned")
    assert_account_rows(row, actions)
    assert [site["url"] for site in row["sites"]] == urls
    assert store.health_counts() == before


def test_action_matrix_keeps_endpoint_scores_severity_and_accounts_separate(matrix_client):
    client, store = matrix_client
    for account in ("First Church", "Second Church", ""):
        prefix = account.replace(" ", "-").lower() or "unassigned"
        capture(client, f"https://matrix-identity.example/{prefix}/down", account)
        capture(client, f"https://matrix-identity.example/{prefix}/updates", account,
                uptime_ok="true", wp_updates="2", security_header_count="0")
    before = store.health_counts()

    payload = client.get("/api/action-matrix").json()
    actions = client.get("/api/actions").json()["actions"]
    assert payload["client_count"] == 3
    assert payload["site_count"] == 6
    assert payload["open_action_count"] == len(actions) == 9
    assert payload["monitoring_gap_count"] == 0
    assert {row["client"] for row in payload["clients"]} == {"First Church", "Second Church", "Unassigned"}
    for row in payload["clients"]:
        assert_account_rows(row, [action for action in actions if action["client"] == row["client"]])
        down, updates = row["sites"]
        assert down["url"].endswith("/down")
        assert down["top_severity"] == "critical"
        assert updates["url"].endswith("/updates")
        assert updates["top_severity"] == "warning"
        assert down["score"] != updates["score"]
    assert store.health_counts() == before


@pytest.mark.parametrize("source", ["snapshot", "care"])
@pytest.mark.parametrize("timestamp", ["2020-01-01 00:00:00", "not-a-timestamp", "2099-01-01T00:00:00Z"])
def test_action_matrix_keeps_same_name_untrusted_sites_in_monitoring_only(matrix_client, source, timestamp):
    client, store = matrix_client
    current_url = "https://matrix-identity.example/current"
    excluded_url = "https://matrix-identity.example/untrusted"
    capture(client, current_url, "Church")
    capture(client, excluded_url, "Church", ssl_days="7")
    with sqlite3.connect(store.path) as con:
        table, field = ("snapshots", "captured_at") if source == "snapshot" else ("care_checks", "checked_at")
        con.execute(f"update {table} set {field}=? where site_id=(select id from sites where url=?)",
                    (timestamp, excluded_url))
    before = store.health_counts()

    payload = client.get("/api/action-matrix").json()
    assert payload["site_count"] == payload["open_action_count"] == 1
    assert payload["clients"][0]["sites"][0]["url"] == current_url
    assert payload["monitoring_gap_count"] == 1
    assert payload["monitoring_clients"][0]["sites"][0]["url"] == excluded_url
    assert store.health_counts() == before
