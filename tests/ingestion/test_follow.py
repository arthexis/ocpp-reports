"""M1 continuous warehouse integration against export/v1 fixtures."""
from tests.support import TEST_ROOT
import copy
import json
from pathlib import Path

import pytest

from ocpp_reports.follow import follow, current_connectors, source_cursor, sync_page


FIXTURES = TEST_ROOT / "fixtures" / "csms_export_v1"


def page(name):
    return json.loads((FIXTURES / name).read_text())


def test_follow_catches_up_and_restarts_without_duplicates(tmp_path):
    database = tmp_path / "warehouse.sqlite"
    active, late = page("active.json"), page("late_stop.json")
    source = active["data"]["source_id"]
    calls = []

    def producer(_directory, *, after, limit):
        calls.append(after)
        if after == 0:
            result = copy.deepcopy(active)
            result["data"]["cursor"]["more"] = True
            return result
        if after == active["data"]["cursor"]["next"]:
            return copy.deepcopy(late)
        empty = copy.deepcopy(late)
        empty["data"]["events"] = []
        empty["data"]["energy"] = []
        empty["data"]["transactions"] = []
        empty["data"]["cursor"] = {"after": after, "next": after, "more": False}
        return empty

    follow(database, tmp_path, once=True, producer=producer)
    cursor = source_cursor(database, source)
    assert cursor == late["data"]["cursor"]["next"]
    follow(database, tmp_path, once=True, producer=producer)
    assert source_cursor(database, source) == cursor
    assert calls.count(0) == 3  # first probe, first import, restart probe


def test_state_updates_even_without_cursor_progress(tmp_path):
    database = tmp_path / "warehouse.sqlite"
    first = page("empty.json")
    first["data"]["cursor"] = {"after": 0, "next": 0, "more": False}
    first["data"]["status"] = {"chargers": [{
        "id": "cp", "connected": True,
        "connectors": [{"id": 1, "status": "Available", "transaction": None}]
    }]}
    first["data"]["exported_at"] = "2026-01-01T00:00:00Z"
    sync_page(database, first)
    second = copy.deepcopy(first)
    second["data"]["status"]["chargers"][0]["connectors"][0]["status"] = "Charging"
    second["data"]["exported_at"] = "2026-01-01T00:00:05Z"
    sync_page(database, second)
    assert current_connectors(database)[0]["status"] == "Charging"
    sync_page(database, first)
    assert current_connectors(database)[0]["status"] == "Charging"


def test_invalid_follow_configuration(tmp_path):
    with pytest.raises(ValueError, match="positive"):
        follow(tmp_path / "db", tmp_path, interval=0, once=True, producer=lambda *_a, **_k: {})


def test_follow_recovers_transient_warehouse_lock_without_duplicate_evidence(tmp_path, monkeypatch):
    import importlib
    import sqlite3
    module = importlib.import_module("ocpp_reports.follow")
    database = tmp_path / "warehouse.sqlite"
    fixture = page("active.json")
    source = fixture["data"]["source_id"]
    # Generate an authentic SQLITE_BUSY using a separate file and connection.
    lockfile = tmp_path / "lock.sqlite"
    with sqlite3.connect(lockfile) as writer:
        writer.execute("CREATE TABLE fixture (id INTEGER)")
        writer.execute("BEGIN EXCLUSIVE")
        def busy_once(*args, **kwargs):
            with sqlite3.connect(lockfile, timeout=0) as contender:
                contender.execute("SELECT * FROM fixture").fetchall()
            return sync_page(*args, **kwargs)
        monkeypatch.setattr(module, "sync_page", busy_once)
        delays = []
        def release(delay):
            delays.append(delay)
            writer.rollback()
        follow(database, tmp_path, once=True, producer=lambda *_a, **_k: fixture, sleep=release)
    assert delays == [0.25]
    assert source_cursor(database, source) == fixture["data"]["cursor"]["next"]
    with sqlite3.connect(database) as db:
        first_count = db.execute("SELECT count(*) FROM events").fetchone()[0]
    follow(database, tmp_path, once=True, producer=lambda *_a, **_k: fixture, sleep=lambda _: None)
    with sqlite3.connect(database) as db:
        assert db.execute("SELECT count(*) FROM events").fetchone()[0] == first_count


def test_contention_retry_is_bounded_and_preserves_other_errors(tmp_path):
    import importlib
    import sqlite3
    module = importlib.import_module("ocpp_reports.follow")
    dbpath = tmp_path / "lock.sqlite"
    with sqlite3.connect(dbpath) as writer:
        writer.execute("CREATE TABLE fixture (id INTEGER)")
        writer.execute("BEGIN EXCLUSIVE")
        delays = []
        def blocked():
            with sqlite3.connect(dbpath, timeout=0) as reader:
                reader.execute("SELECT * FROM fixture").fetchall()
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            module._retry_sqlite_contention(blocked, delays.append)
        assert delays == [0.25, 0.5, 1.0]
        writer.rollback()
    delays = []
    def invalid():
        with sqlite3.connect(dbpath) as db:
            db.execute("SELECT * FROM nonexistent_table")
    with pytest.raises(sqlite3.OperationalError, match="no such table"):
        module._retry_sqlite_contention(invalid, delays.append)
    assert not delays


