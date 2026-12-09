#!/usr/bin/env python3
"""Restore reviewed Arthexis summary metadata, never reimport transactions.

Dry-run by default; writes require matching preview and a new protected backup.
No raw RFID, archive values, or exception text in CLI output.
"""
from __future__ import annotations

import argparse
from collections import Counter
import hashlib
import hmac
import json
from pathlib import Path
import sqlite3
import sys

if __package__:
    from . import import_legacy_arthexis as legacy
else:
    import import_legacy_arthexis as legacy

FIELDS = ("rfid", "soc_start", "soc_end", "stop_reason")
PROVENANCE = "arthexis-django-sqlite-summary-v1"


def digest(value):
    return hashlib.sha256(legacy.canonical(value).encode()).hexdigest()


def text_value(value, limit):
    if value is None or value == "":
        return None
    if (not isinstance(value, str) or not 1 <= len(value) <= limit
            or value != value.strip() or any(ord(c) < 32 or ord(c) == 127 for c in value)):
        raise ValueError("Invalid archive text metadata")
    return value


def percent(value):
    if value is None:
        return None
    if type(value) not in (int, float) or not 0 <= value <= 100:
        raise ValueError("Invalid archive SoC")
    return value


def metadata(row, base, tag):
    """Accepted real session evidence; no rejected or unidentified starts."""
    auth, rejected = row["authorization_status"], row["rejected_at"]
    if auth == "rejected" or rejected:
        if base["stopped_at"] or base["historical_provenance"]["ocpp_transaction_id"]:
            raise ValueError("Conflicting rejected session evidence")
        return {}, False
    if tag == "primary" and auth != "accepted":
        raise ValueError("Unknown primary archive authorization")
    complete = base["stopped_at"] is not None
    if not complete and not base["historical_provenance"]["ocpp_transaction_id"]:
        return {}, False
    tag_value = text_value(row["rfid"], 20)
    # Do not promote an empty/all-zero sentinel into a customer RFID.
    if tag_value and set(tag_value) == {"0"}:
        tag_value = None
    return {
        "rfid": tag_value,
        "soc_start": percent(row["soc_start"]),
        "soc_end": percent(row["soc_stop"]) if complete else None,
        "stop_reason": text_value(row["stop_reason"], 64) if complete else None,
    }, not complete and row["soc_stop"] is not None


def plan(old, target, source, cp, tag):
    if tag not in legacy.LEGACY_BASES:
        raise ValueError("Unknown archive")
    if not legacy.REQUIRED_REPORTS <= legacy.tables(target):
        raise ValueError("Missing warehouse schema")
    if target.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='replicate_transaction_update'").fetchone() is None:
        raise ValueError("Missing update changefeed")
    if [r[0] for r in target.execute("SELECT source_id FROM sources ORDER BY source_id")] != [source]:
        raise ValueError("Source mismatch")
    if not set(legacy.REQUIRED_OLD) <= legacy.tables(old) or any(
            not cols <= legacy.columns(old, name) for name, cols in legacy.REQUIRED_OLD.items()):
        raise ValueError("Unsupported archive schema")
    cols = legacy.columns(old, "ocpp_transaction")
    required = {"rfid", "soc_start", "soc_stop"}
    if tag == "primary":
        required |= {"ocpp_transaction_id", "authorization_status", "rejected_at", "stop_reason"}
    if not required <= cols:
        raise ValueError("Missing archive metadata columns")
    optional = ("ocpp_transaction_id", "authorization_status", "rejected_at", "stop_reason")
    select = ["id", "charger_id", "connector_id", "meter_start", "meter_stop", "start_time", "stop_time",
              "rfid", "soc_start", "soc_stop"]
    select += [k if k in cols else "NULL AS " + k for k in optional]
    assignments = {r[0]: (r[1], r[2]) for r in old.execute(
        "SELECT id,charger_id,connector_id FROM ocpp_charger")}
    candidates = {}
    duplicates = 0
    for row in old.execute("SELECT " + ",".join(select) +
                           " FROM ocpp_transaction WHERE is_deleted=0 AND is_seed_data=0 ORDER BY id"):
        if assignments.get(row["charger_id"]) != (cp, row["connector_id"]):
            raise ValueError("Archive charger/connector mismatch")
        base = legacy.record(row, cp, source, tag)
        meta, withheld = metadata(row, base, tag)
        signature = tuple(base[k] for k in ("charger_id", "connector_id", "started_at",
                                             "stopped_at", "meter_start_wh", "meter_stop_wh"))
        if signature in candidates:
            # The original importer retained the first PK. Recycled legacy
            # OCPP IDs are not identity; never copy conflicting metadata.
            if candidates[signature][1:] != (meta, withheld):
                raise ValueError("Conflicting duplicate archive metadata")
            duplicates += 1
            continue
        candidates[signature] = (base, meta, withheld)
    rows = {}
    for r in target.execute("SELECT transaction_id,payload,fingerprint,imported_at FROM current_transactions "
                            "WHERE source_id=? AND charger_id=?", (source, cp)):
        payload = json.loads(r[1])
        if payload.get("historical_provenance", {}).get("archive_tag") == tag:
            rows[r[0]] = (r[1], r[2], r[3], payload)
    if set(rows) != {base["id"] for base, _, _ in candidates.values()}:
        raise ValueError("Archive projection coverage mismatch")
    updates = []
    evidence = []
    counts = Counter()
    for base, meta, withheld in candidates.values():
        raw, fingerprint, imported_at, payload = rows[base["id"]]
        if any(payload.get(k) != v for k, v in base.items()):
            raise ValueError("Archived identity or boundary mismatch")
        if not meta:
            counts["excluded"] += 1
            continue
        counts["eligible"] += 1
        counts["withheld_incomplete_soc_end"] += int(withheld)
        existing_provenance = payload.get("historical_metadata_provenance")
        if existing_provenance not in (None, PROVENANCE):
            raise ValueError("Conflicting metadata provenance")
        changed = {}
        for field, value in meta.items():
            prior = payload.get(field)
            alias = {"soc_start": "battery_start_pct", "soc_end": "battery_stop_pct"}.get(field)
            if alias and payload.get(alias) is not None and value is not None and payload[alias] != value:
                raise ValueError("Conflicting legacy SoC alias")
            if prior is not None and value is not None and prior != value:
                raise ValueError("Conflicting existing metadata")
            if prior is None and value is not None:
                changed[field] = value
                counts[field] += 1
        evidence.append([base["id"], raw, fingerprint, imported_at, meta, withheld])
        if changed:
            patched = {**payload, **changed, "historical_metadata_provenance": PROVENANCE}
            updates.append((base["id"], legacy.canonical(patched)))
    token = digest([source, cp, tag, sorted(evidence), duplicates, sorted(rows)])
    summary = {"source_id": source, "archive_tag": tag, "matched": len(rows),
               "duplicate_rows": duplicates, "eligible": counts["eligible"],
               "excluded": counts["excluded"], "would_update": len(updates),
               "withheld_incomplete_soc_end": counts["withheld_incomplete_soc_end"],
               "fields": {f: counts[f] for f in FIELDS}, "preview_token": token}
    return updates, summary


