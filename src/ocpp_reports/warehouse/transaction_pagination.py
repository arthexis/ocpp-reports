"""Read-only SQL pagination of local and replicated transaction projections.

The source allowlist is enforced in SQLite before filters, counts or selection.
Only selected transaction payloads are JSON-decoded by Python. No schema
change, cursor advance, or write operation is needed.
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

from ..dashboard_charger_scope import ChargerScope, scope_predicate
from ..charger_locations import location_sql


def _local_day(value: object, zone: ZoneInfo) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(zone).date().isoformat()
    except (ValueError, OverflowError):
        return None


def _card_locations(db, tables, identities):
    """Resolve configured location by source and charger, never source as fallback."""
    locations = {}
    identities = sorted(set(identities))
    for offset in range(0, len(identities), 200):
        batch = identities[offset:offset + 200]
        predicate = " OR ".join("(a.source_id=? AND a.charger_id=?)" for _ in batch)
        values = [value for identity in batch for value in identity]
        if "collector_source_locations" in tables:
            sources = sorted({source for source, _ in batch})
            defaults = dict(db.execute(
                "SELECT source_id,location FROM collector_source_locations WHERE source_id IN ("
                + ",".join("?" for _ in sources) + ")", sources))
            locations.update({identity: defaults[identity[0]] for identity in batch
                              if identity[0] in defaults})
        if "collector_charger_locations" in tables:
            locations.update({
                (r[0], r[1]): r[2] for r in db.execute(
                    "SELECT a.source_id,a.charger_id,a.location FROM collector_charger_locations a WHERE "
                    + predicate, values)
            })
        if {"report_sites", "report_site_assignments"}.issubset(tables):
            locations.update({
                (r[0], r[1]): r[2] for r in db.execute(
                    "SELECT a.source_id,a.charger_id,s.location_name FROM report_site_assignments a"
                    " JOIN report_sites s ON s.site_id=a.site_id"
                    " WHERE s.location_name IS NOT NULL AND TRIM(s.location_name)<>'' AND ("
                    + predicate + ")", values)
            })
    return {key: label if isinstance(label, str) and label.strip()
            and label.strip() != key[0] else None for key, label in locations.items()}


def transaction_page(
    db: sqlite3.Connection, tables: set[str], *,
    source_id: str | None, charger_id: str | None,
    allowed_source_ids: tuple[str, ...] | None,
    term: str, status: str, location: str,
    date_from: str, date_to: str, zone: str,
    view: str, page: int, page_size: int = 20, connector_id: int | None = None,
    card_summary: bool = False, rfid: str | None = None, card_history: bool = False,
    others: bool = False, allowed_chargers: ChargerScope = None,
    history_sources: tuple[str, ...] = (), excluded=(),
) -> dict:
    if view not in ("success", "failed", "all", "active"):
        raise ValueError("Invalid transaction view")
    if page < 1 or page_size not in (10, 20):
        raise ValueError("Invalid transaction page")
    if connector_id is not None and (type(connector_id) is not int or connector_id < 0):
        raise ValueError("Invalid connector ID")
    if allowed_source_ids is not None and not allowed_source_ids:
        raise ValueError("Source allowlist must not be empty")
    for day in (date_from, date_to):
        if day:
            datetime.strptime(day, "%Y-%m-%d")
    if date_from and date_to and date_from > date_to:
        raise ValueError("Date range start must not exceed end")
    timezone = ZoneInfo(zone)
    if others and rfid is not None:
        raise ValueError("RFID and Otros are mutually exclusive")
    db.create_function("dashboard_rfid", 1, lambda s: s if isinstance(s, str) and s.strip() else None)
    db.create_function("dashboard_casefold", 1, lambda s: str(s or "").casefold())
    db.create_function("dashboard_local_day", 1, lambda s: _local_day(s, timezone))

    source_predicates, source_args = [], []
    if allowed_source_ids is not None:
        source_predicates.append("t.source_id IN (" + ",".join("?" * len(allowed_source_ids)) + ")")
        source_args.extend(allowed_source_ids)
    if history_sources:
        if not charger_id or not source_id or history_sources[0] != source_id:
            raise ValueError("Charger history requires a matching current pair")
        source_predicates.append("t.source_id IN (" + ",".join("?" * len(history_sources)) + ")")
        source_args.extend(history_sources)
    elif source_id:
        source_predicates.append("t.source_id=?")
        source_args.append(source_id)
    if charger_id:
        source_predicates.append("t.charger_id=?")
        source_args.append(charger_id)
    if allowed_chargers is not None:
        predicate, params = scope_predicate(allowed_chargers, "t.source_id", "t.charger_id")
        source_predicates.append(predicate)
        source_args.extend(params)
    source_clause = " AND ".join(source_predicates) if source_predicates else "1=1"

    # CTE covers only current projection rows, not the large event/change log.
    # The local projection wins for an identical (source, charger, transaction)
    # when a warehouse serves both its local source and the central collector.
    branches = []
    args = []
    if "current_transactions" in tables:
        branches.append(
            "SELECT t.source_id,t.charger_id,t.transaction_id AS tx_id,t.payload,"
            " t.imported_at AS fallback_time FROM current_transactions t WHERE " + source_clause
        )
        args.extend(source_args)
    if "collector_latest" in tables:
        remote_clause = " AND ".join([
            "t.kind='transaction'",
            source_clause,
        ])
        if "current_transactions" in tables:
            remote_clause += (
                " AND NOT EXISTS (SELECT 1 FROM current_transactions l"
                " WHERE l.source_id=t.source_id AND l.charger_id=json_extract(t.payload,'$.charger_id')"
                " AND l.transaction_id=json_extract(t.payload,'$.id'))"
            )
        # 'charger_id' is stored in the remote JSON payload, not a column.
        remote_source_clause = source_clause.replace("t.charger_id", "json_extract(t.payload,'$.charger_id')")
        remote_clause = remote_clause.replace(source_clause, remote_source_clause, 1)
        branches.append(
            "SELECT t.source_id,json_extract(t.payload,'$.charger_id') AS charger_id,"
            " json_extract(t.payload,'$.id') AS tx_id,t.payload,"
            " '' AS fallback_time FROM collector_latest t WHERE " + remote_clause
        )
        args.extend(source_args)
    if "history_evidence" in tables:
        from ..history import projection
        branches.append("SELECT * FROM (" + projection(db, tables) + ") t WHERE " + source_clause)
        args.extend(source_args)
    if not branches:
        return {"cards": [], "card_points": [], "transactions": [], "counts": {"all": 0, "success": 0, "failed": 0, "active": 0},
                "page": 1, "pages": 1, "total": 0}

    location_join, location_expression = location_sql(tables, "x.source_id", "x.charger_id")
    # Keep the established casefold substring and date-overlap semantics.
    filters, filter_args = [], []
    if excluded:
        db.create_function("dashboard_duplicate", 3, lambda s, c, tx: (s, c, tx) in excluded)
        filters.append("NOT dashboard_duplicate(x.source_id,x.charger_id,x.tx_id)")
    term = term.casefold().strip()
    status = status.casefold().strip()
    location = location.casefold().strip()
    if term:
        filters.append(
            "(instr(dashboard_casefold(x.source_id),?)>0 OR"
            " instr(dashboard_casefold(x.charger_id),?)>0 OR"
            " instr(dashboard_casefold(" + location_expression + "),?)>0 OR"
            " instr(dashboard_casefold(json_extract(x.payload,'$.state')),?)>0)"
        )
        filter_args.extend([term] * 4)
    tag_expression = ("CASE WHEN json_type(x.payload,'$.rfid')='text'"
                      " THEN dashboard_rfid(json_extract(x.payload,'$.rfid')) END")
    if others:
        filters.append("(" + tag_expression + ") IS NULL")
    elif rfid is not None:
        filters.append("(" + tag_expression + ")=?")
        filter_args.append(rfid)
    if connector_id is not None:
        # Filter before counts and LIMIT on *both* local and replicated rows.
        # Require JSON integer to avoid coercing arbitrary strings to C0.
        filters.append("json_type(x.payload,'$.connector_id')='integer' AND "
                       "json_extract(x.payload,'$.connector_id')=?")
        filter_args.append(connector_id)
    if location:
        filters.append("instr(dashboard_casefold(" + location_expression + "),?)>0")
        filter_args.append(location)
    if status:
        filters.append("instr(dashboard_casefold(json_extract(x.payload,'$.state')),?)>0")
        filter_args.append(status)
    if date_from or date_to:
        start = "dashboard_local_day(json_extract(x.payload,'$.started_at'))"
        stop = "dashboard_local_day(json_extract(x.payload,'$.stopped_at'))"
        filters.append("COALESCE(" + start + "," + stop + ") IS NOT NULL")
        if date_from:
            filters.append("COALESCE(" + stop + "," + start + ") >= ?")
            filter_args.append(date_from)
        if date_to:
            filters.append("COALESCE(" + start + "," + stop + ") <= ?")
            filter_args.append(date_to)
    filter_clause = " WHERE " + " AND ".join(filters) if filters else ""

    sql = (
        "WITH projected AS (" + " UNION ALL ".join(branches) + "),"
        " classified AS (SELECT x.source_id,x.charger_id,x.tx_id,x.payload,"
        " COALESCE(json_extract(x.payload,'$.stopped_at'),"
        " json_extract(x.payload,'$.started_at'),x.fallback_time) AS sort_at,"
        " CASE WHEN json_type(x.payload,'$.energy_wh') IN ('integer','real')"
        " AND json_extract(x.payload,'$.energy_wh') > 0 THEN 1 ELSE 0 END AS success,"
        " CASE WHEN json_type(x.payload,'$.energy_wh') IN ('integer','real')"
        " AND json_extract(x.payload,'$.energy_wh') = 0 THEN 1 ELSE 0 END AS failed,"
        " CASE WHEN json_type(x.payload,'$.active')='true'"
        " AND lower(COALESCE(json_extract(x.payload,'$.state'),'')) IN ('open','active','charging')"
        " AND json_extract(x.payload,'$.stopped_at') IS NULL"
        " AND json_extract(x.payload,'$.energy_wh') IS NULL"
        " THEN 1 ELSE 0 END AS ongoing"
        " FROM projected x " + location_join + filter_clause + ") "
    )
    parameters = [*args, *filter_args]
    extras = {}
    if card_summary:
        cards = [dict(row) for row in db.execute(
            sql + ", tagged AS (SELECT source_id,charger_id,tx_id,success,payload,"
            " CASE WHEN json_type(payload,'$.rfid')='text'"
            " THEN dashboard_rfid(json_extract(payload,'$.rfid')) END AS rfid,"
            " strftime('%Y-%m-%dT%H:%M:%fZ',json_extract(payload,'$.started_at')) AS access_at"
            " FROM classified), ranked AS (SELECT *,"
            " SUM(success) OVER (PARTITION BY rfid) AS charges,"
            " SUM(CASE WHEN success=1 THEN json_extract(payload,'$.energy_wh') ELSE 0 END)"
            " OVER (PARTITION BY rfid)/1000.0 AS energy_kwh,"
            " ROW_NUMBER() OVER (PARTITION BY rfid ORDER BY access_at DESC,"
            " source_id,charger_id,tx_id DESC) AS rank FROM tagged)"
            " SELECT rfid,charges,energy_kwh,access_at AS last_access_at,source_id,charger_id"
            " FROM ranked WHERE rank=1 ORDER BY rfid IS NULL,energy_kwh DESC,rfid", parameters)]
        locations = _card_locations(db, tables, ((c["source_id"], c["charger_id"]) for c in cards
                                                  if c["last_access_at"] and c["charger_id"] is not None))
        for card in cards:
            identity = (card.pop("source_id"), card.pop("charger_id"))
            card["last_location"] = locations.get(identity) if card["last_access_at"] else None
        extras["cards"] = cards
    if card_history:
        extras["card_points"] = [dict(row) for row in db.execute(
            sql + "SELECT tx_id AS id, source_id, charger_id, sort_at AS at,"
            " CASE WHEN success=1 OR failed=1 THEN json_extract(payload, '$.energy_wh')/1000.0 END AS kwh"
            " FROM classified ORDER BY julianday(sort_at),source_id,charger_id,tx_id", parameters)]
    count = db.execute(
        sql + "SELECT COUNT(*),COALESCE(SUM(success),0),COALESCE(SUM(failed),0),COALESCE(SUM(ongoing),0) FROM classified",
        parameters,
    ).fetchone()
    counts = {"all": count[0], "success": count[1], "failed": count[2], "active": count[3]}
    total = counts[view]
    pages = max(1, (total + page_size - 1) // page_size)
    page = min(page, pages)
    view_clause = {"all": "", "success": " WHERE success=1", "failed": " WHERE failed=1",
                   "active": " WHERE ongoing=1"}[view]
    rows = db.execute(
        sql + "SELECT source_id,charger_id,tx_id,payload FROM classified" + view_clause
        + " ORDER BY sort_at DESC,source_id,charger_id,tx_id DESC LIMIT ? OFFSET ?",
        [*parameters, page_size, (page - 1) * page_size],
    ).fetchall()
    transactions = [{**json.loads(r["payload"]), "source_id": r["source_id"]}
                    for r in rows]
    if card_history and rows:
        locations = _card_locations(db, tables, ((r["source_id"], r["charger_id"]) for r in rows
                                                  if r["charger_id"] is not None))
        for transaction, row in zip(transactions, rows):
            transaction["location"] = locations.get((row["source_id"], row["charger_id"]))
    return {**extras, "transactions": transactions, "counts": counts, "page": page,
            "pages": pages, "total": total}



def connector_charge_counts(database, connectors: list[dict], *,
                            allowed_source_ids: tuple[str, ...] | None = None
                            ) -> dict[tuple[str, str, int], int]:
    """Count distinct historical transactions per visible physical connector.

    Current local projections take precedence over replicated projections for
    the same (source, charger, transaction) identity. Count all recorded starts,
    including active and zero-energy sessions, never individual OCPP events.
    Connector 0 is a station rollup and must not count separately.
    The full result stays scoped to visible connector identities and sources.
    """
    from pathlib import Path

    identities = {
        (row["source_id"], row["charger_id"], row["connector_id"])
        for row in connectors
        if isinstance(row.get("source_id"), str)
        and isinstance(row.get("charger_id"), str)
        and type(row.get("connector_id")) is int
        and (allowed_source_ids is None or row["source_id"] in allowed_source_ids)
    }
    if not identities:
        return {}
    sources = sorted({key[0] for key in identities})
    chargers = sorted({key[1] for key in identities})
    source_marks = ",".join("?" for _ in sources)
    charger_marks = ",".join("?" for _ in chargers)

    with sqlite3.connect(f"file:{Path(database).resolve()}?mode=ro", uri=True) as db:
        db.execute("PRAGMA query_only=ON")
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        branches, parameters = [], []
        if "current_transactions" in tables:
            branches.append(
                "SELECT t.source_id,t.charger_id,t.transaction_id AS tx_id,"
                " json_extract(t.payload,'$.connector_id') AS connector_id"
                " FROM current_transactions t WHERE t.source_id IN (" + source_marks + ")"
                " AND t.charger_id IN (" + charger_marks + ")"
                " AND json_type(t.payload,'$.connector_id')='integer'"
            )
            parameters.extend([*sources, *chargers])
        if "collector_latest" in tables:
            shadow = ""
            if "current_transactions" in tables:
                shadow = (
                    " AND NOT EXISTS (SELECT 1 FROM current_transactions l"
                    " WHERE l.source_id=t.source_id"
                    " AND l.charger_id=json_extract(t.payload,'$.charger_id')"
                    " AND l.transaction_id=json_extract(t.payload,'$.id'))"
                )
            branches.append(
                "SELECT t.source_id,json_extract(t.payload,'$.charger_id') AS charger_id,"
                " json_extract(t.payload,'$.id') AS tx_id,"
                " json_extract(t.payload,'$.connector_id') AS connector_id"
                " FROM collector_latest t WHERE t.kind='transaction'"
                " AND t.source_id IN (" + source_marks + ")"
                " AND json_extract(t.payload,'$.charger_id') IN (" + charger_marks + ")"
                " AND json_type(t.payload,'$.connector_id')='integer'"
                " AND json_type(t.payload,'$.id')='integer'" + shadow
            )
            parameters.extend([*sources, *chargers])
        counts: dict[tuple[str, str, int], int] = {}
        if branches:
            rows = db.execute(
                "WITH projected AS (" + " UNION ALL ".join(branches) + "),"
                " unique_charges AS (SELECT source_id,charger_id,tx_id,"
                " MIN(connector_id) AS connector_id FROM projected"
                " WHERE connector_id>0 GROUP BY source_id,charger_id,tx_id)"
                " SELECT source_id,charger_id,connector_id,COUNT(*)"
                " FROM unique_charges GROUP BY source_id,charger_id,connector_id",
                parameters,
            )
            counts = {(source, charger, connector): count
                      for source, charger, connector, count in rows}

    station_totals: dict[tuple[str, str], int] = {}
    for (source, charger, connector), count in counts.items():
        if connector > 0:
            key = (source, charger)
            station_totals[key] = station_totals.get(key, 0) + count
    return {
        key: (station_totals.get(key[:2], 0) if key[2] == 0
              else counts.get(key, 0))
        for key in identities
    }


def latest_completed_charges(database, connectors: list[dict], *,
                             allowed_source_ids: tuple[str, ...] | None = None) -> dict[tuple[str, str, int], str]:
    """Last actual StopTransaction timestamp for visible source/charger/connector.

    Read from the current local/replicated transaction projections, not from
    the ten displayed transaction rows, connector freshness or snapshot times.
    Never combine equal charger IDs from different sources or expose other
    tenants' transactions. No writes, no additional retained state.
    """
    from pathlib import Path

    identities = {
        (row["source_id"], row["charger_id"], row["connector_id"])
        for row in connectors
        if isinstance(row.get("source_id"), str)
        and isinstance(row.get("charger_id"), str)
        and type(row.get("connector_id")) is int
        and (allowed_source_ids is None or row["source_id"] in allowed_source_ids)
    }
    if not identities:
        return {}
    sources = sorted({key[0] for key in identities})
    placeholders = ",".join("?" for _ in sources)
    with sqlite3.connect(f"file:{Path(database).resolve()}?mode=ro", uri=True) as db:
        db.execute("PRAGMA query_only=ON")
        tables = {row[0] for row in db.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        branches, params = [], []
        if "current_transactions" in tables:
            branches.append(
                "SELECT source_id,charger_id,payload FROM current_transactions "
                "WHERE source_id IN (" + placeholders + ")")
            params.extend(sources)
        if "collector_latest" in tables:
            branches.append(
                "SELECT source_id,json_extract(payload,'$.charger_id') AS charger_id,payload "
                "FROM collector_latest WHERE kind='transaction' "
                "AND source_id IN (" + placeholders + ")")
            params.extend(sources)
        if not branches:
            return {}
        rows = db.execute(
            "SELECT source_id,charger_id,json_extract(payload,'$.connector_id') AS connector_id,"
            "MAX(json_extract(payload,'$.stopped_at')) AS stopped_at "
            "FROM (" + " UNION ALL ".join(branches) + ") "
            "WHERE json_type(payload,'$.connector_id')='integer' "
            "AND json_type(payload,'$.stopped_at')='text' "
            "AND json_extract(payload,'$.stopped_at')!='' "
            "GROUP BY source_id,charger_id,connector_id",
            params,
        ).fetchall()
    return {
        (source, charger, connector): timestamp
        for source, charger, connector, timestamp in rows
        if (source, charger, connector) in identities
        and isinstance(timestamp, str) and _parse_completed_at(timestamp) is not None
    }


def _parse_completed_at(value: str) -> datetime | None:
    from datetime import timezone
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return parsed.astimezone(timezone.utc) if parsed.tzinfo else None
    except (ValueError, OverflowError):
        return None
