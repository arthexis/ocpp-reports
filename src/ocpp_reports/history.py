"""Private, acquisition-bound IOCharger evidence. Never enters replication."""

import gzip
import hashlib
import hmac
import io
import json
import os
import sqlite3
import stat
import tarfile
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

LIMIT = 32 << 20


def digest(data):
    return hashlib.sha256(data).hexdigest()


def fingerprint(value):
    return digest(json.dumps(value, sort_keys=True, allow_nan=False).encode())


def require(condition):
    if not condition:
        raise ValueError("history verification failed")


def private(path, limit):
    with os.fdopen(
        os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb"
    ) as f:
        s = os.fstat(f.fileno())
        require(
            stat.S_ISREG(s.st_mode)
            and s.st_uid == os.geteuid()
            and not s.st_mode & 0o077
        )
        data = f.read(limit + 1)
        require(len(data) <= limit)
        return data


def unique(items):
    require(len(dict(items)) == len(items))
    return dict(items)


def members(data):
    if data.startswith(b"\x1f\x8b"):
        with gzip.GzipFile(fileobj=io.BytesIO(data)) as f:
            data = f.read(LIMIT + 1)
    require(len(data) <= LIMIT and len(data) % 512 == 0)
    # Inspect each physical header; reject extension records before tarfile
    # can interpret a sparse map, alternate path or an oversized PAX header.
    offset = 0
    names = set()
    while data[offset : offset + 512].strip(b"\0"):
        header = tarfile.TarInfo.frombuf(data[offset : offset + 512], "utf8", "strict")
        name = header.name
        require(header.type in (b"0", b"\0") and 0 < header.size <= 262144)
        require(not header.mode & 0o111 and "\\" not in name and ":" not in name)
        require(not set(name.split("/")) & {"", ".", ".."} and name not in names)
        require(name.endswith((".syn", ".dat")) and len(names) < 2048)
        names.add(name)
        offset += 512
        body = data[offset : offset + header.size]
        require(len(body) == header.size)
        offset += (header.size + 511) // 512 * 512
        yield digest(name.encode()), digest(body), name[-3:], body
    require(names and len(data) - offset >= 1024 and not data[offset:].strip(b"\0"))


def timestamp(value):
    require(946684800 <= value < 4102444800)
    return datetime.fromtimestamp(value, timezone.utc).isoformat()


def record(raw, meta):
    require(isinstance(raw, dict))
    for key in ("chargePointId", "charge_point_id", "charger_id", "source_id"):
        expected = meta["source_id" if key == "source_id" else "charge_point_id"]
        require(raw.get(key, expected) == expected)
    fields = (
        "connectorId",
        "startTime",
        "stopTime",
        "meterStart",
        "meterStop",
        "startSoc",
        "stopSoc",
        "transactionId",
        "syncStart",
        "syncStop",
    )
    require(all(type(raw.get(k)) is int and abs(raw[k]) < 2**53 for k in fields))
    c, a, b, m, n, x, y, tx, _, _ = (raw[k] for k in fields)
    require(0 < c <= 255 and a <= b and 0 <= m <= n and (a < b or m == n))
    require(
        isinstance(raw.get("MeterValues"), list) and isinstance(raw.get("reason"), str)
    )
    require(all(0 <= v <= 100 or v == meta["soc_unknown"] for v in (x, y)))
    key = fingerprint([meta["source_id"], meta["charge_point_id"], c, a, b, m, n])
    return dict(
        id="io-" + key,
        charger_id=meta["charge_point_id"],
        connector_id=c,
        started_at=timestamp(a),
        stopped_at=timestamp(b),
        meter_start_wh=m,
        meter_stop_wh=n,
        energy_wh=n - m,
        soc_start=x if 0 <= x <= 100 else None,
        soc_end=y if 0 <= y <= 100 else None,
        state="historical",
        active=False,
        historical_provenance={k: raw[k] for k in fields},
    )


def epoch(value):
    dt = datetime.fromisoformat(value)
    require(dt.tzinfo is not None)
    return dt.timestamp()


