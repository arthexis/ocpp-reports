"""Authenticated, source-scoped diagnostic history and archive preview."""
import io
import sqlite3
import tarfile
import time
import zipfile

import pytest
from fastapi.testclient import TestClient

from ocpp_reports.dashboard_auth import Permission
from ocpp_reports.dashboard_login import provision, route_permission
from ocpp_reports.diagnostic_archive import store
from ocpp_reports.diagnostic_requests import index
from ocpp_reports.web import create_app
from tests.authorization.test_device_detail_login_permissions import _authenticated
from tests.dashboard.test_device_details import seed


def package(kind):
    buffer = io.BytesIO()
    text = b"INFO boot\nWARN NTP delayed\n<script>alert(1)</script>\n"
    if kind == "zip":
        with zipfile.ZipFile(buffer, "w") as archive:
            archive.writestr("logs/system.log", text)
            archive.writestr("binary.bin", b"\x00data")
    else:
        with tarfile.open(fileobj=buffer, mode="w:gz" if kind == "tar.gz" else "w") as archive:
            member = tarfile.TarInfo("logs/system.log")
            member.size = len(text)
            archive.addfile(member, io.BytesIO(text))
    return buffer.getvalue()


@pytest.mark.parametrize("kind", ["zip", "tar", "tar.gz"])
def test_diagnostics_history_preview_download_and_scope(tmp_path, monkeypatch, kind):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    root = tmp_path / "diagnostics"
    payload = package(kind)
    digest = store(root, "a", "same", "report." + kind, io.BytesIO(payload))["sha256"]
    store(root, "b", "same", "secret.zip", io.BytesIO(package("zip")))
    with index(root) as conn:
        conn.execute("INSERT INTO upload_requests(source,id,cp,capability_hash,expires) VALUES(?,?,?,?,?)",
                     ("a", "a"*32, "same", "not-for-display", time.time() + 3600))
    auth = str(tmp_path / "auth.sqlite")
    for name, role in (("administrator", "admin"), ("operator", "operator"), ("customer", "user")):
        provision(auth, name, "test-password-long-enough", role, "tenant-a")
    monkeypatch.setenv("OCPP_REPORTS_AUTH_DATABASE", auth)
    monkeypatch.setenv("OCPP_REPORTS_AUTH_TENANT", "tenant-a")
    app = create_app(db, allowed_source_ids=("a",), diagnostics_root=root)
    base = "/chargers/a/same/diagnostics"
    detail = base + "/" + digest
    with TestClient(app, base_url="https://reports.example.test") as guest:
        assert guest.get(base, follow_redirects=False).status_code == 303
        assert guest.get(detail, follow_redirects=False).status_code == 303
        assert guest.get(detail + "/download", follow_redirects=False).status_code == 403
    for username in ("operator", "customer"):
        with _authenticated(app, username) as client:
            for url in (base, detail, detail + "/download"):
                assert client.get(url).status_code == 403
            if username == "operator":
                assert 'href="' + base not in client.get("/chargers/a/same").text
    with _authenticated(app, "administrator") as client:
        assert 'href="' + base in client.get("/chargers/a/same").text
        history = client.get(base)
        assert history.status_code == 200
        assert "report." + kind in history.text and "Pendiente" in history.text
        assert "secret.zip" not in history.text and "not-for-display" not in history.text
        page = client.get(detail)
        assert page.status_code == 200
        assert "logs/system.log" in page.text and "WARN NTP" in page.text
        assert "&lt;script&gt;" in page.text and "<script>alert(1)</script>" not in page.text
        assert page.headers["cache-control"] == "no-store"
        filtered = client.get(detail, params={"member": 0, "q": "NTP"})
        assert "WARN NTP delayed" in filtered.text and "INFO boot" not in filtered.text
        assert client.get(detail, params={"member": 4095}).status_code == 404
        original = client.get(detail + "/download")
        assert original.content == payload
        assert original.headers["content-disposition"].startswith("attachment")
        assert original.headers["x-content-type-options"] == "nosniff"
        for suffix in ("", "/" + digest, "/" + digest + "/download"):
            assert client.get("/chargers/b/same/diagnostics" + suffix).status_code == 404
        assert client.get("/chargers/a/other/diagnostics/" + digest).status_code == 404
        assert client.post(detail).status_code == 403