def refresh(archive, warehouse, source, cp, tag, *, apply=False, expect_preview=None, backup=None):
    archive, warehouse = Path(archive), Path(warehouse)
    if archive.resolve() == warehouse.resolve() or not warehouse.is_file() or warehouse.is_symlink():
        raise ValueError("Unsafe archive or warehouse")
    if apply and (backup is None or not isinstance(expect_preview, str) or len(expect_preview) != 64):
        raise ValueError("Apply requires backup and preview")
    with legacy.open_readonly(archive) as old, legacy.open_readonly(warehouse) as db:
        updates, summary = plan(old, db, source, cp, tag)
    if not apply:
        return {**summary, "status": "would_update" if updates else "unchanged"}
    if not hmac.compare_digest(summary["preview_token"], expect_preview):
        raise ValueError("Stale preview")
    if not updates:
        return {**summary, "status": "unchanged"}
    legacy.backup_database(warehouse, Path(backup))
    with sqlite3.connect(warehouse.resolve().as_uri() + "?mode=rw", uri=True, timeout=30) as db:
        db.execute("BEGIN IMMEDIATE")
        with legacy.open_readonly(archive) as old:
            updates, summary = plan(old, db, source, cp, tag)
        if not hmac.compare_digest(summary["preview_token"], expect_preview):
            raise ValueError("Stale preview after writer lock")
        before = db.execute("SELECT COALESCE(MAX(sequence),0) FROM replication_changes WHERE source_id=?", (source,)).fetchone()[0]
        for txid, payload in updates:
            cursor = db.execute("UPDATE current_transactions SET payload=?,fingerprint=? "
                                "WHERE source_id=? AND charger_id=? AND transaction_id=?",
                                (payload, hashlib.sha256(payload.encode()).hexdigest(), source, cp, txid))
            if cursor.rowcount != 1:
                raise ValueError("Missing projected transaction")
        after = db.execute("SELECT COALESCE(MAX(sequence),0) FROM replication_changes WHERE source_id=?", (source,)).fetchone()[0]
        count = db.execute("SELECT COUNT(*) FROM replication_changes WHERE source_id=? AND sequence>? AND kind='transaction'",
                           (source, before)).fetchone()[0]
        if count != len(updates):
            raise ValueError("Unexpected changefeed receipt count")
    return {**summary, "status": "updated", "updated": len(updates),
            "sequence_before": before, "sequence_after": after}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--legacy-db", type=Path, required=True)
    p.add_argument("--warehouse", type=Path, required=True)
    p.add_argument("--source-id", required=True)
    p.add_argument("--cp", required=True)
    p.add_argument("--archive-tag", choices=tuple(legacy.LEGACY_BASES), required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-preview")
    p.add_argument("--backup", type=Path)
    a = p.parse_args(argv)
    try:
        print(json.dumps(refresh(a.legacy_db, a.warehouse, a.source_id, a.cp, a.archive_tag,
                                 apply=a.apply, expect_preview=a.expect_preview, backup=a.backup), sort_keys=True))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error) as exc:
        # Archive values, paths and raw exception strings may be sensitive.
        print(json.dumps({"status": "failed", "type": type(exc).__name__}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
