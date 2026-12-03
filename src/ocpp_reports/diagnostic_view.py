"""Read-only, bounded dashboard access to immutable diagnostic evidence."""
from __future__ import annotations

import re
import sqlite3
import stat
import tarfile
import time
import zipfile
from contextlib import closing
from datetime import datetime, timezone
from pathlib import PurePosixPath

from .diagnostic_archive import validate
from .diagnostic_body import validate_archive, safe_name, MEMBERS
from .diagnostic_requests import MAXIMUM, TTL
from . import diagnostic_analysis

PAGE_SIZE = 25
EVENT_PAGE_SIZE = 50
DIAGNOSTIC_STATES = frozenset({"Idle", "Uploading", "Uploaded", "UploadFailed"})
PREVIEW_BYTES = 128 * 1024
DIGEST = re.compile(r"[0-9a-f]{64}\Z")
TEXT = {".log", ".txt", ".json", ".xml", ".csv", ".ini", ".conf", ".cfg", ".yaml", ".yml"}


def valid_identity(source, cp):
    try:
        validate(source, cp)
    except ValueError:
        return False
    return True


def _connect(root):
    index = root / "index.sqlite3"
    if index.is_symlink():
        raise ValueError("Unexpected index link")
    db = sqlite3.connect(index.resolve().as_uri() + "?mode=ro", uri=True)
    db.row_factory = sqlite3.Row
    return db


def history(root, source, cp, page):
    """Paginate both evidence streams independently with the same page index."""
    validate(source, cp)
    result = dict(archives=[], requests=[], total=0, request_total=0,
                  pending=0, latest=None, has_next=False)
    if not (root / "index.sqlite3").exists():
        return result
    offset = (page - 1) * PAGE_SIZE
    with closing(_connect(root)) as db:
        params = (source, cp)
        count, latest = db.execute(
            "SELECT count(*), max(received_at) FROM diagnostics WHERE source=? AND cp=?",
            params).fetchone()
        result.update(total=count, latest=latest)
        result["archives"] = [dict(row) for row in db.execute(
            """SELECT digest AS sha256,size AS bytes,original_name AS filename,received_at
               FROM diagnostics WHERE source=? AND cp=? ORDER BY received_at DESC,digest
               LIMIT ? OFFSET ?""", (*params, PAGE_SIZE, offset))]
        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upload_requests'").fetchone():
            now = time.time()
            total, pending = db.execute(
                """SELECT count(*), coalesce(sum(state='pending' AND expires>?),0)
                   FROM upload_requests WHERE source=? AND cp=?""", (now, *params)).fetchone()
            result.update(request_total=total, pending=pending)
            for row in db.execute(
                """SELECT id AS request_id, expires, state, sha256, bytes
                   FROM upload_requests WHERE source=? AND cp=? ORDER BY expires DESC,id
                   LIMIT ? OFFSET ?""", (*params, PAGE_SIZE, offset)):
                entry = dict(row)
                expires = entry.pop("expires")
                entry["expires_at"] = datetime.fromtimestamp(expires, timezone.utc).isoformat()
                # Reservations use the fixed two-hour TTL; this is a window,
                # not a persisted CSMS dispatch timestamp.
                entry["window_start"] = datetime.fromtimestamp(expires - TTL, timezone.utc).isoformat()
                if entry["state"] == "pending" and row["expires"] <= now:
                    entry["state"] = "expired"
                # A receipt and original must agree on exact source, CP,
                # digest and size. Uploaded notifications cannot establish this.
                entry["has_archive"] = False
                if entry["state"] == "received" and isinstance(entry["sha256"], str):
                    try:
                        found = archive_record(root, source, cp, entry["sha256"])
                        entry["has_archive"] = bool(found and found[0]["bytes"] == entry["bytes"])
                    except (OSError, ValueError, sqlite3.Error):
                        pass
                result["requests"].append(entry)
        result["has_next"] = max(result["total"], result["request_total"]) > offset + PAGE_SIZE
    return result


def _event_timestamp(value):
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.timestamp() if parsed.utcoffset() is not None else None
    except (ValueError, OverflowError, OSError):
        return None


