"""Dashboards, inventories, operator queues, and reports must not split evidence updates."""
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timezone
from unittest.mock import Mock
import importlib
import sqlite3
import warnings

import pytest

from wp_fleet_ops.checks import evaluate_site
from wp_fleet_ops.fleet import FleetSite, calculate_health_score, generate_alerts
from wp_fleet_ops.storage import FleetOpsStore


def capture(store, *, failing=False, connection=None):
    name, url = "Report Site", "https://report-snapshot.example"
    site = FleetSite(name, url, not failing, 90, 0, 12, 100, 3)
    check = evaluate_site(
        name, url, 503 if failing else 200, 100, 90, "unknown", 0, 12,
        {}, security_header_count=3,
    )
    check = replace(check, checked_at="2026-12-05T04:00:00+00:00")
    if connection is None:
        ids = store.save_observation(
            name, url, "Client", site, calculate_health_score(site), generate_alerts(site), check,
        )
        with closing(store._connect()) as con, con:
            con.execute("update snapshots set captured_at=? where id=?", (check.checked_at, ids["snapshot_id"]))
    else:
        site_id = store._upsert_site(connection, name, url, "Client")
        snapshot_id = store._insert_snapshot(connection, site_id, site, calculate_health_score(site), generate_alerts(site))
        connection.execute("update snapshots set captured_at=? where id=?", (check.checked_at, snapshot_id))
        store._insert_care_check(connection, site_id, check)


