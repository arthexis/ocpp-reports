"""Recovery of a satellite warehouse and its distinct forwarder binding."""
from contextlib import closing
import sqlite3
import time

import pytest

from ocpp_reports.replication import recovery
from ocpp_reports.replication.forwarder import confirmed_cursor, save_cursor, verify_source_binding
from ocpp_reports.warehouse.schema import _schema


@pytest.fixture
def pair(tmp_path):
    db = tmp_path/"warehouse"
    state = tmp_path/"forward"
    with closing(sqlite3.connect(db)) as conn, conn:
        _schema(conn)
        conn.execute("INSERT INTO sources(source_id,cursor) VALUES('evidence',7)")
        conn.execute("INSERT INTO events VALUES('evidence',7,'{}')")
        conn.execute("INSERT INTO replication_changes VALUES(11,'evidence','event','7','{}')")
    verify_source_binding(state,"satellite","evidence")
    return db,state


def options():
    return dict(node_id="satellite", deadline=time.monotonic()+10)


def test_cut_with_concurrent_ack_and_ingest(pair,tmp_path,monkeypatch):
    db,state = pair
    save_cursor(state,"satellite",11)
    original = recovery._copy
    def advance(source,target,limit):
        original(source,target,limit)
        if source==state:
            with closing(sqlite3.connect(db)) as conn, conn:
                conn.execute("INSERT INTO events VALUES('evidence',9,'{}')")
                conn.execute("UPDATE sources SET cursor=9")
                conn.execute("INSERT INTO replication_changes VALUES(15,'evidence','event','9','{}')")
            save_cursor(state,"satellite",15)
    monkeypatch.setattr(recovery,"_copy",advance)
    out, restored = tmp_path/"out", tmp_path/"restored"
    with closing(sqlite3.connect(db)) as writer:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("SELECT * FROM sources").fetchall()
        proof = recovery.capture_pair(db,state,out,**options())
    recovery.restore_pair(out,restored,expected=proof,**options())
    assert confirmed_cursor(restored/"forwarder.sqlite","satellite")==11
    assert confirmed_cursor(state,"satellite")==15
    with closing(sqlite3.connect(restored/"warehouse.sqlite")) as replay:
        assert replay.execute("SELECT cursor FROM sources").fetchone()==(9,)
    with pytest.raises(FileExistsError):
        recovery.restore_pair(out,restored,expected=proof,**options())


def test_preserve_bound_but_unacknowledged(pair,tmp_path):
    with pytest.raises(ValueError):
        recovery.capture_pair(*pair,tmp_path/"unconfirmed",**options())
    proof = recovery.capture_pair(*pair,tmp_path/"out",before_first_ack=True,**options())
    recovery.restore_pair(tmp_path/"out",tmp_path/"restored",expected=proof,**options())
    with closing(sqlite3.connect(tmp_path/"restored/forwarder.sqlite")) as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name='forward_cursors'").fetchall()


@pytest.mark.parametrize("fault",["ahead","different","ingestion","missing","wrong-node","expired"])
def test_reject(pair,tmp_path,fault):
    db,state = pair
    args = options()
    save_cursor(state,"satellite",11)
    if fault=="ahead":
        save_cursor(state,"satellite",12)
    if fault=="different":
        with closing(sqlite3.connect(state)) as s, s:
            s.execute("UPDATE source_bindings SET evidence_source='foreign'")
    if fault=="ingestion":
        with closing(sqlite3.connect(db)) as s, s:
            s.execute("UPDATE sources SET cursor=10")
    if fault=="missing":
        state = tmp_path/"unknown"
    if fault=="wrong-node":
        args["node_id"]="other"
    if fault=="expired":
        args["deadline"]=time.monotonic()-1
    with pytest.raises((ValueError,TimeoutError,FileNotFoundError)):
        recovery.capture_pair(db,state,tmp_path/"out",**args)
    if fault=="missing":
        assert not state.exists()


def test_tamper(pair,tmp_path):
    save_cursor(pair[1],"satellite",11)
    out = tmp_path/"out"
    proof = recovery.capture_pair(*pair,out,**options())
    (out/"forwarder.sqlite").write_bytes(b"unrelated")
    with pytest.raises(ValueError):
        recovery.restore_pair(out,tmp_path/"restore",expected=proof,**options())
    assert not (tmp_path/"restore").exists()


