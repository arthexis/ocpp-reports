"""Direct charger uploads share archive storage but not the replication cursor."""
import hashlib
import io
import logging
import sqlite3
import tarfile
import time
import uuid

import pytest
from fastapi.testclient import TestClient
from ocpp_reports import diagnostic_archive as archive, diagnostic_requests as caps, diagnostic_body
from ocpp_reports.collector_server import DiagnosticAccessFilter
from ocpp_reports.replication.collector import create_collector
from ocpp_reports.warehouse.collector_schema import ensure_collector_schema

A = "test-source-a"
B = "test-source-b"
KEYS = {A:"a"*48,B:"b"*48}


def headers(source=A):
    return {"Authorization":"Bearer "+KEYS[source]}


def tar_bytes(name="charger.log", data=b"diagnostics"):
    file = io.BytesIO()
    with tarfile.open(fileobj=file,mode="w:gz") as t:
        member = tarfile.TarInfo(name)
        member.size = len(data)
        t.addfile(member,io.BytesIO(data))
    return file.getvalue()


@pytest.fixture
def environment(tmp_path,monkeypatch):
    root = tmp_path/"archive"
    warehouse = tmp_path/"warehouse.sqlite"
    monkeypatch.setattr(archive,"DEFAULT_ARCHIVE",root)
    with sqlite3.connect(warehouse) as db:
        ensure_collector_schema(db)
        for source in (A,B):
            db.execute("INSERT INTO collector_latest VALUES(?,?,?,?,?)",
                       (source,"connector","CP1:1",1,'{"charger_id":"CP1"}'))
        db.execute("INSERT INTO collector_cursors VALUES(?,?)",(A,19))
    return TestClient(create_collector(warehouse,dict(KEYS))),root,warehouse


def reserve(client,source=A,cp="CP1",rid=None,auth=None):
    body = {"source_id":source,"cp":cp,"request_id":rid or uuid.uuid4().hex}
    return client.post("/api/diagnostics/requests",json=body,headers=headers(source) if auth is None else auth)


def status(client,r,source=A):
    return client.get("/api/diagnostics/requests/"+r["request_id"],params={"source_id":source},headers=headers(source))


@pytest.mark.parametrize("method,suffix", [("PUT",""),("POST","/"),("POST","/vendor.log.tar.gz")])
def test_upload_receipt_identity_and_replay(environment,method,suffix):
    client,root,warehouse = environment
    response = reserve(client)
    assert response.status_code == 200,response.text
    r = response.json()
    path = r["upload_path"]
    assert reserve(client,rid=r["request_id"]).json() == r
    data = tar_bytes()
    assert status(client,r).json()["state"] == "pending"
    assert client.request(method,path+suffix,content=data).status_code == 201
    receipt = status(client,r).json()
    assert receipt["state"] == "received"
    assert receipt["source_id"] == A and receipt["cp"] == "CP1"
    assert receipt["sha256"] == hashlib.sha256(data).hexdigest()
    assert receipt["bytes"] == len(data)
    assert len(archive.inventory(root,A,"CP1")) == 1
    assert not archive.inventory(root,B,"CP1")
    assert client.request(method,path+suffix,content=data).status_code == 409
    assert status(client,r,B).status_code == 404
    assert client.get(path).status_code == 405
    with sqlite3.connect(warehouse) as db:
        assert db.execute("SELECT sequence FROM collector_cursors WHERE source_id=?",(A,)).fetchone() == (19,)
    token = path.split("/")[-2]
    assert token.encode() not in (root/"index.sqlite3").read_bytes()
    assert token not in str(receipt)


def test_multipart_validates_single_file(environment):
    client,root,_ = environment
    r = reserve(client).json()
    data = tar_bytes()
    assert client.post(r["upload_path"],files={"archive":("x.tar.gz",data,"application/gzip")}).status_code == 201
    assert status(client,r).json()["bytes"] == len(data)
    r = reserve(client).json()
    assert client.post(r["upload_path"],files=[("a",("a",data)),("b",("b",data))]).status_code == 400
    assert status(client,r).json()["state"] == "pending"


def test_reject_source_cp_hold_and_revoke(environment):
    client,root,warehouse = environment
    assert reserve(client,auth={}).status_code == 401
    assert reserve(client,source=B,auth=headers(A)).status_code == 401
    assert reserve(client,cp="OTHER").status_code == 403
    r = reserve(client).json()
    with sqlite3.connect(warehouse) as db:
        db.execute("INSERT INTO collector_source_holds VALUES(?,?)",(A,"now"))
    assert reserve(client).status_code == 503
    assert client.put(r["upload_path"],content=tar_bytes()).status_code == 503
    with sqlite3.connect(warehouse) as db:
        db.execute("DELETE FROM collector_source_holds WHERE source_id=?",(A,))
    url = "/api/diagnostics/requests/"+r["request_id"]
    assert client.delete(url,params={"source_id":A},headers=headers()).json()["state"] == "revoked"
    assert client.put(r["upload_path"],content=tar_bytes()).status_code == 410
    assert archive.inventory(root) == []


