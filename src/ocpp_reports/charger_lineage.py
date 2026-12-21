"""Explicit satellite handovers. The warehouse and its source identities stay immutable."""
from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
import tempfile

from .charger_locations import validate
from .dashboard_charger_scope import can_view, ChargerScope

Pair = tuple[str, str]
Links = dict[Pair, tuple[str, ...]]


def _path(database):
    path = Path(database).resolve()
    return path.with_name(path.name + ".lineage.json")


def _validate(entries) -> Links:
    if not isinstance(entries, list):
        raise ValueError("Expected a list of charger handovers")
    links, seen = {}, set()
    for entry in entries:
        if (not isinstance(entry, dict) or set(entry) != {"charger", "sources"}
                or not isinstance(entry["sources"], list) or len(entry["sources"]) < 2):
            raise ValueError("Each charger requires current and historical sources")
        charger = validate(entry["charger"], "charger")
        sources = tuple(validate(s, "source") for s in entry["sources"])
        if charger != entry["charger"] or list(sources) != entry["sources"]:
            raise ValueError("Unexpected whitespace in identity")
        for source in sources:
            if (source, charger) in seen:
                raise ValueError("Ambiguous or repeated charger membership")
            seen.add((source, charger))
        links[sources[0], charger] = sources
    return links


def _load(database) -> Links:
    try:
        raw = _path(database).read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    return _validate(json.loads(raw))


def _entries(links):
    return [dict(charger=charger, sources=list(sources))
            for (_, charger), sources in sorted(links.items())]


def visible_links(database, allowed_sources, scope: ChargerScope, charger_id=None) -> Links:
    """Only a visible current pair may include its separately authorized history."""
    links = {}
    for (current, charger), sources in _load(database).items():
        if charger_id is not None and charger != charger_id:
            continue
        if not can_view(scope, current, charger, allowed_sources):
            continue
        visible = tuple(s for s in sources if can_view(scope, s, charger, allowed_sources))
        if len(visible) > 1:
            links[current, charger] = visible
    return links


def _instant(value):
    if isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo:
                return dt.astimezone(timezone.utc)
        except (ValueError, OverflowError):
            pass
    return None


@dataclass
class History:
    links: Links = field(default_factory=dict)
    excluded: set[tuple[str, str, int]] = field(default_factory=set)
    counts: Counter = field(default_factory=Counter)
    latest: dict = field(default_factory=dict)


def _evidence(db, tables, source, charger):
    """Stream compact fields only, preferring local evidence over a replica."""
    branches = []
    if "current_transactions" in tables:
        branches.append("SELECT transaction_id AS id,payload FROM current_transactions "
                        "WHERE source_id=? AND charger_id=?")
    if "collector_latest" in tables:
        branches.append("SELECT json_extract(payload,'$.id') AS id,payload FROM collector_latest "
                        "WHERE source_id=? AND kind='transaction' AND json_extract(payload,'$.charger_id')=?")
    if not branches:
        return
    columns = ("connector_id", "started_at", "stopped_at", "meter_start_wh", "meter_stop_wh", "active")
    fields = ",".join(f"json_extract(payload,'$.{key}')" for key in columns)
    seen = set()
    for row in db.execute(f"SELECT id,{fields} FROM (" + " UNION ALL ".join(branches) + ") ORDER BY id",
                          (source, charger) * len(branches)):
        if type(row[0]) is int and row[0] not in seen:
            seen.add(row[0])
            yield row


def history(database, links: Links) -> History:
    result = History(links)
    if not links:
        return result
    with sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True) as db:
        db.execute("BEGIN")
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for (current, charger), sources in links.items():
            previous = Counter()
            for source in sources:
                occurrences = Counter()
                for tx, number, start, stop, initial, final, active in _evidence(db, tables, source, charger):
                    if type(number) is not int or number <= 0:
                        continue
                    begin, end = _instant(start), _instant(stop)
                    if (begin and end and begin <= end and not active
                            and type(initial) in (int, float) and type(final) in (int, float)
                            and 0 <= initial <= final):
                        signature = (number, begin, end, initial, final)
                        occurrences[signature] += 1
                        # Match one-to-one across satellites, never within one source.
                        if occurrences[signature] <= previous[signature]:
                            result.excluded.add((source, charger, tx))
                            continue
                    for connector in (0, number):
                        key = current, charger, connector
                        result.counts[key] += 1
                        if end and (key not in result.latest or end > _instant(result.latest[key])):
                            result.latest[key] = stop
                previous |= occurrences
    return result


def manage(database, charger=None, current=None, archived=(), *, remove=False, apply=False):
    """Local administrator only. Lock the directory across read/validate/replace."""
    import fcntl

    path = _path(database)
    if not any((charger, current, archived, remove, apply)):
        return {"links": _entries(_load(database))}
    if not charger or not current or not archived:
        raise ValueError("Specify charger, current and at least one historical source")
    sources = (current, *archived)
    pair = current, charger
    requested = _validate([{"charger": charger, "sources": list(sources)}])
    descriptor = os.open(path.parent, os.O_DIRECTORY | os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX if apply else fcntl.LOCK_SH)
        links = _load(database)
        before = _entries(links)
        if remove:
            if links.get(pair) != sources:
                raise ValueError("Removal requires an exact match")
            del links[pair]
        else:
            if pair in links and links[pair] != sources:
                raise ValueError("Remove the previous mapping first")
            links.update(requested)
            _validate(_entries(links))
            with sqlite3.connect(Path(database).resolve().as_uri() + "?mode=ro", uri=True) as db:
                for source in sources:
                    if not db.execute(
                        "SELECT 1 FROM collector_latest WHERE source_id=? AND kind='connector' "
                        "AND json_extract(payload,'$.charger_id')=? LIMIT 1", (source, charger)
                    ).fetchone():
                        raise ValueError("Missing collector connector evidence for an exact pair")
        summary = history(database, requested)
        after = _entries(links)
        if apply and before != after:
            with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w") as stream:
                try:
                    json.dump(after, stream)
                    stream.flush()
                    os.fchmod(stream.fileno(), 0o640)
                    os.fsync(stream.fileno())
                    os.replace(stream.name, path)
                    os.fsync(descriptor)
                finally:
                    Path(stream.name).unlink(missing_ok=True)
        return {"before": before, "after": after, "applied": apply,
                "sessions": summary.counts[current, charger, 0],
                "duplicate_sessions": len(summary.excluded)}
    finally:
        os.close(descriptor)