def test_diagnostic_permissions_and_legacy_denial(tmp_path):
    route = "/chargers/a/same/diagnostics"
    for path in (route, route + "/" + "a"*64, route + "/" + "a"*64 + "/download"):
        assert route_permission(path, "GET") is Permission.DIAGNOSTICS_VIEW
        assert route_permission(path, "POST") is None
    for path in (route + "/bad", route + "/" + "a"*64 + "/extra", route + "/"):
        assert route_permission(path, "GET") is None
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    client = TestClient(create_app(db, diagnostics_root=tmp_path / "diag"))
    assert client.get(route).status_code == 403


def test_unsafe_and_bounded_previews(tmp_path):
    from ocpp_reports.diagnostic_view import preview, PREVIEW_BYTES
    path = tmp_path / "unsafe.bin"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("../escape.log", "secret")
    assert preview(path, "unsafe.zip", None, "")["notice"]
    assert not (tmp_path / "escape.log").exists()
    path.write_bytes(b"x" * (PREVIEW_BYTES + 10))
    result = preview(path, "large.log", None, "")
    assert result["truncated"] and len(result["content"]) == PREVIEW_BYTES


def test_archive_index_and_request_states_are_read_only(tmp_path):
    from ocpp_reports.diagnostic_view import archive_record, history

    root = tmp_path / "diag"
    payload = package("zip")
    receipt = store(root, "a", "same", "report.zip", io.BytesIO(payload))
    digest = receipt["sha256"]
    now = time.time()
    with index(root) as conn:
        for identifier, state, expires, sha, size in (
            ("a", "pending", now-10, None, None),
            ("b", "revoked", now+10, None, None),
            ("c", "received", now+10, digest, len(payload)),
            ("d", "pending", now+3600, None, None),
        ):
            conn.execute("""INSERT INTO upload_requests
                (source,id,cp,capability_hash,expires,state,sha256,bytes)
                VALUES (?,?,?,?,?,?,?,?)""",
                ("a", identifier*32, "same", identifier, expires, state, sha, size))
    result = history(root, "a", "same", 1)
    assert result["total"] == result["pending"] == 1
    assert {item["state"] for item in result["requests"]} == {"expired", "revoked", "received", "pending"}
    received = next(item for item in result["requests"] if item["state"] == "received")
    assert received["has_archive"] and received["sha256"] == digest
    assert "capability_hash" not in str(result)
    with sqlite3.connect(root / "index.sqlite3") as conn:
        assert conn.execute("SELECT state FROM upload_requests WHERE id=?", ("a"*32,)).fetchone()[0] == "pending"
    record, path = archive_record(root, "a", "same", digest)
    assert record["bytes"] == len(payload)
    assert archive_record(root, "a", "unknown", digest) is None
    path.unlink()
    outside = tmp_path / "outside"
    outside.write_bytes(payload)
    path.symlink_to(outside)
    with pytest.raises(ValueError, match="link"):
        archive_record(root, "a", "same", digest)


def test_unscoped_nonadministration_tenant_fails_closed(tmp_path, monkeypatch):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    root = tmp_path / "diagnostics"
    store(root, "a", "same", "report.zip", io.BytesIO(package("zip")))
    auth = str(tmp_path / "auth.sqlite")
    provision(auth, "administrator", "test-password-long-enough", "admin", "tenant-a")
    monkeypatch.setenv("OCPP_REPORTS_AUTH_DATABASE", auth)
    monkeypatch.setenv("OCPP_REPORTS_AUTH_TENANT", "tenant-a")
    app = create_app(db, diagnostics_root=root)
    with _authenticated(app, "administrator") as client:
        assert client.get("/chargers/a/same/diagnostics").status_code == 403
        assert '/chargers/a/same/diagnostics' not in client.get("/chargers/a/same").text


