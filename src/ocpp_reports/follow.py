"""Continuous, read-only CSMS export consumption into the Reports warehouse."""
from __future__ import annotations

import json
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Any

from .ingest import ingest_page
from .contracts.csms_export import validate_export


def source_cursor(database: Path, source_id: str) -> int:
    if not database.exists():
        return 0
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name='sources'").fetchone():
            return 0
        row = db.execute("SELECT cursor FROM sources WHERE source_id=?", (source_id,)).fetchone()
        return int(row[0]) if row else 0


def _connector_updates(db: sqlite3.Connection, data: dict, observed: str):
    """Plan semantic changes against the same committed connector projection."""
    source = data["source_id"]
    # The producer status is a read snapshot, not a stream of immutable events.
    # Preserve the most recent energy sample already seen when a page is empty.
    samples = {}
    for sample in data["energy"]:
        key = (sample.get("charger_id"), sample.get("connector_id"))
        samples[key] = sample
    for charger in data["status"].get("chargers", []):
        for connector in charger.get("connectors", []):
            cid = connector["id"]
            sample = samples.get((charger["id"], cid), {})
            previous = db.execute(
                "SELECT power_w, energy_wh, payload, status, connected, transaction_id, observed_at FROM connector_state WHERE source_id=? AND charger_id=? AND connector_id=?",
                (source, charger["id"], cid),
            ).fetchone()
            power = sample.get("power_w") if sample.get("power_w") is not None else (previous[0] if previous else None)
            energy = sample.get("energy_wh") if sample.get("energy_wh") is not None else (previous[1] if previous else None)
            previous_payload = json.loads(previous[2]) if previous else {}
            measured_at = sample.get("at") or observed
            power_at = measured_at if sample.get("power_w") is not None else previous_payload.get("power_observed_at")
            energy_at = measured_at if sample.get("energy_wh") is not None else previous_payload.get("energy_observed_at")
            status_at = connector.get("status_received_at")
            if not isinstance(status_at, str):
                status_at = None
            if status_at is None and previous:
                prior = previous_payload.get("connector") or {}
                if (prior.get("status") == connector.get("status")
                        and prior.get("error_code") == connector.get("error_code")):
                    status_at = previous_payload.get("status_observed_at")
            transaction = connector.get("transaction") or {}
            payload = {"charger": charger, "connector": connector,
                       "status_observed_at": status_at,
                       "power_observed_at": power_at,
                       "energy_observed_at": energy_at,
                       "last_activity_at": charger.get("last_seen")}
            status = connector.get("derived_status") or connector.get("status")
            connected = int(bool(charger.get("connected")))
            transaction_id = transaction.get("id")
            # Observation ordering is still governed by the producer export.
            # A later export is not, by itself, evidence of charger activity.
            if previous and (observed < previous[6] or (
                    (power, energy, status, connected, transaction_id, payload)
                    == (previous[0], previous[1], previous[3], previous[4],
                        previous[5], previous_payload))):
                continue
            yield (source, charger["id"], cid, status, connected, transaction_id,
                   power, energy, observed, datetime.now(timezone.utc).isoformat(),
                   json.dumps(payload, sort_keys=True))


def _unchanged_empty_page(database: Path, page: dict, observed: str) -> bool:
    """Prove a no-op using a read-only snapshot, before schema/BEGIN IMMEDIATE.

    Initial setup, schema upgrades, cursor gaps, new producer evidence and
    operator metadata changes take the ordinary atomic ingest path.
    """
    data = page["data"]
    cursor = data["cursor"]
    if (not database.is_file() or cursor["more"] or cursor["after"] != cursor["next"]
            or any(data.get(key) for key in
                   ("events", "energy", "transactions", "configuration_snapshots"))):
        return False
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True)) as db:
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not {"sources", "connector_state", "connector_ratings", "replication_changes",
                "transaction_observations", "current_transactions"}.issubset(tables):
            return False
        triggers = dict(db.execute("SELECT name,sql FROM sqlite_master WHERE type='trigger' "
                                   "AND name IN ('replicate_connector_insert','replicate_connector_update')"))
        if any("last_activity_at" not in (triggers.get(name) or "") for name in
               ("replicate_connector_insert", "replicate_connector_update")):
            return False
        row = db.execute("SELECT cursor FROM sources WHERE source_id=?", (data["source_id"],)).fetchone()
        if row is None or row[0] != cursor["after"]:
            return False
        if next(_connector_updates(db, data, observed), None) is not None:
            return False
        # Ratings are independently projected; compare explicit clears as well.
        for charger in data["status"].get("chargers", []):
            for connector in charger.get("connectors", []):
                if "rated_power_w" not in connector:
                    continue
                current = db.execute(
                    "SELECT rated_power_w,rating_scope FROM connector_ratings "
                    "WHERE source_id=? AND charger_id=? AND connector_id=?",
                    (data["source_id"], charger["id"], connector["id"])).fetchone()
                desired = (connector["rated_power_w"], connector.get("rating_scope"))
                if current != desired and not (current is None and desired == (None, None)):
                    return False
        return True


