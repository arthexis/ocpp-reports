"""End-to-end, source-isolated, unpaginated CSV download for charger detail."""
import csv
import io
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from ocpp_reports.web import create_app
from ocpp_reports.dashboard_login import route_permission
from ocpp_reports.dashboard_auth import Permission
from ocpp_reports.warehouse.schema import _schema
from ocpp_reports.warehouse.collector_schema import ensure_collector_schema
from ocpp_reports.warehouse.charger_csv import CHARGER_HEADERS


def rows(response):
    return list(csv.reader(io.StringIO(response.text)))


def seed(path):
    with sqlite3.connect(path) as db:
        _schema(db)
        ensure_collector_schema(db)
        for source in ("a", "b"):
            db.execute("INSERT INTO sources(source_id,cursor) VALUES (?,?)", (source, 1))
            for txid in range(1, 46):
                tx = {
                    "id": txid, "charger_id": "same", "connector_id": 1,
                    "started_at": "2026-11-01T10:00:00Z",
                    "stopped_at": "2026-11-01T11:00:00Z",
                    "energy_wh": 0 if txid == 1 else txid,
                    "meter_start_wh": 100, "meter_stop_wh": 100 + txid,
                    "state": "completed", "active": False,
                    "stop_reason": "=SUM(1,1)" if txid == 1 else "Local",
                }
                db.execute("INSERT INTO current_transactions VALUES (?,?,?,?,?,?,?,?)",
                           (source, "same", txid, 0, 1, "digest",
                            json.dumps(tx), "2026-11-01T12:00:00Z"))
            db.execute(
                "INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                (source, "transaction", "same:1", 1, json.dumps({
                    "id": 1, "charger_id": "same", "connector_id": 2,
                    "energy_wh": 99999,
                    "started_at": "2026-11-01T10:00:00Z"})))
            db.execute(
                "INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                (source, "transaction", "same:46", 2, json.dumps({
                    "id": 46, "charger_id": "same", "connector_id": 2,
                    "energy_wh": None, "state": "open", "active": True,
                    "started_at": "2026-11-01T12:00:00Z"})))
        db.execute("INSERT INTO collector_charger_locations VALUES (?,?,?)",
                   ("a", "same", "=BAD()"))
        db.execute("INSERT INTO collector_charger_locations VALUES (?,?,?)",
                   ("b", "same", "Otro cliente"))
        db.execute("INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                   ("a", "connector", "empty:1", 3,
                    json.dumps({"charger_id": "empty", "connector_id": 1})))


def test_csv_download_all_rows_exact_scope_and_safe_cells(tmp_path):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    client = TestClient(create_app(db, allowed_source_ids=("a",), timezones=("America/Monterrey",)))
    html = client.get("/chargers/a/same?tz=America/Monterrey")
    assert html.status_code == 200
    assert 'Descargar CSV' in html.text
    assert '/chargers/a/same/report.csv?tz=America/Monterrey' in html.text
    response = client.get("/chargers/a/same/report.csv?tz=America/Monterrey")
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    assert "attachment;" in response.headers["content-disposition"]
    assert response.headers["content-type"].startswith("text/csv")
    data = rows(response)
    assert tuple(data[0]) == CHARGER_HEADERS == (
        "UBICACIÓN", "CONECTOR", "FECHA INICIO", "FECHA FINAL",
        "WH INICIO", "WH FINAL", "WH USADOS", "% INICIAL", "% FINAL", "RFID")
    assert all(len(row) == 10 for row in data)
    assert "SUM(1,1)" not in response.text
    assert len(data) == 47  # 46 sessions, including beyond the HTML's page 1
    assert data[1] == ["'=BAD()", "1", "2026-11-01 04:00:00", "2026-11-01 05:00:00",
                       "100", "101", "0", "", "", ""]
    assert data[-1][1] == "2" and data[-1][6] == ""  # provisional, never fabricated
    assert "99999" not in response.text
    assert "Otro cliente" not in response.text
    assert client.get("/chargers/b/same/report.csv").status_code == 404
    assert client.get("/chargers/a/unknown/report.csv").status_code == 404
    assert client.get("/chargers/a/same/report.csv?tz=Europe/Paris").status_code == 422


