"""Client escalations count affected endpoints, not nonunique display names."""
import importlib
import warnings

import pytest


@pytest.fixture
def escalation_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "escalation-counts.sqlite3"))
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


@pytest.mark.parametrize("account", ["Church", ""])
@pytest.mark.parametrize("site_count", [1, 2, 3])
@pytest.mark.parametrize("multiple_incidents", [False, True])
def test_same_name_escalations_count_distinct_urls(
    escalation_client, account, site_count, multiple_incidents,
):
    client, store = escalation_client
    urls = {f"https://shared-escalation.example/site-{index}" for index in range(site_count)}
    for url in sorted(urls):
        capture(client, url, account, **({"ssl_days": "7", "wp_updates": "5"} if multiple_incidents else {}))
    # Identical labels alone do not make healthy or unobserved endpoints affected.
    capture(client, "https://shared-escalation.example/healthy", account, uptime_ok="true")
    store.upsert_site("Shared site name", "https://shared-escalation.example/missing", account)
    before = store.health_counts()

    response = client.get("/api/client-escalations")
    assert response.status_code == 200
    payload = response.json()
    incidents = client.get("/api/incidents").json()
    assert payload["client_count"] == 1
    row = payload["clients"][0]
    assert row["client"] == (account or "Unassigned")
    assert {incident["site"] for incident in row["incidents"]} == {"Shared site name"}
    assert {incident["url"] for incident in row["incidents"]} == urls
    assert row["affected_site_count"] == site_count
    assert payload["affected_site_count"] == incidents["affected_site_count"] == site_count
    expected_incident_count = site_count * (3 if multiple_incidents else 1)
    assert row["critical_incident_count"] == payload["critical_incident_count"] == expected_incident_count
    assert len(row["incidents"]) == expected_incident_count
    assert row["top_site"] == "Shared site name"
    assert row["top_recommended_action"]
    assert payload["monitoring_gap_count"] == 1
    assert payload["monitoring_status"] == "incomplete"
    assert store.health_counts() == before


def test_same_name_escalations_keep_accounts_separate(escalation_client):
    client, store = escalation_client
    expected = {
        "First Church": {"https://account-escalation.example/first", "https://account-escalation.example/second"},
        "Second Church": {"https://account-escalation.example/third"},
        "Unassigned": {"https://account-escalation.example/fourth"},
    }
    for account, urls in expected.items():
        for url in sorted(urls):
            capture(client, url, "" if account == "Unassigned" else account, ssl_days="7")
    before = store.health_counts()

    response = client.get("/api/client-escalations")
    assert response.status_code == 200
    payload = response.json()
    assert payload["client_count"] == len(expected)
    assert payload["affected_site_count"] == sum(map(len, expected.values()))
    assert payload["critical_incident_count"] == 2 * payload["affected_site_count"]
    assert payload["monitoring_status"] == "complete"
    assert payload["monitoring_gaps"] == []
    for row in payload["clients"]:
        urls = expected[row["client"]]
        assert row["affected_site_count"] == len(urls)
        assert row["critical_incident_count"] == 2 * len(urls)
        assert {incident["url"] for incident in row["incidents"]} == urls
        assert {incident["client"] for incident in row["incidents"]} == {row["client"]}
    assert store.health_counts() == before