def test_protocol_history_preserves_receipt_independence_and_ambiguity(tmp_path):
    import json
    from datetime import datetime, timezone
    from ocpp_reports.diagnostic_view import protocol_history, history
    from ocpp_reports.diagnostic_requests import TTL

    db = tmp_path / "warehouse.sqlite"
    seed(db)
    root = tmp_path / "diagnostics"
    payload = package("zip")
    digest = store(root, "a", "same", "report.zip", io.BytesIO(payload))["sha256"]
    now = time.time()
    with index(root) as conn:
        for rid, expires, state, sha, size in (
            ("a"*32, now + 100, "received", digest, len(payload)),
            ("b"*32, now + 2000, "pending", None, None),
        ):
            conn.execute("""INSERT INTO upload_requests
                (source,id,cp,capability_hash,expires,state,sha256,bytes)
                VALUES (?,?,?,?,?,?,?,?)""",
                ("a", rid, "same", rid, expires, state, sha, size))
    def event(eid, at, action, direction, status=None, cp="same"):
        return json.dumps({"id":eid, "at":datetime.fromtimestamp(at,timezone.utc).isoformat(),
                           "kind":"ocpp", "action":action, "direction":direction,
                           "charger_id":cp, "diagnostic_status":status,
                           "payload":{"location":"https://secret.test/token"}})
    with sqlite3.connect(db) as conn:
        for eid, at, action, direction, status in (
            (101, now - TTL + 101, "GetDiagnostics", "out", None),
            (102, now - TTL + 200, "DiagnosticsStatusNotification", "in", "Uploading"),
            (103, now - 10, "DiagnosticsStatusNotification", "in", "Uploaded"),
            (104, now - 5, "DiagnosticsStatusNotification", "in", "secret-token"),
            (105, now - 1, "DiagnosticsStatusNotification", "out", "Uploaded"),
            (106, now + 101, "DiagnosticsStatusNotification", "in", "UploadFailed"),
            (107, now + 102, "DiagnosticsStatusNotification", None, "Uploaded"),
        ):
            conn.execute("INSERT INTO events VALUES (?,?,?)", ("a", eid, event(eid,at,action,direction,status)))
        conn.execute("INSERT INTO events VALUES (?,?,?)", ("b", 108, event(108,now,"DiagnosticsStatusNotification","in","Uploaded")))
        conn.execute("INSERT INTO events VALUES (?,?,?)", ("a", 109, event(109,now,"DiagnosticsStatusNotification","in","Uploaded",cp="other")))
        conn.execute("INSERT INTO collector_latest VALUES (?,?,?,?,?)",
                     ("a","event","103",103,event(103,now,"DiagnosticsStatusNotification","in","UploadFailed")))
    rows = protocol_history(db, root, "a", "same", 1)["protocol_events"]
    by_id = {row["event_id"]:row for row in rows}
    assert set(by_id) == set(range(101,108))
    assert by_id[101]["candidate_request"] == "a"*32
    assert by_id[102]["diagnostic_status"] == "Uploading"
    assert by_id[103]["diagnostic_status"] == "Uploaded" and by_id[103]["correlation"] == "ambiguous"
    assert by_id[103]["candidate_request"] is None
    assert by_id[104]["diagnostic_status"] is None
    assert by_id[105]["diagnostic_status"] is None and by_id[105]["candidate_request"] is None
    assert by_id[106]["candidate_request"] == "b"*32
    assert by_id[107]["diagnostic_status"] is None and by_id[107]["candidate_request"] is None
    assert "secret" not in str(rows)
    result = history(root, "a", "same", 1)
    assert result["pending"] == 1
    received = next(row for row in result["requests"] if row["state"] == "received")
    assert received["has_archive"]
    (root / "a" / "same" / (digest + ".bin")).unlink()
    received = next(row for row in history(root, "a", "same", 1)["requests"] if row["state"] == "received")
    assert not received["has_archive"]


