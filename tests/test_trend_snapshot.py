"""Trend membership, paired evidence, and bounded history share one WAL snapshot."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
import importlib
import sqlite3
import warnings

import pytest

from wp_fleet_ops.checks import evaluate_site
from wp_fleet_ops.fleet import FleetSite, calculate_health_score, generate_alerts


URL = "https://trend-snapshot.example"
CAPTURED_AT = "2026-12-11T18:00:00+00:00"


def capture(store, account, *, url=URL, failing=False, connection=None):
    site = FleetSite("Trend Site", url, not failing, 90, 0, 12, 100, 3)
    check = replace(
        evaluate_site(site.name, url, 503 if failing else 200, 100, 90, "unknown", 0, 12),
        checked_at=CAPTURED_AT,
    )
    if connection is None:
        ids = store.save_observation(
            site.name, url, account, site, calculate_health_score(site), generate_alerts(site), check,
        )
        with closing(store._connect()) as con, con:
            con.execute("update snapshots set captured_at=? where id=?", (CAPTURED_AT, ids["snapshot_id"]))
    else:
        site_id = store._upsert_site(connection, site.name, url, account)
        snapshot_id = store._insert_snapshot(connection, site_id, site, calculate_health_score(site), generate_alerts(site))
        connection.execute("update snapshots set captured_at=? where id=?", (CAPTURED_AT, snapshot_id))
        store._insert_care_check(connection, site_id, check)


@pytest.fixture
def trend_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "trends.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class TrendClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 12, 11, 19, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", TrendClock)
    with TestClient(main.app) as client:
        yield client, main.store


QUERIES = {
    "before-fleet": "join snapshots sn on sn.id =",
    "before-care": "join care_checks c on c.id",
    "before-history": "join snapshots sn on sn.id in",
}


@pytest.mark.parametrize("scope", [None, "Client", "Unassigned"])
@pytest.mark.parametrize("mutation", ["capture", "remove", "reassign"])
@pytest.mark.parametrize("phase", QUERIES)
@pytest.mark.parametrize("limit", [2, 100])
def test_trends_keep_inventory_evidence_and_history_on_one_snapshot(
    trend_client, monkeypatch, scope, mutation, phase, limit,
):
    client, store = trend_client
    account = "" if scope == "Unassigned" else "Client"
    # The small history limit omits this older site's comparison. Its latest
    # snapshot must be backfilled from the very same state as the bounded pair.
    for _ in range(2):
        capture(store, account, url="https://backfill-trend.example")
    for _ in range(2):
        capture(store, account)
    store.upsert_site("Registry only", "https://missing-trend.example", account)
    params = {"limit": limit, **({"client": scope} if scope is not None else {})}
    baseline = client.get("/api/site-trends", params=params)
    assert baseline.status_code == 200
    expected = baseline.json()
    attempts, readers = [], []

    class InterleavingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if QUERIES[phase] in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    writer.execute("pragma foreign_keys = on")
                    if mutation == "capture":
                        capture(store, account, failing=True, connection=writer)
                        store._upsert_site(writer, "New Site", "https://new-trend.example", account)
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
        response = client.get("/api/site-trends", params=params)
    assert response.status_code == 200
    assert attempts == [mutation], "The reader must allow a concurrent WAL writer to commit."
    assert response.json() == expected, "Membership, source freshness, comparisons, and totals must share one state."
    assert len(readers) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    current = client.get("/api/site-trends", params=params).json()
    if mutation == "capture":
        assert current["site_count"] == 4
        assert current["regressing_count"] == 1
        assert current["monitoring_gap_count"] == 2
    elif mutation == "remove":
        if scope is None:
            assert current["site_count"] == 0
            assert current["trends"] == []
        else:
            assert client.get("/api/site-trends", params=params).status_code == 404
    elif scope is None:
        renamed = next(row for row in current["trends"] if row["url"] == URL)
        assert (renamed["name"], renamed["client"]) == ("Renamed", "Other")
    else:
        assert current["site_count"] == 2
        assert URL not in {row["url"] for row in current["trends"]}


@pytest.mark.parametrize("query", [*QUERIES.values(), "select * from sites order by"])
def test_trend_snapshot_closes_on_read_failure_without_writes(trend_client, monkeypatch, query):
    client, store = trend_client
    capture(store, "Client")
    before = store.health_counts()
    statements = []

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if query in sql:
                raise sqlite3.DatabaseError("forced trend read failure")
            return super().execute(sql, *args, **kwargs)

    con = sqlite3.connect(store.path, factory=FailingConnection, check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.set_trace_callback(statements.append)

    def authorize(action, *_args):
        assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
        return sqlite3.SQLITE_OK

    con.set_authorizer(authorize)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", lambda: con)
        with pytest.raises(sqlite3.DatabaseError, match="forced trend read failure"):
            client.get("/api/site-trends")
    assert "begin" in [sql.lower() for sql in statements]
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        con.execute("select 1")
    assert store.health_counts() == before
