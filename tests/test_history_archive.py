import io
import json
import sqlite3
import subprocess
import tarfile
from pathlib import Path
import sys

import pytest
from ocpp_reports.history import digest, run, members, record
from ocpp_reports.warehouse.collector_schema import ensure_collector_schema
from ocpp_reports.warehouse.charger_csv import charger_transactions, render_charger_csv
from ocpp_reports.warehouse.transaction_pagination import transaction_page

BASE = dict(
    connectorId=1,
    startTime=1700000000,
    stopTime=1700000100,
    meterStart=40,
    meterStop=42,
    startSoc=255,
    stopSoc=60,
    transactionId=7,
    syncStart=2,
    syncStop=2,
    reason="test",
    MeterValues=[],
)


def archive(records, name="record", mode="w:gz"):
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode=mode) as tf:
        for i, row in enumerate(records):
            data = json.dumps(row).encode()
            item = tarfile.TarInfo(
                name + str(i) + (".syn" if row["transactionId"] > 0 else ".dat")
            )
            item.size = len(data)
            tf.addfile(item, io.BytesIO(data))
    return stream.getvalue()


@pytest.fixture
def staged(tmp_path, monkeypatch):
    token = "z" * 40
    monkeypatch.setenv("REPORTS_HISTORY_TOKEN", token)
    stage = tmp_path / "private"
    stage.mkdir(mode=0o700)
    db = tmp_path / "collector.sqlite"
    with sqlite3.connect(db) as conn:
        ensure_collector_schema(conn)
        conn.execute(
            "INSERT INTO collector_latest VALUES ('src','connector','a',1,?)",
            (json.dumps(dict(charger_id="cp", connector_id=1)),),
        )
    data = archive(
        [
            BASE,
            BASE,
            dict(BASE, connectorId=2),
            dict(BASE, connectorId=3, transactionId=0, meterStop=40),
        ]
    )
    sha = digest(data)
    meta = dict(
        source_id="src",
        charge_point_id="cp",
        sha256=sha,
        acquisition_id="synthetic",
        soc_unknown=255,
        time="unix-seconds-UTC",
        meter="Wh",
    )
    for name, value in [
        (sha + ".tar", data),
        (sha + ".json", json.dumps(meta).encode()),
        ("token.sha256", digest(token.encode()).encode()),
    ]:
        (stage / name).write_bytes(value)
        (stage / name).chmod(0o600)
    return db, stage, meta


