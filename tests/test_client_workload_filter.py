"""Account workload filters must scope both actions and paired monitoring gaps."""
from contextlib import closing
import importlib
import warnings

import pytest

from wp_fleet_ops.checks import MAX_CLIENT_NAME_LENGTH


ACCOUNT = 'Église & Mission + "East" / 東京'


@pytest.fixture
def workload_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "workload-filter.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        for name, url, account, uptime in (
            ("Selected Site", "https://selected.example", ACCOUNT, "false"),
            ("Outside Site", "https://outside.example", "Other Client", "false"),
            ("Unassigned Site", "https://unassigned.example", "", "true"),
        ):
            response = client.post(
                "/snapshot",
                data={
                    "name": name, "url": url, "client": account, "uptime_ok": uptime,
                    "ssl_days": 90, "wp_updates": 0, "backup_age_hours": 12,
                    "response_ms": 100, "security_header_count": 3,
                },
                follow_redirects=False,
            )
            assert response.status_code == 303
        main.store.upsert_site("Selected Gap", "https://selected-gap.example", ACCOUNT)
        main.store.upsert_site("Outside Gap", "https://outside-gap.example", "Other Client")
        main.store.upsert_site("Registry Only", "https://registry-only.example", "Registry Client")
        yield client, main


def test_workload_filter_scopes_actions_gaps_and_denominator(workload_client):
    client, main = workload_client
    before = main.store.health_counts()
    response = client.get("/api/client-workload", params={"client": f"  {ACCOUNT}  "})
    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == ACCOUNT
    assert payload["tracked_client_count"] == payload["client_count"] == 1
    assert payload["status"] == "red"
    assert payload["open_action_count"] == payload["critical_action_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_client_count"] == payload["monitoring_gap_count"] == 1
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == 1
    assert payload["paired_coverage_percent"] == 50
    assert [row["client"] for row in payload["clients"]] == [ACCOUNT]
    assert payload["clients"][0]["top_site"] == "Selected Site"
    assert [row["client"] for row in payload["monitoring_clients"]] == [ACCOUNT]
    assert [site["url"] for site in payload["monitoring_clients"][0]["sites"]] == [
        "https://selected-gap.example",
    ]
    assert "Outside" not in response.text
    assert "unassigned.example" not in response.text
    assert main.store.health_counts() == before


def test_workload_filter_accepts_unassigned_case_insensitively(workload_client):
    client, _ = workload_client
    response = client.get("/api/client-workload", params={"client": "  uNaSsIgNeD  "})
    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Unassigned"
    assert payload["tracked_client_count"] == payload["current_evidence_count"] == 1
    assert payload["status"] == "green"
    assert payload["paired_coverage_percent"] == 100
    assert payload["open_action_count"] == payload["monitoring_gap_count"] == 0
    assert payload["clients"] == payload["monitoring_clients"] == []


def test_workload_filter_includes_accounts_without_observations(workload_client):
    client, _ = workload_client
    response = client.get("/api/client-workload", params={"client": "Registry Client"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Registry Client"
    assert payload["tracked_client_count"] == payload["monitoring_gap_client_count"] == 1
    assert payload["status"] == "yellow"
    assert payload["current_evidence_count"] == payload["open_action_count"] == 0
    assert payload["paired_coverage_percent"] == 0
    assert payload["monitoring_gap_count"] == payload["snapshot_gap_count"] == payload["care_check_gap_count"] == 1
    assert payload["clients"] == []
    assert payload["monitoring_clients"][0]["sites"][0]["url"] == "https://registry-only.example"


@pytest.mark.parametrize("table, timestamp, snapshot_gaps, care_gaps", [
    ("snapshots", "captured_at", 2, 1),
    ("care_checks", "checked_at", 1, 2),
])
def test_workload_filter_keeps_stale_evidence_out_of_current_actions(
    workload_client, table, timestamp, snapshot_gaps, care_gaps,
):
    client, main = workload_client
    with closing(main.store._connect()) as con, con:
        con.execute(
            f"update {table} set {timestamp}='2000-01-01 00:00:00' "
            "where site_id=(select id from sites where url=?)",
            ("https://selected.example",),
        )
    payload = client.get("/api/client-workload", params={"client": ACCOUNT}).json()
    assert payload["status"] == "yellow"
    assert payload["open_action_count"] == payload["critical_action_count"] == 0
    assert payload["current_evidence_count"] == payload["paired_coverage_percent"] == 0
    assert payload["monitoring_gap_count"] == 2
    assert payload["snapshot_gap_count"] == snapshot_gaps
    assert payload["care_check_gap_count"] == care_gaps
    assert payload["clients"] == []
    assert {site["url"] for site in payload["monitoring_clients"][0]["sites"]} == {
        "https://selected.example", "https://selected-gap.example",
    }


@pytest.mark.parametrize("account, status", [
    ("Missing Client", 404), ("", 422), ("   ", 422), ("Bad\nClient", 422),
    ("x" * (MAX_CLIENT_NAME_LENGTH + 1), 422),
])
def test_workload_filter_rejects_unknown_or_invalid_accounts(workload_client, account, status):
    client, _ = workload_client
    response = client.get("/api/client-workload", params={"client": account})
    assert response.status_code == status
    assert set(response.json()) == {"detail"}


def test_unfiltered_workload_preserves_full_fleet_view(workload_client):
    client, _ = workload_client
    response = client.get("/api/client-workload")
    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] is None
    assert payload["tracked_client_count"] == 4
    assert payload["client_count"] == 2
    assert payload["open_action_count"] == payload["critical_action_count"] == 2
    assert payload["current_evidence_count"] == payload["monitoring_gap_count"] == 3
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == 3
    assert payload["paired_coverage_percent"] == 50
    assert {row["client"] for row in payload["clients"]} == {ACCOUNT, "Other Client"}
    assert {row["client"] for row in payload["monitoring_clients"]} == {ACCOUNT, "Other Client", "Registry Client"}
