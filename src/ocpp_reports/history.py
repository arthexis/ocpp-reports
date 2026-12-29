"""Private, acquisition-bound IOCharger evidence. Never enters replication."""

import gzip
import time
from .history_sanitize import FORMAT, verify
import hashlib
import hmac
import io
import json
import os
import sqlite3
import stat
import tarfile
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from itertools import accumulate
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


def records(data, meta):
    if meta.get("format", "tar") == "tar":
        yield from members(data)
        return
    if meta["format"] == FORMAT:
        for i, row in enumerate(verify(data, meta)):
            yield (
                digest(f"data/{i}".encode()),
                row["raw_sha256"],
                FORMAT,
                json.dumps(row).encode(),
            )
        return
    require(meta["format"] == "interface-json")
    envelope = json.loads(data, object_pairs_hook=unique)
    require(type(envelope["code"]) is int and envelope["code"] in (0, 200))
    require(isinstance(envelope["message"], str))
    rows = envelope["data"]
    require(isinstance(rows, list) and 0 < len(rows) <= 2048)
    for i, row in enumerate(rows):
        body = json.dumps(row, sort_keys=True, allow_nan=False).encode()
        require(len(body) <= 262144)
        yield digest(f"data/{i}".encode()), digest(body), "json", body


def record(raw, meta):
    require(isinstance(raw, dict))
    for key in (
        "chargePointId",
        "charge_point_id",
        "charger_id",
        "chargerId",
        "source_id",
        "sourceId",
    ):
        expected = meta[
            "source_id" if key in ("source_id", "sourceId") else "charge_point_id"
        ]
        require(raw.get(key, expected) == expected)
    if meta.get("format") in ("interface-json", FORMAT):
        for edge in ("start", "stop"):
            iso = raw.get(edge + "TimeStr")
            seconds = raw.get(edge + "Time")
            require(isinstance(iso, str) and type(seconds) is int)
            require(abs(epoch(iso) - seconds) <= 1)
            require(edge + "SoC" in raw and edge + "Soc" not in raw)
            raw[edge + "Soc"] = raw[edge + "SoC"]
        require(type(raw.get("reason")) in (str, int))
        raw["reason"] = str(raw["reason"])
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
        (meta.get("format") == FORMAT or isinstance(raw.get("MeterValues"), list))
        and isinstance(raw.get("reason"), str)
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
    if abs(a - start) <= 1 and abs(b - stop) <= 1:
        if all(
            live.get(k) == tx[k]
            for k in ("connector_id", "meter_start_wh", "meter_stop_wh")
        ):
            return "matched"
        return "conflict"
    if a < stop and b > start or a == start or b == stop:
        return "ambiguous"
    return None


class Intervals:
    """Index connector intervals once per snapshot. Unknown dates remain ambiguous."""

    def __init__(self, transactions):
        groups = defaultdict(list)
        self.index = {}
        for tx in transactions:
            try:
                a = epoch(tx["started_at"])
                b = epoch(tx["stopped_at"]) if tx.get("stopped_at") else float("inf")
                require(a <= b)
            except (KeyError, ValueError, TypeError, OverflowError):
                a, b = -float("inf"), float("inf")
            groups[tx.get("connector_id")].append((a, b, tx))
        for connector, rows in groups.items():
            rows.sort(key=lambda r: r[0])
            # A long earlier interval may still overlap after a shorter one ends.
            self.index[connector] = (
                [a for a, _, _ in rows],
                list(accumulate((b for _, b, _ in rows), max)),
                rows,
            )

    def overlaps(self, tx):
        for connector in (tx["connector_id"], None):
            if connector not in self.index:
                continue
            starts, ends, rows = self.index[connector]
            left = bisect_left(ends, epoch(tx["started_at"]) - 1)
            right = bisect_right(starts, epoch(tx["stopped_at"]) + 1)
            for i in range(left, right):
                other = rows[i][2]
                status = relation(tx, other)
                if status:
                    yield other, status


def producer_rows(db, tables, source, cp):
    for (p,) in db.execute(
        """SELECT payload FROM collector_latest WHERE source_id=?
        AND kind='transaction' AND json_extract(payload,'$.charger_id')=?""",
        (source, cp),
    ):
        yield json.loads(p)
    for table in ("current_transactions", "transaction_observations"):
        if table in tables:
            for (p,) in db.execute(
                f"SELECT payload FROM {table} WHERE source_id=? AND charger_id=?",
                (source, cp),
            ):
                yield json.loads(p)
            break


