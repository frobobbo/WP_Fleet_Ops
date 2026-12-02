"""Header-only report monitors retain rendering, scoping, and validation."""
import importlib
import warnings
from datetime import datetime, timezone
from unittest.mock import Mock

import pytest


@pytest.fixture
def report_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "reports.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class FrozenDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = cls(2026, 12, 1, 20, 0, 0, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", FrozenDatetime)
    main.store.upsert_site("Selected Gap", "https://selected.example", "Church Client")
    main.store.upsert_site("Outside Gap", "https://outside.example", "Other Client")
    main.store.upsert_site("Unassigned Gap", "https://unassigned.example")
    with TestClient(main.app) as client:
        yield client, main


@pytest.mark.parametrize("account", [None, "  Church Client  ", " uNaSsIgNeD "])
@pytest.mark.parametrize("download", [False, True], ids=["inline", "download"])
def test_head_report_matches_get_without_body_or_persistent_changes(report_client, account, download):
    client, main = report_client
    params = {"download": str(download).lower()}
    if account is not None:
        params["client"] = account
    before = (main.store.list_sites(), main.store.latest_dashboard(), main.store.latest_care_checks())

    get = client.get("/report", params=params)
    head = client.head("/report", params=params)

    assert get.status_code == head.status_code == 200
    assert head.content == b""
    assert dict(head.headers) == dict(get.headers)
    if account is not None:
        assert "Outside Gap" not in get.text
        assert ("Selected Gap" if account.strip() == "Church Client" else "Unassigned Gap") in get.text
    assert (main.store.list_sites(), main.store.latest_dashboard(), main.store.latest_care_checks()) == before


@pytest.mark.parametrize("account,status", [("Missing Client", 404), ("", 422), ("Bad\nClient", 422)])
@pytest.mark.parametrize("download", [False, True])
def test_head_report_retains_account_validation(report_client, account, status, download):
    client, _main = report_client
    params = {"client": account, "download": str(download).lower()}

    get = client.get("/report", params=params)
    head = client.head("/report", params=params)

    assert get.status_code == head.status_code == status
    assert head.content == b""
    assert dict(head.headers) == dict(get.headers)
    assert "content-disposition" not in head.headers


def test_head_report_executes_existing_report_renderer(report_client, monkeypatch):
    client, main = report_client
    render = Mock(wraps=main._build_text_report)
    monkeypatch.setattr(main, "_build_text_report", render)

    assert client.head("/report", params={"client": "Church Client"}).status_code == 200

    render.assert_called_once_with("Church Client")


def test_head_report_does_not_enable_writes_or_change_openapi(report_client):
    client, _main = report_client
    assert client.post("/report").status_code == 405
    assert client.delete("/report").status_code == 405
    assert set(client.get("/openapi.json").json()["paths"]["/report"]) == {"get"}
