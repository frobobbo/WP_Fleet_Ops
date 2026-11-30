"""Latest inventories must scale with sites, not accumulated observation history."""
from contextlib import closing
from dataclasses import replace

import pytest

from wp_fleet_ops.checks import evaluate_site
from wp_fleet_ops.fleet import FleetSite, calculate_health_score, generate_alerts
from wp_fleet_ops.storage import FleetOpsStore


@pytest.fixture
def populated_store(tmp_path):
    store = FleetOpsStore(tmp_path / "latest.sqlite3")
    expected = {"latest_care_checks": {}, "latest_dashboard": {}}
    # Include registry-only and single-source sites, as well as identical names.
    for label, sources in (
        ("z", ("care", "snapshot")),
        ("a", ("care", "snapshot")),
        ("care-only", ("care",)),
        ("snapshot-only", ("snapshot",)),
        ("registry-only", ()),
    ):
        name, url = "Same name", f"https://{label}.example"
        site_id = store.upsert_site(name, url, "Client" if label != "a" else "")
        for value in (100, 3000):
            # The most recently inserted record remains latest even if its
            # observation time is older. Freshness classification happens later.
            timestamp = "2026-01-01 00:00:00" if value == 100 else "2000-01-01 00:00:00"
            if "care" in sources:
                check = evaluate_site(
                    name, url, 200, value, 90, "unknown", 0, 12,
                    {"strict-transport-security": "max-age=31536000"},
                )
                check = replace(check, checked_at=timestamp)
                row_id = store.save_care_check(site_id, check)
                expected["latest_care_checks"][url] = row_id
            if "snapshot" in sources:
                site = FleetSite(name, url, True, 90, 0, 12, value, 3)
                row_id = store.save_snapshot(
                    site_id, site, calculate_health_score(site), generate_alerts(site),
                )
                with closing(store._connect()) as con, con:
                    con.execute("update snapshots set captured_at=? where id=?", (timestamp, row_id))
                expected["latest_dashboard"][url] = row_id
    return store, expected


@pytest.mark.parametrize("method", ["latest_care_checks", "latest_dashboard"])
def test_latest_inventory_preserves_identity_payload_and_insert_order(populated_store, method):
    store, expected = populated_store
    before = store.health_counts()
    rows = getattr(store, method)()
    assert {row["url"]: row["id"] for row in rows} == expected[method]
    # All saved scores match, so both methods retain the existing name/URL ties.
    assert [row["url"] for row in rows] == sorted(expected[method])
    assert all(row["name"] == "Same name" for row in rows)
    assert [row["client"] for row in rows if row["url"] == "https://a.example"] == [""]
    for row in rows:
        if method == "latest_care_checks":
            assert row["latency_ms"] == 3000
            assert row["checked_at"] == "2000-01-01 00:00:00"
            assert isinstance(row["actions"], list)
            assert row["security_headers"] == {"strict-transport-security": "max-age=31536000"}
        else:
            assert row["response_ms"] == 3000
            assert row["captured_at"] == "2000-01-01 00:00:00"
            assert isinstance(row["alerts"], list)
    assert store.health_counts() == before


@pytest.mark.parametrize("method,index", [
    ("latest_care_checks", "idx_care_checks_site_id_id"),
    ("latest_dashboard", "idx_snapshots_site_id_id"),
])
def test_latest_inventory_uses_bounded_per_site_index_lookup(populated_store, monkeypatch, method, index):
    store, _ = populated_store
    connect = store._connect
    statements = []

    def traced_connection():
        con = connect()
        con.set_trace_callback(statements.append)
        return con

    monkeypatch.setattr(store, "_connect", traced_connection)
    getattr(store, method)()
    selects = [sql for sql in statements if sql.lstrip().lower().startswith("select")]
    assert len(selects) == 1
    with closing(connect()) as con:
        plan = [row[3].upper() for row in con.execute("explain query plan " + selects[0])]
    assert any(f"USING COVERING INDEX {index.upper()} (SITE_ID=?)" in step for step in plan), plan
    # A scan of the small registry is fine; scanning either full history is not.
    assert all(not step.startswith("SCAN ") or step.split()[1] == "S" for step in plan), plan