def sync_page(database: Path, page: dict[str, Any]) -> int:
    """Commit evidence, cursor and connector projections atomically.

    A status snapshot may change even when the event cursor has not advanced.
    Do not let an older producer observation overwrite a newer snapshot.
    """
    validate_export(page)
    data = page["data"]
    observed = data.get("exported_at") or datetime.now(timezone.utc).isoformat()
    if _unchanged_empty_page(database, page, observed):
        return data["cursor"]["next"]
    database.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(database) as db:
        db.execute("""CREATE TABLE IF NOT EXISTS connector_state (
            source_id TEXT NOT NULL, charger_id TEXT NOT NULL,
            connector_id INTEGER NOT NULL, status TEXT, connected INTEGER,
            transaction_id INTEGER, power_w REAL, energy_wh REAL,
            observed_at TEXT NOT NULL, synced_at TEXT NOT NULL,
            payload TEXT NOT NULL,
            PRIMARY KEY(source_id, charger_id, connector_id)
        )""")
        # Upgrade pre-existing triggers so replicated snapshots include measurement age.
        # Schema changes are committed before the atomic evidence transaction.
        for trigger in ("replicate_connector_insert", "replicate_connector_update"):
            definition = db.execute(
                "SELECT sql FROM sqlite_master WHERE type='trigger' AND name=?", (trigger,)
            ).fetchone()
            if definition and ("status_observed_at" not in definition[0] or "last_activity_at" not in definition[0]):
                db.execute('DROP TRIGGER "' + trigger + '"')
        db.executescript("""
        CREATE TRIGGER IF NOT EXISTS replicate_connector_insert
        AFTER INSERT ON connector_state BEGIN
            INSERT INTO replication_changes(source_id,kind,record_key,payload)
            VALUES (NEW.source_id,'connector',
                    NEW.charger_id || ':' || NEW.connector_id,
                    json_object('charger_id',NEW.charger_id,'connector_id',NEW.connector_id,
                        'status',NEW.status,'connected',NEW.connected,
                        'transaction_id',NEW.transaction_id,'power_w',NEW.power_w,
                        'energy_wh',NEW.energy_wh,'observed_at',NEW.observed_at, 'status_observed_at',json_extract(NEW.payload,'$.status_observed_at'), 'power_observed_at',json_extract(NEW.payload,'$.power_observed_at'), 'energy_observed_at',json_extract(NEW.payload,'$.energy_observed_at'), 'last_activity_at',json_extract(NEW.payload,'$.last_activity_at')));
        END;
        CREATE TRIGGER IF NOT EXISTS replicate_connector_update
        AFTER UPDATE ON connector_state
        WHEN OLD.observed_at != NEW.observed_at OR OLD.status IS NOT NEW.status
             OR OLD.connected IS NOT NEW.connected OR OLD.power_w IS NOT NEW.power_w
             OR OLD.energy_wh IS NOT NEW.energy_wh
             OR OLD.transaction_id IS NOT NEW.transaction_id
             OR OLD.payload IS NOT NEW.payload BEGIN
            INSERT INTO replication_changes(source_id,kind,record_key,payload)
            VALUES (NEW.source_id,'connector',
                    NEW.charger_id || ':' || NEW.connector_id,
                    json_object('charger_id',NEW.charger_id,'connector_id',NEW.connector_id,
                        'status',NEW.status,'connected',NEW.connected,
                        'transaction_id',NEW.transaction_id,'power_w',NEW.power_w,
                        'energy_wh',NEW.energy_wh,'observed_at',NEW.observed_at, 'status_observed_at',json_extract(NEW.payload,'$.status_observed_at'), 'power_observed_at',json_extract(NEW.payload,'$.power_observed_at'), 'energy_observed_at',json_extract(NEW.payload,'$.energy_observed_at'), 'last_activity_at',json_extract(NEW.payload,'$.last_activity_at')));
        END;
        """)
    def project(db: sqlite3.Connection) -> None:
        for row in _connector_updates(db, data, observed):
            db.execute("""INSERT INTO connector_state VALUES (?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(source_id,charger_id,connector_id) DO UPDATE SET
                status=excluded.status, connected=excluded.connected,
                transaction_id=excluded.transaction_id, power_w=excluded.power_w,
                energy_wh=excluded.energy_wh, observed_at=excluded.observed_at,
                synced_at=excluded.synced_at, payload=excluded.payload
                WHERE excluded.observed_at >= connector_state.observed_at""", row)
    return ingest_page(database, page, project=project)