def test_protocol_events_visible_without_archive_and_no_payload_leak(tmp_path, monkeypatch):
    import json
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    with sqlite3.connect(db) as conn:
        conn.execute("INSERT INTO events VALUES (?,?,?)", ("a", 150, json.dumps(
            {"id":150,"charger_id":"same","kind":"ocpp","action":"DiagnosticsStatusNotification",
             "direction":"in","at":"2026-12-03T00:00:00Z","diagnostic_status":"Uploaded",
             "payload":{"location":"https://secret.test/private"}})))
    auth = str(tmp_path / "auth.sqlite")
    provision(auth, "administrator", "test-password-long-enough", "admin", "tenant-a")
    monkeypatch.setenv("OCPP_REPORTS_AUTH_DATABASE", auth)
    monkeypatch.setenv("OCPP_REPORTS_AUTH_TENANT", "tenant-a")
    app = create_app(db, allowed_source_ids=("a",), diagnostics_root=tmp_path / "missing")
    with _authenticated(app, "administrator") as client:
        result = client.get("/chargers/a/same/diagnostics")
        assert result.status_code == 200
        assert "Uploaded" in result.text and "Sin archivos recibidos" in result.text
        assert "secret.test" not in result.text and "no un recibo" in result.text
        assert client.get("/chargers/a/same/diagnostics?event_page=0").status_code == 422


def test_analysis_rules_are_conservative_and_reference_original_lines():
    from ocpp_reports.diagnostic_analysis import analyze, classify

    lines = (
        "INFO NTP synchronization successful\n"
        "INFO DNS resolved host\n"
        "INFO errors=0 warnings: 0\n"
        "WARN NTP synchronization delayed\n"
        "ERROR DNS resolution failed\n"
        "TLS certificate expired\n"
        "WARN OCPP WebSocket disconnected\n"
        "network unreachable\n"
        "ERROR vendor service stopped\n"
    ).encode()
    assert classify("INFO no errors") is None
    assert classify("INFO 0 errors") is None
    assert classify("INFO DNS lookup successful") is None
    result = analyze([{"index": 0, "name": "system.log", "bytes": len(lines), "text": True}],
                     lambda _: io.BytesIO(lines))
    assert result["scanned"] == 1 and not result["partial"]
    assert result["matched"] == 6 and result["warnings"] == 2 and result["errors"] == 4
    assert {g["category"] for g in result["groups"]} == {"ntp","dns","tls","ocpp","network","general"}
    ntp = next(g for g in result["groups"] if g["category"] == "ntp")
    assert ntp["references"] == [{"member":0,"name":"system.log","line":4}]
    assert "synchronization delayed" not in str(result)


@pytest.mark.parametrize("kind", ["zip", "tar", "tar.gz"])
def test_package_analysis_and_focus(tmp_path, kind):
    from ocpp_reports.diagnostic_view import preview

    path = tmp_path / "archive.bin"
    path.write_bytes(package(kind))
    view = preview(path, "report." + kind, None, "", analyze=True)
    assert view["analysis"]["scanned"] == 1
    group, = view["analysis"]["groups"]
    assert group["category"] == "ntp"
    ref, = group["references"]
    assert ref["line"] == 2
    focused = preview(path, "report." + kind, ref["member"], "", line=ref["line"])
    assert focused["focus"]["text"] == "WARN NTP delayed"
    assert focused["focus"]["line"] == 2
    assert focused["analysis"] is None
    with pytest.raises(IndexError):
        preview(path, "report." + kind, ref["member"], "", line=100)


