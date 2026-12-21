import csv
from datetime import datetime, timezone
import io
import json
import sqlite3

from fastapi.testclient import TestClient
import pytest
from typer.testing import CliRunner

from ocpp_reports import charger_lineage as lineage
from ocpp_reports.cli import app
from ocpp_reports.dashboard_charger_scope import current_scope
from ocpp_reports.warehouse.collector_schema import ensure_collector_schema
from ocpp_reports.warehouse.charger_energy import charger_energy_30_days
from ocpp_reports.web import create_app


@pytest.fixture
def warehouse(tmp_path):
    path = tmp_path / "reports.sqlite"
    with sqlite3.connect(path) as db:
        ensure_collector_schema(db)

        def insert(source, record_kind, key, **fields):
            payload = json.dumps({"charger_id": "cp", **fields})
            db.execute("INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                       (source, record_kind, str(key), 1, payload))

        for source in ("old", "new"):
            for n in range(3):
                insert(source, "connector", n, connector_id=n, connected=1,
                       status="Available" if source == "new" else "Faulted",
                       energy_wh=5000 if source == "new" else 3000)
            insert(source, "event", 1, id=1, action="BootNotification", kind="ocpp",
                   at="2026-11-01T00:00:00Z" if source == "old" else "2026-11-03T00:00:00Z")
        insert("old", "connector", "other", charger_id="other", connector_id=1, status="Available")

        def tx(source, number, day, start, end, connector=1):
            insert(source, "transaction", number, id=number, connector_id=connector,
                   started_at=f"2026-11-{day:02}T12:00:00Z", rfid="demo",
                   stopped_at=f"2026-11-{day:02}T12:10:00Z" if end is not None else None,
                   state="stopped" if end is not None else "open", active=end is None,
                   meter_start_wh=start, meter_stop_wh=end,
                   energy_wh=end-start if end is not None else None)
        tx("old", 1, 1, 100, 200)
        tx("new", 1, 2, 200, 300)
        tx("old", 5, 2, 200, 300)  # identical signed boundaries across sources
        tx("old", 6, 3, 300, 300, 2)
        tx("new", 8, 4, 300, None, 2)
    return path


def link(path, **options):
    return lineage.manage(path, "cp", "new", ["old"], apply=True, **options)


def test_preview_replay_conflict_and_removal(warehouse):
    before = warehouse.read_bytes()
    args = ["lineage", "--database", str(warehouse)]
    runner = CliRunner()
    proposal = args + ["--current", "new", "--historical", "old", "--charger", "cp"]
    preview = runner.invoke(app, proposal)
    assert preview.exit_code == 0, preview.output
    assert json.loads(preview.stdout)["sessions"] == 4
    assert not lineage._path(warehouse).exists()
    assert runner.invoke(app, proposal + ["--apply"]).exit_code == 0
    assert link(warehouse)["duplicate_sessions"] == 1
    assert json.loads(runner.invoke(app, args).stdout)["links"] == link(warehouse)["after"]
    for current, previous in [("old", ["new"]), ("new", ["new"]), ("other", ["old"])]:
        with pytest.raises(ValueError):
            lineage.manage(warehouse, "cp", current, previous, apply=True)
    with pytest.raises(ValueError):
        lineage.manage(warehouse, "unknown", "new", ["old"], apply=True)
    assert link(warehouse, remove=True)["after"] == []
    assert warehouse.read_bytes() == before


def test_views_counts_events_and_history(warehouse):
    client = TestClient(create_app(warehouse))
    api = "/api/v1/connectors?charger_id=cp"
    assert len(client.get(api).json()["items"]) == 6
    link(warehouse)
    for mode, numbers in (("station", [0]), ("individual", [1, 2]), ("combined", [0, 1, 2])):
        rows = client.get(api + "&connector_view=" + mode).json()["items"]
        assert [r["connector_id"] for r in rows] == numbers
        assert all(r["source_id"] == "new" and not r["connection_fresh"] for r in rows)
        html = client.get(f"/?charger_id=cp&connector_view={mode}").text
        assert html.count('<td data-label="Cargador"') == len(numbers)
        assert '/chargers/old/cp?' not in html
        assert 'data-label="Cargas">4<' in html if 0 in numbers else html.count('data-label="Cargas">2<') == 2
    assert rows[0]["aggregate_energy_wh"] == 10000
    assert len(client.get("/api/snapshot?charger_id=cp").json()["connectors"]) == 6
    assert len(client.get("/api/v1/stations").json()["items"]) == 2
    assert client.get("/api/v1/transactions").json()["total"] == 4
    assert client.get("/api/v1/transactions?source_id=old").json()["total"] == 3
    detail = client.get("/chargers/new/cp")
    assert detail.status_code == 200
    assert '/transactions/old/cp/1?' in detail.text and '/transactions/new/cp/1?' in detail.text
    assert '/transactions/old/cp/5?' not in detail.text
    assert 'data-source="old"' in detail.text and 'data-source="new"' in detail.text
    assert 'details.dataset.source' in detail.text
    connector = client.get("/connectors/new/cp/2").text
    assert '/transactions/old/cp/6?' in connector and '/transactions/new/cp/8?' in connector
    assert '/transactions/old/cp/1?' not in connector
    assert len(list(csv.reader(io.StringIO(client.get("/chargers/new/cp/report.csv").text)))) == 5
    assert len(list(csv.reader(io.StringIO(client.get("/chargers/old/cp/report.csv").text)))) == 4
    card = client.get("/rfid?rfid=demo")
    assert card.status_code == 200 and "/transactions/old/cp/5?" not in card.text
    summary = lineage.history(warehouse, lineage.visible_links(warehouse, None, None))
    energy = charger_energy_30_days(warehouse, source_id="new", charger_id="cp",
                                    now=datetime(2026, 11, 5, tzinfo=timezone.utc), linked=summary)
    assert energy["total_kwh"] == 0.2 and energy["sessions_count"] == 3
    link(warehouse, remove=True)
    assert len(client.get(api).json()["items"]) == 6


@pytest.mark.parametrize("source,other,total", [("old", "new", 3), ("new", "old", 2)])
@pytest.mark.parametrize("by_account", [True, False])
def test_scoped_history(warehouse, source, other, total, by_account):
    link(warehouse)
    token = current_scope.set(frozenset({(source, "cp")}) if by_account else None)
    try:
        client = TestClient(create_app(warehouse, allowed_source_ids=None if by_account else (source,)))
        assert client.get("/api/v1/transactions").json()["total"] == total
        rows = client.get("/api/v1/connectors?charger_id=cp").json()["items"]
        assert len(rows) == 3 and all(r["source_id"] == source for r in rows)
        detail = client.get(f"/chargers/{source}/cp").text
        assert f"/transactions/{other}/cp/" not in detail
        assert f'data-source="{other}"' not in detail
        assert len(client.get(f"/chargers/{source}/cp/report.csv").text.splitlines()) == total + 1
    finally:
        current_scope.reset(token)


def test_paging_is_applied_after_linking(warehouse):
    with sqlite3.connect(warehouse) as db:
        for tx in range(10, 35):
            payload = dict(charger_id="cp", id=tx, connector_id=1, started_at="2026-09-01T01:00:00Z",
                           state="incomplete", energy_wh=None, active=False)
            db.execute("INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                       ("old", "transaction", str(tx), tx, json.dumps(payload)))
    link(warehouse)
    client = TestClient(create_app(warehouse))
    api = "/api/v1/transactions?charger_id=cp&page="
    first, second = [client.get(api + str(p)).json() for p in (1, 2)]
    assert first["total"] == second["total"] == 29
    assert len(first["items"]) == 20 and len(second["items"]) == 9
    assert len({(row["source_id"], row["id"]) for row in first["items"] + second["items"]}) == 29
    detail = client.get("/chargers/new/cp?tx_page=2")
    assert "/transactions/old/cp/10?" in detail.text
    assert "/transactions/new/cp/1?" not in detail.text