def _idle_page(at, *, last_seen=None, cursor=0, connected=True, status="Available"):
    result = page("empty.json")
    data = result["data"]
    data["cursor"] = {"after": cursor, "next": cursor, "more": False}
    data["exported_at"] = at
    if last_seen is not None:
        data["status"] = {"chargers": [{
            "id": "cp", "connected": connected, "last_seen": last_seen,
            "connectors": [{"id": 1, "status": status, "transaction": None,
                            "status_received_at": "2026-01-01T00:00:00Z"}],
        }]}
    return result


@pytest.mark.parametrize("has_charger", [False, True])
def test_every_five_seconds_without_new_evidence_is_read_only(tmp_path, monkeypatch, has_charger):
    import sqlite3
    from ocpp_reports.changefeed import changes_page
    database = tmp_path / "warehouse.sqlite"
    at = "2026-01-01T00:00:00Z"
    last_seen = at if has_charger else None
    first = _idle_page(at, last_seen=last_seen)
    sync_page(database, first)
    source = first["data"]["source_id"]
    before = database.read_bytes(), database.stat().st_mtime_ns
    sequence = changes_page(database, source)["next"]
    actual_connect = sqlite3.connect
    connections = []

    def observe_connect(path, *args, **kwargs):
        # Assert that the actual poll cannot start a database write transaction,
        # not merely that UPSERTs ended up leaving an equal row count.
        assert kwargs.get("uri") and str(path).endswith("?mode=ro")
        connections.append(path)
        return actual_connect(path, *args, **kwargs)

    monkeypatch.setattr(sqlite3, "connect", observe_connect)
    for seconds in range(5, 60, 5):
        sync_page(database, _idle_page(f"2026-01-01T00:00:{seconds:02d}Z", last_seen=last_seen))
    assert len(connections) == 11
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before
    assert not database.with_name(database.name + "-journal").exists()
    monkeypatch.setattr(sqlite3, "connect", actual_connect)
    assert changes_page(database, source, after=sequence)["changes"] == []


def test_real_heartbeat_replicates_original_activity_and_idle_does_not(tmp_path):
    from datetime import datetime, timedelta, timezone
    from ocpp_reports.changefeed import changes_page
    from ocpp_reports.replication.collector import Batch, accept_batch
    from ocpp_reports.warehouse.queries import snapshot
    from ocpp_reports.web import project_dashboard_connectors
    database = tmp_path / "satellite.sqlite"
    collector = tmp_path / "collector.sqlite"
    t0 = "2026-01-01T00:00:00Z"
    first = _idle_page(t0, last_seen=t0)
    sync_page(database, first)
    source = first["data"]["source_id"]
    first_batch = changes_page(database, source)
    accept_batch(collector, Batch.model_validate(first_batch))
    t1 = "2026-01-01T00:01:00Z"
    heartbeat = _idle_page("2026-01-01T00:01:05Z", last_seen=t1)
    heartbeat["data"]["cursor"]["next"] = 1
    heartbeat["data"]["events"] = [{
        "id": 1, "at": t1, "charger_id": "cp", "kind": "Heartbeat",
        "action": "Heartbeat", "direction": "in"}]
    sync_page(database, heartbeat)
    batch = changes_page(database, source, after=first_batch["next"])
    assert {c["kind"] for c in batch["changes"]} == {"event", "connector"}
    assert [c["payload"]["last_activity_at"] for c in batch["changes"] if c["kind"] == "connector"] == [t1]
    accept_batch(collector, Batch.model_validate(batch))
    for path in (database, collector):
        data = snapshot(path)
        row = data["connectors"][0]
        assert row["last_activity_at"] == t1
        assert row["status_observed_at"] == t0
        # Isolate the independent source-clock check at the freshness boundary.
        instant = datetime.fromisoformat(t1.replace("Z", "+00:00"))
        fresh = project_dashboard_connectors(data, now=instant + timedelta(seconds=180),
                                             source_freshness={source: "fresh"})
        assert fresh["connectors"][0]["activity_freshness"] == "fresh"
        stale = project_dashboard_connectors(data, now=instant + timedelta(seconds=181),
                                             source_freshness={source: "fresh"})
        assert stale["connectors"][0]["activity_freshness"] == "old"
        assert stale["connectors"][0]["stale"]
    before = database.read_bytes(), database.stat().st_mtime_ns
    sync_page(database, _idle_page("2026-01-01T00:01:10Z", last_seen=t1, cursor=1))
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before
    assert changes_page(database, source, after=batch["next"])["changes"] == []
    disconnect = _idle_page("2026-01-01T00:01:15Z", last_seen=t1, cursor=1, connected=False)
    sync_page(database, disconnect)
    changes = changes_page(database, source, after=batch["next"])["changes"]
    assert len(changes) == 1
    assert changes[0]["payload"]["connected"] == 0
    assert changes[0]["payload"]["last_activity_at"] == t1


def test_unchanged_cursor_rating_change_is_not_suppressed(tmp_path):
    database = tmp_path / "warehouse.sqlite"
    at = "2026-01-01T00:00:00Z"
    first = _idle_page(at, last_seen=at)
    sync_page(database, first)
    rated = _idle_page("2026-01-01T00:00:05Z", last_seen=at)
    rated["data"]["status"]["chargers"][0]["connectors"][0].update(
        rated_power_w=60000, rating_scope="charger")
    sync_page(database, rated)
    from ocpp_reports.warehouse.queries import snapshot
    assert snapshot(database)["connectors"][0]["rated_power_w"] == 60000
    before = database.read_bytes(), database.stat().st_mtime_ns
    rated["data"]["exported_at"] = "2026-01-01T00:00:10Z"
    sync_page(database, rated)
    assert (database.read_bytes(), database.stat().st_mtime_ns) == before