def test_analysis_budgets_binary_and_partial_line():
    from ocpp_reports.diagnostic_analysis import (
        analyze, MAX_FILES, MAX_FILE_BYTES, MAX_TOTAL_BYTES, MAX_REFERENCES)

    payload = b"WARN NTP delayed\n" * 10000
    entries = [{"index": i, "name": str(i)+".log", "bytes":len(payload), "text":True}
               for i in range(20)]
    opened = []
    def opener(i):
        opened.append(i)
        return io.BytesIO(payload)
    result = analyze(entries, opener)
    assert len(opened) <= MAX_FILES
    assert result["bytes"] <= MAX_TOTAL_BYTES
    assert result["partial"] and result["scanned"] < result["eligible"]
    assert result["groups"][0]["count"] == result["matched"]
    assert len(result["groups"][0]["references"]) == MAX_REFERENCES
    assert result["matched"] <= (MAX_FILE_BYTES // len(b"WARN NTP delayed\n")) * len(opened)
    raw = b"ERROR\x00binary"
    binary = analyze([{"index":0,"name":"binary.log","bytes":len(raw),"text":True}],
                     lambda _:io.BytesIO(raw))
    assert binary["partial"] and binary["skipped"] == 1 and binary["matched"] == 0


def test_analysis_http_focus_and_scope(tmp_path, monkeypatch):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    root = tmp_path / "diagnostics"
    payload = package("zip")
    digest = store(root, "a", "same", "report.zip", io.BytesIO(payload))["sha256"]
    auth = str(tmp_path / "auth.sqlite")
    provision(auth, "administrator", "test-password-long-enough", "admin", "tenant-a")
    monkeypatch.setenv("OCPP_REPORTS_AUTH_DATABASE", auth)
    monkeypatch.setenv("OCPP_REPORTS_AUTH_TENANT", "tenant-a")
    app = create_app(db, allowed_source_ids=("a",), diagnostics_root=root)
    url = "/chargers/a/same/diagnostics/" + digest
    with _authenticated(app, "administrator") as client:
        page = client.get(url)
        assert page.status_code == 200
        assert "Resumen automático" in page.text and "Sincronización NTP" in page.text
        assert "logs/system.log:2" in page.text
        focus = client.get(url, params={"member":0,"line":2})
        assert focus.status_code == 200
        assert '<mark id="log-line">2: WARN NTP delayed</mark>' in focus.text
        assert "Analizar paquete" in focus.text
        assert client.get(url, params={"line":2}).status_code == 422
        assert client.get(url, params={"member":0,"line":2,"q":"NTP"}).status_code == 422
        assert client.get(url, params={"member":0,"line":100}).status_code == 404
        assert client.get(url.replace("/a/", "/b/"), params={"analysis":1}).status_code == 404


def test_native_diagnostic_api_scope_and_minimal_payload(tmp_path, monkeypatch):
    db = tmp_path / "warehouse.sqlite"
    seed(db)
    root = tmp_path / "diagnostics"
    payload = package("zip")
    digest = store(root, "a", "same", "private-name.zip", io.BytesIO(payload))["sha256"]
    auth = str(tmp_path / "auth.sqlite")
    for username, role in (("administrator", "admin"), ("operator", "operator"), ("customer", "user")):
        provision(auth, username, "test-password-long-enough", role, "tenant-a")
    monkeypatch.setenv("OCPP_REPORTS_AUTH_DATABASE", auth)
    monkeypatch.setenv("OCPP_REPORTS_AUTH_TENANT", "tenant-a")
    app = create_app(db, allowed_source_ids=("a",), diagnostics_root=root)
    history_url = "/api/v1/diagnostics"
    analysis_url = history_url + "/analysis"
    params = {"source_id":"a","charger_id":"same"}
    detail = {**params,"sha256":digest}
    with TestClient(app, base_url="https://reports.example.test") as guest:
        assert guest.get(history_url, params=params).status_code == 403
    for username in ("operator", "customer"):
        with _authenticated(app, username) as client:
            assert client.get(history_url, params=params).status_code == 403
            assert client.get(analysis_url, params=detail).status_code == 403
    with _authenticated(app, "administrator") as client:
        history = client.get(history_url, params=params)
        assert history.status_code == 200
        assert history.headers["cache-control"] == "no-store"
        body = history.json()
        assert body["schema"] == "ocpp-reports/diagnostic-history/v1"
        assert body["source_id"] == "a" and body["charger_id"] == "same"
        assert body["data"]["archives"][0]["sha256"] == digest
        assert "private-name" not in history.text
        analysis = client.get(analysis_url, params=detail)
        assert analysis.status_code == 200
        assert analysis.json()["schema"] == "ocpp-reports/diagnostic-analysis/v1"
        assert analysis.json()["data"]["groups"][0]["references"] == [{"member":0,"line":2}]
        for value in ("WARN NTP delayed", "system.log", "private-name", "<script>"):
            assert value not in analysis.text
        assert client.get(history_url, params={**params,"source_id":"b"}).status_code == 404
        assert client.get(analysis_url, params={**detail,"source_id":"b"}).status_code == 404
        assert client.get(analysis_url, params={**detail,"sha256":"0"*64}).status_code == 404
        assert client.get(history_url, params={"source_id":"a"}).status_code == 422
        assert client.post(history_url, params=params).status_code == 403
