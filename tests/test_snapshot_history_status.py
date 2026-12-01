"""Snapshot history must not hide saved alerts behind a healthy score."""
import importlib
import warnings
from contextlib import closing

import pytest

from wp_fleet_ops.fleet import Alert, FleetSite, calculate_health_score, generate_alerts


@pytest.fixture
def history_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "history.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        yield client, main


@pytest.mark.parametrize("endpoint", ["/api/snapshot-history", "/api/site-snapshot-history"])
@pytest.mark.parametrize("historical", [False, True], ids=["recent", "stale"])
@pytest.mark.parametrize("updates,expected", [(0, "green"), (1, "yellow"), (5, "red")])
def test_history_status_honors_saved_alerts_without_rewriting_evidence(
    history_client, endpoint, historical, updates, expected,
):
    client, main = history_client
    site = FleetSite("History Site", "https://history.example", True, 90, updates, 12, 100, 3)
    site_id = main.store.upsert_site(site.name, site.url, "History Client")
    score, alerts = calculate_health_score(site), generate_alerts(site)
    assert score >= 85, "Regression requires a numerically green snapshot."
    snapshot_id = main.store.save_snapshot(site_id, site, score, alerts)
    if historical:
        with closing(main.store._connect()) as connection, connection:
            connection.execute("update snapshots set captured_at = '2000-01-01 00:00:00'")
    before = main.store.latest_dashboard()

    response = client.get(endpoint, params={"url": site.url})

    assert response.status_code == 200
    payload = response.json()
    assert payload["snapshot_count"] == payload["total_snapshot_count"] == 1
    row = payload["snapshots"][0]
    assert row["status"] == expected
    assert row["score"] == score
    assert row["snapshot_id"] == snapshot_id
    assert row["captured_at"] == before[0]["captured_at"]
    assert row["alerts"] == [alert.__dict__ for alert in alerts]
    assert row["alert_count"] == len(alerts)
    assert main.store.latest_dashboard() == before
    # History is not a current-health feed: no paired care check was captured.
    assert client.get("/api/site-directory").json()["sites"][0]["status"] == "unknown"


@pytest.mark.parametrize("endpoint", ["/api/snapshot-history", "/api/site-snapshot-history"])
@pytest.mark.parametrize("score,severities,expected", [
    (64, ["warning"], "red"),
    (65, ["warning"], "yellow"),
    (84, [], "yellow"),
    (85, [], "green"),
    (100, ["info"], "green"),
    (100, ["warning", "critical"], "red"),
])
def test_history_status_preserves_score_boundaries_and_worst_alert(
    history_client, endpoint, score, severities, expected,
):
    client, main = history_client
    site = FleetSite("Imported Site", "https://imported.example", True, 90, 0, 12, 100, 3)
    site_id = main.store.upsert_site(site.name, site.url)
    alerts = [Alert(site.name, severity, "Saved observation finding.") for severity in severities]
    main.store.save_snapshot(site_id, site, score, alerts)

    response = client.get(endpoint, params={"url": site.url})

    assert response.status_code == 200
    row = response.json()["snapshots"][0]
    assert row["status"] == expected
    assert row["score"] == score
    assert row["alerts"] == [alert.__dict__ for alert in alerts]