def lineage(db, source, cp):
    from .charger_lineage import _load

    path = db.execute("PRAGMA database_list").fetchone()[2]
    if not path:
        return (source,)
    links = _load(path)
    for (current, charger), sources in links.items():
        if cp == charger and source in sources:
            require(current == source)
            return sources
    return (source,)


def projection(db, tables, scope):
    """Call inside a reader transaction. Cache only for this projection."""
    indexes = {}
    memberships = {}

    def visible(source, cp, payload):
        if (source, cp) not in indexes:
            try:
                memberships[source, cp] = list(lineage(db, source, cp))
            except (ValueError, OSError):
                return 0
            indexes[source, cp] = Intervals(
                tx
                for member in memberships[source, cp]
                for tx in producer_rows(db, tables, member, cp)
            )
        tx = json.loads(payload)
        if tx.get("history_sources", [source]) != memberships[source, cp]:
            return 0
        return int(not any(indexes[source, cp].overlaps(tx)))

    db.create_function("history_visible", 3, visible)
    # CASE evaluates lazily. Never load producer data for an excluded pair.
    # scope is generated by the caller from fixed SQL and bound parameters.
    return f"""SELECT t.source_id,t.charger_id,t.identity AS tx_id,t.payload,
               t.created AS fallback_time FROM history_evidence t WHERE visible=1
               AND CASE WHEN ({scope}) THEN history_visible(t.source_id,t.charger_id,t.payload)
               ELSE 0 END"""