def test_empty_known_charger_header_only_and_legacy_layout(tmp_path):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    app = create_app(db, allowed_source_ids=("a",), csv_profile="vendor-csv")
    client = TestClient(app)
    empty = client.get("/chargers/a/empty/report.csv")
    assert empty.status_code == 200 and rows(empty) == [list(CHARGER_HEADERS)]
    other = rows(client.get("/chargers/a/same/report.csv"))
    assert other[1][2] == "2026-11-01T10:00:00+00:00"
    assert len(other) == 47
    assert client.get("/chargers/a/empty").status_code == 200


def test_invalid_profile_and_authenticated_permission_policy(tmp_path):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    with pytest.raises(ValueError, match="CSV profile"):
        create_app(db, csv_profile="unknown")
    assert (route_permission("/chargers/a/same/report.csv", "GET")
            == Permission.TRANSACTIONS_VIEW)
    assert route_permission("/chargers/a/same/report.csv", "POST") is None
    assert route_permission("/chargers/a/same/anything", "GET") is None


def test_source_and_charger_required_even_if_other_source_has_same_id(tmp_path):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    with sqlite3.connect(db) as conn:
        conn.execute("DELETE FROM current_transactions WHERE source_id='a'")
        conn.execute("DELETE FROM collector_latest WHERE source_id='a' AND kind='transaction'")
        conn.execute("DELETE FROM collector_latest WHERE source_id='a' AND kind='connector'")
    client = TestClient(create_app(db, allowed_source_ids=("a",)))
    assert client.get("/chargers/a/same/report.csv").status_code == 404
    assert client.get("/chargers/b/same/report.csv").status_code == 404


@pytest.mark.parametrize("profile", ["vendor", "vendor-csv"])
def test_transaction_csv_matches_charger_row_and_preserves_scope(tmp_path, profile, monkeypatch):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    client = TestClient(create_app(
        db, allowed_source_ids=("a",), csv_profile=profile,
        timezones=("America/Monterrey",)))
    suffix = "?tz=America/Monterrey"
    from ocpp_reports.warehouse import charger_csv

    def download(path):
        response = client.get(path + suffix)
        assert response.status_code == 200
        # Preserve UTF-8 without BOM and compare all bytes after the first field.
        assert response.content.startswith("UBICACIÓN,".encode("utf-8"))
        with monkeypatch.context() as patch:
            patch.setattr(charger_csv, "CHARGER_HEADERS", ("LOCACION", *CHARGER_HEADERS[1:]))
            original = client.get(path + suffix)
        assert original.status_code == 200
        assert response.content == original.content.replace(b"LOCACION,", "UBICACIÓN,".encode(), 1)
        return response

    charger = rows(download("/chargers/a/same/report.csv"))
    for txid in (1, 23, 46):
        path = f"/transactions/a/same/{txid}/report.csv"
        response = download(path)
        assert response.status_code == 200
        assert rows(response) == [charger[0], charger[txid]]
        assert response.headers["content-disposition"] == (
            f'attachment; filename="txn-a-same-{txid}.csv"')
        assert response.headers["cache-control"] == "no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-type"].startswith("text/csv")
    html = client.get("/transactions/a/same/1" + suffix)
    assert html.status_code == 200
    assert 'Descargar CSV' in html.text
    assert '/transactions/a/same/1/report.csv?tz=America/Monterrey' in html.text
    assert client.get("/transactions/b/same/1/report.csv").status_code == 404
    assert client.get("/transactions/a/empty/1/report.csv").status_code == 404
    assert client.get("/transactions/a/same/999/report.csv").status_code == 404
    assert client.get("/transactions/a/same/1/report.csv?tz=Europe/Paris").status_code == 422


def test_transaction_csv_permission():
    path = "/transactions/a/same/1/report.csv"
    assert route_permission(path, "GET") == Permission.TRANSACTIONS_VIEW
    assert route_permission(path, "POST") is None
    assert route_permission("/transactions/a/same/1/other", "GET") is None
    assert route_permission("/transactions/a//1/report.csv", "GET") is None