def _retry_sqlite_contention(operation: Callable[[], Any], sleep: Callable[[float], None]) -> Any:
    """Retry only transient SQLite BUSY/LOCKED, with bounded backoff.

    Each operation owns its transaction. Its context manager rolls back a
    failed write, and sync_page reuses immutable producer evidence/cursors.
    No integrity, identity or other operational error is swallowed.
    """
    for attempt in range(4):
        try:
            return operation()
        except sqlite3.OperationalError as exc:
            code = getattr(exc, "sqlite_errorcode", None)
            if code is None or (code & 0xff) not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED) or attempt == 3:
                raise
            logging.getLogger(__name__).warning("SQLite contention during ingestion; retry %d/3", attempt + 1)
            sleep(0.25 * (2 ** attempt))


def follow(database: Path, data_dir: Path, *, interval: float = 5.0,
           limit: int = 500, once: bool = False,
           producer: Callable[..., dict[str, Any]] | None = None,
           sleep: Callable[[float], None] = time.sleep) -> None:
    """Catch up completely, then keep synchronizing. Fail visibly for systemd restart."""
    if interval <= 0 or limit < 1:
        raise ValueError("interval and limit must be positive")
    if producer is None:
        try:
            from ocpp_csms.export_contract import export_contract
        except ImportError as exc:
            raise RuntimeError("Local ocpp-csms Python package is required for --follow") from exc
        producer = export_contract
    database.parent.mkdir(parents=True, exist_ok=True)
    while True:
        # Source identity comes from producer; never infer it from hostname.
        identity = producer(data_dir, after=0, limit=1)["data"]["source_id"]
        while True:
            cursor = _retry_sqlite_contention(lambda: source_cursor(database, identity), sleep)
            page = producer(data_dir, after=cursor, limit=limit)
            if page["data"]["source_id"] != identity:
                raise ValueError("CSMS source identity changed during synchronization")
            new_cursor = _retry_sqlite_contention(lambda: sync_page(database, page), sleep)
            if new_cursor < cursor or (page["data"]["cursor"]["more"] and new_cursor == cursor):
                raise ValueError("CSMS cursor did not progress")
            if not page["data"]["cursor"]["more"]:
                break
        if once:
            return
        sleep(interval)


def current_connectors(database: Path) -> list[dict[str, Any]]:
    """Read current state only from Reports SQLite; clients calculate freshness."""
    with sqlite3.connect(f"file:{database.resolve()}?mode=ro", uri=True) as db:
        db.row_factory = sqlite3.Row
        return [{**{k: v for k, v in dict(row).items() if k != "payload"},
                 "status_observed_at": json.loads(row["payload"]).get("status_observed_at"),
                 "power_observed_at": json.loads(row["payload"]).get("power_observed_at"),
                 "energy_observed_at": json.loads(row["payload"]).get("energy_observed_at"),
                 "last_activity_at": json.loads(row["payload"]).get("last_activity_at")}
                for row in db.execute(
            "SELECT source_id,charger_id,connector_id,status,connected,transaction_id,"
            "power_w,energy_wh,observed_at,synced_at,payload FROM connector_state "
            "ORDER BY source_id,charger_id,connector_id"
        )]
