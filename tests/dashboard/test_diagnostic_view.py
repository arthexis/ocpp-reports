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
        assert guest.get(base).status_code == 403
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