def plan(db, meta, data):
    source, cp = meta["source_id"], meta["charge_point_id"]
    tables = {
        r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    require(
        db.execute(
            """SELECT 1 FROM collector_latest WHERE source_id=?
        AND kind IN ('connector','transaction') AND json_extract(payload,'$.charger_id')=? LIMIT 1""",
            (source, cp),
        ).fetchone()
    )
    sources = lineage(db, source, cp)
    if meta.get("format") in ("interface-json", FORMAT) or len(sources) > 1:
        require(meta.get("sources") == list(sources))
        for member in sources:
            require(
                db.execute(
                    """SELECT 1 FROM collector_latest WHERE source_id=?
                AND kind IN ('connector','transaction') AND json_extract(payload,'$.charger_id')=? LIMIT 1""",
                    (member, cp),
                ).fetchone()
            )
    live = [tx for member in sources for tx in producer_rows(db, tables, member, cp)]
    old = []
    if "history_evidence" in tables:
        old = [
            json.loads(p)
            for member in sources
            for (p,) in db.execute(
                "SELECT payload FROM history_evidence WHERE source_id=? AND charger_id=? AND visible=1",
                (member, cp),
            )
        ]
    result = []
    for member, sha, ext, body in records(data, meta):
        item = dict(member=member, digest=sha, format=ext, disposition="invalid")
        result.append(item)
        try:
            tx = record(json.loads(body, object_pairs_hook=unique), meta)
        except (ValueError, RecursionError):
            continue
        if ext == FORMAT:
            tx["historical_provenance"].update(
                raw_sha256=sha,
                sample_count=json.loads(body)["sample_count"],
                original_sha256=meta["original_sha256"],
            )
        tx["history_sources"] = list(sources)
        item.update(
            payload=tx, zero_energy=not tx["energy_wh"], energy_wh=tx["energy_wh"]
        )
    valid = [r for r in result if "payload" in r]
    counts = Counter(
        r["payload"]["historical_provenance"]["transactionId"] for r in valid
    )
    authoritative = Intervals(live + old)
    incoming = Intervals(r["payload"] for r in valid)
    seen = set()
    for item in valid:
        tx = item["payload"]
        key = tx["id"]
        tid = tx["historical_provenance"]["transactionId"]
        item["unresolved_id"] = tid <= 0 or counts[tid] > 1
        hits = [status for _, status in authoritative.overlaps(tx)]
        overlaps = any(other["id"] != key for other, _ in incoming.overlaps(tx))
        # A weaker time-only overlap cannot undo a unique corroborated match.
        # Keep the warning, and never promote an overlapped interval to new.
        if hits.count("matched") == 1 and "conflict" not in hits:
            status = "matched"
            item["additional_overlap"] = overlaps or len(hits) > 1
        elif overlaps:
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


def snapshot(db, meta, batch):
    # Only evidence in this handover and receipts of this batch participate.
    cp = meta["charge_point_id"]
    sources = lineage(db, meta["source_id"], cp)
    tables = {
        t for (t,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }
    state = hashlib.sha256()
    state.update(fingerprint(sources).encode())
    for member in sources:
        state.update(fingerprint(member).encode())
        for tx in producer_rows(db, tables, member, cp):
            state.update(fingerprint(tx).encode())
        if "history_evidence" in tables:
            for row in db.execute(
                "SELECT * FROM history_evidence WHERE source_id=? AND charger_id=? ORDER BY batch,member",
                (member, cp),
            ):
                state.update(fingerprint(tuple(row)).encode())
    if "history_receipts" in tables:
        for (receipt,) in db.execute(
            "SELECT receipt FROM history_receipts WHERE batch=? ORDER BY rowid",
            (batch,),
        ):
            state.update(digest(receipt.encode()).encode())
    return state.hexdigest()


RUNNER_STATE = Path.home() / ".local/state"
RUNNER_DATABASE = Path("/var/lib/ocpp-reports/warehouse.sqlite")


def fresh_backup(proof, database):
    require(0 <= time.time() - proof["verified"] <= 7200)
    sidecar = database.with_suffix(".sqlite.lineage.json")
    require(
        not sidecar.is_symlink() and digest(sidecar.read_bytes()) == proof["lineage"]
    )


def seal_backup(stage, attestation):
    request = json.loads(attestation, object_pairs_hook=unique)
    key = request["run"]
    require(Path(key).name == key and key not in ("", ".", ".."))
    folder = stage.parent / key
    identity = []
    for name in (
        "verified.json",
        "warehouse.sqlite",
        "restore.sqlite",
        "warehouse.sqlite.lineage.json",
        "restore.sqlite.lineage.json",
    ):
        info = (folder / name).lstat()
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        require(info.st_uid == os.geteuid() and not info.st_mode & 0o077)
        identity.append(
            [
                info.st_dev,
                info.st_ino,
                info.st_ctime_ns,
                info.st_mtime_ns,
                info.st_size,
                info.st_mode,
            ]
        )
    return hmac.digest(
        os.environ["REPORTS_HISTORY_TOKEN"].encode(),
        fingerprint([request, identity]).encode(),
        "sha256",
    ).hex()


def runner_backup(
    database, stage, meta, data, batch, basis, preview, attestation, preflight=False
):
    """Only the admitted maintenance runner supplies this private import environment."""
    import re

    require(database == RUNNER_DATABASE == database.resolve())
    root = stage.parent
    require(root.parent == RUNNER_STATE and stage == root / "stage" == stage.resolve())
    require(meta.get("format") == FORMAT and meta.get("attested") is True)
    request = json.loads(attestation, object_pairs_hook=unique)
    key = request["run"]
    require(re.fullmatch(r"[1-9][0-9]{0,18}-[1-9][0-9]{0,8}", key))
    require(request["preview"] == preview)
    folder = root / key
    for path in (root, folder):
        info = path.lstat()
        require(
            stat.S_ISDIR(info.st_mode)
            and info.st_uid == os.geteuid()
            and not info.st_mode & 0o077
        )
    proof = json.loads(
        private(folder / "verified.json", 4096), object_pairs_hook=unique
    )
    require(proof == request["proof"] and proof["backup_run"] == key)
    require(proof["restored"] is True and proof["offline_delete"] is True)
    require(re.fullmatch("[0-9a-f]{40}", request["workflow"]))
    require(proof["workflow_sha"] == request["workflow"])
    fresh_backup(proof, database)
    seal = seal_backup(stage, attestation)
    if not preflight:
        require(hmac.compare_digest(seal, os.environ.get("REPORTS_RUNNER_SEAL", "")))
        return proof
    for name in ("warehouse.sqlite", "restore.sqlite"):
        path = folder / name
        require(
            digest(private(folder / (name + ".lineage.json"), 1048576))
            == proof["lineage"]
        )
        info = path.lstat()
        require(
            stat.S_ISREG(info.st_mode)
            and info.st_uid == os.geteuid()
            and info.st_nlink == 1
        )
        require(not info.st_mode & 0o077 and info.st_size == proof["size"])
        with path.open("rb") as stream:
            require(
                hashlib.file_digest(stream, "sha256").hexdigest() == proof["sha256"]
            )
        with closing(
            sqlite3.connect(path.as_uri() + "?mode=ro&immutable=1", uri=True)
        ) as saved:
            require(snapshot(saved, meta, batch) == basis)
            require(fingerprint([meta, plan(saved, meta, data), basis]) == preview)
        require(path.stat().st_ctime_ns == info.st_ctime_ns)
    require(seal == seal_backup(stage, attestation))
    return seal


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
    suffix = (
        ".interface.json"
        if meta.get("format") in ("interface-json", FORMAT)
        else ".tar"
    )
    if meta.get("format") == FORMAT:
        suffix = ".sanitized.json"
    data = private(stage / (sha256 + suffix), LIMIT)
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
        db.execute("PRAGMA busy_timeout=500")
        db.execute("BEGIN IMMEDIATE" if action == "rollback" else "BEGIN")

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
        basis = snapshot(db, meta, batch)
        receipt = dict(
            batch=batch,
            action=action,
            manifest=fingerprint(meta),
            sha256=sha256,
            source_id=source_id,
            charge_point_id=charge_point_id,
            preview=fingerprint([meta, items, basis]),
            new_energy_wh=sum(
                i["energy_wh"] for i in items if i["disposition"] == "new"
            ),
            counts=dict(Counter(i["disposition"] for i in items)),
            valid=all("payload" in i for i in items),
            records=[{k: v for k, v in i.items() if k != "payload"} for i in items],
        )
        if not write:
            precheck = os.environ.get("REPORTS_RUNNER_PREFLIGHT")
            if precheck is not None:
                require(action == "preview" and receipt["valid"])
                db.commit()
                receipt["runner_seal"] = runner_backup(
                    database,
                    stage,
                    meta,
                    data,
                    batch,
                    basis,
                    receipt["preview"],
                    precheck,
                    True,
                )
            return receipt
        require(receipt["valid"] and preview == receipt["preview"])
        receipt["created"] = datetime.now(timezone.utc).isoformat()
        # Release the reader before copying. Revalidate this plan under the writer lock.
        db.commit()
        attestation = os.environ.get("REPORTS_RUNNER_BACKUP")
        if attestation is not None:
            receipt["runner_backup"] = runner_backup(
                database, stage, meta, data, batch, basis, preview, attestation
            )
        else:
            backup = stage / (batch + "-" + os.urandom(8).hex() + ".sqlite")
            os.close(os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
            with (
                closing(sqlite3.connect(uri + "?mode=ro", uri=True)) as src,
                closing(sqlite3.connect(backup)) as dest,
            ):
                stop = time.monotonic() + 300
                src.backup(
                    dest,
                    pages=256,
                    progress=lambda *_: require(time.monotonic() < stop),
                )
                require(dest.execute("PRAGMA quick_check").fetchall() == [("ok",)])
            receipt["backup"] = backup.name
        if meta.get("format") == FORMAT:
            receipt["derivation"] = {
                k: meta[k]
                for k in ("original_sha256", "count", "transformation", "format")
            }
        db.execute("BEGIN IMMEDIATE")
        deadline = time.monotonic() + 2
        db.set_progress_handler(lambda: int(time.monotonic() > deadline), 1000)
        if attestation is not None:
            fresh_backup(receipt["runner_backup"], database)
            require(
                hmac.compare_digest(
                    seal_backup(stage, attestation), os.environ["REPORTS_RUNNER_SEAL"]
                )
            )
            require(db.execute("PRAGMA journal_mode").fetchone()[0] == "delete")
            require(fingerprint([meta, plan(db, meta, data), basis]) == preview)
        require(basis == snapshot(db, meta, batch))
        require(preview == fingerprint([meta, items, basis]))
        require(time.monotonic() < deadline)
        require(
            items[0]["payload"]["history_sources"]
            == list(lineage(db, source_id, charge_point_id))
        )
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
            require(time.monotonic() < deadline)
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