def test_entrypoints(staged):
    db, stage, meta = staged
    common = ["--database", str(db), "--stage", str(stage)]
    args = {k: meta[k] for k in ("source_id", "charge_point_id", "sha256")}
    exe = str(Path(sys.executable).with_name("ocpp-reports"))

    def cli(*opts):
        return json.loads(
            subprocess.check_output(
                [
                    exe,
                    "history",
                    *common,
                    "--source-id",
                    "src",
                    "--charge-point-id",
                    "cp",
                    "--sha256",
                    args["sha256"],
                    *opts,
                ]
            )
        )

    before = db.read_bytes()
    preview = cli()
    assert db.read_bytes() == before
    assert [r["disposition"] for r in preview["records"]] == [
        "new",
        "duplicate",
        "new",
        "held",
    ]
    assert preview["records"][-1]["zero_energy"]
    assert preview["records"][0]["unresolved_id"]

    def mcp(*opts):
        calls = [
            ("initialize", {}),
            ("tools/list", {}),
            ("tools/call", dict(name="history_validate", arguments=args)),
            (
                "tools/call",
                dict(
                    name="history_import",
                    arguments=dict(args, preview=preview["preview"]),
                ),
            ),
        ]
        lines = [
            json.dumps(dict(jsonrpc="2.0", id=i, method=m, params=p))
            for i, (m, p) in enumerate(calls)
        ]
        output = subprocess.check_output(
            [exe, "history-mcp", *common, *opts],
            input="\n".join(lines) + "\n",
            text=True,
        )
        return list(map(json.loads, output.splitlines()))

    readonly = mcp()
    assert len(readonly[1]["result"]["tools"]) == 2 and "error" in readonly[-1]
    assert db.read_bytes() == before
    result = mcp("--enable-execute")
    assert not result[2]["result"]["isError"]
    receipt = json.loads(result[-1]["result"]["content"][0]["text"])
    assert (stage / receipt["backup"]).is_file()
    assert cli("--action", "import", "--preview", preview["preview"]) == receipt
    rows, _ = charger_transactions(db, source_id="src", charger_id="cp")
    assert len(rows) == 2
    for profile in ["vendor", "vendor-csv"]:
        assert (
            render_charger_csv(
                rows, location="Example", timezone="UTC", profile=profile
            ).count("IOCharger")
            == 2
        )
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        tables = {
            r[0]
            for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        page = transaction_page(
            conn,
            tables,
            source_id="src",
            charger_id="cp",
            allowed_source_ids=("src",),
            term="",
            status="",
            location="",
            date_from="",
            date_to="",
            zone="UTC",
            view="success",
            page=1,
            connector_id=1,
        )
        assert page["total"] == 1
        tx = dict(rows[0], id=123, state="completed")
        conn.execute(
            "INSERT INTO collector_latest VALUES ('src','transaction','live',2,?)",
            (json.dumps(tx),),
        )
    rows, _ = charger_transactions(db, source_id="src", charger_id="cp")
    assert len(rows) == 2 and 123 in [t["id"] for t in rows]
    cli("--action", "rollback", "--preview", preview["preview"])
    assert charger_transactions(db, source_id="src", charger_id="cp")[0] == [tx]


def test_refusals(staged, monkeypatch):
    db, stage, meta = staged
    args = (db, stage, "src", "cp", meta["sha256"])
    preview = run(*args)["preview"]
    with sqlite3.connect(db) as conn:
        tx = record(BASE, meta)
        tx.update(id=10, meter_stop_wh=47)
        conn.execute(
            "INSERT INTO collector_latest VALUES ('src','transaction','late',2,?)",
            (json.dumps(tx),),
        )
    assert run(*args)["records"][0]["disposition"] == "conflict"
    with pytest.raises(ValueError):
        run(*args, "import", preview)
    for change in [
        dict(chargePointId="other"),
        dict(startSoc=120),
        dict(meterStop=1),
        dict(stopTime=0),
    ]:
        with pytest.raises(ValueError):
            record(dict(BASE, **change), meta)
    assert len(list(members(archive([BASE], mode="w")))) == 1
    with pytest.raises(ValueError):
        list(members(archive([BASE], "../")))
    monkeypatch.delenv("REPORTS_HISTORY_TOKEN")
    with pytest.raises(ValueError):
        run(*args)


def test_failed_batch_rolls_back(staged):
    db, stage, meta = staged
    args = (db, stage, "src", "cp", meta["sha256"])
    preview = run(*args)["preview"]
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE history_receipts(batch TEXT, receipt TEXT)")
        conn.execute("""CREATE TRIGGER fail_receipt BEFORE INSERT ON history_receipts
                     BEGIN SELECT RAISE(ABORT, 'synthetic failure'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        run(*args, "import", preview)
    with sqlite3.connect(db) as conn:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='history_evidence'"
        ).fetchone()
        assert not conn.execute("SELECT 1 FROM history_receipts").fetchone()


@pytest.mark.parametrize(
    "change",
    [{"meter": "kWh"}, {"time": "local"}, {"soc_unknown": 0}, {"source_id": "other"}],
)
def test_wrong_manifest(staged, change):
    db, stage, meta = staged
    sha = meta["sha256"]
    (stage / (sha + ".json")).write_text(json.dumps({**meta, **change}))
    with pytest.raises(ValueError):
        run(db, stage, "src", "cp", sha)


def test_interval_index_includes_unknown_and_nested_intervals():
    from ocpp_reports.history import Intervals

    tx = record(BASE, dict(source_id="src", charge_point_id="cp", soc_unknown=255))
    earlier = "2020-01-01T00:00:00+00:00"
    idx = Intervals(
        [
            dict(tx, started_at=earlier, stopped_at=None),
            dict(tx, started_at=earlier, stopped_at=tx["started_at"]),
            dict(tx, started_at=None),
            dict(tx, connector_id=9),
            tx,
        ]
    )
    assert sorted(s for _, s in idx.overlaps(tx)) == [
        "ambiguous",
        "ambiguous",
        "matched",
    ]


def test_links_and_oversized_members():
    for kind, size in [(tarfile.SYMTYPE, 0), (tarfile.REGTYPE, 262145)]:
        header = tarfile.TarInfo("item.dat")
        header.type = kind
        header.size = size
        with pytest.raises(ValueError):
            list(members(header.tobuf() + bytes(1024)))


def test_scope_precedes_history_projection(staged):
    db, stage, meta = staged
    args = (db, stage, "src", "cp", meta["sha256"])
    run(*args, "import", run(*args)["preview"])
    with sqlite3.connect(db) as conn:
        conn.execute("UPDATE history_evidence SET payload='malformed' WHERE visible=1")
    assert charger_transactions(db, source_id="another", charger_id="cp") is None


def test_interface_handover(staged):
    from datetime import datetime, timezone

    db, stage, meta = staged

    def native(offset, delta):
        row = dict(
            BASE,
            startTime=BASE["startTime"] + offset,
            stopTime=BASE["stopTime"] + offset,
            meterStop=40 + delta,
        )
        for edge in ("start", "stop"):
            row[edge + "SoC"] = row.pop(edge + "Soc")
            row[edge + "TimeStr"] = datetime.fromtimestamp(
                row[edge + "Time"], timezone.utc
            ).isoformat()
        return row

    rows = [native(50 if i == 1 else 200 * i, 0 if i >= 243 else 2) for i in range(288)]
    data = json.dumps(dict(code=0, data=rows, message="ok")).encode()
    sha = digest(data)
    meta.update(format="interface-json", sources=["src", "prior"], sha256=sha)
    for suffix, body in [
        (".json", json.dumps(meta).encode()),
        (".interface.json", data),
    ]:
        path = stage / (sha + suffix)
        path.write_bytes(body)
        path.chmod(0o600)
    with sqlite3.connect(db) as conn:
        for i in range(213):
            tx = record(native(51 if i == 1 else 200 * i + 1, 2), meta)
            tx.update(id=i, state="completed")
            conn.execute(
                "INSERT INTO collector_latest VALUES (?,'transaction',?,?,?)",
                ("prior" if i % 2 else "src", str(i), i, json.dumps(tx)),
            )
        late = dict(record(rows[213].copy(), meta), id=500, state="completed")
        conn.execute(
            "INSERT INTO collector_latest VALUES ('prior','transaction','other',500,?)",
            (json.dumps(dict(late, charger_id="other")),),
        )
    args = (db, stage, "src", "cp", sha)
    with pytest.raises(ValueError):
        run(*args)
    Path(str(db) + ".lineage.json").write_text(
        json.dumps([dict(charger="cp", sources=meta["sources"])])
    )
    result = run(*args)
    assert result["counts"] == dict(matched=213, new=30, held=45)
    assert sum(r.get("additional_overlap", False) for r in result["records"]) == 2
    assert result["new_energy_wh"] == 60
    run(*args, "import", result["preview"])

    def imported():
        return [
            t
            for t in charger_transactions(db, source_id="src", charger_id="cp")[0]
            if t["state"] == "historical"
        ]

    assert len(imported()) == 30

    # Synthetic San Pedro handover: both dashboard profiles export 213 + 30.
    import csv

    from fastapi.testclient import TestClient

    from ocpp_reports.web import create_app

    for profile, scope in (("vendor", ("src", "prior")), ("vendor-csv", None)):
        client = TestClient(create_app(db, allowed_source_ids=scope, csv_profile=profile))
        response = client.get("/chargers/src/cp/report.csv")
        assert response.status_code == 200
        header, *sessions = csv.reader(io.StringIO(response.text))
        assert header[0] == "UBICACIÓN" and header[-1] == "RFID"
        assert len(sessions) == 243
        recovered = [r for r in sessions if "IOCharger historical" in r[0]]
        assert len(recovered) == 30
        assert sum(int(r[6]) for r in recovered) == 60
        assert sum(int(r[6]) for r in sessions) == 486

    with sqlite3.connect(db) as conn:
        conn.execute(
            "INSERT INTO collector_latest VALUES ('prior','transaction','late',501,?)",
            (json.dumps(late),),
        )
    assert len(imported()) == 29
    with pytest.raises(ValueError):
        record(dict(rows[0], startTimeStr=rows[1]["startTimeStr"]), meta)


def sanitized(staged):
    from ocpp_reports.history_sanitize import derive, verify

    db, stage, meta = staged
    row = dict(
        BASE,
        reason=1,
        startTimeStr="2023-11-14T22:13:20Z",
        stopTimeStr="2023-11-14T22:15:00Z",
        private_note="discard-me",
        MeterValues=[{"private_note": "discard-me"}],
    )
    for edge in ("start", "stop"):
        row[edge + "SoC"] = row.pop(edge + "Soc")
    data = json.dumps(dict(code=0, message="discard-me", data=[row])).encode()
    clean = derive(data, digest(data), "src", "cp")
    assert b"discard-me" not in clean and b"MeterValues" not in clean
    manifest = json.loads(clean)
    rows = manifest.pop("data")
    assert rows[0]["raw_sha256"] == digest(json.dumps(row).encode())
    meta.update(manifest, attested=True, sources=["src"], sha256=digest(clean))
    with pytest.raises(ValueError):
        verify(clean, dict(meta, attested=False))
    for suffix, body in [
        (".sanitized.json", clean),
        (".json", json.dumps(meta).encode()),
    ]:
        path = stage / (digest(clean) + suffix)
        path.write_bytes(body)
        path.chmod(0o600)
    args = (db, stage, "src", "cp", digest(clean))
    return args, digest(data)


def test_sanitized_import(staged):
    args, original = sanitized(staged)
    result = run(*args)
    assert result["counts"] == {"new": 1}
    receipt = run(*args, "import", result["preview"])
    assert receipt["derivation"]["original_sha256"] == original


@pytest.mark.parametrize("relevant", [True, False])
def test_concurrent_writer_during_backup(staged, monkeypatch, relevant):
    db, stage, meta = staged
    args = (db, stage, "src", "cp", meta["sha256"])
    preview = run(*args)["preview"]
    connect = sqlite3.connect

    class Writer(sqlite3.Connection):
        def backup(self, *a, **kw):
            with connect(db, timeout=0) as conn:
                conn.execute("CREATE TABLE synthetic_commit(i)")
                tx = dict(record(BASE, meta), id=90)
                conn.execute(
                    "INSERT INTO collector_latest VALUES (?,'transaction','changed',2,?)",
                    ("src" if relevant else "unrelated", json.dumps(tx)),
                )
            return super().backup(*a, **kw)

    monkeypatch.setattr(
        sqlite3, "connect", lambda *a, **kw: connect(*a, factory=Writer, **kw)
    )
    if relevant:
        with pytest.raises(ValueError):
            run(*args, "import", preview)
    else:
        run(*args, "import", preview)
        run(*args, "rollback", preview)
    with connect(db) as conn:
        assert conn.execute("SELECT 1 FROM synthetic_commit").fetchone() is None
        assert conn.execute(
            "SELECT 1 FROM collector_latest WHERE record_key='changed'"
        ).fetchone()
        if relevant:
            assert not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='history_evidence'"
            ).fetchone()
        else:
            assert not conn.execute("SELECT 1 FROM history_evidence").fetchone()


@pytest.mark.parametrize(
    "fault",
    [
        "ok",
        "restore",
        "warehouse",
        "lineage",
        "expired",
        "workflow",
        "ref",
        "substitution",
        "missing",
        "scope",
        "race",
        "swap",
        "rewrite",
        "no_seal",
    ],
)
def test_abb_proof(staged, monkeypatch, fault):
    import time
    import ocpp_reports.history as history

    args, _ = sanitized(staged)
    db, stage, *_ = args
    stage = stage.rename(stage.parent / "stage")
    args = (db, stage, *args[2:])
    monkeypatch.setattr(history, "RUNNER_STATE", stage.parent.parent)
    monkeypatch.setattr(history, "RUNNER_DATABASE", db)
    key = "123-1"
    folder = stage.parent / key
    folder.mkdir(mode=0o700)

    def save(name, data):
        path = folder / name
        path.write_bytes(data)
        path.chmod(0o600)

    side = b"[]"
    db.with_suffix(".sqlite.lineage.json").write_bytes(side)
    data = db.read_bytes()
    for name in ("warehouse", "restore"):
        save(name + ".sqlite", data + (b"x" if fault == name else b""))
        save(name + ".sqlite.lineage.json", b"[ ]" if fault == "lineage" else side)
    proof = dict(
        sha256=digest(data),
        size=len(data),
        verified=int(time.time()) - (7300 if fault == "expired" else 0),
        lineage=digest(side),
        restored=fault != "missing",
        offline_delete=True,
        backup_run=key,
        workflow_sha="a" * 40,
    )
    save("verified.json", json.dumps(proof).encode())
    preview = run(*args)["preview"]
    with pytest.raises(ValueError):
        run(*args, "rollback", preview)

    def change(relevant):
        with sqlite3.connect(db) as c:
            c.execute(
                "INSERT INTO collector_latest VALUES (?,'transaction','added',2,?)",
                (
                    "src" if relevant else "other",
                    json.dumps(
                        dict(record(BASE, dict(staged[2], format="archive")), id=90)
                    ),
                ),
            )

    if fault == "race":
        original = history.runner_backup

        def race(*a):
            result = original(*a)
            if len(a) == 8:
                change(True)
            return result

        monkeypatch.setattr(history, "runner_backup", race)
    else:
        change(fault == "scope")
        preview = run(*args)["preview"]
    if fault == "substitution":
        proof["size"] += 1
    monkeypatch.setenv(
        "REPORTS_RUNNER_BACKUP",
        json.dumps(
            dict(
                run="../123-1" if fault == "ref" else key,
                proof=proof,
                preview=preview,
                workflow=("b" if fault == "workflow" else "a") * 40,
            )
        ),
    )
    import os

    monkeypatch.setenv("REPORTS_RUNNER_PREFLIGHT", os.environ["REPORTS_RUNNER_BACKUP"])
    if fault not in {"race", "swap", "rewrite", "ok", "no_seal"}:
        with pytest.raises(ValueError):
            run(*args)
        return
    seal = run(*args)["runner_seal"]
    monkeypatch.delenv("REPORTS_RUNNER_PREFLIGHT")
    if fault != "no_seal":
        monkeypatch.setenv("REPORTS_RUNNER_SEAL", seal)
    if fault == "swap":
        save("replacement", data)
        (folder / "replacement").replace(folder / "restore.sqlite")
    if fault == "rewrite":
        save("warehouse.sqlite", data)
    monkeypatch.setattr(
        history.hashlib, "file_digest", lambda *a: pytest.fail("offline rehash")
    )
    if fault == "ok":
        result = run(*args, "import", preview)
        assert result["runner_backup"] == proof
        assert run(*args, "import", preview) == result
        run(*args, "rollback", preview)
        with sqlite3.connect(db) as c:
            assert c.execute("SELECT count(*) FROM history_evidence").fetchone() == (0,)
            assert c.execute(
                "SELECT count(*) FROM collector_latest WHERE source_id='other'"
            ).fetchone() == (1,)
    else:
        with pytest.raises(ValueError):
            run(*args, "import", preview)
    assert not list(stage.glob("*.sqlite"))
