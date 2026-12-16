"""Local-only, repeatable, source-scoped collector maintenance.

Hold acquisition shares the batch writer lock: on return, earlier batches have
committed and later batches cannot write. All collector workers must run the
hold-aware release before using this tool. Coordination receipts and release
authorization remain operator gates; this module never starts a forwarder.
"""
from __future__ import annotations

import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import sqlite3

from .warehouse.collector_schema import ensure_collector_schema
from .charger_locations import DEFAULTS as SOURCE_LOCATION_TABLE

DATA_TABLES = ("collector_changes", "collector_latest", "collector_cursors")
OPTIONAL_HISTORY_TABLES = ("collector_meter_samples", "collector_meter_enrichments", "collector_configuration_snapshots", "collector_configuration_enrichments")
HOLD_TABLE = "collector_source_holds"
RECEIPT_TABLE = "collector_receipts"
LOCATION_TABLE = "collector_charger_locations"
CUSTOMER_TABLE = "report_customers"
SITE_TABLE = "report_sites"
SITE_ASSIGNMENT_TABLE = "report_site_assignments"
LOCAL_COLUMNS = {
    "sources": ["source_id", "cursor", "last_ingested_at"],
    "events": ["source_id", "event_id", "payload"],
    "energy_samples": ["source_id", "event_id", "sample_index", "payload"],
    "configuration_snapshots": ["source_id", "charger_id", "source_event_id", "at", "payload"],
    "configuration_enrichments": ["source_id", "source_event_id", "payload"],
    "sample_enrichments": ["source_id", "event_id", "sample_index", "payload"],
    "meter_replication_sources": ["source_id", "enabled"],
    "current_transactions": ["source_id", "charger_id", "transaction_id", "page_after",
                             "page_next", "fingerprint", "payload", "imported_at"],
    "transaction_observations": ["source_id", "charger_id", "transaction_id", "page_after",
                                 "page_next", "fingerprint", "payload", "imported_at"],
    "replication_changes": ["sequence", "source_id", "kind", "record_key", "payload"],
    "connector_ratings": ["source_id", "charger_id", "connector_id", "rated_power_w", "rating_scope"],
    "connector_state": ["source_id", "charger_id", "connector_id", "status", "connected",
                        "transaction_id", "power_w", "energy_wh", "observed_at",
                        "synced_at", "payload"],
}
LOCAL_TRIGGERS = {
    "replicate_event_insert": "events",
    "replicate_configuration_snapshot_insert": "configuration_snapshots",
    "replicate_configuration_enrichment_insert": "configuration_enrichments",
    "replicate_energy_sample_insert": "energy_samples",
    "replicate_sample_enrichment_insert": "sample_enrichments",
    "replicate_transaction_insert": "current_transactions",
    "replicate_transaction_update": "current_transactions",
    "replicate_rating_insert": "connector_ratings",
    "replicate_rating_update": "connector_ratings",
    "replicate_connector_insert": "connector_state",
    "replicate_connector_update": "connector_state",
}


def _connect(database: Path, *, readonly: bool = False) -> sqlite3.Connection:
    # mode=rw refuses accidental creation or a mistyped database path.
    mode = "ro" if readonly else "rw"
    db = sqlite3.connect(database.resolve().as_uri() + f"?mode={mode}", uri=True, timeout=30)
    if readonly:
        db.execute("PRAGMA query_only=ON")
    return db


def _schema(db: sqlite3.Connection) -> tuple:
    return (db.execute("PRAGMA user_version").fetchone()[0],
            db.execute("SELECT type,name,tbl_name,sql FROM sqlite_master "
                       "WHERE name NOT LIKE 'sqlite_%' ORDER BY type,name").fetchall())