@pytest.mark.parametrize("profile", ["vendor", "vendor-csv"])
def test_measured_soc_and_rfid_in_both_csv_downloads(tmp_path, profile):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    with sqlite3.connect(db) as conn:
        for txid, patch in (
            (1, {"soc_start": 0, "soc_end": 87, "battery_start_pct": 99,
                 "battery_stop_pct": 99, "rfid": "0000ABCD"}),
            (2, {"soc_start": None, "battery_start_pct": 22,
                 "battery_stop_pct": 0, "rfid": "=UNTRUSTED"}),
            (3, {"soc_end": 15}),
        ):
            row = conn.execute(
                "SELECT payload FROM current_transactions WHERE source_id='a' AND transaction_id=?",
                (txid,)).fetchone()
            tx = json.loads(row[0])
            tx.update(patch)
            conn.execute(
                "UPDATE current_transactions SET payload=? WHERE source_id='a' AND transaction_id=?",
                (json.dumps(tx), txid))
    client = TestClient(create_app(db, allowed_source_ids=("a",), csv_profile=profile))
    data = rows(client.get("/chargers/a/same/report.csv"))
    assert data[0][-1] == "RFID"
    assert "RAZON FINAL" not in data[0] and all(len(row) == 10 for row in data)
    assert data[1][7:9] == ["0", "87"]
    assert data[1][9] == "0000ABCD"
    assert data[2][7:9] == ["22", "0"]
    assert data[2][9] == "'=UNTRUSTED"
    assert data[3][7:9] == ["", "15"]
    assert data[3][9] == ""
    for txid in (1, 2, 3):
        assert rows(client.get(f"/transactions/a/same/{txid}/report.csv")) == [
            data[0], data[txid]]