def relation(tx, live):
    if live.get("connector_id") not in (None, tx["connector_id"]):
        return None
    try:
        start, stop = epoch(tx["started_at"]), epoch(tx["stopped_at"])
        a = epoch(live["started_at"])
        b = epoch(live["stopped_at"]) if live.get("stopped_at") else float("inf")
        require(a <= b)
    except (KeyError, ValueError, TypeError, OverflowError):
        return "ambiguous"
    if (a, b) == (start, stop):
        if all(
            live.get(k) == tx[k]
            for k in ("connector_id", "meter_start_wh", "meter_stop_wh")
        ):
            return "matched"
        return "conflict"
    if a < stop and b > start or a == start or b == stop:
        return "ambiguous"
    return None


def projection(db, tables):
    """Re-evaluate late authoritative evidence in the reader's snapshot."""
    db.create_function(
        "history_overlap",
        2,
        lambda a, b: int(bool(relation(json.loads(a), json.loads(b)))),
    )
    query = """SELECT h.source_id,h.charger_id,h.identity AS tx_id,h.payload,
               h.created AS fallback_time FROM history_evidence h WHERE visible=1
               AND NOT EXISTS (SELECT 1 FROM collector_latest l
               WHERE l.source_id=h.source_id AND l.kind='transaction'
               AND json_extract(l.payload,'$.charger_id')=h.charger_id
               AND history_overlap(h.payload,l.payload))"""
    for table in ("current_transactions", "transaction_observations"):
        if table in tables:
            query += f""" AND NOT EXISTS (SELECT 1 FROM {table} l
                WHERE l.source_id=h.source_id AND l.charger_id=h.charger_id
                AND history_overlap(h.payload,l.payload))"""
            break
    return query