def _check_schema(db: sqlite3.Connection, *, legacy_status: bool = False) -> None:
    tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
              if not r[0].startswith("sqlite_")}
    required = set(DATA_TABLES) | (set() if legacy_status else {HOLD_TABLE})
    allowed = {*DATA_TABLES, *OPTIONAL_HISTORY_TABLES, HOLD_TABLE,
               RECEIPT_TABLE, LOCATION_TABLE, SOURCE_LOCATION_TABLE, CUSTOMER_TABLE, SITE_TABLE,
               SITE_ASSIGNMENT_TABLE, *LOCAL_COLUMNS}
    if not required.issubset(tables) or tables - allowed:
        raise ValueError("Unrecognized collector tables; reset requires schema review")
    local_tables = tables.intersection(LOCAL_COLUMNS)
    if local_tables and not (set(LOCAL_COLUMNS) -
                             {"connector_state", "connector_ratings", "sample_enrichments", "meter_replication_sources", "configuration_snapshots", "configuration_enrichments"}).issubset(local_tables):
        raise ValueError("Incomplete local ingestion schema; reset requires schema review")
    for name, table in db.execute("SELECT name,tbl_name FROM sqlite_master WHERE type='trigger'"):
        # Local ingestion triggers cannot fire on collector-only deletions.
        # Collector triggers and unknown local triggers still fail closed.
        if LOCAL_TRIGGERS.get(name) != table:
            raise ValueError("Collector triggers require reset review")
    expected = {
        "collector_changes": ["source_id", "sequence", "kind", "record_key", "payload"],
        "collector_latest": ["source_id", "kind", "record_key", "sequence", "payload"],
        "collector_cursors": ["source_id", "sequence"],
        **({OPTIONAL_HISTORY_TABLES[0]: ["source_id", "event_id", "sample_index",
                                        "charger_id", "connector_id", "transaction_id",
                                        "observed_at", "payload"]}
           if OPTIONAL_HISTORY_TABLES[0] in tables else {}),
        **({OPTIONAL_HISTORY_TABLES[1]: ["source_id", "event_id", "sample_index",
                                        "payload"]}
           if OPTIONAL_HISTORY_TABLES[1] in tables else {}),
        **({OPTIONAL_HISTORY_TABLES[2]: ["source_id", "charger_id", "source_event_id",
                                        "at", "payload"]}
           if OPTIONAL_HISTORY_TABLES[2] in tables else {}),
        **({OPTIONAL_HISTORY_TABLES[3]: ["source_id", "source_event_id", "payload"]}
           if OPTIONAL_HISTORY_TABLES[3] in tables else {}),
        HOLD_TABLE: ["source_id", "held_at"],
        **({RECEIPT_TABLE: ["source_id", "received_at", "sequence"]} if RECEIPT_TABLE in tables else {}),
        **({LOCATION_TABLE: ["source_id", "charger_id", "location"]} if LOCATION_TABLE in tables else {}),
        **({SOURCE_LOCATION_TABLE: ["source_id", "location"]} if SOURCE_LOCATION_TABLE in tables else {}),
        **({CUSTOMER_TABLE: ["customer_id", "customer_name"]} if CUSTOMER_TABLE in tables else {}),
        **({SITE_TABLE: ["site_id", "customer_id", "location_name", "address",
                         "branch_phone", "contact_name", "contact_phone", "timezone",
                         "contact_hours"]} if SITE_TABLE in tables else {}),
        **({SITE_ASSIGNMENT_TABLE: ["source_id", "charger_id", "site_id"]}
           if SITE_ASSIGNMENT_TABLE in tables else {}),
        **{table: LOCAL_COLUMNS[table] for table in local_tables},
    }
    for table, columns in expected.items():
        if legacy_status and table == HOLD_TABLE and table not in tables:
            continue
        if [r[1] for r in db.execute(f'PRAGMA table_info("{table}")')] != columns:
            raise ValueError("Unrecognized collector columns; reset requires schema review")
        if db.execute(f'PRAGMA foreign_key_list("{table}")').fetchone():
            raise ValueError("Foreign keys require reset review")


def _digest(db: sqlite3.Connection, source: str | None = None) -> str:
    """Stable logical digest, independent of SQLite file layout and row order."""
    result = hashlib.sha256()
    tables = sorted(r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")
                    if not r[0].startswith("sqlite_") or r[0] == "sqlite_sequence")
    for table in tables:
        result.update(table.encode())
        count = len(db.execute(f'PRAGMA table_info("{table}")').fetchall())
        order = ",".join(str(i) for i in range(1, count + 1))
        query = f'SELECT * FROM "{table}"'
        params = ()
        if source is not None and table not in {"sqlite_sequence", CUSTOMER_TABLE, SITE_TABLE, SOURCE_LOCATION_TABLE}:
            query += " WHERE source_id<>?"
            params = (source,)
        for row in db.execute(query + " ORDER BY " + order, params):
            result.update(json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode())
            result.update(b"\n")
    return result.hexdigest()


