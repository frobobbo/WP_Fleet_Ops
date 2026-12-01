"""Readiness counters must describe one writable database snapshot."""
from contextlib import closing
import sqlite3

from wp_fleet_ops.checks import evaluate_site
from wp_fleet_ops.fleet import FleetSite, calculate_health_score, generate_alerts
from wp_fleet_ops.storage import FleetOpsStore


def observation(name, url):
    site = FleetSite(name, url, True, 90, 0, 12, 200, 3)
    check = evaluate_site(name, url, 200, 200, 90, "unknown", 0, 12)
    return site, check


def test_readiness_counts_are_inside_the_rolled_back_write_transaction(tmp_path, monkeypatch):
    store = FleetOpsStore(tmp_path / "readiness.sqlite3")
    site, check = observation("Existing", "https://existing.example")
    store.save_observation(site.name, site.url, "Client", site, 100, [], check)
    connect = store._connect
    states = []
    statements = []

    def traced_connection():
        con = connect()

        def trace(sql):
            statements.append(sql.lower())
            if sql.lower().startswith("select count(*)"):
                states.append(con.in_transaction)

        con.set_trace_callback(trace)
        return con

    monkeypatch.setattr(store, "_connect", traced_connection)
    assert store.health_counts() == {"sites": 1, "care_checks": 1, "fleet_snapshots": 1}
    assert states == [True, True, True], "Counters must share the readiness write transaction."
    assert statements.index("begin immediate") < statements.index("select count(*) from sites")
    assert statements[-1] == "rollback"
    assert "commit" not in statements


def test_concurrent_capture_cannot_split_readiness_counters(tmp_path, monkeypatch):
    store = FleetOpsStore(tmp_path / "concurrent.sqlite3")
    site, check = observation("Existing", "https://existing.example")
    store.save_observation(site.name, site.url, "Client", site, 100, [], check)
    before = store.health_counts()
    new_site, new_check = observation("New", "https://new.example")
    attempts = []

    class InterleavingConnection(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            if sql == "select count(*) from care_checks":
                # The site count has already been fetched. Try an atomic capture
                # now, without timing or threads: it must not enter between counts.
                with closing(sqlite3.connect(store.path, timeout=0)) as writer, writer:
                    try:
                        writer.execute("begin immediate")
                    except sqlite3.OperationalError as exc:
                        assert exc.sqlite_errorcode == sqlite3.SQLITE_BUSY
                        attempts.append("blocked")
                    else:
                        site_id = store._upsert_site(writer, new_site.name, new_site.url, "Client")
                        store._insert_care_check(writer, site_id, new_check)
                        store._insert_snapshot(
                            writer, site_id, new_site,
                            calculate_health_score(new_site), generate_alerts(new_site),
                        )
                        attempts.append("committed")
            return super().execute(sql, *args, **kwargs)

    def interleaving_connection():
        con = sqlite3.connect(store.path, factory=InterleavingConnection)
        con.row_factory = sqlite3.Row
        con.execute("pragma foreign_keys = on")
        return con

    with monkeypatch.context() as patch:
        patch.setattr(store, "_connect", interleaving_connection)
        assert store.health_counts() == before
    assert attempts == ["blocked"]
    assert store.health_counts() == before
    # The rolled-back readiness transaction must not retain the writer lock.
    store.save_observation(new_site.name, new_site.url, "Client", new_site, 100, [], new_check)
    assert store.health_counts() == {"sites": 2, "care_checks": 2, "fleet_snapshots": 2}
