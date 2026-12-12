"""Incident rows and their coverage must describe the same registry/evidence state."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import importlib
import sqlite3
import warnings

import pytest

from wp_fleet_ops.checks import evaluate_site
from wp_fleet_ops.fleet import FleetSite, calculate_health_score, generate_alerts


URL = "https://incident-snapshot.example"
CAPTURED_AT = "2026-12-12T06:00:00+00:00"


def capture(store, account, *, failing=False, connection=None):
    site = FleetSite("Incident Site", URL, not failing, 90, 0, 12, 100, 3)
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
def incident_client(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "incidents.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class IncidentClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 12, 12, 7, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", IncidentClock)
    with TestClient(main.app) as client:
        yield client, main


@pytest.mark.parametrize("scope", [None, "Client", "Unassigned"])
@pytest.mark.parametrize("mutation", ["capture", "reassign", "remove"])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care", "after-care"])
@pytest.mark.parametrize("initially_failing", [False, True])
def test_incidents_keep_rows_and_coverage_on_one_snapshot(
    incident_client, monkeypatch, scope, mutation, phase, initially_failing,
):
    client, main = incident_client
    store = main.store
    account = "" if scope == "Unassigned" else "Client"
    capture(store, account, failing=initially_failing)
    store.upsert_site("Registry only", "https://missing-incident.example", account)
    params = {"client": f"  {scope}  "} if scope is not None else {}
    baseline = client.get("/api/incidents", params=params)
    assert baseline.status_code == 200
    expected = baseline.json()
    attempts, readers = [], []

    def mutate():
        with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
            writer.row_factory = sqlite3.Row
            writer.execute("pragma foreign_keys = on")
            if mutation == "capture":
                capture(store, account, failing=not initially_failing, connection=writer)
                store._upsert_site(writer, "New Site", "https://new-incident.example", account)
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
        response = client.get("/api/incidents", params=params)
    assert response.status_code == 200
    assert attempts == [mutation], "The short WAL reader must allow the writer to commit."
    assert response.json() == expected, "Incidents, account scope, and coverage must share one state."
    assert len(readers) == 1, "Incident rows and monitoring gaps must not open independent readers."
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    current_response = client.get("/api/incidents", params=params)
    if mutation == "remove" and scope is not None:
        assert current_response.status_code == 404
        return
    assert current_response.status_code == 200
    current = current_response.json()
    if mutation == "capture":
        assert current["tracked_site_count"] == 3
        assert current["current_evidence_count"] == 1
        assert current["monitoring_gap_count"] == 2
        assert current["incident_count"] == (0 if initially_failing else 1)
    elif mutation == "remove":
        assert current["tracked_site_count"] == current["incident_count"] == 0
        assert current["monitoring_sites"] == []
        assert current["status"] == "yellow"
    elif scope is not None:
        assert current["tracked_site_count"] == 1
        assert current["incident_count"] == current["current_evidence_count"] == 0
        assert current["monitoring_gap_count"] == 1
    elif initially_failing:
        assert (current["incidents"][0]["site"], current["incidents"][0]["client"]) == ("Renamed", "Other")


@pytest.mark.parametrize("query", ["select * from sites order by", "join snapshots sn on sn.id", "join care_checks c on c.id"])
def test_incident_snapshot_closes_on_failure_without_writes(incident_client, monkeypatch, query):
    client, main = incident_client
    store = main.store
    capture(store, "Client")
    before = store.health_counts()
    statements = []

    class FailingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if query in sql:
                raise sqlite3.DatabaseError("forced incident read failure")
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
        with pytest.raises(sqlite3.DatabaseError, match="forced incident read failure"):
            client.get("/api/incidents")
    assert "begin" in [sql.lower() for sql in statements]
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        con.execute("select 1")
    assert store.health_counts() == before


@pytest.mark.parametrize("scope", [None, "Client", "Unassigned"])
def test_incident_reader_closes_before_calculation_without_writes(incident_client, monkeypatch, scope):
    client, main = incident_client
    account = "" if scope == "Unassigned" else "Client"
    capture(main.store, account, failing=True)
    params = {"client": scope} if scope is not None else {}
    expected = client.get("/api/incidents", params=params).json()
    before = main.store.health_counts()
    con = sqlite3.connect(main.store.path, check_same_thread=False)
    con.row_factory = sqlite3.Row
    statements = []
    con.set_trace_callback(statements.append)

    def authorize(action, *_args):
        assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
        return sqlite3.SQLITE_OK

    con.set_authorizer(authorize)
    calculations = []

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
        response = client.get("/api/incidents", params=params)
    assert response.status_code == 200
    assert response.json() == expected
    assert calculations == ["actions", "coverage"]
    assert "begin" in [sql.lower() for sql in statements]
    assert sum(sql.lstrip().lower().startswith("select") for sql in statements) == 3
    assert main.store.health_counts() == before


def test_incidents_use_one_clock_for_incidents_and_coverage(incident_client, monkeypatch):
    client, main = incident_client
    capture(main.store, "Client", failing=True)
    observed_at = datetime.fromisoformat(CAPTURED_AT)
    boundary = observed_at + timedelta(hours=main.SNAPSHOT_FRESHNESS_HOURS)
    clock_calls = []

    class AdvancingClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = boundary + timedelta(seconds=len(clock_calls))
            clock_calls.append(instant)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", AdvancingClock)
    payload = client.get("/api/incidents").json()
    assert clock_calls == [boundary]
    assert payload["generated_at"] == boundary.isoformat()
    assert payload["incident_count"] == payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["monitoring_sites"] == []
    assert payload["status"] == "red"
