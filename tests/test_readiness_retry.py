"""Readiness contention retains retry guidance without masking database faults."""
import importlib
import sqlite3
import warnings
from unittest.mock import Mock

import pytest


@pytest.fixture
def readiness_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "readiness-retry.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        yield client, main


@pytest.mark.parametrize("method", ["get", "head"])
@pytest.mark.parametrize("code, retryable", [
    (sqlite3.SQLITE_BUSY, True),
    (sqlite3.SQLITE_LOCKED, True),
    (sqlite3.SQLITE_BUSY_SNAPSHOT, True),
    (sqlite3.SQLITE_LOCKED_SHAREDCACHE, True),
    (sqlite3.SQLITE_READONLY, False),
    (sqlite3.SQLITE_CORRUPT, False),
    (None, False),
])
def test_readiness_retry_after_uses_sqlite_codes(readiness_client, monkeypatch, method, code, retryable):
    client, main = readiness_client
    # Deliberately misleading text proves that retryability comes from SQLite's
    # primary result code, not a string match or an indiscriminate 503 header.
    error = sqlite3.OperationalError("database is locked" if not retryable else "private database details")
    if code is not None:
        error.sqlite_errorcode = code
    health_counts = Mock(side_effect=error)
    monkeypatch.setattr(main.store, "health_counts", health_counts)

    response = getattr(client, method)("/ready")

    assert response.status_code == 503
    assert response.headers.get("retry-after") == ("1" if retryable else None)
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"] == "application/json"
    assert str(error) not in response.text
    if method == "get":
        assert response.json() == {
            "status": "not_ready", "app": "wp-fleet-ops",
            "revision": main.APP_REVISION, "database": "unavailable",
        }
    else:
        assert response.content == b""
    health_counts.assert_called_once_with()
    assert client.get("/health").status_code == 200
    assert "retry-after" not in client.get("/health").headers
    health_counts.assert_called_once_with()


@pytest.mark.parametrize("method", ["get", "head"])
def test_successful_readiness_has_no_retry_after(readiness_client, method):
    client, main = readiness_client
    before = main.store.health_counts()
    response = getattr(client, method)("/ready")
    assert response.status_code == 200
    assert "retry-after" not in response.headers
    if method == "get":
        assert response.json()["status"] == "ready"
    else:
        assert response.content == b""
    assert main.store.health_counts() == before