def plan(db, meta, data):
    source, cp = meta["source_id"], meta["charge_point_id"]
    tables = {
        r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    rows = db.execute(
        """SELECT kind,payload FROM collector_latest WHERE source_id=?
        AND kind IN ('connector','transaction') AND json_extract(payload,'$.charger_id')=?""",
        (source, cp),
    ).fetchall()
    require(rows)
    live = [json.loads(p) for k, p in rows if k == "transaction"]
    for table in ("current_transactions", "transaction_observations"):
        if table in tables:
            live.extend(
                json.loads(p)
                for (p,) in db.execute(
                    f"SELECT payload FROM {table} WHERE source_id=? AND charger_id=?",
                    (source, cp),
                )
            )
            break
    old = []
    if "history_evidence" in tables:
        old = [
            json.loads(p)
            for (p,) in db.execute(
                "SELECT payload FROM history_evidence WHERE source_id=? AND charger_id=? AND visible=1",
                (source, cp),
            )
        ]
    result = []
    for member, sha, ext, body in members(data):
        item = dict(member=member, digest=sha, format=ext, disposition="invalid")
        result.append(item)
        try:
            tx = record(json.loads(body, object_pairs_hook=unique), meta)
        except (ValueError, RecursionError):
            continue
        item.update(payload=tx, zero_energy=not tx["energy_wh"])
    valid = [r for r in result if "payload" in r]
    counts = Counter(
        r["payload"]["historical_provenance"]["transactionId"] for r in valid
    )
    seen = set()
    for item in valid:
        tx = item["payload"]
        key = tx["id"]
        tid = tx["historical_provenance"]["transactionId"]
        item["unresolved_id"] = tid <= 0 or counts[tid] > 1
        hits = list(filter(None, (relation(tx, other) for other in live + old)))
        if any(relation(tx, r["payload"]) for r in valid if r["payload"]["id"] != key):
            status = "ambiguous"
        elif hits:
            status = hits[0] if len(hits) == 1 else "ambiguous"
        elif key in seen:
            status = "duplicate"
        elif item["zero_energy"] or tid <= 0:
            status = "held"
        else:
            status = "new"
        item["disposition"] = status
        seen.add(key)
    return result


def run(
    database: Path,
    stage: Path,
    source_id: str,
    charge_point_id: str,
    sha256: str,
    action="preview",
    preview="",
):
    s = stage.lstat()
    require(
        stat.S_ISDIR(s.st_mode) and s.st_uid == os.geteuid() and not s.st_mode & 0o077
    )
    token = os.environ.get("REPORTS_HISTORY_TOKEN", "").encode()
    require(
        len(token) >= 32
        and hmac.compare_digest(
            private(stage / "token.sha256", 128).strip(), digest(token).encode()
        )
    )
    require(action in ("preview", "validate", "import", "rollback"))
    require(len(sha256) == 64 and all(c in "0123456789abcdef" for c in sha256))
    meta = json.loads(
        private(stage / (sha256 + ".json"), 4096), object_pairs_hook=unique
    )
    require(
        meta["source_id"] == source_id and meta["charge_point_id"] == charge_point_id
    )
    require(
        source_id
        and charge_point_id
        and meta["sha256"] == sha256
        and meta["acquisition_id"]
    )
    require(
        meta["time"] == "unix-seconds-UTC"
        and meta["meter"] == "Wh"
        and type(meta["soc_unknown"]) is int
        and meta["soc_unknown"] in (-1, 255)
    )
    data = private(stage / (sha256 + ".tar"), LIMIT)
    require(digest(data) == sha256)
    batch = fingerprint([source_id, charge_point_id, sha256])
    write = action in ("import", "rollback")
    uri = database.resolve().as_uri()
    with (
        closing(
            sqlite3.connect(uri + ("?mode=rw" if write else "?mode=ro"), uri=True)
        ) as db,
        db,
    ):
        db.execute("BEGIN IMMEDIATE" if write else "BEGIN")
        if db.execute(
            "SELECT 1 FROM sqlite_master WHERE name='history_receipts'"
        ).fetchone():
            prior = db.execute(
                "SELECT receipt FROM history_receipts WHERE batch=? ORDER BY rowid DESC LIMIT 1",
                (batch,),
            ).fetchone()
            if prior and json.loads(prior[0])["action"] == "import":
                receipt = json.loads(prior[0])
                if action == "import":
                    require(
                        preview == receipt["preview"]
                        and fingerprint(meta) == receipt["manifest"]
                    )
                    return receipt
                if action == "rollback":
                    require(
                        preview == receipt["preview"]
                        and fingerprint(meta) == receipt["manifest"]
                    )
                    db.execute("DELETE FROM history_evidence WHERE batch=?", (batch,))
                    receipt["action"] = action
                    receipt["created"] = datetime.now(timezone.utc).isoformat()
                    db.execute(
                        "INSERT INTO history_receipts VALUES (?,?)",
                        (batch, json.dumps(receipt)),
                    )
                    return receipt
        require(action != "rollback")
        items = plan(db, meta, data)
        receipt = dict(
            batch=batch,
            action=action,
            manifest=fingerprint(meta),
            sha256=sha256,
            source_id=source_id,
            charge_point_id=charge_point_id,
            preview=fingerprint([meta, items]),
            valid=all("payload" in i for i in items),
            records=[{k: v for k, v in i.items() if k != "payload"} for i in items],
        )
        if not write:
            return receipt
        require(receipt["valid"] and preview == receipt["preview"])
        receipt["created"] = datetime.now(timezone.utc).isoformat()
        backup = stage / (batch + "-" + os.urandom(8).hex() + ".sqlite")
        os.close(os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        with (
            closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(backup)) as dest,
        ):
            src.backup(dest)
            require(dest.execute("PRAGMA quick_check").fetchall() == [("ok",)])
        receipt["backup"] = backup.name
        db.execute(
            "CREATE TABLE IF NOT EXISTS history_receipts(batch TEXT, receipt TEXT)"
        )
        db.execute("""CREATE TABLE IF NOT EXISTS history_evidence(
            batch TEXT, source_id TEXT, charger_id TEXT, identity TEXT, payload TEXT,
            visible INTEGER, created TEXT, member TEXT, PRIMARY KEY(batch,member))""")
        db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS history_visible ON history_evidence(identity) WHERE visible=1"
        )
        for item in items:
            tx = item["payload"]
            db.execute(
                "INSERT INTO history_evidence VALUES (?,?,?,?,?,?,?,?)",
                (
                    batch,
                    source_id,
                    charge_point_id,
                    tx["id"],
                    json.dumps(tx),
                    int(item["disposition"] == "new"),
                    receipt["created"],
                    item["member"],
                ),
            )
        db.execute(
            "INSERT INTO history_receipts VALUES (?,?)", (batch, json.dumps(receipt))
        )
        return receipt
