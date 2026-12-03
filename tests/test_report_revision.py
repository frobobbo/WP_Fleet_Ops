"""Saved JSON reports identify the same deployed source revision as probes."""
import importlib
import warnings
from datetime import datetime, timezone

import pytest


@pytest.fixture(params=["c" * 40, "  release-test  ", " \t ", None],
                ids=["git-sha", "trimmed", "blank", "unset"])
def revision_client(request, tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "report-revision.sqlite3"))
    if request.param is None:
        monkeypatch.delenv("WP_FLEET_OPS_REVISION", raising=False)
    else:
        monkeypatch.setenv("WP_FLEET_OPS_REVISION", request.param)
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    instant = datetime.now(timezone.utc)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FixedClock)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Report provenance must not run site checks.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    with TestClient(main.app) as client:
        yield client, main, (request.param or "").strip() or "unknown"


def saved_evidence(main):
    return (main.store.list_sites(), main.store.latest_dashboard(),
            main.store.latest_care_checks(), main.store.health_counts())


@pytest.mark.parametrize("account", [None, "Église & Mission / 東京", "Unassigned"])
def test_report_revision_survives_scope_download_and_header_only_monitoring(revision_client, account):
    client, main, expected = revision_client
    main.store.upsert_site("Named Site", "https://revision.example", "Église & Mission / 東京")
    main.store.upsert_site("Unassigned Site", "https://unassigned-revision.example")
    before = saved_evidence(main)
    params = {} if account is None else {"client": account}
    inline = client.get("/api/report", params=params)
    download = client.get("/api/report", params={**params, "download": "true"})

    assert inline.status_code == download.status_code == 200
    assert inline.json() == download.json()
    payload = inline.json()
    assert payload["revision"] == expected
    assert payload["revision"] == client.get("/health").json()["revision"]
    assert payload["revision"] == client.get("/ready").json()["revision"]
    assert payload["client"] == account
    assert payload["tracked_site_count"] == (2 if account is None else 1)
    assert payload["monitoring_gap_count"] == payload["tracked_site_count"]
    assert payload["current_evidence_count"] == 0
    assert payload["status"] == "yellow"
    assert "content-disposition" not in inline.headers
    assert "content-disposition" in download.headers
    for response, query in ((inline, params), (download, {**params, "download": "true"})):
        head = client.head("/api/report", params=query)
        assert head.status_code == 200
        assert head.content == b""
        assert dict(head.headers) == dict(response.headers)
    assert saved_evidence(main) == before


def test_empty_fleet_report_still_identifies_revision_without_claiming_health(revision_client):
    client, main, expected = revision_client
    before = saved_evidence(main)
    response = client.get("/api/report?download=true")
    assert response.status_code == 200
    payload = response.json()
    assert payload["revision"] == expected
    assert payload["status"] == "yellow"
    assert payload["tracked_site_count"] == payload["current_evidence_count"] == 0
    assert saved_evidence(main) == before
