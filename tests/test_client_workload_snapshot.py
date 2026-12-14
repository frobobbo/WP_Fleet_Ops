"""Client action totals and monitoring gaps must describe the same evidence."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import importlib
import sqlite3
import warnings

import pytest

from wp_fleet_ops.checks import evaluate_site
from wp_fleet_ops.fleet import FleetSite, calculate_health_score, generate_alerts


URL = "https://workload-snapshot.example"
CAPTURED_AT = "2026-12-14T00:00:00+00:00"


def capture(store, account, *, failing=False, connection=None):
    site = FleetSite("Workload Site", URL, not failing, 90, 0, 12, 100, 3)
    check = replace(
        evaluate_site(site.name, URL, 503 if failing else 200, 100, 90, "unknown", 0, 12),
        checked_at=CAPTURED_AT,
    )
    if connection is None:
        with closing(store._connect()) as con, con:
            capture(store, account, failing=failing, connection=con)
        return
    site_id = store._upsert_site(connection, site.name, URL, account)
    snapshot_id = store._insert_snapshot(
        connection, site_id, site, calculate_health_score(site), generate_alerts(site),
    )
    connection.execute("update snapshots set captured_at=? where id=?", (CAPTURED_AT, snapshot_id))
    store._insert_care_check(connection, site_id, check)


@pytest.fixture
def workload_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "workload-snapshot.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class WorkloadClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 12, 14, 1, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", WorkloadClock)
    with TestClient(main.app) as client:
        yield client, main


@pytest.mark.parametrize("account", ["Church", ""])
@pytest.mark.parametrize("mutation", ["capture", "reassign", "remove"])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care", "after-care"])
@pytest.mark.parametrize("initially_failing", [False, True])
def test_workload_keeps_actions_and_coverage_on_one_snapshot(
    workload_client, monkeypatch, account, mutation, phase, initially_failing,
):
    client, main = workload_client
    store = main.store
    capture(store, account, failing=initially_failing)
    store.upsert_site("Registry only", "https://workload-missing.example", account)
    expected = client.get("/api/client-workload").json()
    attempts, readers = [], []

    def mutate():
        with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
            writer.row_factory = sqlite3.Row
            writer.execute("pragma foreign_keys = on")
            if mutation == "capture":
                capture(store, account, failing=not initially_failing, connection=writer)
                store._upsert_site(writer, "New Site", "https://workload-new.example", account)
            elif mutation == "reassign":
                writer.execute("update sites set name='Renamed', client='Other' where url=?", (URL,))
            else:
                writer.execute("delete from care_checks")
                writer.execute("delete from snapshots")
                writer.execute("delete from sites")
        attempts.append(mutation)

    class InterleavingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            should_mutate = trigger in sql and not attempts
            if should_mutate and phase != "after-care":
                mutate()
            result = super().execute(sql, *args, **kwargs)
            if should_mutate and phase == "after-care":
                mutate()
            return result

    def connect():
        con = sqlite3.connect(store.path, factory=InterleavingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("pragma foreign_keys = on")
        readers.append(con)
        return con

    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", connect)
        response = client.get("/api/client-workload")
    assert response.status_code == 200
    assert attempts == [mutation], "The WAL reader must allow the writer to commit."
    assert response.json() == expected, "Workload, account identity, and coverage must share one state."
    assert len(readers) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    current = client.get("/api/client-workload").json()
    if mutation == "capture":
        assert current["current_evidence_count"] == 1
        assert current["monitoring_gap_count"] == 2
        assert current["open_action_count"] == (0 if initially_failing else 1)
    elif mutation == "remove":
        assert current["tracked_client_count"] == current["current_evidence_count"] == 0
        assert current["clients"] == current["monitoring_clients"] == []
        assert current["status"] == "yellow"
    elif initially_failing:
        assert current["clients"][0]["client"] == "Other"
        assert current["clients"][0]["top_site"] == "Renamed"


def test_workload_uses_one_clock_for_actions_and_coverage(workload_client, monkeypatch):
    client, main = workload_client
    capture(main.store, "Church", failing=True)
    boundary = datetime.fromisoformat(CAPTURED_AT) + timedelta(hours=main.SNAPSHOT_FRESHNESS_HOURS)
    calls = []

    class AdvancingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = boundary + timedelta(seconds=len(calls))
            calls.append(instant)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", AdvancingClock)
    payload = client.get("/api/client-workload").json()
    assert calls == [boundary]
    assert payload["generated_at"] == boundary.isoformat()
    assert payload["open_action_count"] == payload["critical_action_count"] == 1
    assert payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["paired_coverage_percent"] == 100
    assert payload["monitoring_clients"] == []


def test_workload_closes_read_only_snapshot_before_calculation(workload_client, monkeypatch):
    client, main = workload_client
    capture(main.store, "Church", failing=True)
    expected = client.get("/api/client-workload").json()
    before = main.store.health_counts()
    con = sqlite3.connect(main.store.path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    statements, calculations = [], []
    con.set_trace_callback(statements.append)

    def authorize(action, *_args):
        assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
        return sqlite3.SQLITE_OK

    con.set_authorizer(authorize)

    def after_close(builder, label):
        def calculate(*args, **kwargs):
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                con.execute("select 1")
            calculations.append(label)
            return builder(*args, **kwargs)
        return calculate

    with monkeypatch.context() as patch:
        patch.setattr(main.store, "_connect", lambda: con)
        patch.setattr(main, "_current_actions", after_close(main._current_actions, "actions"))
        patch.setattr(main, "_monitoring_coverage_payload", after_close(main._monitoring_coverage_payload, "coverage"))
        response = client.get("/api/client-workload")
    assert response.status_code == 200
    assert response.json() == expected
    assert calculations == ["actions", "coverage"]
    assert "begin" in [sql.lower() for sql in statements]
    assert sum(sql.lstrip().lower().startswith("select") for sql in statements) == 3
    assert main.store.health_counts() == before
