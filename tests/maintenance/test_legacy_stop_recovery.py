import json
import sqlite3

import pytest

from scripts import import_legacy_arthexis as legacy
from scripts import refresh_legacy_arthexis_metadata as metadata
from scripts import recover_legacy_arthexis_stops as recovery
from ocpp_reports.warehouse.schema import _schema


@pytest.fixture
def stores(tmp_path):
    old, db = tmp_path / "old.sqlite", tmp_path / "reports.sqlite"
    logs = tmp_path / "logs"
    logs.mkdir()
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
            (1,1,1,"10",100,200,"2026-06-01 12:00:00",None,0,0,"CARD-A",0,75,"","accepted",None),
            (2,1,1,"11",300,300,"2026-06-02 12:00:00",None,0,0,"CARD-B",None,None,"","accepted",None),
            (3,1,1,"12",400,None,"2026-06-03 12:00:00",None,0,0,"CARD-C",None,None,"","accepted",None),
            (4,1,1,"13",400,None,"2026-06-03 12:00:00",None,0,0,"CARD-C",None,None,"","accepted",None),
        ])
    with sqlite3.connect(db) as c:
        _schema(c)
        c.execute("INSERT INTO sources(source_id,cursor) VALUES ('node',123)")
        c.execute("INSERT INTO current_transactions VALUES (?,?,?,?,?,?,?,?)",
                  ("node","CP",1,0,1,"x",json.dumps({"id":1,"charger_id":"CP","started_at":"2026-10-01T12:00:00.000Z"}),"x"))
    legacy.import_once(old, db, "node", apply=True, backup=tmp_path/"import-backup")
    p = metadata.refresh(old, db, "node", "CP", "primary")
    metadata.refresh(old, db, "node", "CP", "primary", apply=True,
                     expect_preview=p["preview_token"], backup=tmp_path/"metadata-backup")
    messages = []
    for tx, day, meter, card in [(10,1,100,"CARD-A"),(11,2,300,"CARD-B"),(12,3,400,"CARD-C"),(13,3,400,"CARD-C")]:
        start = f"2026-06-{day:02}T12:00:00.000Z"
        messages.extend([[2,f"s{tx}","StartTransaction",{"timestamp":start,"connectorId":1,"meterStart":meter,"idTag":card}],
                         [3,f"s{tx}",{"transactionId":tx,"idTagInfo":{"status":"Accepted"}}]])
        if tx not in (10,11):
            continue
        end=f"2026-06-{day:02}T13:00:00.000Z"
        endmeter=200 if tx==10 else 300
        values=[{"measurand":"Energy.Active.Import.Register","value":str(endmeter/1000),"unit":"kWh","context":"Transaction.End"}]
        if tx==10:
            values.append({"measurand":"SoC","value":"75","unit":"Percent","context":"Transaction.End"})
        messages.append([2,f"m{tx}","MeterValues",{"transactionId":tx,"connectorId":1,"meterValue":[{"timestamp":end,"sampledValue":values}]}])
        for j in range(2):
            messages.append([2,f"e{tx}-{j}","StopTransaction",{"transactionId":tx,"timestamp":end,"meterStop":endmeter,"idTag":card,"reason":"Local"}])
        if tx==11:
            messages.append([3,f"e{tx}-1",{"idTagInfo":{"status":"Accepted"}}])
    log=logs/"charger.CP.log"
    log.write_text("".join("2026-06-01 12:00:00.000 "+("< " if a[0]==3 else "")+json.dumps(a)+"\n" for a in messages))
    return old,db,logs


def run(stores, **kwargs):
    return recovery.refresh(*stores, "node", "CP", [1,2], [3], **kwargs)


def test_exact_recovery_and_replication(stores,tmp_path):
    old,db,logs=stores
    before=db.read_bytes()
    p=run(stores)
    assert db.read_bytes()==before and p["would_update"]==2
    assert [(r["energy_wh"],r["soc_end"],r["acknowledged"]) for r in p["recoveries"]]==[(100,75,False),(0,None,True)]
    assert p["orphan_audit"][0]["classification"]=="unresolved_start_retry"
    backup=tmp_path/"private"
    backup.mkdir(mode=0o700)
    out=run(stores,apply=True,expect_preview=p["preview_token"],backup=backup/"db")
    assert out["updated"]==2 and out["sequence_after"]-out["sequence_before"]==2
    with sqlite3.connect(db) as c:
        a={i:json.loads(v) for i,v in c.execute("SELECT transaction_id,payload FROM current_transactions")}
        assert len(a)==4 and a[1000000001]["stopped_at"]=="2026-06-01T13:00:00.000Z"
        assert a[1000000001]["energy_wh"]==100 and a[1000000001]["soc_end"]==75
        assert a[1000000002]["energy_wh"]==0 and "soc_end" not in a[1000000002]
        assert a[1000000003]["stopped_at"] is None and a[1000000003]["energy_wh"] is None
        assert c.execute("SELECT cursor FROM sources").fetchone()[0]==123
        assert all("historical_stop_provenance" not in json.loads(v) for v, in c.execute("SELECT payload FROM transaction_observations"))
        assert "CARD-A" not in json.dumps(a[1000000001]["historical_stop_provenance"])
    assert run(stores)["would_update"]==0


@pytest.mark.parametrize("old,new",[
    ('"meterStop": 200','"meterStop": 199'),
    ('"value": "75"','"value": "76"'),
    ('"connectorId": 1','"connectorId": 2'),
    ('"timestamp": "2026-06-01T13:00:00.000Z"','"timestamp": "2026-06-01T13:00:00"'),
])
def test_conflicting_evidence_refused(stores,old,new):
    path=stores[2]/"charger.CP.log"
    path.write_text(path.read_text().replace(old,new,1))
    with pytest.raises(ValueError):
        run(stores)


def test_stale_preview_and_isolation(stores,tmp_path):
    p=run(stores)
    path=stores[2]/"charger.CP.log"
    path.write_text(path.read_text()+"unrelated line\n")
    with pytest.raises(ValueError,match="Stale preview"):
        run(stores,apply=True,expect_preview=p["preview_token"],backup=tmp_path/"backup")
    assert not (tmp_path/"backup").exists()
    with pytest.raises(ValueError,match="Source mismatch"):
        recovery.refresh(*stores,"another","CP",[1])