def _candidate_requests(root, source, cp, events):
    """Annotate only a unique reservation window; OCPP 1.6 has no request ID
    in DiagnosticsStatusNotification. Never present temporal context as proof.
    """
    if not (root / "index.sqlite3").exists():
        return
    with closing(_connect(root)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='upload_requests'").fetchone():
            return
        for event in events:
            at = _event_timestamp(event["at"])
            if at is None or event["direction"] not in ("in", "out"):
                continue
            if event["action"] == "DiagnosticsStatusNotification" and event["direction"] != "in":
                continue
            matches = db.execute(
                """SELECT id FROM upload_requests
                   WHERE source=? AND cp=? AND expires>=? AND expires<=?
                   ORDER BY expires,id LIMIT 2""",
                (source, cp, at, at + TTL)).fetchall()
            if len(matches) == 1:
                event["candidate_request"] = matches[0]["id"]
                event["correlation"] = "temporal"
            elif len(matches) > 1:
                event["correlation"] = "ambiguous"


def protocol_history(warehouse, root, source, cp, page):
    """Read a bounded, sanitized slice of local and replicated diagnostic events.

    Local immutable event identity takes precedence over replicated copies.
    Legacy records without direction/status remain explicitly unknown.
    """
    validate(source, cp)
    result = {"protocol_events": [], "protocol_has_next": False}
    if not warehouse.is_file():
        return result
    with closing(sqlite3.connect(warehouse.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        pieces, parameters = [], []
        where = ("source_id=? AND CASE WHEN json_valid(payload) THEN "
                 "json_extract(payload,'$.charger_id')=? AND "
                 "json_extract(payload,'$.action') IN ('GetDiagnostics','DiagnosticsStatusNotification') "
                 "AND json_extract(payload,'$.kind')='ocpp' ELSE 0 END")
        if "events" in tables:
            pieces.append("SELECT event_id,payload FROM events WHERE " + where)
            parameters.extend((source, cp))
        if "collector_latest" in tables:
            remote = ("SELECT CAST(json_extract(payload,'$.id') AS INTEGER) AS event_id,payload "
                      "FROM collector_latest WHERE kind='event' AND " + where)
            if "events" in tables:
                remote += (" AND NOT EXISTS (SELECT 1 FROM events l WHERE l.source_id=collector_latest.source_id"
                           " AND l.event_id=CAST(json_extract(collector_latest.payload,'$.id') AS INTEGER))")
            pieces.append(remote)
            parameters.extend((source, cp))
        if not pieces:
            return result
        rows = db.execute(
            """SELECT event_id,json_extract(payload,'$.at') AS at,
                      json_extract(payload,'$.action') AS action,
                      json_extract(payload,'$.direction') AS direction,
                      json_extract(payload,'$.diagnostic_status') AS diagnostic_status
               FROM (""" + " UNION ALL ".join(pieces) + """)
               ORDER BY julianday(at) DESC,event_id DESC LIMIT ? OFFSET ?""",
            (*parameters, EVENT_PAGE_SIZE + 1, (page - 1) * EVENT_PAGE_SIZE)).fetchall()
    events = []
    for row in rows[:EVENT_PAGE_SIZE]:
        entry = dict(row)
        if entry["direction"] not in ("in", "out"):
            entry["direction"] = None
        status = entry["diagnostic_status"]
        if (entry["action"] != "DiagnosticsStatusNotification" or entry["direction"] != "in"
                or not isinstance(status, str) or status not in DIAGNOSTIC_STATES):
            entry["diagnostic_status"] = None
        entry.update(candidate_request=None, correlation="none")
        events.append(entry)
    _candidate_requests(root, source, cp, events)
    result.update(protocol_events=events, protocol_has_next=len(rows) > EVENT_PAGE_SIZE)
    return result


def archive_record(root, source, cp, digest):
    validate(source, cp)
    if not DIGEST.fullmatch(digest) or not (root / "index.sqlite3").exists():
        return None
    with closing(_connect(root)) as db:
        row = db.execute(
            """SELECT digest AS sha256,size AS bytes,original_name AS filename,received_at
               FROM diagnostics WHERE source=? AND cp=? AND digest=?""",
            (source, cp, digest)).fetchone()
    if row is None:
        return None
    path = root / source / cp / (digest + ".bin")
    if any(part.is_symlink() for part in (root, root / source, path.parent, path)):
        raise ValueError("Unexpected archive link")
    info = path.stat()
    if not stat.S_ISREG(info.st_mode) or not 0 <= info.st_size <= MAXIMUM or info.st_size != row["bytes"]:
        raise ValueError("Archive does not match index")
    return dict(row), path


def download_name(name, digest):
    basename = name.replace("\\", "/").rsplit("/", 1)[-1]
    clean = re.sub(r"[^A-Za-z0-9._-]", "_", basename).strip(".")[:180]
    return clean or ("diagnostic-" + digest[:12] + ".bin")


def _member(name, size, index):
    safe_name(name)
    return {"name": name.encode("utf-8", "replace").decode(), "bytes": size,
            "index": index, "text": PurePosixPath(name).suffix.lower() in TEXT}


def _text(stream, size, query, line=None):
    raw = stream.read(PREVIEW_BYTES + 1)
    if b"\x00" in raw:
        return "", False, "Archivo binario; descargue el original.", None
    truncated = len(raw) > PREVIEW_BYTES or size > PREVIEW_BYTES
    content = raw[:PREVIEW_BYTES].decode("utf-8", errors="replace")
    focus = None
    if line is not None:
        # Preserve original numbering; do not combine line focus with search.
        original = content.splitlines()
        if not 1 <= line <= len(original):
            raise IndexError("No such line in preview")
        start = max(1, line - 3)
        stop = min(len(original), line + 3)
        focus = {"before": [(i, original[i - 1]) for i in range(start, line)],
                 "line": line, "text": original[line - 1],
                 "after": [(i, original[i - 1]) for i in range(line + 1, stop + 1)]}
        content = ""
    elif query:
        content = "\n".join(row for row in content.splitlines()
                            if query.casefold() in row.casefold())
    return content, truncated, None, focus


def preview(path, filename, member, query, *, analyze=False, line=None):
    """Validate legacy archives too, then read one selected text member only."""
    result = dict(members=[], selected=None, content="", truncated=False, notice=None,
                  analysis=None, focus=None)

    def choose(entries, opener):
        result["members"] = entries
        if analyze:
            result["analysis"] = diagnostic_analysis.analyze(entries, opener)
        if member is None:
            selected = next((e for e in entries if e["text"]), entries[0] if entries else None)
        else:
            selected = next((e for e in entries if e["index"] == member), None)
            if selected is None:
                raise IndexError("No such member")
        result["selected"] = selected
        if selected is None or not selected["text"]:
            result["notice"] = "No hay vista previa de texto para este archivo."
            return
        with opener(selected["index"]) as stream:
            result["content"], result["truncated"], result["notice"], result["focus"] = _text(
                stream, selected["bytes"], query, line)

    try:
        with path.open("rb") as source:
            # Forwarded plain text is supported, but archive suffixes and magic
            # must go through structural validation (including CRC and limits).
            magic = source.read(4)
            source.seek(0)
            if (not magic.startswith((b"PK", b"\x1f\x8b"))
                    and PurePosixPath(filename).suffix.lower() in TEXT):
                choose([_member(download_name(filename, "0" * 64), path.stat().st_size, 0)],
                       lambda _: path.open("rb"))
                return result
            validate_archive(source)
            if magic.startswith(b"PK"):
                with zipfile.ZipFile(source) as archive:
                    entries = archive.infolist()
                    choose([_member(e.filename, e.file_size, i) for i, e in enumerate(entries)
                            if not e.is_dir()], lambda i: archive.open(entries[i]))
            else:
                with tarfile.open(fileobj=source, mode="r:*") as archive:
                    entries = archive.getmembers()
                    if len(entries) > MEMBERS:
                        raise ValueError("Too many members")
                    choose([_member(e.name, e.size, i) for i, e in enumerate(entries)
                            if e.isfile()], lambda i: archive.extractfile(entries[i]))
    except (OSError, ValueError, EOFError, tarfile.TarError, zipfile.BadZipFile,
            RuntimeError, NotImplementedError, OverflowError):
        result.update(members=[], selected=None, content="", truncated=False, focus=None,
                      analysis={"unavailable": True} if analyze else None,
                      notice="Vista previa no disponible para este paquete. Descargue el original.")
    return result
