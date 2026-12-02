"""Header-only dashboard checks exercise rendering and site preparation."""
import importlib
import warnings
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest


@pytest.fixture
def dashboard_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "dashboard.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = cls(2026, 12, 2, 7, 0, 0, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FrozenDatetime)
    with TestClient(main.app) as client:
        yield client, main


def saved_evidence(main):
    return (main.store.list_sites(), main.store.latest_dashboard(), main.store.latest_care_checks())


@pytest.mark.parametrize("populated", [False, True], ids=["empty", "populated"])
def test_head_dashboard_matches_get_and_preserves_evidence(dashboard_client, populated):
    client, main = dashboard_client
    if populated:
        assert client.post("/snapshot", data={
            "name": "Dashboard Site", "url": "https://dashboard.example",
            "client": "Care Client", "uptime_ok": "true", "ssl_days": 90,
            "wp_updates": 0, "backup_age_hours": 12,
            "response_ms": 100, "security_header_count": 3,
        }, follow_redirects=False).status_code == 303
    before = saved_evidence(main)
    headers = {"Accept-Encoding": "identity"}

    get = client.get("/", headers=headers)
    head = client.head("/", headers=headers)

    assert get.status_code == head.status_code == 200
    assert head.content == b""
    assert dict(head.headers) == dict(get.headers)
    assert head.headers["content-type"].startswith("text/html")
    assert saved_evidence(main) == before


@pytest.mark.parametrize("site,status", [
    ("dashboard.example/", 200),
    ("https://missing.example", 404),
    ("ftp://dashboard.example", 422),
    ("", 422),
])
def test_head_dashboard_retains_site_preparation_validation(dashboard_client, site, status):
    client, main = dashboard_client
    main.store.upsert_site("Dashboard Site", "https://dashboard.example", "Care Client")
    before = saved_evidence(main)
    params = {"site": site}
    headers = {"Accept-Encoding": "identity"}

    get = client.get("/", params=params, headers=headers)
    head = client.head("/", params=params, headers=headers)

    assert get.status_code == head.status_code == status
    assert head.content == b""
    assert dict(head.headers) == dict(get.headers)
    assert saved_evidence(main) == before


def test_head_dashboard_executes_template_renderer(dashboard_client, monkeypatch):
    client, main = dashboard_client
    render = Mock(wraps=main.templates.TemplateResponse)
    monkeypatch.setattr(main.templates, "TemplateResponse", render)

    assert client.head("/").status_code == 200

    render.assert_called_once()


def test_head_dashboard_does_not_add_writes_or_change_openapi(dashboard_client):
    client, _main = dashboard_client
    assert client.post("/").status_code == 405
    assert client.delete("/").status_code == 405
    assert set(client.get("/openapi.json").json()["paths"]["/"]) == {"get"}
