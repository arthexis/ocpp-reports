"""Historical metadata update is scoped, guarded, and leaves original evidence intact."""
import json
import sqlite3
from pathlib import Path

import pytest

from scripts import import_legacy_arthexis as legacy
from scripts import refresh_legacy_arthexis_metadata as refresh
from ocpp_reports.warehouse.schema import _schema


@pytest.fixture
def stores(tmp_path):
    old, db = tmp_path / "old.sqlite", tmp_path / "reports.sqlite"
    with sqlite3.connect(old) as c:
        c.executescript("""
        CREATE TABLE ocpp_charger(id INTEGER PRIMARY KEY,charger_id TEXT,connector_id INTEGER);
        CREATE TABLE ocpp_transaction(id INTEGER PRIMARY KEY,charger_id INTEGER,connector_id INTEGER,
          ocpp_transaction_id TEXT,meter_start INTEGER,meter_stop INTEGER,start_time TEXT,stop_time TEXT,
          is_deleted INTEGER,is_seed_data INTEGER,rfid TEXT,soc_start REAL,soc_stop REAL,stop_reason TEXT,
          authorization_status TEXT,rejected_at TEXT);
        INSERT INTO ocpp_charger VALUES (1,'CP',1);
        """)
        c.executemany("INSERT INTO ocpp_transaction VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", [
            (1,1,1,"10",100,200,"2026-06-01 12:00:00","2026-06-01 13:00:00",0,0,"CARD-A",0,75,"Local","accepted",None),
            (2,1,1,"11",200,None,"2026-06-02 12:00:00",None,0,0,"CARD-B",None,34,"","accepted",None),
            (3,1,1,"",None,None,"2026-06-03 12:00:00",None,0,0,"REJECTED",None,None,"","rejected","2026-06-03 12:00:00"),
            (4,1,1,"12",200,None,"2026-06-02 12:00:00",None,0,0,"CARD-B",None,34,"","accepted",None),
        ])
    with sqlite3.connect(db) as c:
        _schema(c)
        c.execute("INSERT INTO sources(source_id,cursor) VALUES ('gway-002',123)")
        c.execute("INSERT INTO current_transactions VALUES (?,?,?,?,?,?,?,?)",
                  ("gway-002","CP",1,0,1,"x",json.dumps({"id":1,"charger_id":"CP","started_at":"2026-10-01T12:00:00.000Z"}),"x"))
    legacy.import_once(old, db, "gway-002", apply=True, backup=tmp_path/"import-backup")
    return old, db


def run(stores, **kw):
    return refresh.refresh(*stores, "gway-002", "CP", "primary", **kw)


def test_guarded_update_preserves_original_evidence(stores, tmp_path):
    old, db = stores
    before = db.read_bytes()
    preview = run(stores)
    assert preview["would_update"] == 2
    assert preview["fields"] == {"rfid":2,"soc_start":1,"soc_end":1,"stop_reason":1}
    assert preview["excluded"] == 1 and preview["duplicate_rows"] == 1
    assert preview["withheld_incomplete_soc_end"] == 1
    assert db.read_bytes() == before
    out = run(stores, apply=True, expect_preview=preview["preview_token"], backup=tmp_path/"backup")
    assert out["updated"] == 2
    with sqlite3.connect(db) as c:
        a = {i:json.loads(p) for i,p in c.execute("SELECT transaction_id,payload FROM current_transactions")}
        assert len(a) == 4
        assert a[1000000001]["rfid"] == "CARD-A"
        assert a[1000000001]["soc_start"] == 0
        assert a[1000000001]["soc_end"] == 75
        assert a[1000000002]["rfid"] == "CARD-B" and "soc_end" not in a[1000000002]
        assert "rfid" not in a[1000000003] and "rfid" not in a[1]
        assert c.execute("SELECT cursor FROM sources").fetchone()[0] == 123
        assert all("rfid" not in json.loads(p) for p, in c.execute("SELECT payload FROM transaction_observations"))
    assert run(stores)["would_update"] == 0


def test_stale_and_conflicting_duplicate_fail_closed(stores, tmp_path):
    preview = run(stores)
    with sqlite3.connect(stores[0]) as c:
        c.execute("UPDATE ocpp_transaction SET soc_stop=76 WHERE id=1")
    with pytest.raises(ValueError, match="Stale preview"):
        run(stores, apply=True, expect_preview=preview["preview_token"], backup=tmp_path/"backup")
    assert not (tmp_path/"backup").exists()
    with sqlite3.connect(stores[0]) as c:
        c.execute("UPDATE ocpp_transaction SET rfid='OTHER' WHERE id=4")
    with pytest.raises(ValueError, match="Conflicting duplicate"):
        run(stores)
