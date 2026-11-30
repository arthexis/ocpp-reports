"""SQL-backed dashboard pagination preserves source scope, filters and full history."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone

from fastapi.testclient import TestClient

from ocpp_reports.web import create_app
from ocpp_reports.warehouse.queries import snapshot
from ocpp_reports.warehouse.schema import _schema
from ocpp_reports.warehouse.collector_schema import ensure_collector_schema


def _record(n, *, cp="cp-local", energy=1000, state="closed", start="2026-10-30T12:00:00Z",
            stop="2026-10-30T13:00:00Z"):
    return {"id": n, "charger_id": cp, "state": state, "active": False,
            "started_at": start, "stopped_at": stop, "energy_wh": energy}


def _seed(dbpath, *, local=61, remote=42):
    with sqlite3.connect(dbpath) as db:
        _schema(db)
        ensure_collector_schema(db)
        db.execute("INSERT INTO sources(source_id,cursor) VALUES (?,?)", ("local", 0))
        db.execute("INSERT INTO collector_cursors(source_id,sequence) VALUES (?,?)", ("remote", 1))
        db.execute("INSERT INTO collector_charger_locations VALUES (?,?,?)",
                   ("remote", "cp-remote", "West Calzada"))
        db.execute("INSERT INTO collector_charger_locations VALUES (?,?,?)",
                   ("local", "cp-local", "East"))
        for n in range(1, local + 1):
            payload = json.dumps(_record(n, energy=0 if n % 10 == 0 else 1000),
                                 sort_keys=True)
            db.execute("INSERT INTO current_transactions VALUES (?,?,?,?,?,?,?,?)",
                       ("local", "cp-local", n, 0, 0, "hash", payload, "2026-10-30T13:00:00Z"))
        for n in range(1, remote + 1):
            payload = json.dumps(_record(n, cp="cp-remote", energy=0 if n % 10 == 0 else 1000))
            db.execute("INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                       ("remote", "transaction", f"cp-remote:{n}", n, payload))


def _page(dbpath, **kw):
    return snapshot(dbpath, allowed_source_ids=("local", "remote"),
                    transaction_pagination={
                        "term": "", "status": "", "location": "", "date_from": "",
                        "date_to": "", "zone": "UTC", "view": "all", "page": 1,
                        **kw,
                    })


def test_all_history_is_counted_and_only_page_records_loaded(tmp_path):
    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=521, remote=42)
    first = _page(dbpath)
    assert first["transaction_pagination"]["counts"] == {
        "all": 563, "success": 507, "failed": 56, "active": 0
    }
    assert len(first["transactions"]) == 20
    assert first["transaction_pagination"]["pages"] == 29
    last = _page(dbpath, page=29)
    assert len(last["transactions"]) == 3
    assert last["transaction_pagination"]["total"] == 563
    assert _page(dbpath, page=50000)["transaction_pagination"]["page"] == 29
    # Existing public API still returns the regular bounded snapshot.
    assert len(snapshot(dbpath, limit=10)["transactions"]) == 10


def test_filter_and_count_before_offset_and_source_isolation(tmp_path):
    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=25, remote=42)
    remote = _page(dbpath, location="west", view="failed")
    assert remote["transaction_pagination"]["counts"] == {
        "all": 42, "success": 38, "failed": 4, "active": 0
    }
    assert [r["id"] for r in remote["transactions"]] == [40, 30, 20, 10]
    matching = _page(dbpath, term="EAST", view="success", page=2)
    assert matching["transaction_pagination"]["counts"]["all"] == 25
    assert matching["transaction_pagination"]["counts"]["success"] == 23
    assert len(matching["transactions"]) == 3
    east = snapshot(dbpath, allowed_source_ids=("local",),
                       transaction_pagination={
                           "term": "", "status": "", "location": "",
                           "date_from": "", "date_to": "", "zone": "UTC",
                           "view": "all", "page": 1,
                       })
    assert east["transaction_pagination"]["total"] == 25
    assert all(r["source_id"] == "local" for r in east["transactions"])
    client = TestClient(create_app(dbpath, allowed_source_ids=("remote",), timezones=("UTC",)))
    assert client.get("/?source_id=local").status_code == 403
    response = client.get("/?tx_view=all&tx_page=2")
    assert response.status_code == 200
    assert "Mostrando 11–20 de 42" in response.text
    assert response.text.count('aria-label="Ver detalles de transacción ') == 10
    assert "East" not in response.text
    third = client.get("/?tx_view=all&tx_page=3")
    assert "Mostrando 21–30 de 42" in third.text
    final = client.get("/?tx_view=all&tx_page=5")
    assert "Mostrando 41–42 de 42" in final.text
    assert final.text.count('aria-label="Ver detalles de transacción ') == 2
    assert 'aria-current="page">5</span>' in final.text


def test_date_intersection_and_unknown_energy_semantics(tmp_path):
    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=2, remote=0)
    with sqlite3.connect(dbpath) as db:
        db.execute("UPDATE current_transactions SET payload=? WHERE transaction_id=1",
                   (json.dumps(_record(1, start="2026-10-29T23:00:00-06:00",
                                       stop="2026-10-30T03:00:00-06:00", energy=None)),))
        db.execute("UPDATE current_transactions SET payload=? WHERE transaction_id=2",
                   (json.dumps(_record(2, start="2026-10-31T12:00:00Z",
                                       stop="2026-10-31T13:00:00Z", energy=0)),))
    result = _page(dbpath, zone="America/Monterrey",
                   date_from="2026-10-30", date_to="2026-10-30")
    assert result["transaction_pagination"]["counts"] == {
        "all": 1, "success": 0, "failed": 0, "active": 0
    }
    assert result["transactions"][0]["id"] == 1
    failed = _page(dbpath, zone="America/Monterrey",
                   date_from="2026-10-31", date_to="2026-10-31", view="failed")
    assert failed["transaction_pagination"]["total"] == 1
    assert failed["transactions"][0]["id"] == 2


def test_local_projection_wins_against_duplicate_collector_latest(tmp_path):
    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=1, remote=0)
    with sqlite3.connect(dbpath) as db:
        db.execute("INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                   ("local", "transaction", "cp-local:1", 2,
                    json.dumps(_record(1, energy=0))))
    result = _page(dbpath)
    assert result["transaction_pagination"]["total"] == 1
    assert result["transactions"][0]["energy_wh"] == 1000


def test_dashboard_10_rows_does_not_change_20_row_device_detail(tmp_path):
    db = tmp_path / "warehouse.sqlite"
    _seed(db, local=27, remote=0)
    client = TestClient(create_app(db, allowed_source_ids=("local",), timezones=("UTC",)))
    home = client.get("/?tx_view=all")
    assert home.status_code == 200
    assert "Mostrando 1–10 de 27" in home.text
    assert home.text.count('aria-label="Ver detalles de transacción ') == 10
    device = client.get("/chargers/local/cp-local")
    assert device.status_code == 200
    assert "1–20 de 27" in device.text
    assert device.text.count('href="/transactions/local/cp-local/') == 20
    assert client.get("/chargers/local/cp-local?tx_page=2").status_code == 200


def test_rfid_summary_and_history_are_scoped_and_not_page_limited(tmp_path):
    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=25, remote=3)
    with sqlite3.connect(dbpath) as db:
        db.execute("UPDATE current_transactions SET payload=json_set(payload, '$.rfid', 'A/B+&')")
        db.execute("UPDATE collector_latest SET payload=json_set(payload, '$.rfid', 'A/B+&')")
    result = _page(dbpath, card_summary=True, page_size=10)
    assert result["transaction_pagination"]["cards"] == [
        {"rfid": "A/B+&", "charges": 26, "energy_kwh": 26.0,
         "last_access_at": "2026-10-30T12:00:00.000Z", "last_location": "East"}
    ]
    client = TestClient(create_app(dbpath, allowed_source_ids=("local",)))
    dashboard = client.get("/?tx_view=all")
    assert dashboard.status_code == 200
    assert "<th>ID</th><th>RFID</th>" in dashboard.text
    assert "Tarjetas RFID" in dashboard.text
    history = client.get("/rfid", params={"rfid": "A/B+&"})
    assert history.status_code == 200
    assert "25 sesiones" in history.text
    assert history.text.count("<circle ") == 25
    assert "<polyline " in history.text
    assert "23.00 kWh acumulados" in history.text
    assert "Último acceso" in dashboard.text
    assert "<th>Ubicación</th><th>Cargador</th>" in history.text
    assert "<th>Fin</th><th>Duración</th>" in history.text
    assert "<td>1:00:00</td>" in history.text
    assert '<td>East</td><td><a href="/chargers/local/cp-local?tz=' in history.text
    assert "West Calzada" not in history.text
    assert "cp-remote" not in history.text
    assert client.get("/rfid", params={"rfid": "unknown"}).status_code == 404


def test_rfid_last_access_uses_session_start_and_cumulative_energy(tmp_path):
    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=4, remote=1)
    with sqlite3.connect(dbpath) as db:
        for n, start, stop, energy in [
            (1, "2026-10-30T10:00:00Z", "2026-10-30T11:00:00Z", 1500),
            (2, "2026-10-30T11:00:00Z", "2026-10-30T12:00:00Z", 2500),
            (3, "2026-10-30T13:00:00Z", "2026-10-30T14:00:00Z", 0),
            (4, "2026-10-30T09:30:00-06:00", None, None),
        ]:
            payload = _record(n, start=start, stop=stop, energy=energy)
            payload["rfid"] = "card"
            if n == 4:
                payload.update(state="open", active=True)
            db.execute("UPDATE current_transactions SET payload=? WHERE transaction_id=?",
                       (json.dumps(payload), n))
        db.execute("UPDATE collector_latest SET payload=json_set(payload, '$.rfid', 'card', '$.started_at', '2026-11-01T00:00:00Z')")
    result = snapshot(dbpath, allowed_source_ids=("local",), transaction_pagination={
        "term": "", "status": "", "location": "", "date_from": "", "date_to": "",
        "zone": "UTC", "view": "success", "page": 1, "card_summary": True,
    })
    assert result["transaction_pagination"]["cards"] == [
        {"rfid": "card", "charges": 2, "energy_kwh": 4.0,
         "last_access_at": "2026-10-30T15:30:00.000Z", "last_location": "East"}
    ]
    history = TestClient(create_app(dbpath, allowed_source_ids=("local",))).get("/rfid", params={"rfid": "card"})
    assert history.status_code == 200
    assert history.text.count("<circle ") == 3
    assert "1.50 kWh acumulados" in history.text
    assert "2.50 kWh de sesión · 4.00 kWh acumulados" in history.text
    assert "0.00 kWh de sesión · 4.00 kWh acumulados" in history.text
    assert "<polyline " in history.text


def test_rfid_history_missing_location_does_not_display_satellite(tmp_path):
    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=1, remote=0)
    with sqlite3.connect(dbpath) as db:
        db.execute("UPDATE current_transactions SET payload=json_set(payload, '$.rfid', 'card')")
        db.execute("DELETE FROM collector_charger_locations WHERE source_id='local'")
    history = TestClient(create_app(dbpath, allowed_source_ids=("local",))).get("/rfid", params={"rfid": "card"})
    assert history.status_code == 200
    assert '<td>—</td><td><a href="/chargers/local/cp-local?tz=' in history.text


def test_rfid_pages_escape_authorization_tag(tmp_path):
    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=1, remote=0)
    tag = '<TEST&RFID>'
    with sqlite3.connect(dbpath) as db:
        db.execute("UPDATE current_transactions SET payload=json_set(payload, '$.rfid', ?)", (tag,))
    client = TestClient(create_app(dbpath, allowed_source_ids=("local",)))
    for response in (client.get("/?tx_view=all"), client.get("/rfid", params={"rfid": tag})):
        assert response.status_code == 200
        assert tag not in response.text
        assert "&lt;TEST&amp;RFID&gt;" in response.text


def test_otros_is_separate_from_literal_card_and_last_location_is_scoped(tmp_path):
    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=4, remote=1)
    with sqlite3.connect(dbpath) as db:
        for n, tag in [(1, None), (2, "  "), (3, "Otros"), (4, "\t")]:
            db.execute("UPDATE current_transactions SET payload=json_set(payload,'$.rfid',?) WHERE transaction_id=?", (tag,n))
    client = TestClient(create_app(dbpath, allowed_source_ids=("local",)))
    dashboard = client.get("/?tx_view=all")
    assert dashboard.status_code == 200
    assert "<th>Último acceso</th><th>Ubicación</th>" in dashboard.text
    assert "otros=true" in dashboard.text
    other = client.get("/rfid", params={"otros": "true"})
    assert other.status_code == 200
    assert "<h1>Otros</h1>" in other.text
    assert "3 sesiones" in other.text
    assert "cp-remote" not in other.text
    assert '<td>East</td><td><a href="/chargers/local/cp-local?tz=' in other.text
    literal = client.get("/rfid", params={"rfid": "Otros"})
    assert literal.status_code == 200 and "1 sesiones" in literal.text
    assert client.get("/rfid", params={"otros": "true", "rfid": "Otros"}).status_code == 422
    assert client.get("/rfid").status_code == 422


def test_rfid_history_period_filters_chart_table_and_scope(tmp_path):
    from datetime import datetime, timedelta, timezone

    dbpath = tmp_path / "warehouse.sqlite"
    _seed(dbpath, local=25, remote=1)
    today = datetime.now(timezone.utc).replace(hour=12, minute=0, second=0, microsecond=0)
    with sqlite3.connect(dbpath) as db:
        for n in range(1, 26):
            age = 1 if n <= 21 else {22: 10, 23: 50, 24: 180, 25: 400}[n]
            start = today - timedelta(days=age)
            stop = start + timedelta(hours=1)
            payload = _record(n, start=start.isoformat(), stop=stop.isoformat(), energy=1000)
            payload["rfid"] = "period-card"
            db.execute("UPDATE current_transactions SET payload=? WHERE transaction_id=?",
                       (json.dumps(payload), n))
        db.execute("UPDATE collector_latest SET payload=json_set(payload, '$.rfid', 'remote-only', '$.started_at', ?, '$.stopped_at', ?)",
                   (today.isoformat(), (today + timedelta(hours=1)).isoformat()))
    client = TestClient(create_app(dbpath, allowed_source_ids=("local",), timezones=("UTC",)))
    for period, count in (("week", 21), ("month", 22), ("quarter", 23), ("year", 24), ("all", 25)):
        response = client.get("/rfid", params={"rfid": "period-card", "tz": "UTC", "period": period})
        assert response.status_code == 200
        assert f"{count} cargas exitosas · {count:.2f} kWh · {count} sesiones" in response.text
        assert response.text.count("<circle ") == count
        assert f'value="{period}" selected' in response.text
        assert 'id="rfid-period"' in response.text
        assert response.text.count('id="rfid-period"') == 1
        chart_start = response.text.index("<h2>Energía acumulada (kWh)</h2>")
        chart_end = response.text.index("</section>", chart_start)
        assert chart_start < response.text.index('id="rfid-period"') < chart_end
        assert response.text.index("<h2>Sesiones de carga</h2>") > chart_end
        assert "Cada punto suma" not in response.text
        assert "cp-remote" not in response.text
    second = client.get("/rfid", params={"rfid": "period-card", "tz": "UTC", "period": "week", "page": 2})
    assert second.status_code == 200
    assert "Página 2 de 2" in second.text
    assert second.text.count("<circle ") == 21
    assert "period=week" in second.text
    assert client.get("/rfid", params={"rfid": "remote-only", "period": "week"}).status_code == 404
    assert client.get("/rfid", params={"rfid": "period-card", "period": "invalid"}).status_code == 422
    with sqlite3.connect(dbpath) as db:
        db.execute("UPDATE current_transactions SET payload=json_set(payload,'$.rfid','old-card') WHERE transaction_id=25")
    empty = client.get("/rfid", params={"rfid": "old-card", "period": "week"})
    assert empty.status_code == 200
    assert "0 sesiones" in empty.text
    assert "Sin sesiones en este período." in empty.text
    assert 'id="rfid-period"' in empty.text
    assert "<circle " not in empty.text
    assert client.get("/rfid", params={"rfid": "old-card", "period": "all"}).status_code == 200
