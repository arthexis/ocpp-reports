"""Account-level charger scope primitives. None is unrestricted; empty denies all."""
from __future__ import annotations

import json
import sqlite3

ChargerIdentity = tuple[str, str]
ChargerScope = frozenset[ChargerIdentity] | None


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
