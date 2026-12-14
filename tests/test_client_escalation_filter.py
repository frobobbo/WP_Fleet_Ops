"""Account escalation filters must scope incidents and monitoring gaps together."""
from contextlib import closing
import importlib
import warnings

import pytest

from wp_fleet_ops.checks import MAX_CLIENT_NAME_LENGTH


ACCOUNT = 'Église & Mission + "East" / 東京'


@pytest.fixture
def escalation_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "escalation-filter.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        for name, url, account, uptime, ssl_days in (
            ("Selected Site", "https://selected.example", ACCOUNT, "false", 7),
            ("Outside Site", "https://outside.example", "Other Client", "false", 90),
            ("Unassigned Site", "https://unassigned.example", "", "true", 90),
        ):
            response = client.post(
                "/snapshot",
                data={
                    "name": name, "url": url, "client": account, "uptime_ok": uptime,
                    "ssl_days": ssl_days, "wp_updates": 0, "backup_age_hours": 12,
                    "response_ms": 100, "security_header_count": 3,
                },
                follow_redirects=False,
            )
            assert response.status_code == 303
        main.store.upsert_site("Selected Gap", "https://selected-gap.example", ACCOUNT)
        main.store.upsert_site("Outside Gap", "https://outside-gap.example", "Other Client")
        main.store.upsert_site("Registry Only", "https://registry-only.example", "Registry Client")
        yield client, main


def test_escalation_filter_scopes_incidents_counts_and_gaps(escalation_client, monkeypatch):
    client, main = escalation_client
    before = main.store.health_counts()
    reads = []
    read_evidence = main.store.report_evidence

    def read_once():
        reads.append(True)
        return read_evidence()

    monkeypatch.setattr(main.store, "report_evidence", read_once)
    response = client.get("/api/client-escalations", params={"client": f"  {ACCOUNT}  "})
    assert response.status_code == 200
    payload = response.json()
    assert reads == [True]
    assert payload["client"] == ACCOUNT
    assert payload["client_count"] == payload["affected_site_count"] == 1
    assert payload["critical_incident_count"] == 2
    assert payload["monitoring_status"] == "incomplete"
    assert payload["monitoring_gap_count"] == payload["snapshot_gap_count"] == payload["care_check_gap_count"] == 1
    assert [row["client"] for row in payload["clients"]] == [ACCOUNT]
    incidents = payload["clients"][0]["incidents"]
    assert len(incidents) == 2
    assert {row["url"] for row in incidents} == {"https://selected.example"}
    assert {row["client"] for row in incidents} == {ACCOUNT}
    assert [row["url"] for row in payload["monitoring_gaps"]] == ["https://selected-gap.example"]
    assert {row["client"] for row in payload["monitoring_gaps"]} == {ACCOUNT}
    assert "Outside" not in response.text
    assert "unassigned.example" not in response.text
    assert main.store.health_counts() == before


def test_escalation_filter_accepts_unassigned_without_other_accounts_gaps(escalation_client):
    client, _ = escalation_client
    response = client.get("/api/client-escalations", params={"client": "  uNaSsIgNeD  "})
    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Unassigned"
    assert payload["client_count"] == payload["critical_incident_count"] == payload["affected_site_count"] == 0
    assert payload["monitoring_status"] == "complete"
    assert payload["monitoring_gap_count"] == payload["snapshot_gap_count"] == payload["care_check_gap_count"] == 0
    assert payload["clients"] == payload["monitoring_gaps"] == []


def test_escalation_filter_includes_registry_only_accounts(escalation_client):
    client, _ = escalation_client
    response = client.get("/api/client-escalations", params={"client": "Registry Client"})
    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] == "Registry Client"
    assert payload["client_count"] == payload["critical_incident_count"] == payload["affected_site_count"] == 0
    assert payload["monitoring_status"] == "incomplete"
    assert payload["monitoring_gap_count"] == payload["snapshot_gap_count"] == payload["care_check_gap_count"] == 1
    assert payload["clients"] == []
    assert payload["monitoring_gaps"][0]["url"] == "https://registry-only.example"


@pytest.mark.parametrize("table, timestamp, snapshot_gaps, care_gaps", [
    ("snapshots", "captured_at", 2, 1),
    ("care_checks", "checked_at", 1, 2),
])
def test_escalation_filter_keeps_stale_incidents_in_monitoring_gaps(
    escalation_client, table, timestamp, snapshot_gaps, care_gaps,
):
    client, main = escalation_client
    with closing(main.store._connect()) as con, con:
        con.execute(
            f"update {table} set {timestamp}='2000-01-01 00:00:00' "
            "where site_id=(select id from sites where url=?)",
            ("https://selected.example",),
        )
    payload = client.get("/api/client-escalations", params={"client": ACCOUNT}).json()
    assert payload["client_count"] == payload["critical_incident_count"] == payload["affected_site_count"] == 0
    assert payload["clients"] == []
    assert payload["monitoring_status"] == "incomplete"
    assert payload["monitoring_gap_count"] == 2
    assert payload["snapshot_gap_count"] == snapshot_gaps
    assert payload["care_check_gap_count"] == care_gaps
    assert {row["url"] for row in payload["monitoring_gaps"]} == {
        "https://selected.example", "https://selected-gap.example",
    }


@pytest.mark.parametrize("account, status", [
    ("Missing Client", 404), ("", 422), ("   ", 422), ("Bad\nClient", 422),
    ("x" * (MAX_CLIENT_NAME_LENGTH + 1), 422),
])
def test_escalation_filter_rejects_unknown_or_invalid_accounts(escalation_client, account, status):
    client, _ = escalation_client
    response = client.get("/api/client-escalations", params={"client": account})
    assert response.status_code == status
    assert set(response.json()) == {"detail"}


def test_unfiltered_escalations_keep_full_fleet_view(escalation_client):
    client, _ = escalation_client
    response = client.get("/api/client-escalations")
    assert response.status_code == 200
    payload = response.json()
    assert payload["client"] is None
    assert payload["client_count"] == payload["affected_site_count"] == 2
    assert payload["critical_incident_count"] == 3
    assert payload["monitoring_status"] == "incomplete"
    assert payload["monitoring_gap_count"] == payload["snapshot_gap_count"] == payload["care_check_gap_count"] == 3
    assert {row["client"] for row in payload["clients"]} == {ACCOUNT, "Other Client"}
    assert {row["client"] for row in payload["monitoring_gaps"]} == {ACCOUNT, "Other Client", "Registry Client"}