def test_expiry_does_not_revive_capability(environment,monkeypatch):
    client,root,_ = environment
    r = reserve(client).json()
    monkeypatch.setattr(caps.time,"time",lambda:r["expires_at"]+1)
    assert status(client,r).json()["state"] == "expired"
    assert client.put(r["upload_path"],content=tar_bytes()).status_code == 410
    assert reserve(client,rid=r["request_id"]).status_code == 409


def test_invalid_body_retry_and_size(environment,monkeypatch):
    client,root,_ = environment
    r = reserve(client).json()
    path = r["upload_path"]
    assert client.put(path,content=b"not an archive").status_code in (400,503)
    assert client.put(path,content=tar_bytes("../evil")).status_code == 400
    assert client.put(path+"?cp=OTHER",content=tar_bytes()).status_code == 404
    assert client.put(path.replace(path.split("/")[-2],"f"*64),content=tar_bytes()).status_code == 404
    with monkeypatch.context() as patch:
        patch.setattr(diagnostic_body,"MAXIMUM",10)
        assert client.put(path,content=tar_bytes()).status_code == 413
    assert client.put(path,content=tar_bytes()).status_code == 201
    assert len(archive.inventory(root)) == 1


def test_lease_exclusion_and_crash_retry(environment):
    client,root,warehouse = environment
    r = reserve(client).json()
    token = r["upload_path"].split("/")[-2]
    first = caps.claim(root,warehouse,KEYS,token)
    assert client.put(r["upload_path"],content=tar_bytes()).status_code == 409
    with sqlite3.connect(root/"index.sqlite3") as db:
        db.execute("UPDATE upload_requests SET lease_until=?",(time.time()-1,))
    second = caps.claim(root,warehouse,KEYS,token)
    caps.release(root,first)
    assert client.put(r["upload_path"],content=tar_bytes()).status_code == 409
    caps.release(root,second)
    assert client.put(r["upload_path"],content=tar_bytes()).status_code == 201


def test_capability_log_filter():
    rec = logging.LogRecord("uvicorn.access",logging.INFO,"",1,"%s",("/api/diagnostics/uploads/"+"a"*64+"/upload.bin",),None)
    assert not DiagnosticAccessFilter().filter(rec)



def test_receipt_transaction_rolls_back_after_file_publication(environment):
    client,root,warehouse = environment
    r = reserve(client).json()
    data = tar_bytes()
    with sqlite3.connect(root/"index.sqlite3") as db:
        db.execute("""CREATE TRIGGER abort_archive BEFORE INSERT ON diagnostics
                      BEGIN SELECT RAISE(ABORT,'synthetic crash boundary'); END""")
    assert client.put(r["upload_path"],content=data).status_code == 503
    assert status(client,r).json()["state"] == "pending"
    assert archive.inventory(root) == []
    with sqlite3.connect(root/"index.sqlite3") as db:
        db.execute("DROP TRIGGER abort_archive")
    assert client.put(r["upload_path"],content=data).status_code == 201
    receipt = status(client,r).json()
    assert receipt["sha256"] == hashlib.sha256(data).hexdigest()
    assert len(archive.inventory(root)) == 1


def test_hold_and_rotation_checked_at_publication(environment):
    client,root,warehouse = environment
    r = reserve(client).json()
    cap = r["upload_path"].split("/")[-2]
    claim = caps.claim(root,warehouse,KEYS,cap)
    with sqlite3.connect(warehouse) as db:
        db.execute("INSERT INTO collector_source_holds VALUES(?,?)",(A,"now"))
    with pytest.raises(caps.Rejected) as error:
        archive.store(root,A,"CP1","upload.bin",io.BytesIO(tar_bytes()),
                      commit_hook=caps.finalize(warehouse,KEYS,claim))
    assert error.value.status == 503
    with sqlite3.connect(warehouse) as db:
        db.execute("DELETE FROM collector_source_holds")
    rotated = {**KEYS,A:"c"*48}
    with pytest.raises(caps.Rejected):
        archive.store(root,A,"CP1","upload.bin",io.BytesIO(tar_bytes()),
                      commit_hook=caps.finalize(warehouse,rotated,claim))
    assert archive.inventory(root) == []
    caps.release(root,claim)


def test_bounded_reservations_and_zip_validation(environment):
    import zipfile
    client,root,_ = environment
    r = reserve(client).json()
    for _ in range(3):
        assert reserve(client).status_code == 200
    assert reserve(client).status_code == 429
    content=io.BytesIO()
    with zipfile.ZipFile(content,"w",compression=zipfile.ZIP_DEFLATED) as z:
        z.writestr("logs.txt","test")
    assert client.put(r["upload_path"],content=content.getvalue()).status_code == 201


def test_nginx_contract_for_direct_diagnostics():
    from pathlib import Path
    text = Path("ansible/templates/ocpp-reports-collector.nginx.j2").read_text()
    block = text.split("location ^~ /api/diagnostics/uploads/",1)[1].split("location /",1)[0]
    for item in ("limit_except POST PUT", "access_log off", "error_log /dev/null crit",
                 "client_max_body_size 100m", "proxy_request_buffering off", 'proxy_set_header Authorization ""'):
        assert item in block
