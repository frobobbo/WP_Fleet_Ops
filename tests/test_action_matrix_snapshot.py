"""Dispatch rows and monitoring gaps must describe one registry/evidence state."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import importlib
import sqlite3
import warnings

import pytest

from wp_fleet_ops.checks import evaluate_site
from wp_fleet_ops.fleet import FleetSite, calculate_health_score, generate_alerts


URL = "https://matrix-snapshot.example"
CAPTURED_AT = "2026-12-13T14:00:00+00:00"


def capture(store, account, *, failing=False, connection=None):
    site = FleetSite("Matrix Site", URL, not failing, 90, 0, 12, 100, 3)
    check = replace(
        evaluate_site(site.name, URL, 503 if failing else 200, 100, 90, "unknown", 0, 12),
        checked_at=CAPTURED_AT,
    )
    if connection is None:
        ids = store.save_observation(
            site.name, URL, account, site, calculate_health_score(site), generate_alerts(site), check,
        )
        with closing(store._connect()) as con, con:
            con.execute("update snapshots set captured_at=? where id=?", (CAPTURED_AT, ids["snapshot_id"]))
    else:
        site_id = store._upsert_site(connection, site.name, URL, account)
        snapshot_id = store._insert_snapshot(connection, site_id, site, calculate_health_score(site), generate_alerts(site))
        connection.execute("update snapshots set captured_at=? where id=?", (CAPTURED_AT, snapshot_id))
        store._insert_care_check(connection, site_id, check)


@pytest.fixture
def matrix_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "matrix-snapshot.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class MatrixClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 12, 13, 15, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", MatrixClock)
    with TestClient(main.app) as client:
        yield client, main


@pytest.mark.parametrize("account", ["Church", ""])
@pytest.mark.parametrize("mutation", ["capture", "reassign", "remove"])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care", "after-care"])
@pytest.mark.parametrize("initially_failing", [False, True])
def test_matrix_keeps_dispatch_and_coverage_on_one_snapshot(
    matrix_client, monkeypatch, account, mutation, phase, initially_failing,
):
    client, main = matrix_client
    store = main.store
    capture(store, account, failing=initially_failing)
    store.upsert_site("Registry only", "https://matrix-missing.example", account)
    expected = client.get("/api/action-matrix").json()
    attempts, readers = [], []

    def mutate():
        with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
            writer.row_factory = sqlite3.Row
            writer.execute("pragma foreign_keys = on")
            if mutation == "capture":
                capture(store, account, failing=not initially_failing, connection=writer)
                store._upsert_site(writer, "New Site", "https://matrix-new.example", account)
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
        response = client.get("/api/action-matrix")
    assert response.status_code == 200
    assert attempts == [mutation], "The WAL reader must allow the writer to commit."
    assert response.json() == expected, "Dispatch, account identity, and coverage must share one state."
    assert len(readers) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    current = client.get("/api/action-matrix").json()
    if mutation == "capture":
        assert current["current_evidence_count"] == 1
        assert current["monitoring_gap_count"] == 2
        assert current["open_action_count"] == (0 if initially_failing else 1)
    elif mutation == "remove":
        assert current["site_count"] == current["current_evidence_count"] == 0
        assert current["clients"] == current["monitoring_clients"] == []
        assert current["status"] == "yellow"
    elif initially_failing:
        assert current["clients"][0]["client"] == "Other"
        assert current["clients"][0]["sites"][0]["site"] == "Renamed"


def test_matrix_uses_one_clock_for_actions_and_coverage(matrix_client, monkeypatch):
    client, main = matrix_client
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
    payload = client.get("/api/action-matrix").json()
    assert calls == [boundary]
    assert payload["generated_at"] == boundary.isoformat()
    assert payload["open_action_count"] == payload["site_count"] == payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["monitoring_clients"] == []


def test_matrix_closes_read_only_snapshot_before_calculation(matrix_client, monkeypatch):
    client, main = matrix_client
    capture(main.store, "Church", failing=True)
    expected = client.get("/api/action-matrix").json()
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
        response = client.get("/api/action-matrix")
    assert response.status_code == 200
    assert response.json() == expected
    assert calculations == ["actions", "coverage"]
    assert "begin" in [sql.lower() for sql in statements]
    assert sum(sql.lstrip().lower().startswith("select") for sql in statements) == 3
    assert main.store.health_counts() == before
