"""Account-level charger scope primitives. None is unrestricted; empty denies all."""
from __future__ import annotations

import json
import sqlite3
from contextvars import ContextVar

ChargerIdentity = tuple[str, str]
ChargerScope = frozenset[ChargerIdentity] | None
current_scope: ContextVar[ChargerScope] = ContextVar("dashboard_charger_scope", default=None)


def normalize_scope(value: object) -> ChargerScope:
    if value is None:
        return None
    if not isinstance(value, (list, tuple, set, frozenset)) or len(value) > 1000:
        raise ValueError("Invalid charger selection")
    result = set()
    for pair in value:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError("Invalid charger identity")
        if any(not isinstance(x, str) or not x or x != x.strip()
               or len(x) > 256 or any(ord(c) < 32 for c in x) for x in pair):
            raise ValueError("Invalid charger identity")
        result.add(tuple(pair))
    return frozenset(result)


def encode_scope(scope: ChargerScope) -> str | None:
    scope = normalize_scope(scope)
    return None if scope is None else json.dumps(sorted(scope), separators=(",", ":"))


def decode_scope(value: str | None) -> ChargerScope:
    if value is None:
        return None
    decoded = json.loads(value)
    if not isinstance(decoded, list):
        raise ValueError("Invalid stored charger scope")
    return normalize_scope(decoded)


def intersect_scope(left: ChargerScope, right: ChargerScope) -> ChargerScope:
    if left is None:
        return right
    if right is None:
        return left
    return left & right


def can_view(scope: ChargerScope, source: str, charger: str,
             allowed_sources: tuple[str, ...] | None = None) -> bool:
    return ((allowed_sources is None or source in allowed_sources)
            and (scope is None or (source, charger) in scope))


def validate_delegation(requested: ChargerScope, actor: ChargerScope,
                        eligible: frozenset[ChargerIdentity]) -> None:
    if requested is None:
        if actor is not None:
            raise ValueError("Restricted administrator cannot grant unrestricted access")
        return
    if not requested <= eligible or (actor is not None and not requested <= actor):
        raise ValueError("Charger outside administrator authority")


def scope_predicate(scope: ChargerScope, source_column: str,
                    charger_column: str) -> tuple[str, tuple[str, ...]]:
    """Columns are trusted SQL expressions from the calling query, never user input.

    Use one JSON parameter to avoid SQLite's variable limit with large selections.
    Exact composite identity comparison prevents same-ID cross-source leakage.
    """
    if scope is None:
        return "1=1", ()
    if not scope:
        return "0=1", ()
    return (
        "EXISTS (SELECT 1 FROM json_each(?) AS charger_scope "
        f"WHERE json_extract(charger_scope.value,'$[0]')={source_column} "
        f"AND json_extract(charger_scope.value,'$[1]')={charger_column})",
        (encode_scope(scope),),
    )


def initialize_scope(db: sqlite3.Connection) -> None:
    columns = {row[1] for row in db.execute("PRAGMA table_info(dashboard_users)")}
    if "charger_scope_json" not in columns:
        db.execute("ALTER TABLE dashboard_users ADD COLUMN charger_scope_json TEXT")


def account_scope(db: sqlite3.Connection, user: str, tenant: str) -> ChargerScope:
    row = db.execute(
        "SELECT charger_scope_json FROM dashboard_users WHERE user_id=? AND tenant_id=? AND active=1",
        (user, tenant),
    ).fetchone()
    if row is None:
        raise ValueError("Account unavailable")
    return decode_scope(row[0])


def inventory(database, allowed_sources=None):
    """Enumerate stable identities including historical transactions and offline stations."""
    from pathlib import Path
    with sqlite3.connect(Path(database).resolve().as_uri()+"?mode=ro", uri=True) as db:
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        identities = set()
        for table in ("connector_state", "current_transactions", "collector_charger_locations",
                      "configuration_snapshots", "collector_configuration_snapshots", "report_site_assignments"):
            if table in tables:
                identities.update(db.execute(f"SELECT DISTINCT source_id,charger_id FROM {table}"))
        if "collector_latest" in tables:
            identities.update(db.execute("SELECT DISTINCT source_id,json_extract(payload,'$.charger_id') "
                                         "FROM collector_latest WHERE kind IN ('connector','transaction','rating')"))
        labels = {}
        if "collector_charger_locations" in tables:
            labels.update({(s,c):label for s,c,label in db.execute("SELECT * FROM collector_charger_locations")})
    return [
        {"source": s, "charger": c, "label": labels.get((s,c)), "key": json.dumps([s,c], separators=(",",":"))}
        for s,c in sorted((s,c) for s,c in identities if isinstance(s,str) and s and isinstance(c,str) and c
                          and (allowed_sources is None or s in allowed_sources))
    ]
