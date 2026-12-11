"""History totals, clamped offsets, and rows must describe one database state."""
from contextlib import closing
import importlib
import sqlite3
import warnings

import pytest

from wp_fleet_ops.checks import evaluate_site
from wp_fleet_ops.fleet import FleetSite, calculate_health_score, generate_alerts


URL = "https://history-snapshot.example"


def capture(store, client_name="Client", connection=None):
    site = FleetSite("History Site", URL, True, 90, 0, 12, 100, 3)
    check = evaluate_site("History Site", URL, 200, 100, 90, "unknown", 0, 12)
    if connection is None:
        return store.save_observation(
            site.name, URL, client_name, site, calculate_health_score(site), generate_alerts(site), check,
        )
    site_id = store._upsert_site(connection, site.name, URL, client_name)
    store._insert_snapshot(connection, site_id, site, calculate_health_score(site), generate_alerts(site))
    store._insert_care_check(connection, site_id, check)


@pytest.fixture
def history_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "history.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)
    with TestClient(main.app) as client:
        yield client, main.store


SCOPES = [
    ("/api/snapshot-history", "snapshots", {}),
    ("/api/snapshot-history", "snapshots", {"url": URL}),
    ("/api/snapshot-history", "snapshots", {"client": "Client"}),
    ("/api/snapshot-history", "snapshots", {"client": "Unassigned"}),
    ("/api/care-check-history", "care_checks", {}),
    ("/api/care-check-history", "care_checks", {"url": URL}),
    ("/api/care-check-history", "care_checks", {"client": "Client"}),
    ("/api/care-check-history", "care_checks", {"client": "Unassigned"}),
    ("/api/site-snapshot-history", "snapshots", {"url": URL}),
]


@pytest.mark.parametrize("endpoint,rows_key,scope", SCOPES)
@pytest.mark.parametrize("mutation", ["capture", "remove", "reassign"])
@pytest.mark.parametrize("offset", [0, 999])
def test_history_keeps_count_and_page_on_one_snapshot(
    history_client, monkeypatch, endpoint, rows_key, scope, mutation, offset,
):
    client, store = history_client
    account = "" if scope.get("client") == "Unassigned" else "Client"
    capture(store, account)
    capture(store, account)
    params = {**scope, "limit": 1, "offset": offset}
    expected_response = client.get(endpoint, params=params)
    assert expected_response.status_code == 200
    expected = expected_response.json()
    expected.pop("generated_at")
    attempts, readers = [], []

    class InterleavingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            # The count query has finished; commit a real WAL writer before the
            # page SELECT starts. It must not block or change this response.
            if "select s.name" in sql.lower() and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    writer.execute("pragma foreign_keys = on")
                    if mutation == "capture":
                        capture(store, account, connection=writer)
                    elif mutation == "reassign":
                        writer.execute("update sites set name='Renamed', client='Other' where url=?", (URL,))
                    else:
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                attempts.append(mutation)
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=InterleavingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("pragma foreign_keys = on")
        readers.append(con)
        return con

    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", connect)
        response = client.get(endpoint, params=params)
    assert response.status_code == 200
    actual = response.json()
    actual.pop("generated_at")
    assert attempts == [mutation], "The read transaction must allow a concurrent WAL commit."
    assert actual == expected, "Count, offset, identities, evidence, and navigation must share one snapshot."
    assert len(readers) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    # A new request sees the committed change, not an accidentally retained read
    # transaction. Account reassignment removes rows only from scoped histories.
    current = client.get(endpoint, params=params).json()
    total_key = "total_snapshot_count" if rows_key == "snapshots" else "total_care_check_count"
    if mutation == "capture":
        assert current[total_key] == 3
        assert current["offset"] == (0 if offset == 0 else 2)
        assert current[rows_key][0] != expected[rows_key][0] or offset != 0
    elif mutation == "remove" or "client" in scope:
        assert current[total_key] == current["offset"] == current["page_count"] == 0
        assert current[rows_key] == []
        assert current["has_more"] is False
    else:
        assert current[total_key] == 2
        assert current[rows_key][0]["client"] == "Other"
        assert current[rows_key][0]["name"] == "Renamed"


@pytest.mark.parametrize("endpoint,rows_key", [
    ("/api/snapshot-history", "snapshots"),
    ("/api/care-check-history", "care_checks"),
    ("/api/site-snapshot-history", "snapshots"),
])
def test_history_closes_read_snapshot_on_page_failure(history_client, monkeypatch, endpoint, rows_key):
    client, store = history_client
    capture(store)
    before = store.health_counts()
    con = sqlite3.connect(store.path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    traced = []
    con.set_trace_callback(traced.append)

    def authorize(action, _table, column, *_args):
        assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
        if action == sqlite3.SQLITE_READ and column == "name":
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    con.set_authorizer(authorize)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", lambda: con)
        with pytest.raises(sqlite3.DatabaseError, match="prohibited"):
            client.get(endpoint, params={"url": URL})
    assert any(sql.lower() == "begin" for sql in traced)
    assert any("count(*)" in sql.lower() for sql in traced)
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        con.execute("select 1")
    assert store.health_counts() == before
