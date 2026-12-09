#!/usr/bin/env python3
"""Recover exact historical stop boundaries from retained Arthexis charger logs.

Read-only by default. Explicit archive PKs, fresh preview and new backup required
for writes. Never copy a stop across accepted retry identities.
"""
from __future__ import annotations

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from decimal import Decimal, InvalidOperation
import hashlib
import hmac
import json
from pathlib import Path
import re
import sqlite3
import sys

if __package__:
    from . import import_legacy_arthexis as legacy
    from .refresh_legacy_arthexis_metadata import PROVENANCE, digest, percent, text_value
else:
    import import_legacy_arthexis as legacy
    from refresh_legacy_arthexis_metadata import PROVENANCE, digest, percent, text_value

VERSION = "arthexis-ocpp16-stop-evidence-v1"
WIRE = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d(?:\.\d+)?) (< )?(\[[234]\s*,.*)$")
MAX_LOG = 128 * 1024 * 1024
MAX_TOTAL = 256 * 1024 * 1024


def event_date(value):
    if not isinstance(value, str):
        raise ValueError("Missing event timestamp")
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError("Naive device timestamp")
    if dt.microsecond % 1000:
        raise ValueError("Submillisecond event timestamp unsupported")
    return legacy.utc_date(value)


def number(value):
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError("Invalid sample number")
    n = Decimal(str(value))
    if not n.is_finite():
        raise ValueError("Nonfinite sample")
    return n


def scan_logs(directory, cp, ids):
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", cp):
        raise ValueError("Invalid charger filename identity")
    paths = sorted(Path(directory).glob("charger." + cp + "*.log"))
    paths = [p for p in paths if re.fullmatch(
        r"charger\." + re.escape(cp) + r"(?:_+(?:[12]|all|pending))?\.log", p.name)]
    if not paths or not any(p.name == "charger." + cp + ".log" for p in paths):
        raise ValueError("Missing primary charger log")
    starts, stops, samples = defaultdict(list), defaultdict(list), defaultdict(list)
    manifests = {}
    size = 0
    for p in paths:
        if p.is_symlink() or not p.is_file() or p.stat().st_size > MAX_LOG:
            raise ValueError("Unsafe or oversized log")
        raw = p.read_bytes()
        size += len(raw)
        if len(raw) > MAX_LOG or size > MAX_TOTAL:
            raise ValueError("Log size limit")
        manifests[p.name] = hashlib.sha256(raw).hexdigest()
        pending = {}
        for line_no, line in enumerate(raw.decode("utf-8").splitlines(), 1):
            if " Connected (subprotocol=" in line:
                pending.clear()
            m = WIRE.match(line)
            if not m:
                continue
            a, _ = json.JSONDecoder().raw_decode(m[3])
            ref = [p.name, line_no, m[1]]
            if not isinstance(a, list) or len(a) < 3 or not isinstance(a[1], str):
                raise ValueError("Malformed wire message")
            kind, mid = a[:2]
            if kind == 2 and m[2] is None and len(a) == 4 and isinstance(a[3], dict):
                action, b = a[2:]
                if action == "StartTransaction":
                    pending[mid] = ("start", ref, b)
                elif action == "StopTransaction" and str(b.get("transactionId")) in ids:
                    rec = {"ref": ref, "body": b, "reply": None}
                    stops[str(b["transactionId"])].append(rec)
                    pending[mid] = ("stop", ref, rec)
                elif action == "MeterValues" and str(b.get("transactionId")) in ids:
                    samples[str(b["transactionId"])].append((ref, b))
            elif kind in (3, 4) and m[2] is not None and mid in pending:
                action, call_ref, b = pending.pop(mid)
                if action == "start" and kind == 3 and isinstance(a[2], dict):
                    tx = str(a[2].get("transactionId"))
                    if tx in ids:
                        starts[tx].append((call_ref, ref, b, a[2].get("idTagInfo", {}).get("status")))
                elif action == "stop":
                    b["reply"] = {"ref": ref, "type": "CALLRESULT" if kind == 3 else "CALLERROR"}
    return manifests, starts, stops, samples


def start_signature(row):
    return (row["connector_id"], legacy.utc_date(row["start_time"]), row["meter_start"], row["rfid"])


def verify_start(row, records):
    sig = start_signature(row)
    if not records:
        raise ValueError("No correlated accepted start")
    for _, _, body, status in records:
        if (body.get("connectorId"), event_date(body.get("timestamp")),
                body.get("meterStart"), body.get("idTag")) != sig or status != "Accepted":
            raise ValueError("Conflicting accepted start identity")
    return [[call, reply] for call, reply, _, _ in records]


def stop_evidence(row, stop_calls, meter_calls):
    if not stop_calls:
        raise ValueError("No exact stop evidence")
    values = set()
    for rec in stop_calls:
        b = rec["body"]
        if b.get("idTag") != row["rfid"]:
            raise ValueError("Stop RFID mismatch")
        meter = b.get("meterStop")
        if type(meter) is not int or meter != row["meter_stop"]:
            raise ValueError("Stop register mismatch")
        values.add((event_date(b.get("timestamp")), meter, text_value(b.get("reason"), 64)))
    if len(values) != 1:
        raise ValueError("Conflicting stop evidence")
    end, meter, reason = next(iter(values))
    start = legacy.utc_date(row["start_time"])
    begin = legacy.meter(row["meter_start"])
    if not reason or end <= start or begin is None or meter < begin:
        raise ValueError("Invalid recovered boundary or register regression")
    end_registers, soc_values, refs = set(), set(), []
    for ref, b in meter_calls:
        if b.get("connectorId") != row["connector_id"]:
            raise ValueError("Meter connector mismatch")
        for sample in b.get("meterValue", []):
            if event_date(sample.get("timestamp")) != end:
                continue
            for sv in sample.get("sampledValue", []):
                kind = sv.get("measurand")
                if kind not in ("Energy.Active.Import.Register", "SoC"):
                    continue
                if sv.get("context") != "Transaction.End":
                    continue
                value = number(sv.get("value"))
                if kind == "Energy.Active.Import.Register":
                    unit = sv.get("unit", "Wh")
                    if unit not in ("Wh", "kWh"):
                        raise ValueError("Unsupported register unit")
                    end_registers.add(value * (1000 if unit == "kWh" else 1))
                else:
                    if sv.get("unit") != "Percent" or not 0 <= value <= 100:
                        raise ValueError("Invalid SoC sample")
                    soc_values.add(value)
                if ref not in refs:
                    refs.append(ref)
    if end_registers != {Decimal(meter)}:
        raise ValueError("Missing or conflicting Transaction.End register")
    archived_soc = percent(row["soc_stop"])
    if archived_soc is None:
        if soc_values:
            raise ValueError("Unexpected SoC evidence requires review")
    elif soc_values != {Decimal(str(archived_soc))}:
        raise ValueError("Missing or conflicting Transaction.End SoC")
    return end, meter - begin, archived_soc, reason, refs


def build_plan(old, db, directory, source, cp, recover_ids, orphan_ids):
    if (not recover_ids or set(recover_ids) & set(orphan_ids)
            or len(set(recover_ids)) != len(recover_ids) or len(set(orphan_ids)) != len(orphan_ids)):
        raise ValueError("Explicit unique recovery identities required")
    if [r[0] for r in db.execute("SELECT source_id FROM sources ORDER BY source_id")] != [source]:
        raise ValueError("Source mismatch")
    if not db.execute("SELECT 1 FROM sqlite_master WHERE type='trigger' AND name='replicate_transaction_update'").fetchone():
        raise ValueError("Missing changefeed")
    rows = list(old.execute("SELECT t.*,c.charger_id AS cp,c.connector_id AS physical_connector "
                           "FROM ocpp_transaction t JOIN ocpp_charger c ON c.id=t.charger_id "
                           "WHERE t.is_deleted=0 AND t.is_seed_data=0 AND c.charger_id=?", (cp,)))
    by_pk = {r["id"]: r for r in rows}
    reviewed = set(recover_ids) | set(orphan_ids)
    if not reviewed <= by_pk.keys():
        raise ValueError("Missing archive identity")
    signatures = defaultdict(list)
    for r in rows:
        if r["authorization_status"] == "accepted" and not r["rejected_at"]:
            signatures[start_signature(r)].append(r)
    related = {r["id"]: r for pk in reviewed for r in signatures[start_signature(by_pk[pk])]}
    if not reviewed <= related.keys():
        raise ValueError("Unaccepted archive identity")
    ids = {str(r["ocpp_transaction_id"]) for r in related.values()}
    if "" in ids or "None" in ids or len(ids) != len(related):
        raise ValueError("Missing or ambiguous original transaction IDs")
    # Refuse ID reuse anywhere else in the same archived charger.
    counts = defaultdict(int)
    for r in rows:
        counts[str(r["ocpp_transaction_id"])] += 1
    if any(counts[i] != 1 for i in ids):
        raise ValueError("Reused original transaction ID")
    manifests, starts, stops, samples = scan_logs(directory, cp, ids)
    updates, evidence, previews, orphans = [], [], [], []
    for pk in sorted(reviewed):
        r = by_pk[pk]
        tx = str(r["ocpp_transaction_id"])
        if r["physical_connector"] != r["connector_id"] or r["stop_time"] is not None:
            raise ValueError("Archive is not an incomplete physical transaction")
        base = legacy.record(r, cp, source, "primary")
        row = db.execute("SELECT payload,fingerprint,imported_at FROM current_transactions "
                         "WHERE source_id=? AND charger_id=? AND transaction_id=?",
                         (source, cp, base["id"])).fetchone()
        if row is None:
            raise ValueError("Missing retained projection")
        payload = json.loads(row[0])
        if payload.get("rfid") != r["rfid"] or not r["rfid"] or payload.get("historical_metadata_provenance") != PROVENANCE:
            raise ValueError("Unverified historical metadata")
        start_refs = verify_start(r, starts[tx])
        evidence.append([pk, *row])
        if pk in orphan_ids:
            if any(payload.get(k) != v for k, v in base.items()):
                raise ValueError("Orphan projection drift")
            if stops[tx] or samples[tx]:
                raise ValueError("Orphan has direct evidence; separate review required")
            siblings = []
            for sib in signatures[start_signature(r)]:
                if sib["id"] == pk:
                    continue
                if sib["physical_connector"] != sib["connector_id"]:
                    raise ValueError("Retry sibling connector mismatch")
                sid = str(sib["ocpp_transaction_id"])
                verify_start(sib, starts[sid])
                if stops[sid]:
                    # Completed sibling is already projected; never copy its
                    # consumption to this abandoned accepted retry identity.
                    sbase = legacy.record(sib, cp, source, "primary")
                    if not sbase["stopped_at"]:
                        raise ValueError("Unreconciled retry stop")
                    se, energy, _, _, _ = stop_evidence(sib, stops[sid], samples[sid])
                    if se != sbase["stopped_at"] or energy != sbase["energy_wh"]:
                        raise ValueError("Retry sibling boundary conflict")
                    srow = db.execute("SELECT payload FROM current_transactions WHERE source_id=? "
                                      "AND charger_id=? AND transaction_id=?", (source, cp, sbase["id"])).fetchone()
                    if not srow or any(json.loads(srow[0]).get(k) != v for k,v in sbase.items()):
                        raise ValueError("Missing or conflicting completed sibling")
                    evidence.append(["sibling", sib["id"], srow[0]])
                    siblings.append(sib["id"])
            orphans.append({"archive_pk": pk, "classification": "completed_retry_sibling" if siblings else "unresolved_start_retry",
                            "completed_siblings": siblings, "accepted_start_count": len(signatures[start_signature(r)])})
            continue
        if len(signatures[start_signature(r)]) != 1:
            raise ValueError("Recovery overlaps another accepted start")
        end, energy, soc, reason, refs = stop_evidence(r, stops[tx], samples[tx])
        provenance = {"version": VERSION, "start_refs": start_refs,
                      "stop_refs": [{"call": x["ref"], "reply": x["reply"]} for x in stops[tx]],
                      "end_sample_refs": refs, "log_sha256": manifests,
                      "event_time": "charger_payload_utc", "receipt_time": "original_log_wall_clock"}
        changed = {"stopped_at": end, "energy_wh": energy, "state": "completed",
                   "quality": {"active": False, "incomplete": False, "missing_meter": False},
                   "stop_reason": reason, "historical_stop_provenance": provenance}
        if soc is not None:
            changed["soc_end"] = soc
        if payload.get("battery_stop_pct") is not None and payload["battery_stop_pct"] != soc:
            raise ValueError("Conflicting existing SoC alias")
        if payload.get("soc_end") is not None and payload["soc_end"] != soc:
            raise ValueError("Conflicting existing SoC")
        expected = {**base, **changed}
        if payload.get("historical_stop_provenance") is not None:
            if any(payload.get(k) != v for k,v in expected.items()):
                raise ValueError("Recovered projection drift")
        else:
            if any(payload.get(k) != v for k,v in base.items()) or payload.get("stop_reason") not in (None, reason):
                raise ValueError("Archived boundary mismatch")
            updates.append((base["id"], legacy.canonical({**payload, **changed})))
        previews.append({"archive_pk": pk, "stopped_at": end, "energy_wh": energy, "soc_end": soc,
                         "evidence": provenance,
                         "stop_calls": len(stops[tx]), "acknowledged": any(
                             x["reply"] and x["reply"]["type"] == "CALLRESULT" for x in stops[tx])})
    token = digest([VERSION, source, cp, sorted(recover_ids), sorted(orphan_ids),
                    manifests, evidence, updates, orphans])
    return updates, {"preview_token": token, "would_update": len(updates),
                     "recoveries": previews, "orphan_audit": orphans, "log_sha256": manifests}


def refresh(archive, warehouse, directory, source, cp, recover_ids, orphan_ids=(), *,
            apply=False, expect_preview=None, backup=None):
    archive, warehouse = Path(archive), Path(warehouse)
    if archive.resolve() == warehouse.resolve():
        raise ValueError("Unsafe database identity")
    if apply and (backup is None or not isinstance(expect_preview, str) or len(expect_preview) != 64):
        raise ValueError("Apply requires fresh preview and backup")
    def plan(db):
        with closing(legacy.open_readonly(archive)) as old:
            return build_plan(old, db, directory, source, cp, recover_ids, orphan_ids)
    with closing(legacy.open_readonly(warehouse)) as db:
        updates, summary = plan(db)
    if not apply:
        return {**summary, "status": "would_update" if updates else "unchanged"}
    if not hmac.compare_digest(summary["preview_token"], expect_preview):
        raise ValueError("Stale preview")
    if not updates:
        return {**summary, "status": "unchanged"}
    backup = Path(backup)
    if backup.parent.stat().st_mode & 0o077:
        raise ValueError("Backup directory must be private")
    legacy.backup_database(warehouse, backup)
    with closing(sqlite3.connect(warehouse.resolve().as_uri() + "?mode=rw", uri=True, timeout=30)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        updates, summary = plan(db)
        if not hmac.compare_digest(summary["preview_token"], expect_preview):
            raise ValueError("Stale preview after writer lock")
        before = db.execute("SELECT COALESCE(MAX(sequence),0) FROM replication_changes WHERE source_id=?", (source,)).fetchone()[0]
        for txid, encoded in updates:
            c = db.execute("UPDATE current_transactions SET payload=?,fingerprint=? "
                           "WHERE source_id=? AND charger_id=? AND transaction_id=?",
                           (encoded, hashlib.sha256(encoded.encode()).hexdigest(), source, cp, txid))
            if c.rowcount != 1:
                raise ValueError("Missing projected transaction")
        receipts = db.execute("SELECT kind,record_key,payload FROM replication_changes WHERE source_id=? AND sequence>? ORDER BY sequence",
                              (source, before)).fetchall()
        if receipts != [("transaction", f"{cp}:{txid}", encoded) for txid, encoded in updates]:
            raise ValueError("Unexpected changefeed receipts")
        after = db.execute("SELECT COALESCE(MAX(sequence),0) FROM replication_changes WHERE source_id=?", (source,)).fetchone()[0]
    return {**summary, "status": "updated", "updated": len(updates), "sequence_before": before, "sequence_after": after}


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--legacy-db", required=True, type=Path)
    p.add_argument("--warehouse", required=True, type=Path)
    p.add_argument("--logs", required=True, type=Path)
    p.add_argument("--source-id", required=True)
    p.add_argument("--cp", required=True)
    p.add_argument("--recover", required=True, type=int, nargs="+")
    p.add_argument("--orphans", type=int, nargs="*", default=[])
    p.add_argument("--apply", action="store_true")
    p.add_argument("--expect-preview")
    p.add_argument("--backup", type=Path)
    a = p.parse_args(argv)
    try:
        print(json.dumps(refresh(a.legacy_db, a.warehouse, a.logs, a.source_id, a.cp, a.recover, a.orphans,
                                 apply=a.apply, expect_preview=a.expect_preview, backup=a.backup), sort_keys=True))
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, InvalidOperation) as exc:
        print(json.dumps({"status": "failed", "type": type(exc).__name__}), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
