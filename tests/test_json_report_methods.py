"""Header-only JSON report monitoring shares GET's scope and evidence checks."""
import importlib
import warnings
from contextlib import closing
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest


@pytest.fixture
def report_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "json-report-methods.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    def unexpected_probe(*args, **kwargs):
        pytest.fail("Header-only report monitoring must not run site checks.")

    monkeypatch.setattr(main, "fetch_basic_site_check", unexpected_probe)
    with TestClient(main.app) as client:
        yield client, main


def saved_evidence(main):
    return (main.store.list_sites(), main.store.recent_snapshots(100),
            main.store.recent_care_checks(100), main.store.health_counts())


def freeze_clock(main, monkeypatch):
    instant = datetime.now(timezone.utc)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FrozenDatetime)


@pytest.mark.parametrize("account", [None, "  Église & Mission / 東京  ", "  uNaSsIgNeD  "])
@pytest.mark.parametrize("download", [False, True], ids=["inline", "download"])
@pytest.mark.parametrize("state", ["current", "stale_snapshot", "stale_care", "registry_only"])
def test_head_json_report_matches_get_without_body_or_writes(
    report_client, monkeypatch, account, download, state,
):
    client, main = report_client
    label = "" if account and account.strip().casefold() == "unassigned" else "Église & Mission / 東京"
    url = "https://head-json-report.example"
    if state == "registry_only":
        main.store.upsert_site("Selected Site", url, label)
    else:
        assert client.post("/snapshot", data={
            "name": "Selected Site", "url": url, "client": label, "uptime_ok": "true",
            "ssl_days": 90, "wp_updates": 0, "backup_age_hours": 12,
            "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False).status_code == 303
        if state != "current":
            table, timestamp = (("snapshots", "captured_at") if state == "stale_snapshot"
                                else ("care_checks", "checked_at"))
            with closing(main.store._connect()) as connection, connection:
                connection.execute(f"update {table} set {timestamp} = '2000-01-01 00:00:00'")
    main.store.upsert_site("Outside Site", "https://outside-head-report.example", "Outside Account")
    freeze_clock(main, monkeypatch)
    before = saved_evidence(main)
    params = {"download": str(download).lower()}
    if account is not None:
        params["client"] = account

    get = client.get("/api/report", params=params)
    head = client.head("/api/report", params=params)

    assert get.status_code == head.status_code == 200
    assert head.content == b""
    assert dict(head.headers) == dict(get.headers)
    assert ("content-disposition" in head.headers) == download
    payload = get.json()
    assert payload["client"] == (None if account is None else label or "Unassigned")
    assert payload["tracked_site_count"] == (2 if account is None else 1)
    assert payload["current_evidence_count"] == int(state == "current")
    assert payload["monitoring_gap_count"] == payload["tracked_site_count"] - int(state == "current")
    assert ("Outside Site" in payload["report"]) == (account is None)
    assert saved_evidence(main) == before


@pytest.mark.parametrize("download", [False, True])
def test_head_json_report_supports_empty_fleet(report_client, monkeypatch, download):
    client, main = report_client
    freeze_clock(main, monkeypatch)
    before = saved_evidence(main)
    params = {"download": str(download).lower()}
    get = client.get("/api/report", params=params)
    head = client.head("/api/report", params=params)
    assert get.status_code == head.status_code == 200
    assert head.content == b""
    assert dict(head.headers) == dict(get.headers)
    assert get.json()["status"] == "yellow"
    assert get.json()["tracked_site_count"] == get.json()["current_evidence_count"] == 0
    assert saved_evidence(main) == before


@pytest.mark.parametrize("params,status", [
    ({"client": "Missing Client", "download": "true"}, 404),
    ({"client": "", "download": "true"}, 422),
    ({"client": "Bad\nClient", "download": "true"}, 422),
    ({"client": "x" * 201, "download": "true"}, 422),
    ({"download": "not-a-boolean"}, 422),
])
def test_head_json_report_retains_validation(report_client, params, status):
    client, main = report_client
    before = saved_evidence(main)
    get = client.get("/api/report", params=params)
    head = client.head("/api/report", params=params)
    assert get.status_code == head.status_code == status
    assert head.content == b""
    assert dict(head.headers) == dict(get.headers)
    assert "content-disposition" not in head.headers
    assert saved_evidence(main) == before


def test_head_json_report_executes_existing_renderer(report_client, monkeypatch):
    client, main = report_client
    main.store.upsert_site("Selected Site", "https://render-head-report.example", "Selected Account")
    render = Mock(wraps=main._build_text_report)
    monkeypatch.setattr(main, "_build_text_report", render)
    assert client.head("/api/report", params={"client": "Selected Account"}).status_code == 200
    render.assert_called_once()
    assert render.call_args.args == ("Selected Account",)
    assert isinstance(render.call_args.kwargs["now"], datetime)


def test_head_json_report_does_not_enable_writes_or_change_openapi(report_client):
    client, _main = report_client
    for method in ("POST", "PUT", "PATCH", "DELETE"):
        assert client.request(method, "/api/report").status_code == 405
    assert set(client.get("/openapi.json").json()["paths"]["/api/report"]) == {"get"}
