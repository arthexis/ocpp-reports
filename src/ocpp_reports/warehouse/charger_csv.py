"""Read-only, source-scoped charger CSV projection from the Reports warehouse.

This projection includes all currently recorded sessions, not the HTML page size.
Local transaction snapshots take precedence over Collector replicas by identity.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from ..csv_rendering import _safe
from ..reports.vendor_common import HEADERS, writer_buffer, local_date

CSV_PROFILES = frozenset({"vendor", "vendor-csv"})
CHARGER_HEADERS = (*HEADERS[:-1], "RFID")


def charger_transactions(database: str | Path, *, source_id: str, charger_id: str,
                         transaction_id: int | None = None, linked=None
                         ) -> tuple[list[dict], str] | None:
    """Return (deduplicated sessions, location) or None for an unknown identity.

    When transaction_id is supplied, query only that session and return None
    if it does not exist, even when the charger itself is known.

    Authorization is enforced by the HTTP route before this function is called.
    Every SQL read is constrained to the exact source and charger; no paging or
    writes are performed. A malformed projection fails closed rather than
    emitting another charger's data.
    """
    if linked and transaction_id is None and (source_id, charger_id) in linked.links:
        combined = []
        location = None
        for member in linked.links[source_id, charger_id]:
            found = charger_transactions(database, source_id=member, charger_id=charger_id)
            if found is None:
                continue
            rows, label = found
            if member == source_id:
                location = label
            combined.extend(row for row in rows
                            if (member, charger_id, row["id"]) not in linked.excluded)
        combined.sort(key=_end_date_key, reverse=True)
        return (combined, location) if location is not None or combined else None
    path = Path(database).resolve()
    if not path.is_file():
        raise FileNotFoundError(path)
    with sqlite3.connect(f"file:{path}?mode=ro", uri=True) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        by_id: dict[int, dict] = {}

        local = ("current_transactions" if "current_transactions" in tables
                 else "transaction_observations" if "transaction_observations" in tables
                 else None)
        if local:
            rows = db.execute(
                "SELECT transaction_id,payload FROM " + local
                + " WHERE source_id=? AND charger_id=?"
                + (" AND transaction_id=?" if transaction_id is not None else "")
                + " ORDER BY transaction_id,page_next DESC,page_after DESC,rowid DESC",
                (source_id, charger_id) if transaction_id is None
                else (source_id, charger_id, transaction_id))
            for tx_id, payload in rows:
                transaction = json.loads(payload)
                _check_identity(transaction, charger_id, tx_id)
                by_id.setdefault(tx_id, transaction)

        if "collector_latest" in tables:
            rows = db.execute(
                "SELECT payload FROM collector_latest"
                " WHERE source_id=? AND kind='transaction'"
                " AND json_extract(payload,'$.charger_id')=?"
                + (" AND json_extract(payload,'$.id')=?" if transaction_id is not None else "")
                + " ORDER BY record_key",
                (source_id, charger_id) if transaction_id is None
                else (source_id, charger_id, transaction_id))
            for (payload,) in rows:
                transaction = json.loads(payload)
                tx_id = _check_identity(transaction, charger_id, transaction_id)
                by_id.setdefault(tx_id, transaction)

        historical = []
        if transaction_id is None and "history_evidence" in tables:
            from ..history import projection
            historical = [json.loads(p) for p, in db.execute(
                "SELECT payload FROM (" + projection(db, tables, "t.source_id=? AND t.charger_id=?") + ")",
                (source_id, charger_id))]
        if transaction_id is not None and not by_id:
            return None

        found = bool(by_id or historical)
        if not found and "connector_state" in tables:
            found = db.execute(
                "SELECT 1 FROM connector_state WHERE source_id=? AND charger_id=? LIMIT 1",
                (source_id, charger_id)).fetchone() is not None
        if not found and "events" in tables:
            found = db.execute(
                "SELECT 1 FROM events WHERE source_id=?"
                " AND json_extract(payload,'$.charger_id')=? LIMIT 1",
                (source_id, charger_id)).fetchone() is not None
        if not found and "collector_latest" in tables:
            found = db.execute(
                "SELECT 1 FROM collector_latest WHERE source_id=?"
                " AND kind IN ('connector','event')"
                " AND json_extract(payload,'$.charger_id')=? LIMIT 1",
                (source_id, charger_id)).fetchone() is not None
        if not found:
            return None

        from ..charger_locations import resolved_location
        location = resolved_location(db, tables, source_id, charger_id)
    transactions = [by_id[key] for key in sorted(by_id)
                    if transaction_id is not None or not _legacy_placeholder(by_id[key])]
    # Stable ID tie break; keep undated ends below dated ends but order
    # unfinished sessions by their actual start instant, newest first.
    transactions.extend(historical)
    transactions.sort(key=_end_date_key, reverse=True)
    return transactions, location


def _end_date_key(tx: dict) -> tuple[int, datetime]:
    end = tx.get("stopped_at")
    value = end or tx.get("started_at")
    if not value:
        return 0, datetime.min.replace(tzinfo=timezone.utc)
    # Match local_date's parsing, but compare instants rather than the
    # displayed local clock (which can repeat at daylight-saving boundaries).
    return (2 if end else 1,
            datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc))


def _legacy_placeholder(tx: dict) -> bool:
    """Exclude evidence-free Django import placeholders from bulk charging CSV.

    Do not infer duplicates from dates, IDs, or missing energy alone. Keep the
    stored record and individual transaction export for audit and diagnostics.
    """
    provenance = tx.get("historical_provenance")
    quality = tx.get("quality")
    return (
        isinstance(provenance, dict)
        and provenance.get("producer") == "arthexis-django-sqlite"
        and provenance.get("table") == "ocpp_transaction"
        and provenance.get("archive_tag") == "primary"
        and provenance.get("ocpp_transaction_id") == ""
        and tx.get("state") == "incomplete"
        and tx.get("active") is False
        and isinstance(quality, dict)
        and quality.get("active") is False
        and quality.get("incomplete") is True
        and quality.get("missing_meter") is True
        and all(tx.get(field) is None for field in (
            "meter_start_wh", "meter_stop_wh", "energy_wh", "stopped_at",
            "start_event_at", "start_received_at", "stop_event_at",
            "stop_received_at", "soc_start", "soc_end", "battery_start_pct",
            "battery_stop_pct", "live_energy_wh",
        ))
        and not any(tx.get(field) for field in (
            "rfid", "meter_sample_times", "stop_reason",
        ))
    )


def _check_identity(transaction: dict, charger_id: str, expected_id: int | None = None) -> int:
    if not isinstance(transaction, dict) or transaction.get("charger_id") != charger_id:
        raise ValueError("Inconsistent charger transaction projection")
    tx_id = transaction.get("id")
    if type(tx_id) is not int or (expected_id is not None and tx_id != expected_id):
        raise ValueError("Inconsistent transaction identity")
    return tx_id


def _soc(tx: dict, canonical: str, legacy: str) -> object:
    value = tx.get(canonical)
    return tx.get(legacy) if value is None else value


def render_charger_csv(transactions: list[dict], *, location: str, timezone: str,
                       profile: str) -> str:
    """Nine report columns plus RFID, in local or ISO date format."""
    if profile not in CSV_PROFILES:
        raise ValueError("Unsupported charger CSV profile")
    zone = ZoneInfo(timezone)
    iso = profile == "vendor-csv"
    output, writer = writer_buffer(CHARGER_HEADERS)
    for tx in transactions:
        values = [
            location + " [IOCharger historical]" if tx.get("state") == "historical" else location,
            tx.get("connector_id"),
            local_date(tx.get("started_at"), zone, iso=iso),
            local_date(tx.get("stopped_at"), zone, iso=iso),
            tx.get("meter_start_wh"),
            tx.get("meter_stop_wh"),
            tx.get("energy_wh"),
            _soc(tx, "soc_start", "battery_start_pct"),
            _soc(tx, "soc_end", "battery_stop_pct"),
            tx.get("rfid"),
        ]
        # Tenant-owned location and RFID must remain spreadsheet-safe.
        writer.writerow([_safe(value) for value in values])
    return output.getvalue()
