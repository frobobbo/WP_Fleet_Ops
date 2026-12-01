"""Care history reconciles corrected scores without discarding saved labels."""
import importlib
import warnings
from dataclasses import replace

import pytest

from wp_fleet_ops.checks import evaluate_site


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


@pytest.mark.parametrize("historical", [False, True], ids=["recent", "stale"])
@pytest.mark.parametrize("recorded_status,score,expected", [
    ("green", 64, "red"),
    ("green", 65, "yellow"),
    ("green", 84, "yellow"),
    ("green", 85, "green"),
    ("yellow", 64, "red"),
    ("yellow", 85, "yellow"),
    ("red", 100, "red"),
])
def test_care_history_status_honors_score_and_preserves_recorded_evidence(
    history_client, historical, recorded_status, score, expected,
):
    client, main = history_client
    check = evaluate_site("History Site", "https://history.example", 200, 100, 90, "6.6", 0, 12)
    # Imports or corrected scores can leave the saved color label out of sync.
    check = replace(check, status=recorded_status, score=score)
    if historical:
        check = replace(check, checked_at="2000-01-01 00:00:00")
    site_id = main.store.upsert_site(check.name, check.url, "History Client")
    check_id = main.store.save_care_check(site_id, check)
    before = main.store.latest_care_checks()

    response = client.get("/api/care-check-history", params={"url": check.url})

    assert response.status_code == 200
    payload = response.json()
    assert payload["care_check_count"] == payload["total_care_check_count"] == 1
    row = payload["care_checks"][0]
    assert row["status"] == expected
    assert row["recorded_status"] == recorded_status
    assert row["score"] == score
    assert row["care_check_id"] == check_id
    assert row["checked_at"] == check.checked_at
    assert row["summary"] == check.summary
    assert row["actions"] == check.actions
    assert row["security_headers"] == check.security_headers
    assert main.store.latest_care_checks() == before
    # Historical classification is not proof of current paired site health.
    assert client.get("/api/site-directory").json()["sites"][0]["status"] == "unknown"


def test_care_history_reconciliation_preserves_client_scoping_and_pagination(history_client):
    client, main = history_client
    check = evaluate_site("Alpha Site", "https://alpha.example", 200, 100, 90, "6.6", 0, 12)
    alpha_id = main.store.upsert_site(check.name, check.url, "Alpha")
    for score in (64, 65, 85):
        main.store.save_care_check(alpha_id, replace(check, status="green", score=score))
    beta = replace(check, name="Beta Site", url="https://beta.example")
    beta_id = main.store.upsert_site(beta.name, beta.url, "Beta")
    main.store.save_care_check(beta_id, beta)

    response = client.get("/api/care-check-history", params={"client": "Alpha", "limit": 1, "offset": 1})

    assert response.status_code == 200
    payload = response.json()
    assert payload["total_care_check_count"] == 3
    assert payload["care_check_count"] == 1
    assert payload["page_number"] == 2
    assert payload["page_count"] == 3
    assert payload["previous_offset"] == 0
    assert payload["next_offset"] == 2
    assert payload["care_checks"][0]["client"] == "Alpha"
    assert payload["care_checks"][0]["score"] == 65
    assert payload["care_checks"][0]["status"] == "yellow"
    assert payload["care_checks"][0]["recorded_status"] == "green"
