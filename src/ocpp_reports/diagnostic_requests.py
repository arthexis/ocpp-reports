"""Source-scoped, expiring upload capabilities in the diagnostic archive index."""
from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import sqlite3
import stat
import time
from contextlib import closing, contextmanager

from .diagnostic_archive import archive_writer, connection, validate
from .site_metadata import known_charger

TTL = 7200
LEASE = 240
MAXIMUM = 100 * 1024 * 1024
ID = re.compile(r"[0-9a-f]{32}\Z")
CAP = re.compile(r"[0-9a-f]{64}\Z")
PATH = re.compile(r"upload\.bin(?:/[A-Za-z0-9][A-Za-z0-9._-]{0,99}|/)?\Z")


class Rejected(Exception):
    def __init__(self, status):
        self.status = status


def authorized(warehouse, credentials, source, cp):
    if source not in credentials or not warehouse.is_file():
        raise Rejected(403)
    try:
        with closing(sqlite3.connect(warehouse.resolve().as_uri() + "?mode=ro", uri=True)) as db:
            if db.execute("SELECT 1 FROM collector_source_holds WHERE source_id=?", (source,)).fetchone():
                raise Rejected(503)
            if not known_charger(db, source, cp):
                raise Rejected(403)
    except sqlite3.Error:
        raise Rejected(503) from None


def auth(credentials, source, header):
    token = credentials.get(source)
    if not token or not header or not hmac.compare_digest(header, "Bearer " + token):
        raise Rejected(401)
    # A shared credential cannot establish an independent source identity.
    if sum(hmac.compare_digest(token, t) for t in credentials.values()) != 1:
        raise Rejected(403)
    return token


def capability(token, source, cp, request_id):
    # Idempotent reservation without storing or logging the capability itself.
    return hmac.new(token.encode(), ("diagnostics/v1\0"+source+"\0"+cp+"\0"+request_id).encode(), hashlib.sha256).hexdigest()


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


@contextmanager
def index(root):
    with archive_writer(root), closing(connection(root)) as db:
        db.row_factory = sqlite3.Row
        db.execute("""CREATE TABLE IF NOT EXISTS upload_requests (
            source TEXT NOT NULL, id TEXT NOT NULL, cp TEXT NOT NULL,
            capability_hash TEXT UNIQUE NOT NULL, expires REAL NOT NULL,
            state TEXT NOT NULL DEFAULT 'pending', lease_until REAL,
            attempt TEXT, sha256 TEXT, bytes INTEGER,
            PRIMARY KEY(source,id))""")
        with db:
            db.execute("BEGIN IMMEDIATE")
            yield db


def reserve(root, warehouse, credentials, source, cp, request_id, header):
    token = auth(credentials, source, header)
    try:
        validate(source, cp)
    except ValueError:
        raise Rejected(400) from None
    if not ID.fullmatch(request_id):
        raise Rejected(400)
    authorized(warehouse, credentials, source, cp)
    cap = capability(token, source, cp, request_id)
    now = time.time()
    with index(root) as db:
        row = db.execute("SELECT * FROM upload_requests WHERE source=? AND id=?", (source,request_id)).fetchone()
        if row:
            if row["cp"] != cp or row["capability_hash"] != digest(cap) or row["state"] != "pending" or row["expires"] <= now:
                raise Rejected(409)
            expires = row["expires"]
        else:
            # Keep expired IDs as tombstones: the same capability must never revive.
            daily = db.execute("SELECT count(*) FROM upload_requests WHERE source=? AND expires>?", (source,now-86400)).fetchone()[0]
            if daily >= 64:
                raise Rejected(429)
            count = db.execute("SELECT count(*) FROM upload_requests WHERE source=? AND state='pending' AND expires>?", (source,now)).fetchone()[0]
            if count >= 4:
                raise Rejected(429)
            expires = now + TTL
            db.execute("INSERT INTO upload_requests(source,id,cp,capability_hash,expires) VALUES(?,?,?,?,?)", (source,request_id,cp,digest(cap),expires))
    # Anonymous upload staging files self-clean on process exit; only named
    # publish-stage files can survive a crash. Never touch legacy forwarding files.
    for i, path in enumerate(root.glob(".direct-*")):
        if i >= 32:
            break
        try:
            info = path.lstat()
            if stat.S_ISREG(info.st_mode) and info.st_mtime < now-TTL:
                path.unlink(missing_ok=True)
        except OSError:
            pass
    return {"schema":"ocpp-reports/diagnostic-request/v1","source_id":source,"cp":cp,"request_id":request_id,"expires_at":expires,"upload_path":"/api/diagnostics/uploads/"+cap+"/upload.bin","maximum":MAXIMUM}