@pytest.mark.parametrize("profile", ["vendor", "vendor-csv"])
def test_bulk_csv_excludes_only_provenanced_legacy_placeholders(tmp_path, profile):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    base = {
        "charger_id": "same", "connector_id": 1,
        "started_at": "2026-05-05T12:44:39.965Z",
        "stopped_at": None, "meter_start_wh": None, "meter_stop_wh": None,
        "energy_wh": None, "state": "incomplete", "active": False,
        "quality": {"active": False, "incomplete": True, "missing_meter": True},
        "historical_provenance": {"producer": "arthexis-django-sqlite",
            "table": "ocpp_transaction", "archive_tag": "primary",
            "ocpp_transaction_id": ""},
    }
    with sqlite3.connect(db) as conn:
        for txid, patch in (
            (1000000001, {}),
            (1000000002, {"started_at": "2026-05-05T12:44:40.689Z"}),
            (1000000003, {"meter_start_wh": 0}),
            (1000000004, {"historical_provenance": {**base["historical_provenance"],
                                                     "ocpp_transaction_id": "123"}}),
            (1000000005, {"historical_provenance": None}),
            (1000000006, {"soc_start": 0}),
            (1000000007, {"rfid": "CARD"}),
            (1000000008, {"active": True, "state": "open"}),
            (1000000009, {"historical_provenance": {**base["historical_provenance"],
                                                     "archive_tag": "failover-2025"}}),
            (1000000010, {"start_event_at": base["started_at"]}),
            (1000000011, {"meter_sample_times": [{"event_at": base["started_at"]}]}),
        ):
            tx = {**base, **patch, "id": txid}
            if txid == 1000000002:
                conn.execute("INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                             ("a", "transaction", f"same:{txid}", 99, json.dumps(tx)))
            else:
                conn.execute("INSERT INTO current_transactions VALUES (?,?,?,?,?,?,?,?)",
                             ("a", "same", txid, 0, 1, "digest", json.dumps(tx),
                              "2026-11-01T12:00:00Z"))
    client = TestClient(create_app(db, allowed_source_ids=("a",), csv_profile=profile))
    data = rows(client.get("/chargers/a/same/report.csv"))
    assert len(data) == 47 + 9
    for txid in (1000000001, 1000000002):
        assert len(rows(client.get(f"/transactions/a/same/{txid}/report.csv"))) == 2
    for txid in range(1000000003, 1000000012):
        assert rows(client.get(f"/transactions/a/same/{txid}/report.csv"))[1] in data
    assert data[1][6] == "0"  # completed zero-energy transaction retained


@pytest.mark.parametrize("profile", ["vendor", "vendor-csv"])
def test_bulk_csv_orders_by_end_instant_descending(tmp_path, profile):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    with sqlite3.connect(db) as conn:
        for txid, end in (
            (1, "2026-12-01T10:00:00+02:00"),  # 08:00 UTC
            (2, "2026-12-01T09:00:00Z"),       # newest (tie)
            (3, "2026-12-01T04:00:00-05:00"),  # same instant as 2
            (4, None),
            (5, "2026-12-01T08:30:00Z"),
        ):
            payload, = conn.execute(
                "SELECT payload FROM current_transactions WHERE source_id='a' AND transaction_id=?",
                (txid,)).fetchone()
            tx = json.loads(payload)
            tx.update(stopped_at=end, rfid=f"test-{txid}")
            conn.execute(
                "UPDATE current_transactions SET payload=? WHERE source_id='a' AND transaction_id=?",
                (json.dumps(tx), txid))
        # A replicated row with the newest end date must precede local rows,
        # even though its ID is higher. The original local ID 1 still wins.
        conn.execute("INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                     ("a", "transaction", "same:1000000001", 99, json.dumps({
                         "id": 1000000001, "charger_id": "same",
                         "connector_id": 1, "state": "completed",
                         "started_at": "2026-12-01T09:00:00Z",
                         "stopped_at": "2026-12-01T10:00:00Z",
                         "rfid": "replica"})))
    client = TestClient(create_app(db, allowed_source_ids=("a",), csv_profile=profile))
    data = rows(client.get("/chargers/a/same/report.csv"))
    assert len(data) == 48
    assert [row[-1] for row in data[1:6]] == [
        "replica", "test-2", "test-3", "test-5", "test-1"]
    assert data[-2][3] == "" and data[-2][1] == "2"
    assert data[-1][-1] == "test-4" and data[-1][3] == ""
    for txid, row in zip((1000000001, 2, 3, 5, 1), data[1:6]):
        assert rows(client.get(f"/transactions/a/same/{txid}/report.csv")) == [
            data[0], row]


@pytest.mark.parametrize("profile", ["vendor", "vendor-csv"])
def test_bulk_csv_undated_end_rows_order_by_start_then_id(tmp_path, profile):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    with sqlite3.connect(db) as conn:
        for txid, start in (
            (1, "2026-12-01T10:00:00+02:00"),
            (2, "2026-12-01T09:00:00Z"),
            (3, "2026-12-01T04:00:00-05:00"),
            (4, None),
            (5, "2026-12-01T08:30:00Z"),
        ):
            payload, = conn.execute(
                "SELECT payload FROM current_transactions WHERE source_id='a' AND transaction_id=?",
                (txid,)).fetchone()
            tx = json.loads(payload)
            tx.update(started_at=start, stopped_at=None, rfid=f"undated-{txid}",
                      state="incomplete", energy_wh=None)
            conn.execute(
                "UPDATE current_transactions SET payload=? WHERE source_id='a' AND transaction_id=?",
                (json.dumps(tx), txid))
        conn.execute("INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                     ("a", "transaction", "same:1000000001", 99, json.dumps({
                         "id": 1000000001, "charger_id": "same", "connector_id": 1,
                         "state": "incomplete", "started_at": "2026-12-01T10:00:00Z",
                         "rfid": "replica"})))
    client = TestClient(create_app(db, allowed_source_ids=("a",), csv_profile=profile))
    data = rows(client.get("/chargers/a/same/report.csv"))
    assert len(data) == 48
    assert all(row[3] for row in data[1:41])
    assert all(not row[3] for row in data[41:])
    assert [row[-1] for row in data[41:]] == [
        "replica", "undated-2", "undated-3", "undated-5", "undated-1", "", "undated-4"]
    assert data[-1][2] == ""