def test_lost_cursor_is_not_a_first_start(pair,tmp_path):
    save_cursor(pair[1],"satellite",11)
    with closing(sqlite3.connect(pair[1])) as db, db:
        db.execute("DELETE FROM forward_cursors")
    for first in (True,False):
        with pytest.raises(ValueError):
            recovery.capture_pair(*pair,tmp_path/str(first),before_first_ack=first,**options())


def test_dormant_wal_does_not_gain_sidecars(pair,tmp_path):
    save_cursor(pair[1],"satellite",11)
    with closing(sqlite3.connect(pair[0])) as db:
        db.execute("PRAGMA journal_mode=WAL")
    with pytest.raises(RuntimeError,match="Reports isolated snapshot incomplete"):
        recovery.capture_pair(*pair,tmp_path/"out",**options())
    assert not list(tmp_path.glob("warehouse-*"))


def test_last_wal_writer_closes_before_open(pair,tmp_path,monkeypatch):
    db,state = pair
    save_cursor(state,"satellite",11)
    writer = sqlite3.connect(db)
    writer.execute("PRAGMA journal_mode=WAL")
    writer.execute("SELECT * FROM sources").fetchall()
    real = recovery._worker
    seen = []
    def close_at_open(source,dest,limit):
        if source!=db:
            return real(source,dest,limit)
        # Synchronize after the child's own sidecar checks but before
        # sqlite3.connect. Do not close the writer from the reader process.
        import subprocess
        import sys
        worker = """
from pathlib import Path
import runpy, sqlite3, sys, time
api = runpy.run_path(sys.argv[1])
connect = sqlite3.connect
def barrier(*args,**options):
    if options.get("uri"):
        print("open",flush=True)
        assert input()=="proceed"
    return connect(*args,**options)
sqlite3.connect = barrier
src, dst = map(Path,sys.argv[2:4])
api["_restrict_writes"](dst.parent)
try:
    api["_restricted_copy"](src,dst,time.monotonic()+5)
except sqlite3.OperationalError:
    sys.exit(73)
"""
        with subprocess.Popen([sys.executable,"-IB","-c",worker,recovery.__file__,source,dest],
                              stdin=subprocess.PIPE,stdout=subprocess.PIPE,text=True) as child:
            assert child.stdout.readline().strip()=="open"
            writer.close()
            assert not list(tmp_path.glob("warehouse-*"))
            seen.append(db.read_bytes())
            child.communicate("proceed\n",timeout=8)
            assert child.returncode==73
            raise RuntimeError("Reports isolated snapshot incomplete")
    monkeypatch.setattr(recovery,"_worker",close_at_open)
    with pytest.raises(RuntimeError,match="snapshot incomplete"):
        recovery.capture_pair(db,state,tmp_path/"incomplete",**options())
    assert seen==[db.read_bytes()]
    assert not list(tmp_path.glob("warehouse-*"))
    monkeypatch.setattr(recovery,"_worker",real)
    with closing(sqlite3.connect(db)) as restarted:
        restarted.execute("SELECT * FROM sources").fetchall()
        proof = recovery.capture_pair(db,state,tmp_path/"complete",**options())
        recovery.restore_pair(tmp_path/"complete",tmp_path/"replay",expected=proof,**options())


def test_interrupted_worker_never_certifies_partial_state(pair,tmp_path,monkeypatch):
    import subprocess
    import sys
    db,state = pair
    save_cursor(state,"satellite",11)
    initial = db.read_bytes(),state.read_bytes()
    run = subprocess.run
    def crash(args,**kw):
        import json
        _, destination, _ = json.loads(kw["input"])
        if destination.endswith("forwarder.sqlite"):
            return run(args,**kw)
        return run([sys.executable,"-IB","-c",
            "import os, sys\nwith open(sys.argv[1], 'xb') as f:\n"
            "    f.write(b'partial')\n    f.flush()\n    os.fsync(f.fileno())\nos._exit(75)",
            destination],**kw)
    with monkeypatch.context() as ctx:
        ctx.setattr(subprocess,"run",crash)
        with pytest.raises(RuntimeError,match="snapshot incomplete"):
            recovery.capture_pair(db,state,tmp_path/"broken",**options())
    assert (tmp_path/"broken/forwarder.sqlite").stat().st_size>0
    assert (tmp_path/"broken/warehouse.sqlite").read_bytes()==b"partial"
    assert initial==(db.read_bytes(),state.read_bytes())
    with pytest.raises(FileExistsError):
        recovery.capture_pair(db,state,tmp_path/"broken",**options())
    proof = recovery.capture_pair(db,state,tmp_path/"new",**options())
    recovery.restore_pair(tmp_path/"new",tmp_path/"verified",expected=proof,**options())