def status(root, warehouse, credentials, source, request_id, header, *, revoke=False):
    auth(credentials, source, header)
    if not ID.fullmatch(request_id):
        raise Rejected(404)
    with index(root) as db:
        row = db.execute("SELECT * FROM upload_requests WHERE source=? AND id=?", (source,request_id)).fetchone()
        if not row:
            raise Rejected(404)
        authorized(warehouse, credentials, source, row["cp"])
        state = row["state"]
        if revoke and state == "pending":
            db.execute("UPDATE upload_requests SET state='revoked' WHERE source=? AND id=?", (source,request_id))
            state = "revoked"
        if state == "pending" and row["expires"] <= time.time():
            state = "expired"
        result = {"schema":"ocpp-reports/diagnostic-status/v1","source_id":source,"cp":row["cp"],
                  "request_id":request_id,"expires_at":row["expires"],"state":state}
        if state == "received":
            file = root / source / row["cp"] / (row["sha256"]+".bin")
            registered = db.execute("SELECT 1 FROM diagnostics WHERE source=? AND cp=? AND digest=? AND size=?",
                                    (source,row["cp"],row["sha256"],row["bytes"])).fetchone()
            if not registered or file.is_symlink() or not file.is_file() or file.stat().st_size != row["bytes"]:
                raise Rejected(503)
            result.update(sha256=row["sha256"],bytes=row["bytes"])
        return result


def claim(root, warehouse, credentials, cap):
    if not CAP.fullmatch(cap):
        raise Rejected(404)
    now = time.time()
    with index(root) as db:
        row = db.execute("SELECT * FROM upload_requests WHERE capability_hash=?", (digest(cap),)).fetchone()
        if not row:
            raise Rejected(404)
        source, cp, rid = row["source"], row["cp"], row["id"]
        token = credentials.get(source)
        if not token or not hmac.compare_digest(cap, capability(token,source,cp,rid)):
            raise Rejected(404)
        auth(credentials,source,"Bearer "+token)
        authorized(warehouse, credentials, source, cp)
        if row["expires"] <= now or row["state"] == "revoked":
            raise Rejected(410)
        if row["state"] != "pending" or (row["lease_until"] or 0) > now:
            raise Rejected(409)
        active = db.execute("SELECT count(*) FROM upload_requests WHERE state='pending' AND lease_until>?", (now,)).fetchone()[0]
        if active >= 8:
            raise Rejected(429)
        attempt = secrets.token_hex(16)
        db.execute("UPDATE upload_requests SET attempt=?,lease_until=? WHERE source=? AND id=?", (attempt,now+LEASE,source,rid))
        return source, cp, rid, attempt


def release(root, reservation):
    source, _, rid, attempt = reservation
    with index(root) as db:
        db.execute("UPDATE upload_requests SET attempt=NULL,lease_until=NULL WHERE source=? AND id=? AND attempt=? AND state='pending'",
                   (source,rid,attempt))


def finalize(warehouse, credentials, reservation):
    source, cp, rid, attempt = reservation
    def commit(db, receipt):
        authorized(warehouse, credentials, source, cp)
        token = credentials.get(source)
        if not token:
            raise Rejected(403)
        auth(credentials,source,"Bearer "+token)
        expected = digest(capability(token,source,cp,rid))
        now = time.time()
        changed = db.execute("""UPDATE upload_requests SET state='received',sha256=?,bytes=?,attempt=NULL,lease_until=NULL
            WHERE source=? AND id=? AND attempt=? AND state='pending' AND expires>? AND lease_until>? AND capability_hash=?""",
            (receipt["sha256"],receipt["bytes"],source,rid,attempt,now,now,expected)).rowcount
        if changed != 1:
            raise Rejected(409)
    return commit
