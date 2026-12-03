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
from .diagnostic_requests import MAXIMUM

PAGE_SIZE = 25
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
                entry["expires_at"] = datetime.fromtimestamp(entry.pop("expires"), timezone.utc).isoformat()
                if entry["state"] == "pending" and row["expires"] <= now:
                    entry["state"] = "expired"
                # Only link receipts whose exact archive record exists.
                entry["has_archive"] = bool(entry["state"] == "received" and db.execute(
                    "SELECT 1 FROM diagnostics WHERE source=? AND cp=? AND digest=? AND size=?",
                    (*params, entry["sha256"], entry["bytes"])).fetchone())
                result["requests"].append(entry)
        result["has_next"] = max(result["total"], result["request_total"]) > offset + PAGE_SIZE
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


def _text(stream, size, query):
    raw = stream.read(PREVIEW_BYTES + 1)
    if b"\x00" in raw:
        return "", False, "Archivo binario; descargue el original."
    truncated = len(raw) > PREVIEW_BYTES or size > PREVIEW_BYTES
    content = raw[:PREVIEW_BYTES].decode("utf-8", errors="replace")
    if query:
        content = "\n".join(line for line in content.splitlines()
                            if query.casefold() in line.casefold())
    return content, truncated, None


def preview(path, filename, member, query):
    """Validate legacy archives too, then read one selected text member only."""
    result = dict(members=[], selected=None, content="", truncated=False, notice=None)

    def choose(entries, opener):
        result["members"] = entries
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
            result["content"], result["truncated"], result["notice"] = _text(
                stream, selected["bytes"], query)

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
        result.update(members=[], selected=None, content="", truncated=False,
                      notice="Vista previa no disponible para este paquete. Descargue el original.")
    return result