def interleaved_capture(store, monkeypatch, phase):
    """Commit a real writer between registry, fleet, and care queries."""
    attempts = []
    readers = []

    class InterleavingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    capture(store, failing=True, connection=writer)
                    store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        # TestClient executes sync endpoints in a worker thread; allow the test
        # thread to prove the returned reader was closed after the response.
        con = sqlite3.connect(store.path, factory=InterleavingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row
        con.execute("pragma foreign_keys = on")
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    return attempts, readers


@pytest.mark.parametrize("endpoint", ["/report", "/api/report"])
@pytest.mark.parametrize("download", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
def test_report_uses_one_database_snapshot(tmp_path, monkeypatch, endpoint, download, scoped, phase):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "report.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class ReportClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 12, 5, 5, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", ReportClock)
    capture(main.store)
    params = {"download": str(download).lower()}
    if scoped:
        params["client"] = "Client"
    attempts, readers = interleaved_capture(main.store, monkeypatch, phase)
    with TestClient(main.app) as client:
        response = client.get(endpoint, params=params)
        assert response.status_code == 200
        assert attempts == ["committed"], "A WAL reader must not block the concurrent capture."
        if endpoint == "/api/report":
            payload = response.json()
            assert payload["status"] == "green", "The first report must retain both pre-capture observations."
            assert payload["tracked_site_count"] == payload["current_evidence_count"] == 1
            assert payload["monitoring_gaps"] == []
            text = payload["report"]
        else:
            text = response.text
        assert "New Site" not in text
        assert "Investigate uptime" not in text
        assert "appears down" not in text
        assert "Monitoring Evidence Gaps" not in text
        assert len(readers) == 1, "Registry and both evidence queries must share one connection."
        with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
            readers[0].execute("select 1")

        # A later request must see the committed capture and new registry entry,
        # rather than accidentally retaining the old reader snapshot or writer lock.
        current = client.get("/api/report", params={"client": "Client"} if scoped else {}).json()
        assert current["status"] == "red"
        assert current["tracked_site_count"] == 2
        assert current["current_evidence_count"] == 1
        assert current["monitoring_gap_count"] == 1
        assert current["monitoring_gaps"][0]["url"] == "https://new-report.example"
        assert main.store.health_counts() == {"sites": 2, "care_checks": 2, "fleet_snapshots": 2}


def test_report_snapshot_is_read_only_and_closes_on_failure(tmp_path, monkeypatch):
    store = FleetOpsStore(tmp_path / "failed-read.sqlite3")
    capture(store)
    before = store.health_counts()
    con = store._connect()
    denied = []

    def authorize(action, table, *_args):
        if action == sqlite3.SQLITE_READ and table == "care_checks":
            denied.append(table)
            return sqlite3.SQLITE_DENY
        assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
        return sqlite3.SQLITE_OK

    con.set_authorizer(authorize)
    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", lambda: con)
        with pytest.raises(sqlite3.DatabaseError, match="prohibited"):
            store.report_evidence()
    assert denied
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        con.execute("select 1")
    assert store.health_counts() == before


def test_report_snapshot_preserves_inventory_shapes_and_empty_results(tmp_path):
    store = FleetOpsStore(tmp_path / "shapes.sqlite3")
    assert store.report_evidence() == ([], [], [])
    capture(store)
    store.upsert_site("Registry only", "https://registry-only.example", "")
    expected = (store.list_sites(), store.latest_dashboard(), store.latest_care_checks())
    before = store.health_counts()
    assert store.report_evidence() == expected
    assert store.health_counts() == before


@pytest.mark.parametrize("method", ["get", "head"])
@pytest.mark.parametrize("selected", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
def test_dashboard_uses_one_database_snapshot(tmp_path, monkeypatch, method, selected, phase):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "dashboard.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class DashboardClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 12, 5, 5, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", DashboardClock)
    capture(main.store)
    attempts, readers = interleaved_capture(main.store, monkeypatch, phase)
    original_render = main.templates.TemplateResponse

    def render_after_reader_closes(*args, **kwargs):
        # Database snapshots must not stay open during potentially slow template
        # rendering. Closing the reader also releases its WAL checkpoint pin.
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_render(*args, **kwargs)

    render = Mock(side_effect=render_after_reader_closes)
    monkeypatch.setattr(main.templates, "TemplateResponse", render)
    params = {"site": "https://report-snapshot.example"} if selected else {}
    with TestClient(main.app) as client:
        response = getattr(client, method)("/", params=params)
        assert response.status_code == 200
        assert attempts == ["committed"], "The dashboard reader must not block an atomic capture."
        context = render.call_args.args[2]
        assert context["fleet_summary"]["overall_status"] == "green"
        assert context["fleet_summary"]["sites"] == 1
        assert context["fleet_summary"]["current_evidence_count"] == 1
        assert context["monitoring_gaps"] == []
        assert context["report_clients"] == ["Client"]
        assert len(context["sites"]) == len(context["fleet_rows"]) == len(context["care_checks"]) == 1
        assert context["fleet_rows"][0]["current_status"] == "green"
        assert context["care_checks"][0]["current_status"] == "green"
        assert (context["selected_site"] is not None) == selected
        assert len(readers) == 1, "The registry and both tables must share one reader."
        if method == "get":
            assert 'data-fleet-status="green"' in response.text
            assert "New Site" not in response.text
        else:
            assert response.content == b""

        # The next page must pick up both the new capture and registry entry,
        # keeping summary, tables, and evidence gaps consistent with each other.
        assert client.get("/", params=params).status_code == 200
        current = render.call_args.args[2]
        assert current["fleet_summary"]["overall_status"] == "red"
        assert current["fleet_summary"]["sites"] == 2
        assert current["fleet_summary"]["current_evidence_count"] == 1
        assert current["fleet_summary"]["monitoring_gap_count"] == 1
        assert current["fleet_rows"][0]["current_status"] == "red"
        assert current["care_checks"][0]["current_status"] == "red"
        assert current["monitoring_gaps"][0]["url"] == "https://new-report.example"
        assert main.store.health_counts() == {"sites": 2, "care_checks": 2, "fleet_snapshots": 2}


@pytest.fixture
def summary_app(tmp_path, monkeypatch):
    monkeypatch.setenv("WP_FLEET_OPS_DB", str(tmp_path / "summary.sqlite3"))
    with warnings.catch_warnings():
        warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient` is deprecated.*")
        from fastapi.testclient import TestClient
    import wp_fleet_ops.main as main

    importlib.reload(main)

    class SummaryClock(datetime):
        @classmethod
        def now(cls, tz=None):
            instant = datetime(2026, 12, 5, 5, tzinfo=timezone.utc)
            return instant.astimezone(tz) if tz is not None else instant.replace(tzinfo=None)

    monkeypatch.setattr(main, "datetime", SummaryClock)
    capture(main.store)
    with TestClient(main.app) as client:
        yield main, client


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
def test_summary_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase):
    main, client = summary_app
    attempts, readers = interleaved_capture(main.store, monkeypatch, phase)
    original_summary = main._summary_payload

    def summarize_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_summary(*args, **kwargs)

    monkeypatch.setattr(main, "_summary_payload", summarize_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/summary", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Summary reads must not block an atomic WAL capture."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["overall_status"] == "green"
    assert payload["sites"] == payload["fleet_snapshots"] == payload["care_checks"] == 1
    assert payload["current_evidence_count"] == payload["healthy_sites"] == 1
    assert payload["monitoring_gap_count"] == payload["critical_alerts"] == 0
    assert payload["paired_coverage_percent"] == 100
    assert len(readers) == 1, "Summary inventory and evidence must share one reader."

    current = client.get("/api/summary", params=params).json()
    assert current["overall_status"] == "red"
    assert current["sites"] == 2
    assert current["fleet_snapshots"] == current["care_checks"] == 1
    assert current["current_evidence_count"] == current["needs_attention"] == 1
    assert current["monitoring_gap_count"] == current["critical_alerts"] == 1
    assert current["healthy_sites"] == 0
    assert current["paired_coverage_percent"] == 50
    assert main.store.health_counts() == {"sites": 2, "care_checks": 2, "fleet_snapshots": 2}


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["reassign", "remove"])
def test_summary_keeps_registry_and_evidence_in_the_same_scope(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class RegistryChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    if change == "reassign":
                        writer.row_factory = sqlite3.Row
                        capture(store, failing=True, connection=writer)
                        writer.execute("update sites set client='Other Client'")
                    else:
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=RegistryChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    params = {"client": "Client"} if scoped else {}
    response = client.get("/api/summary", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"]
    payload = response.json()
    assert payload["overall_status"] == "green"
    assert payload["sites"] == payload["fleet_snapshots"] == payload["care_checks"] == 1
    assert payload["current_evidence_count"] == payload["healthy_sites"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert len(readers) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    current = client.get("/api/summary", params=params)
    if scoped:
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'."}
    else:
        assert current.status_code == 200
        assert current.json()["sites"] == (1 if change == "reassign" else 0)
        assert current.json()["overall_status"] == ("red" if change == "reassign" else "yellow")


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "remove"])
def test_monitoring_coverage_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    if change == "capture":
        with closing(store._connect()) as con, con:
            con.execute("update snapshots set captured_at='2026-11-01T04:00:00+00:00'")
            con.execute("update care_checks set checked_at='2026-11-01T04:00:00+00:00'")
    attempts, readers = [], []

    class CoverageChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "capture":
                        capture(store, connection=writer)
                        store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                    elif change == "reassign":
                        writer.execute("update sites set client='Other Client'")
                    else:
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=CoverageChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_action = main._monitoring_coverage_action

    def action_after_reader_closes(*args):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_action(*args)

    monkeypatch.setattr(main, "_monitoring_coverage_action", action_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/monitoring-coverage", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "A coverage reader must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["tracked_site_count"] == 1
    assert payload["current_evidence_count"] == (0 if change == "capture" else 1)
    assert payload["monitoring_gap_count"] == (1 if change == "capture" else 0)
    assert payload["combined_coverage_percent"] == (0 if change == "capture" else 100)
    assert payload["status"] == ("yellow" if change == "capture" else "green")
    row = payload["sites"][0]
    assert row["client"] == "Client"
    assert row["snapshot_freshness"] == row["care_check_freshness"] == (
        "stale" if change == "capture" else "current"
    )
    assert row["recommended_action"] == original_action(row["snapshot_freshness"], row["care_check_freshness"])
    assert len(readers) == 1, "Coverage registry and paired observations must share one reader."

    # Only the next request may see the new registry and evidence together.
    current = client.get("/api/monitoring-coverage", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {
            "detail": "No tracked sites found for client 'Client'.", "client": "Client",
        }
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "capture":
            assert latest["tracked_site_count"] == 2
            assert latest["current_evidence_count"] == latest["monitoring_gap_count"] == 1
            assert latest["snapshot_current_count"] == latest["care_check_current_count"] == 1
            assert latest["combined_coverage_percent"] == 50
            assert latest["sites"][0]["url"] == "https://new-report.example"
        elif change == "reassign":
            assert latest["status"] == "green"
            assert latest["sites"][0]["client"] == "Other Client"
        else:
            assert latest["status"] == "yellow"
            assert latest["tracked_site_count"] == latest["combined_coverage_percent"] == 0
            assert latest["sites"] == []


@pytest.mark.parametrize("endpoint", ["/api/sites", "/api/site-directory"])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "remove"])
def test_site_inventories_use_one_database_snapshot(summary_app, monkeypatch, endpoint, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class InventoryChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "capture":
                        capture(store, failing=True, connection=writer)
                        store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                    elif change == "reassign":
                        capture(store, failing=True, connection=writer)
                        writer.execute("update sites set client='Other Client'")
                    else:
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=InventoryChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get(endpoint, params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Inventory reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["site_count"] == 1
    row = payload["sites"][0]
    assert row["url"] == "https://report-snapshot.example"
    assert row["client"] == "Client"
    assert row["status"] == "green", "A new failed capture must not be mixed with old healthy evidence."
    assert row["evidence_status"] == "current"
    assert row["snapshot_freshness"] == row["care_check_freshness"] == "current"
    if endpoint == "/api/site-directory":
        assert payload["current_evidence_count"] == 1
        assert payload["monitoring_gap_count"] == 0
        assert row["recommended_action"] == "Continue normal monitoring cadence."
    else:
        assert row["critical_alerts"] == 0
        assert row["alerts"] == []
    assert len(readers) == 1, "The registry and paired site evidence must share one reader."
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    # A subsequent request must see the new registry and evidence together.
    current = client.get(endpoint, params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {
            "detail": "No tracked sites found for client 'Client'.", "client": "Client",
        }
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["site_count"] == 0
            assert latest["sites"] == []
        else:
            observed = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
            assert observed["status"] == "red"
            assert observed["client"] == ("Other Client" if change == "reassign" else "Client")
            expected_count = 2 if change == "capture" and endpoint == "/api/site-directory" else 1
            assert latest["site_count"] == expected_count
            if endpoint == "/api/site-directory":
                assert latest["monitoring_gap_count"] == int(change == "capture")


@pytest.mark.parametrize("phase", ["after-fleet", "after-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_client_rollups_use_one_database_snapshot(summary_app, monkeypatch, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class ClientChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            result = super().execute(sql, *args, **kwargs)
            trigger = "join snapshots sn on sn.id" if phase == "after-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "capture":
                        capture(store, failing=True, connection=writer)
                        store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                    elif change in ("reassign", "unassign"):
                        capture(store, failing=True, connection=writer)
                        writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                    else:
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                attempts.append("committed")
            return result

    def connect():
        con = sqlite3.connect(store.path, factory=ClientChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_status = main._paired_site_status

    def status_after_reader_closes(*args):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_status(*args)

    monkeypatch.setattr(main, "_paired_site_status", status_after_reader_closes)
    response = client.get("/api/clients")
    assert response.status_code == 200
    assert attempts == ["committed"], "The account reader must not block a concurrent WAL writer."
    payload = response.json()
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["client_count"] == payload["current_evidence_count"] == 1
    assert payload["monitoring_gap_count"] == 0
    assert payload["paired_coverage_percent"] == 100
    row = payload["clients"][0]
    assert row["client"] == "Client"
    assert row["site_count"] == row["current_evidence_count"] == row["healthy_sites"] == 1
    assert row["current_snapshot_count"] == row["current_care_check_count"] == 1
    assert row["needs_attention"] == row["critical_alerts"] == row["monitoring_gap_count"] == 0
    assert row["average_score"] == 100
    assert row["status"] == "green", "A committed change must not split the account's paired evidence."
    assert len(readers) == 1, "Client registry and paired evidence must share one reader."
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    # The next request sees the committed change, never a retained old snapshot.
    current = client.get("/api/clients")
    assert current.status_code == 200
    latest = current.json()
    if change == "remove":
        assert latest["client_count"] == latest["current_evidence_count"] == 0
        assert latest["paired_coverage_percent"] == 0
        assert latest["clients"] == []
    else:
        assert latest["client_count"] == 1
        observed = latest["clients"][0]
        expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
        assert observed["client"] == expected_client
        assert observed["status"] == "red"
        assert observed["needs_attention"] == observed["critical_alerts"] == 1
        assert observed["healthy_sites"] == 0
        assert observed["site_count"] == (2 if change == "capture" else 1)
        assert observed["monitoring_gap_count"] == int(change == "capture")
        assert latest["paired_coverage_percent"] == (50 if change == "capture" else 100)


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
@pytest.mark.parametrize("endpoint", ["/api/actions", "/api/site-watchlist"])
def test_operator_queue_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change, endpoint):
    main, client = summary_app
    store = main.store
    is_watchlist = endpoint == "/api/site-watchlist"
    rows_key = "sites" if is_watchlist else "actions"
    count_key = "watchlist_count" if is_watchlist else "action_count"
    builder_name = "_site_watchlist_rows" if is_watchlist else "_current_actions"
    if change == "capture":
        # A failing fleet snapshot must not acquire current paired evidence from
        # a later healthy capture, creating an incident that never existed.
        capture(store, failing=True)
        with closing(store._connect()) as con, con:
            con.execute("update care_checks set checked_at='2026-11-01T04:00:00+00:00'")
    attempts, readers = [], []

    class ActionChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "capture":
                        capture(store, connection=writer)
                        store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                    elif change in ("reassign", "unassign"):
                        capture(store, failing=True, connection=writer)
                        writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                    else:
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=ActionChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_builder = getattr(main, builder_name)

    def queue_after_reader_closes(*args):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_builder(*args)

    monkeypatch.setattr(main, builder_name, queue_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get(endpoint, params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "An operator queue reader must not block a concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["tracked_site_count"] == payload["current_snapshot_count"] == 1
    assert payload["stale_snapshot_count"] == payload["missing_snapshot_count"] == 0
    assert payload["current_care_check_count"] == payload["current_evidence_count"] == int(change != "capture")
    assert payload["care_check_gap_count"] == payload["monitoring_gap_count"] == int(change == "capture")
    assert payload["paired_coverage_percent"] == (0 if change == "capture" else 100)
    assert payload["status"] == ("yellow" if change == "capture" else "green")
    assert payload[count_key] == 0
    assert payload[rows_key] == []
    if is_watchlist:
        assert payload["site_count"] == 1
        assert payload["snapshot_gap_count"] == payload["critical_watch_count"] == 0
    assert len(readers) == 1, "Queue scope, coverage, and alerts must share one reader."

    # A later request sees the committed capture or registry change, not a
    # retained old snapshot, mixed client identity, or negative gap count.
    current = client.get(endpoint, params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'."}
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "capture":
            assert latest["tracked_site_count"] == 2
            assert latest["current_evidence_count"] == latest["monitoring_gap_count"] == 1
            assert latest["paired_coverage_percent"] == 50
            assert latest["status"] == "yellow"
            assert latest[rows_key] == []
        elif change == "remove":
            assert latest["tracked_site_count"] == latest["current_evidence_count"] == latest["monitoring_gap_count"] == 0
            assert latest["paired_coverage_percent"] == 0
            assert latest["status"] == "yellow"
            assert latest[rows_key] == []
        else:
            assert latest["tracked_site_count"] == latest["current_evidence_count"] == 1
            assert latest["monitoring_gap_count"] == latest["care_check_gap_count"] == 0
            assert latest["paired_coverage_percent"] == 100
            assert latest["status"] == "red"
            assert latest[count_key] == len(latest[rows_key]) == 1
            assert latest[rows_key][0]["client"] == ("Other Client" if change == "reassign" else "Unassigned")
            assert latest[rows_key][0]["watch_status" if is_watchlist else "severity"] == "critical"
            if is_watchlist:
                assert latest["critical_watch_count"] == 1


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_availability_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class AvailabilityChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "capture":
                        capture(store, failing=True, connection=writer)
                        store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                    elif change in ("reassign", "unassign"):
                        capture(store, failing=True, connection=writer)
                        writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                    else:
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=AvailabilityChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_action = main._availability_recommended_action

    def action_after_reader_closes(*args):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_action(*args)

    monkeypatch.setattr(main, "_availability_recommended_action", action_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/availability", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Availability reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "New evidence must not be paired with the old registry or fleet read."
    assert payload["site_count"] == payload["available_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["down_count"] == payload["unknown_count"] == payload["monitoring_gap_count"] == 0
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == 0
    assert payload["availability_evidence_percent"] == 100
    row = payload["sites"][0]
    assert row["client"] == "Client"
    assert row["availability_status"] == "available"
    assert row["reachable"] is True
    assert row["current_http_status"] == row["last_observed_http_status"] == 200
    assert row["evidence_status"] == "current"
    assert len(readers) == 1, "Availability scope, reachability, and coverage must share one reader."

    current = client.get("/api/availability", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {
            "detail": "No tracked sites found for client 'Client'.", "client": "Client",
        }
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["availability_evidence_percent"] == 0
            assert latest["sites"] == []
        else:
            assert latest["status"] == "red"
            assert latest["down_count"] == latest["current_evidence_count"] == 1
            assert latest["site_count"] == (2 if change == "capture" else 1)
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == int(change == "capture")
            assert latest["availability_evidence_percent"] == (50 if change == "capture" else 100)
            observed = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert observed["client"] == expected_client
            assert observed["availability_status"] == "down"
            assert observed["reachable"] is False
            assert observed["current_http_status"] == 503


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_backups_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class BackupChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, connection=writer)
                        writer.execute("update snapshots set backup_age_hours=96 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set backup_age_hours=120 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=BackupChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_action = main._backup_evidence_recommended_action

    def action_after_reader_closes(*args):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_action(*args)

    monkeypatch.setattr(main, "_backup_evidence_recommended_action", action_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/backups", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Backup reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not change the in-progress backup inventory."
    assert payload["site_count"] == payload["fresh_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["warning_count"] == payload["critical_count"] == payload["unknown_count"] == 0
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["backup_evidence_percent"] == 100
    assert payload["oldest_backup_age_hours"] == 12
    row = payload["sites"][0]
    assert row["client"] == "Client"
    assert row["backup_status"] == "fresh"
    assert row["backup_age_hours"] == row["last_observed_backup_age_hours"] == row["last_observed_care_backup_age_hours"] == 12
    assert row["evidence_status"] == "current"
    assert row["recommended_action"] == "Continue normal backup monitoring."
    assert len(readers) == 1, "Backup scope, paired ages, and coverage must share one reader."

    current = client.get("/api/backups", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {
            "detail": "No tracked sites found for client 'Client'.", "client": "Client",
        }
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["backup_evidence_percent"] == 0
            assert latest["sites"] == []
        else:
            assert latest["status"] == "red"
            assert latest["critical_count"] == latest["current_evidence_count"] == 1
            assert latest["site_count"] == (2 if change == "capture" else 1)
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == int(change == "capture")
            assert latest["backup_evidence_percent"] == (50 if change == "capture" else 100)
            assert latest["oldest_backup_age_hours"] == 120
            observed = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert observed["client"] == expected_client
            assert observed["backup_status"] == "critical"
            assert observed["backup_age_hours"] == observed["last_observed_care_backup_age_hours"] == 120
            assert observed["last_observed_backup_age_hours"] == 96
            assert observed["recommended_action"] == "Run and verify an immediate backup."


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_certificates_use_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class CertificateChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, connection=writer)
                        writer.execute("update snapshots set ssl_days=6 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set ssl_days_remaining=3 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=CertificateChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_action = main._certificate_evidence_recommended_action

    def action_after_reader_closes(*args):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_action(*args)

    monkeypatch.setattr(main, "_certificate_evidence_recommended_action", action_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/certificates", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Certificate reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not change the in-progress certificate inventory."
    assert payload["site_count"] == payload["healthy_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["warning_count"] == payload["critical_count"] == payload["unknown_count"] == 0
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["certificate_evidence_percent"] == 100
    assert payload["minimum_ssl_days"] == 90
    row = payload["sites"][0]
    assert row["client"] == "Client"
    assert row["certificate_status"] == "healthy"
    assert row["ssl_days_remaining"] == row["last_observed_ssl_days_remaining"] == row["last_observed_care_ssl_days_remaining"] == 90
    assert row["evidence_status"] == "current"
    assert row["recommended_action"] == "Continue normal certificate monitoring."
    assert len(readers) == 1, "Certificate scope, paired lifetimes, and coverage must share one reader."

    current = client.get("/api/certificates", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {
            "detail": "No tracked sites found for client 'Client'.", "client": "Client",
        }
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["certificate_evidence_percent"] == 0
            assert latest["minimum_ssl_days"] is None
            assert latest["sites"] == []
        else:
            assert latest["status"] == "red"
            assert latest["critical_count"] == latest["current_evidence_count"] == 1
            assert latest["site_count"] == (2 if change == "capture" else 1)
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == int(change == "capture")
            assert latest["certificate_evidence_percent"] == (50 if change == "capture" else 100)
            assert latest["minimum_ssl_days"] == 3
            observed = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert observed["client"] == expected_client
            assert observed["certificate_status"] == "critical"
            assert observed["ssl_days_remaining"] == observed["last_observed_care_ssl_days_remaining"] == 3
            assert observed["last_observed_ssl_days_remaining"] == 6
            assert observed["recommended_action"] == "Renew or replace the TLS certificate immediately."


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_updates_use_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class UpdateChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, connection=writer)
                        writer.execute("update snapshots set wp_updates=5 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set update_count=8 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=UpdateChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_action = main._update_evidence_recommended_action

    def action_after_reader_closes(*args):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_action(*args)

    monkeypatch.setattr(main, "_update_evidence_recommended_action", action_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/updates", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Update reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not change the in-progress update inventory."
    assert payload["site_count"] == payload["current_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["warning_count"] == payload["critical_count"] == payload["unknown_count"] == 0
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["backlog_count"] == payload["total_pending_updates"] == payload["max_pending_updates"] == 0
    assert payload["update_evidence_percent"] == 100
    row = payload["sites"][0]
    assert row["client"] == "Client"
    assert row["update_status"] == "current"
    assert row["pending_updates"] == row["last_observed_pending_updates"] == row["last_observed_care_pending_updates"] == 0
    assert row["evidence_status"] == "current"
    assert len(readers) == 1, "Update scope, paired backlogs, and coverage must share one reader."

    current = client.get("/api/updates", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {
            "detail": "No tracked sites found for client 'Client'.", "client": "Client",
        }
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["update_evidence_percent"] == 0
            assert latest["backlog_count"] == latest["total_pending_updates"] == latest["max_pending_updates"] == 0
            assert latest["sites"] == []
        else:
            assert latest["status"] == "red"
            assert latest["critical_count"] == latest["current_evidence_count"] == latest["backlog_count"] == 1
            assert latest["site_count"] == (2 if change == "capture" else 1)
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == int(change == "capture")
            assert latest["update_evidence_percent"] == (50 if change == "capture" else 100)
            assert latest["total_pending_updates"] == latest["max_pending_updates"] == 8
            observed = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert observed["client"] == expected_client
            assert observed["update_status"] == "critical"
            assert observed["pending_updates"] == observed["last_observed_care_pending_updates"] == 8
            assert observed["last_observed_pending_updates"] == 5


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_performance_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class PerformanceChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, connection=writer)
                        writer.execute("update snapshots set response_ms=1800 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set latency_ms=2600 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=PerformanceChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_action = main._performance_evidence_recommended_action

    def action_after_reader_closes(*args):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_action(*args)

    monkeypatch.setattr(main, "_performance_evidence_recommended_action", action_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/performance", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Performance reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not change the in-progress performance inventory."
    assert payload["site_count"] == payload["fast_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["warning_count"] == payload["slow_count"] == payload["unknown_count"] == 0
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["average_response_ms"] == payload["max_response_ms"] == 100
    assert payload["performance_evidence_percent"] == 100
    row = payload["sites"][0]
    assert row["client"] == "Client"
    assert row["performance_status"] == "fast"
    assert row["response_ms"] == row["last_observed_response_ms"] == row["last_observed_care_latency_ms"] == 100
    assert row["evidence_status"] == "current"
    assert row["recommended_action"] == "Continue normal performance monitoring."
    assert len(readers) == 1, "Performance scope, paired latencies, and coverage must share one reader."

    current = client.get("/api/performance", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {
            "detail": "No tracked sites found for client 'Client'.", "client": "Client",
        }
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["performance_evidence_percent"] == 0
            assert latest["average_response_ms"] == latest["max_response_ms"] == 0
            assert latest["sites"] == []
        else:
            assert latest["status"] == "red"
            assert latest["slow_count"] == latest["current_evidence_count"] == 1
            assert latest["site_count"] == (2 if change == "capture" else 1)
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == int(change == "capture")
            assert latest["performance_evidence_percent"] == (50 if change == "capture" else 100)
            assert latest["average_response_ms"] == latest["max_response_ms"] == 2600
            observed = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert observed["client"] == expected_client
            assert observed["performance_status"] == "slow"
            assert observed["response_ms"] == observed["last_observed_care_latency_ms"] == 2600
            assert observed["last_observed_response_ms"] == 1800
            assert observed["recommended_action"] == "Investigate hosting, caching, and heavy checkout/page dependencies."


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_security_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class SecurityChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, connection=writer)
                        writer.execute("update snapshots set security_header_count=0 where id=(select max(id) from snapshots)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=SecurityChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_action = main._security_evidence_recommended_action

    def action_after_reader_closes(*args):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_action(*args)

    monkeypatch.setattr(main, "_security_evidence_recommended_action", action_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/security", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Security reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not change the in-progress security inventory."
    assert payload["site_count"] == payload["covered_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["warning_count"] == payload["critical_count"] == payload["unknown_count"] == 0
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["security_evidence_percent"] == 100
    row = payload["sites"][0]
    assert row["client"] == "Client"
    assert row["security_status"] == "covered"
    assert row["security_header_count"] == row["last_observed_security_header_count"] == 3
    assert row["evidence_status"] == "current"
    assert row["recommended_action"] == "Continue normal security header monitoring."
    assert len(readers) == 1, "Security scope, header evidence, and coverage must share one reader."

    current = client.get("/api/security", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {
            "detail": "No tracked sites found for client 'Client'.", "client": "Client",
        }
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["security_evidence_percent"] == 0
            assert latest["sites"] == []
        else:
            assert latest["status"] == "red"
            assert latest["critical_count"] == latest["current_evidence_count"] == 1
            assert latest["site_count"] == (2 if change == "capture" else 1)
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == int(change == "capture")
            assert latest["security_evidence_percent"] == (50 if change == "capture" else 100)
            observed = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert observed["client"] == expected_client
            assert observed["security_status"] == "critical"
            assert observed["security_header_count"] == observed["last_observed_security_header_count"] == 0
            assert observed["recommended_action"] == "Add HSTS and clickjacking protection headers."


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_sla_breaches_use_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class SlaChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, failing=True, connection=writer)
                        writer.execute("update snapshots set ssl_days=5, backup_age_hours=96, response_ms=1800 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set ssl_days_remaining=2, backup_age_hours=120, latency_ms=2600 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=SlaChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_breaches = main._sla_breaches

    def breaches_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_breaches(*args, **kwargs)

    monkeypatch.setattr(main, "_sla_breaches", breaches_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/sla-breaches", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "SLA reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not invent an in-progress SLA breach."
    assert payload["site_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["breach_count"] == payload["critical_breach_count"] == payload["warning_breach_count"] == 0
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["unknown_count"] == 0
    assert payload["sla_evidence_percent"] == 100
    assert payload["sites"] == []
    assert len(readers) == 1, "SLA scope, paired target evidence, and coverage must share one reader."

    current = client.get("/api/sla-breaches", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'."}
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["sla_evidence_percent"] == 0
            assert latest["breach_count"] == latest["unknown_count"] == 0
            assert latest["sites"] == []
        else:
            assert latest["status"] == "red"
            assert latest["breach_count"] == latest["critical_breach_count"] == latest["current_evidence_count"] == 1
            assert latest["site_count"] == (2 if change == "capture" else 1)
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == int(change == "capture")
            assert latest["sla_evidence_percent"] == (50 if change == "capture" else 100)
            observed = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert observed["client"] == expected_client
            assert observed["sla_status"] == "breached"
            assert observed["breach_count"] == 4
            assert observed["highest_severity"] == "critical"
            assert observed["breaches"] == observed["last_observed_breaches"]
            assert {breach["target"]: breach["observed"] for breach in observed["breaches"]} == {
                "availability": "down", "tls_certificate": "2 days remaining",
                "backup_freshness": "120 hours old", "response_time": "2600 ms",
            }


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_slo_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class SloChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, failing=True, connection=writer)
                        writer.execute("update snapshots set ssl_days=5, backup_age_hours=96, response_ms=1800, security_header_count=0 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set ssl_days_remaining=2, backup_age_hours=120, latency_ms=2600 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=SloChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_slo_row = main._slo_row

    def objective_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_slo_row(*args, **kwargs)

    monkeypatch.setattr(main, "_slo_row", objective_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/slo", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "SLO reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["site_count"] == payload["monitored_site_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["paired_coverage_percent"] == 100
    assert payload["objective_count"] == 6
    assert payload["at_risk_count"] == 0
    assert all(
        objective["met_count"] == 1 and objective["miss_count"] == 0
        and objective["compliance_percent"] == 100 and objective["status"] == "healthy"
        for objective in payload["objectives"]
    ), "A concurrent capture must not change the in-progress SLO objectives."
    assert len(readers) == 1, "SLO account scope, objective evidence, and denominator must share one reader."

    current = client.get("/api/slo", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'."}
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["paired_coverage_percent"] == latest["at_risk_count"] == 0
            assert latest["worst_objective"] is None
            assert all(objective["status"] == "unknown" for objective in latest["objectives"])
        else:
            total = 2 if change == "capture" else 1
            assert latest["site_count"] == total
            assert latest["current_snapshot_count"] == latest["current_care_check_count"] == latest["current_evidence_count"] == 1
            assert latest["snapshot_gap_count"] == latest["care_check_gap_count"] == latest["monitoring_gap_count"] == total - 1
            assert latest["paired_coverage_percent"] == (50 if change == "capture" else 100)
            assert latest["at_risk_count"] == (6 if change == "capture" else 5)
            for objective in latest["objectives"]:
                met = int(objective["name"] == "monitoring")
                assert objective["met_count"] == met
                assert objective["miss_count"] == total - met
                assert objective["compliance_percent"] == (100 if total == 1 else 50) * met


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_risk_register_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class RiskChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, failing=True, connection=writer)
                        writer.execute("update snapshots set ssl_days=5, backup_age_hours=96, response_ms=1800, wp_updates=6, security_header_count=0 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set ssl_days_remaining=2, backup_age_hours=120, latency_ms=2600, update_count=8 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=RiskChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_entries = main._risk_register_entries

    def entries_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_entries(*args, **kwargs)

    monkeypatch.setattr(main, "_risk_register_entries", entries_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/risk-register", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Risk-register reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not invent an in-progress risk."
    assert payload["site_count"] == payload["monitored_site_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["unknown_count"] == payload["category_count"] == 0
    assert payload["critical_category_count"] == payload["warning_category_count"] == 0
    assert payload["risk_evidence_percent"] == 100
    assert payload["entries"] == []
    assert len(readers) == 1, "Risk-register account scope, paired evidence, and coverage must share one reader."

    current = client.get("/api/risk-register", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'.", "client": "Client"}
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["risk_evidence_percent"] == latest["category_count"] == 0
            assert latest["entries"] == []
        else:
            total = 2 if change == "capture" else 1
            assert latest["status"] == "red"
            assert latest["site_count"] == total
            assert latest["monitored_site_count"] == 1
            assert latest["current_snapshot_count"] == latest["current_care_check_count"] == latest["current_evidence_count"] == 1
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == total - 1
            assert latest["risk_evidence_percent"] == (50 if change == "capture" else 100)
            assert latest["category_count"] == latest["critical_category_count"] == 6
            assert latest["warning_category_count"] == 0
            assert {entry["category"] for entry in latest["entries"]} == {
                "availability", "tls", "updates", "backups", "performance", "security",
            }
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            for entry in latest["entries"]:
                assert entry["affected_site_count"] == 1
                assert entry["highest_severity"] == "critical"
                assert entry["sites"][0]["url"] == "https://report-snapshot.example"
                assert entry["sites"][0]["client"] == expected_client


@pytest.mark.parametrize("endpoint", ["/api/maintenance-windows", "/api/maintenance-calendar"])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_maintenance_planning_uses_one_database_snapshot(summary_app, monkeypatch, endpoint, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []
    is_calendar = endpoint == "/api/maintenance-calendar"

    class MaintenanceChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, failing=True, connection=writer)
                        writer.execute("update snapshots set wp_updates=6 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set update_count=8 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=MaintenanceChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_builder = main._current_maintenance_rows

    def planning_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_builder(*args, **kwargs)

    monkeypatch.setattr(main, "_current_maintenance_rows", planning_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get(endpoint, params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Maintenance reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not invent in-progress maintenance work."
    assert payload["site_count"] == payload["monitored_site_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["missing_snapshot_count"] == payload["stale_snapshot_count"] == 0
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["unknown_count"] == payload["window_count"] == 0
    assert payload["maintenance_evidence_percent"] == 100
    assert payload["windows" if is_calendar else "sites"] == []
    assert len(readers) == 1, "Maintenance scope, paired evidence, and coverage must share one reader."

    # Only the next request sees committed work and account changes. The old
    # reader must not keep a snapshot pinned or hide newly committed evidence.
    current = client.get(endpoint, params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'.", "client": "Client"}
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["maintenance_evidence_percent"] == latest["window_count"] == 0
            assert latest["windows" if is_calendar else "sites"] == []
        else:
            total = 2 if change == "capture" else 1
            assert latest["status"] == "red"
            assert latest["site_count"] == total
            assert latest["monitored_site_count"] == latest["current_evidence_count"] == 1
            assert latest["current_snapshot_count"] == latest["current_care_check_count"] == 1
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == total - 1
            assert latest["maintenance_evidence_percent"] == (50 if change == "capture" else 100)
            assert latest["window_count"] == 1
            assert latest["immediate_site_count" if is_calendar else "immediate_count"] == 1
            assert latest["scheduled_site_count" if is_calendar else "scheduled_count"] == 0
            if is_calendar:
                window = latest["windows"][0]
                assert window["window"] == "immediate"
                assert window["site_count"] == window["client_count"] == 1
                row = window["sites"][0]
            else:
                row = latest["sites"][0]
                assert row["maintenance_window"] == "immediate"
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert row["url"] == "https://report-snapshot.example"
            assert row["client"] == expected_client
            assert row["risk_count"] == len(row["reasons"]) == 2


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_backup_remediation_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class BackupChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    writer.execute("pragma foreign_keys = on")
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, connection=writer)
                        writer.execute("update snapshots set backup_age_hours=96 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set backup_age_hours=120 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=BackupChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_status = main._backup_status

    def status_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_status(*args, **kwargs)

    monkeypatch.setattr(main, "_backup_status", status_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/backup-remediation", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Remediation reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not invent in-progress backup work."
    assert payload["client_count"] == payload["site_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["unknown_count"] == payload["stale_site_count"] == payload["critical_site_count"] == 0
    assert payload["backup_evidence_percent"] == 100
    account = payload["clients"][0]
    assert account["client"] == "Client"
    assert account["backup_status"] == "fresh"
    assert account["fresh_site_count"] == account["site_count"] == 1
    assert account["oldest_backup_age_hours"] == 12
    assert account["sites"] == []
    assert account["recommended_action"] == "Continue normal backup monitoring."
    assert len(readers) == 1, "Remediation account scope, paired evidence, and totals must share one reader."
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    # Only the next request sees committed evidence, account changes, or removal.
    current = client.get("/api/backup-remediation", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'.", "client": "Client"}
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == 0
            assert latest["backup_evidence_percent"] == latest["client_count"] == 0
            assert latest["clients"] == []
        else:
            total = 2 if change == "capture" else 1
            assert latest["status"] == "red"
            assert latest["site_count"] == total
            assert latest["current_snapshot_count"] == latest["current_care_check_count"] == latest["current_evidence_count"] == 1
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == total - 1
            assert latest["backup_evidence_percent"] == (50 if change == "capture" else 100)
            assert latest["critical_site_count"] == latest["stale_site_count"] == 1
            account = latest["clients"][0]
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert account["client"] == expected_client
            assert account["backup_status"] == "critical"
            assert account["oldest_backup_age_hours"] == 120
            assert account["critical_site_count"] == 1
            assert account["unknown_site_count"] == total - 1
            row = account["sites"][0]
            assert row["url"] == "https://report-snapshot.example"
            assert row["backup_status"] == "critical"
            assert row["backup_age_hours"] == row["last_observed_care_backup_age_hours"] == 120
            assert row["last_observed_backup_age_hours"] == 96
            assert row["evidence_status"] == "current"


@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_restore_drill_queue_uses_one_database_snapshot(summary_app, monkeypatch, scoped, phase, change):
    main, client = summary_app
    store = main.store
    attempts, readers = [], []

    class RestoreChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    writer.execute("pragma foreign_keys = on")
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, connection=writer)
                        writer.execute("update snapshots set backup_age_hours=240 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set backup_age_hours=288 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=RestoreChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_priority = main._restore_drill_priority

    def priority_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_priority(*args, **kwargs)

    monkeypatch.setattr(main, "_restore_drill_priority", priority_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/restore-drill-queue", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Restore-drill reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == "green", "A concurrent capture must not invent an urgent restore drill."
    assert payload["site_count"] == payload["current_evidence_count"] == 1
    assert payload["current_snapshot_count"] == payload["current_care_check_count"] == 1
    assert payload["snapshot_gap_count"] == payload["care_check_gap_count"] == payload["monitoring_gap_count"] == 0
    assert payload["unknown_count"] == payload["urgent_count"] == payload["high_count"] == payload["watch_count"] == 0
    assert payload["routine_count"] == 1
    assert payload["restore_evidence_percent"] == 100
    row = payload["sites"][0]
    assert row["client"] == "Client"
    assert row["restore_drill_priority"] == "routine"
    assert row["backup_age_hours"] == row["last_observed_backup_age_hours"] == row["last_observed_care_backup_age_hours"] == 12
    assert row["recommended_action"] == "Keep the site in the normal quarterly restore-drill rotation."
    assert len(readers) == 1, "Restore-drill account scope, paired evidence, and totals must share one reader."
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    # Only the next request sees committed evidence, account changes, or removal.
    current = client.get("/api/restore-drill-queue", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'.", "client": "Client"}
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == latest["restore_evidence_percent"] == 0
            assert latest["sites"] == []
        else:
            total = 2 if change == "capture" else 1
            assert latest["status"] == "red"
            assert latest["site_count"] == total
            assert latest["current_snapshot_count"] == latest["current_care_check_count"] == latest["current_evidence_count"] == 1
            assert latest["monitoring_gap_count"] == latest["unknown_count"] == total - 1
            assert latest["restore_evidence_percent"] == (50 if change == "capture" else 100)
            assert latest["urgent_count"] == 1
            assert latest["routine_count"] == latest["high_count"] == latest["watch_count"] == 0
            row = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert row["client"] == expected_client
            assert row["restore_drill_priority"] == "urgent"
            assert row["backup_age_hours"] == row["last_observed_care_backup_age_hours"] == 288
            assert row["last_observed_backup_age_hours"] == 240
            assert row["evidence_status"] == "current"


@pytest.mark.parametrize("initial_ssl_days", [90, 0])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_certificate_calendar_uses_one_database_snapshot(summary_app, monkeypatch, initial_ssl_days, scoped, phase, change):
    main, client = summary_app
    store = main.store
    with closing(store._connect()) as con, con:
        con.execute("update snapshots set ssl_days=?", (initial_ssl_days,))
        con.execute("update care_checks set ssl_days_remaining=?", (initial_ssl_days,))
    attempts, readers = [], []

    class CertificateChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    writer.execute("pragma foreign_keys = on")
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, connection=writer)
                        writer.execute("update snapshots set ssl_days=20 where id=(select max(id) from snapshots)")
                        writer.execute("update care_checks set ssl_days_remaining=4 where id=(select max(id) from care_checks)")
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=CertificateChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_freshness = main._snapshot_freshness

    def freshness_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_freshness(*args, **kwargs)

    monkeypatch.setattr(main, "_snapshot_freshness", freshness_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    response = client.get("/api/certificate-renewal-calendar", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Renewal reads must not block the concurrent WAL writer."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["status"] == ("red" if initial_ssl_days == 0 else "green")
    assert payload["site_count"] == payload["current_evidence_count"] == 1
    assert payload["unknown_count"] == payload["immediate_count"] == payload["scheduled_count"] == 0
    assert payload["renewal_evidence_percent"] == 100
    assert payload["renewal_count"] == payload["overdue_count"] == (1 if initial_ssl_days == 0 else 0)
    if initial_ssl_days == 0:
        row = payload["sites"][0]
        assert row["client"] == "Client"
        assert row["renewal_window"] == "overdue"
        assert row["ssl_days_remaining"] == row["last_observed_ssl_days_remaining"] == row["last_observed_care_ssl_days_remaining"] == 0
        assert row["recommended_action"] == "Replace the expired certificate and verify HTTPS immediately."
    else:
        assert payload["sites"] == [], "A concurrent capture must not invent an in-progress renewal."
    assert len(readers) == 1, "Renewal account scope, paired evidence, and totals must share one reader."
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    # Only the next request sees the committed renewal, changed account, or removal.
    current = client.get("/api/certificate-renewal-calendar", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'.", "client": "Client"}
    else:
        assert current.status_code == 200
        latest = current.json()
        if change == "remove":
            assert latest["status"] == "yellow"
            assert latest["site_count"] == latest["current_evidence_count"] == latest["renewal_evidence_percent"] == 0
            assert latest["renewal_count"] == latest["unknown_count"] == 0
            assert latest["sites"] == []
        else:
            total = 2 if change == "capture" else 1
            assert latest["status"] == "red"
            assert latest["site_count"] == total
            assert latest["current_evidence_count"] == 1
            assert latest["unknown_count"] == total - 1
            assert latest["renewal_evidence_percent"] == (50 if change == "capture" else 100)
            assert latest["renewal_count"] == latest["immediate_count"] == 1
            assert latest["overdue_count"] == latest["scheduled_count"] == 0
            row = latest["sites"][0]
            expected_client = {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
            assert row["url"] == "https://report-snapshot.example"
            assert row["client"] == expected_client
            assert row["renewal_window"] == "immediate"
            assert row["ssl_days_remaining"] == row["last_observed_care_ssl_days_remaining"] == 4
            assert row["last_observed_ssl_days_remaining"] == 20
            assert row["evidence_status"] == "current"
            if change == "capture":
                gap = latest["sites"][1]
                assert gap["url"] == "https://new-report.example"
                assert gap["renewal_window"] == "unknown"
                assert gap["ssl_days_remaining"] is None
                assert gap["snapshot_freshness"] == gap["care_check_freshness"] == "missing"
                assert gap["evidence_status"] == "incomplete"


@pytest.mark.parametrize("source", ["snapshots", "care-checks"])
@pytest.mark.parametrize("initial_stale", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_stale_queues_use_one_database_snapshot(summary_app, monkeypatch, source, initial_stale, scoped, phase, change):
    main, client = summary_app
    store = main.store
    stale_at = "2026-11-01T04:00:00+00:00"
    current_at = "2026-12-05T04:00:00+00:00"
    initial_at = stale_at if initial_stale else current_at
    next_at = current_at if initial_stale else stale_at
    with closing(store._connect()) as con, con:
        con.execute("update snapshots set captured_at=?", (initial_at,))
        con.execute("update care_checks set checked_at=?", (initial_at,))
    attempts, readers = [], []

    class StalenessChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, connection=writer)
                        writer.execute("update snapshots set captured_at=? where id=(select max(id) from snapshots)", (next_at,))
                        writer.execute("update care_checks set checked_at=? where id=(select max(id) from care_checks)", (next_at,))
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=StalenessChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_freshness = main._snapshot_freshness

    def freshness_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_freshness(*args, **kwargs)

    monkeypatch.setattr(main, "_snapshot_freshness", freshness_after_reader_closes)
    params = {"client": "  Client  "} if scoped else {}
    endpoint = f"/api/stale-{source}"
    evidence_key = "snapshot" if source == "snapshots" else "care_check"
    response = client.get(endpoint, params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Stale-evidence reads must not block concurrent WAL writers."
    payload = response.json()
    assert payload["client"] == ("Client" if scoped else None)
    assert payload["generated_at"] == "2026-12-05T05:00:00+00:00"
    assert payload["site_count"] == 1
    assert payload["stale_count"] == int(initial_stale)
    assert payload[f"current_{evidence_key}_count"] == int(not initial_stale)
    assert payload[f"{evidence_key}_coverage_percent"] == (0 if initial_stale else 100)
    assert payload[f"missing_{evidence_key}_count"] == payload["invalid_timestamp_count"] == payload["clock_skew_count"] == 0
    if initial_stale:
        row = payload["sites"][0]
        assert row["client"] == "Client"
        assert row["staleness_status"] == "stale"
        assert row[f"latest_{evidence_key}_at"] == stale_at
    else:
        assert payload["sites"] == []
    assert len(readers) == 1, "Registry scope, evidence, and staleness totals must share one reader."
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    # Only the next request sees the committed capture, account change, or removal.
    current = client.get(endpoint, params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'.", "client": "Client"}
        return
    assert current.status_code == 200
    latest = current.json()
    if change == "remove":
        assert latest["site_count"] == latest["stale_count"] == latest[f"current_{evidence_key}_count"] == 0
        assert latest["sites"] == []
        return
    total = 2 if change == "capture" else 1
    missing = int(change == "capture")
    current_count = int(initial_stale)
    assert latest["site_count"] == total
    assert latest["stale_count"] == int(not initial_stale) + missing
    assert latest[f"current_{evidence_key}_count"] == current_count
    assert latest[f"missing_{evidence_key}_count"] == missing
    assert latest[f"{evidence_key}_coverage_percent"] == round(current_count / total * 100)
    if not initial_stale:
        row = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
        assert row["client"] == {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
        assert row["staleness_status"] == "stale"
        assert row[f"latest_{evidence_key}_at"] == stale_at
    if change == "capture":
        gap = next(site for site in latest["sites"] if site["url"] == "https://new-report.example")
        assert gap["staleness_status"] == "missing"
        assert gap[f"latest_{evidence_key}_at"] is None


@pytest.mark.parametrize("initial_failing", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_scorecards_use_one_database_snapshot(summary_app, monkeypatch, initial_failing, scoped, phase, change):
    main, client = summary_app
    store = main.store
    if initial_failing:
        capture(store, failing=True)
    params = {"client": "  Client  "} if scoped else {}
    baseline = client.get("/api/site-scorecards", params=params).json()
    assert baseline["site_count"] == baseline["current_evidence_count"] == 1
    assert baseline["sites"][0]["status"] == ("critical" if initial_failing else "healthy")
    attempts, readers = [], []

    class ScorecardChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    writer.execute("pragma foreign_keys = on")
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, failing=not initial_failing, connection=writer)
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=ScorecardChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_freshness = main._snapshot_freshness

    def freshness_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_freshness(*args, **kwargs)

    monkeypatch.setattr(main, "_snapshot_freshness", freshness_after_reader_closes)
    response = client.get("/api/site-scorecards", params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Scorecard reads must not block concurrent WAL writers."
    assert response.json() == baseline, "Concurrent changes must not invent or hide scorecard risks or gaps."
    assert len(readers) == 1, "Scorecard account scope, paired evidence, and totals must share one reader."
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    # Only a later request sees the new capture, account assignment, or removal.
    current = client.get("/api/site-scorecards", params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'."}
        return
    assert current.status_code == 200
    latest = current.json()
    if change == "remove":
        assert latest["site_count"] == latest["current_evidence_count"] == latest["scorecard_evidence_percent"] == 0
        assert latest["sites"] == []
        return
    total = 2 if change == "capture" else 1
    assert latest["site_count"] == total
    assert latest["current_snapshot_count"] == latest["current_care_check_count"] == latest["current_evidence_count"] == 1
    assert latest["monitoring_gap_count"] == latest["unknown_count"] == total - 1
    assert latest["scorecard_evidence_percent"] == (50 if change == "capture" else 100)
    assert latest["critical_count"] == int(not initial_failing)
    assert latest["healthy_count"] == int(initial_failing)
    assert latest["warning_count"] == 0
    row = next(site for site in latest["sites"] if site["url"] == "https://report-snapshot.example")
    assert row["client"] == {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
    assert row["status"] == ("healthy" if initial_failing else "critical")
    assert row["badges"]["availability"] == row["status"]
    assert row["evidence_status"] == "current"
    if change == "capture":
        gap = next(site for site in latest["sites"] if site["url"] == "https://new-report.example")
        assert gap["status"] == "unknown"
        assert gap["score"] is None
        assert gap["snapshot_freshness"] == gap["care_check_freshness"] == "missing"
        assert gap["evidence_status"] == "incomplete"


@pytest.mark.parametrize("endpoint,scoped", [
    ("/api/site-priorities", False),
    ("/api/site-priorities", True),
    ("/api/client-priorities", False),
])
@pytest.mark.parametrize("initial_failing", [False, True])
@pytest.mark.parametrize("phase", ["before-fleet", "before-care"])
@pytest.mark.parametrize("change", ["capture", "reassign", "unassign", "remove"])
def test_priority_queues_use_one_database_snapshot(summary_app, monkeypatch, endpoint, scoped, initial_failing, phase, change):
    main, client = summary_app
    store = main.store
    if initial_failing:
        capture(store, failing=True)
    params = {"limit": 1, **({"client": "  Client  "} if scoped else {})}
    baseline = client.get(endpoint, params=params).json()
    count_key = "site_count" if endpoint == "/api/site-priorities" else "tracked_site_count"
    rows_key = "sites" if endpoint == "/api/site-priorities" else "clients"
    assert baseline[count_key] == baseline["current_evidence_count"] == 1
    assert len(baseline[rows_key]) == int(initial_failing)
    attempts, readers = [], []

    class PriorityChangingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            trigger = "join snapshots sn on sn.id" if phase == "before-fleet" else "join care_checks c on c.id"
            if trigger in sql and not attempts:
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    writer.row_factory = sqlite3.Row
                    writer.execute("pragma foreign_keys = on")
                    if change == "remove":
                        writer.execute("delete from care_checks")
                        writer.execute("delete from snapshots")
                        writer.execute("delete from sites")
                    else:
                        capture(store, failing=not initial_failing, connection=writer)
                        if change == "capture":
                            store._upsert_site(writer, "New Site", "https://new-report.example", "Client")
                        else:
                            writer.execute("update sites set client=?", ("Other Client" if change == "reassign" else "",))
                attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def connect():
        con = sqlite3.connect(store.path, factory=PriorityChangingConnection, check_same_thread=False)
        con.row_factory = sqlite3.Row

        def authorize(action, *_args):
            assert action not in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE)
            return sqlite3.SQLITE_OK

        con.set_authorizer(authorize)
        readers.append(con)
        return con

    monkeypatch.setattr(store, "_connect", connect)
    original_freshness = main._snapshot_freshness

    def freshness_after_reader_closes(*args, **kwargs):
        for reader in readers:
            with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
                reader.execute("select 1")
        return original_freshness(*args, **kwargs)

    monkeypatch.setattr(main, "_snapshot_freshness", freshness_after_reader_closes)
    response = client.get(endpoint, params=params)
    assert response.status_code == 200
    assert attempts == ["committed"], "Priority reads must not block concurrent WAL writers."
    assert response.json() == baseline, "Concurrent changes must not invent or hide priorities or coverage gaps."
    assert len(readers) == 1, "Priority scope, paired evidence, ranking, and totals must share one reader."
    with pytest.raises(sqlite3.ProgrammingError, match="closed database"):
        readers[0].execute("select 1")

    # The next request must see the complete capture, account change, or removal.
    current = client.get(endpoint, params=params)
    if scoped and change != "capture":
        assert current.status_code == 404
        assert current.json() == {"detail": "No tracked sites found for client 'Client'."}
        return
    assert current.status_code == 200
    latest = current.json()
    if change == "remove":
        assert latest[count_key] == latest["current_evidence_count"] == latest["monitoring_gap_count"] == 0
        assert latest[rows_key] == []
        return
    total = 2 if change == "capture" else 1
    assert latest[count_key] == total
    assert latest["current_snapshot_count"] == latest["current_care_check_count"] == latest["current_evidence_count"] == 1
    assert latest["missing_snapshot_count"] == latest["monitoring_gap_count"] == total - 1
    assert latest["priority_evidence_percent"] == (50 if change == "capture" else 100)
    assert len(latest[rows_key]) == int(not initial_failing)
    if not initial_failing:
        row = latest[rows_key][0]
        assert row["client"] == {"capture": "Client", "reassign": "Other Client", "unassign": "Unassigned"}[change]
        assert row["priority_score"] > 0
        assert row["critical_alert_count"] == 1
    if endpoint == "/api/client-priorities":
        assert latest["tracked_client_count"] == latest["monitored_client_count"] == 1
        assert latest["monitoring_gap_client_count"] == int(change == "capture")
