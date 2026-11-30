"""Trend history should read only the two newest snapshots for each site."""
from contextlib import closing

import pytest

from wp_fleet_ops.fleet import FleetSite, calculate_health_score, generate_alerts
from wp_fleet_ops.storage import FleetOpsStore


@pytest.fixture
def trend_store(tmp_path):
    store = FleetOpsStore(tmp_path / "trends.sqlite3")
    expected = []
    for label, account in (("a", "Client"), ("z", "Client"), ("unassigned", ""), ("other", "Other")):
        name, url = "Same name", f"https://{label}.example"
        site_id = store.upsert_site(name, url, account)
        ids = []
        for response_ms in (100, 200, 300, 400, 500):
            site = FleetSite(name, url, True, 90, 0, 12, response_ms, 3)
            row_id = store.save_snapshot(site_id, site, calculate_health_score(site), generate_alerts(site))
            ids.append(row_id)
        # Insertion order, not observation time, determines the latest pair.
        with closing(store._connect()) as con, con:
            con.execute("update snapshots set captured_at='2000-01-01 00:00:00' where id=?", (ids[-1],))
        expected.extend((row_id, url, account) for row_id in ids[-2:])
    site = FleetSite("Single", "https://single.example", True, 90, 0, 12, 600, 3)
    site_id = store.upsert_site(site.name, site.url, "Client")
    row_id = store.save_snapshot(site_id, site, calculate_health_score(site), generate_alerts(site))
    expected.append((row_id, site.url, "Client"))
    store.upsert_site("No observations", "https://registry.example", "Client")
    return store, sorted(expected, reverse=True)


@pytest.mark.parametrize("account", [None, "Client", "Unassigned", "Other", "Missing"])
@pytest.mark.parametrize("limit", [0, 1, 3, 100])
def test_trend_query_preserves_per_site_pair_account_scope_and_global_limit(trend_store, account, limit):
    store, expected = trend_store
    before = store.health_counts()
    filtered = [row for row in expected if account is None or (row[2] or "Unassigned") == account]
    rows = store.recent_trend_snapshots(limit=limit, client=account)
    assert [(row["id"], row["url"], row["client"]) for row in rows] == filtered[:limit]
    assert all(isinstance(row["alerts"], list) and "site_snapshot_rank" not in row for row in rows)
    assert all(row["response_ms"] in {400, 500, 600} for row in rows)
    assert all(row["captured_at"] == "2000-01-01 00:00:00" for row in rows if row["response_ms"] == 500)
    assert store.health_counts() == before


@pytest.mark.parametrize("account", [None, "Client", "Unassigned"])
def test_trend_query_seeks_bounded_pairs_without_scanning_history(trend_store, monkeypatch, account):
    store, _ = trend_store
    connect = store._connect
    statements = []

    def traced_connection():
        con = connect()
        con.set_trace_callback(statements.append)
        return con

    monkeypatch.setattr(store, "_connect", traced_connection)
    store.recent_trend_snapshots(client=account)
    selects = [sql for sql in statements if sql.lstrip().lower().startswith(("select", "with"))]
    assert len(selects) == 1
    with closing(connect()) as con:
        plan = [row[3].upper() for row in con.execute("explain query plan " + selects[0])]
    assert any("USING COVERING INDEX IDX_SNAPSHOTS_SITE_ID_ID (SITE_ID=?)" in step for step in plan), plan
    assert all(not step.startswith("SCAN ") or step.split()[1] == "S" for step in plan), plan