def _status(db: sqlite3.Connection, source: str) -> dict:
    holds_exist = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                            (HOLD_TABLE,)).fetchone()
    return {"source_id": source,
            "held": bool(holds_exist and db.execute(f"SELECT 1 FROM {HOLD_TABLE} WHERE source_id=?",
                                    (source,)).fetchone()),
            "rows": {table: db.execute(f"SELECT COUNT(*) FROM {table} WHERE source_id=?",
                                       (source,)).fetchone()[0]
                     for table in (*DATA_TABLES, *OPTIONAL_HISTORY_TABLES)
                     if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                                   (table,)).fetchone()},
            "cursor": next((r[0] for r in db.execute(
                "SELECT sequence FROM collector_cursors WHERE source_id=?", (source,))), None)}


def maintain(database: Path, source: str, action: str, backup: Path | None = None) -> dict:
    if not source.strip() or action not in {"status", "hold", "release", "reset"}:
        raise ValueError("Explicit nonempty source and valid action required")
    if action == "status":
        with closing(_connect(database, readonly=True)) as db:
            db.execute("BEGIN")
            _check_schema(db, legacy_status=True)
            return _status(db, source)
    with closing(_connect(database)) as db, db:
        if action == "hold":
            ensure_collector_schema(db)
            db.commit()
        db.execute("BEGIN IMMEDIATE")
        _check_schema(db)
        if action == "hold":
            db.execute(f"INSERT OR IGNORE INTO {HOLD_TABLE} VALUES (?,?)",
                       (source, datetime.now(timezone.utc).isoformat()))
        elif action == "release":
            db.execute(f"DELETE FROM {HOLD_TABLE} WHERE source_id=?", (source,))
        else:
            if not _status(db, source)["held"]:
                raise ValueError("Source must be held before reset")
            for table in LOCAL_COLUMNS:
                if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                              (table,)).fetchone() and db.execute(
                        f"SELECT 1 FROM {table} WHERE source_id=? LIMIT 1", (source,)).fetchone():
                    raise ValueError("Source has locally ingested evidence; coordinated local reseed required")
            if backup is None:
                raise ValueError("A new private backup path is required")
            if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise ValueError("Collector integrity check failed")
            before = _status(db, source)
            signature, other_sources, all_rows = _schema(db), _digest(db, source), _digest(db)
            # The reserved writer lock prevents ALL collector writes during the
            # backup, verification and deletion. A separate reader can back up
            # the last committed state without backing up a write transaction.
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(fd)
            with closing(_connect(database, readonly=True)) as original:
                with closing(sqlite3.connect(backup)) as snapshot:
                    original.backup(snapshot)
                    if snapshot.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                        raise ValueError("Backup integrity check failed")
                    if _schema(snapshot) != signature or _digest(snapshot) != all_rows:
                        raise ValueError("Backup does not match locked collector state")
            with backup.open("rb") as stream:
                os.fsync(stream.fileno())
            parent_fd = os.open(backup.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(parent_fd)
            finally:
                os.close(parent_fd)
            for table in (*DATA_TABLES, *OPTIONAL_HISTORY_TABLES, RECEIPT_TABLE):
                if not db.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
                ).fetchone():
                    continue
                db.execute(f"DELETE FROM {table} WHERE source_id=?", (source,))
            after = _status(db, source)
            if any(after["rows"].values()) or not after["held"]:
                raise ValueError("Source reset verification failed")
            if _schema(db) != signature or _digest(db, source) != other_sources:
                raise ValueError("Reset changed schema or another source")
            return {"status": "source_reset_held", "before": before, "after": after,
                    "backup": str(backup), "backup_verified": True,
                    "other_sources_unchanged": True}
        return _status(db, source)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("status", "hold", "reset", "release"))
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--source", required=True)
    parser.add_argument("--backup", type=Path)
    args = parser.parse_args()
    try:
        result = maintain(args.database, args.source, args.action, args.backup)
    except (ValueError, OSError, sqlite3.Error) as exc:
        parser.exit(1, f"Collector maintenance failed: {exc}\n")
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
