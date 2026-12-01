"""Operator-attested DC connector identities, independent of measured power."""
from __future__ import annotations

import json
from pathlib import Path

DEFAULT_PATH = Path("/etc/ocpp-reports/dc-connectors.json")


def load_dc_connectors(path: str | Path = DEFAULT_PATH) -> frozenset[tuple[str, str, int]]:
    """An absent inventory means no inferred power; invalid entries fail closed.

    Each entry is an exact source, charger and physical connector. Do not infer
    DC from voltage, current, SoC, model naming or nominal power.
    """
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return frozenset()
    if not isinstance(data, list):
        raise ValueError("DC connector inventory must be a list")
    result = set()
    for item in data:
        if (not isinstance(item, dict)
                or set(item) != {"source_id", "charger_id", "connector_id"}
                or any(not isinstance(item[k], str) or not item[k].strip()
                       for k in ("source_id", "charger_id"))
                or type(item["connector_id"]) is not int or item["connector_id"] <= 0):
            raise ValueError("Invalid DC connector identity")
        result.add((item["source_id"], item["charger_id"], item["connector_id"]))
    return frozenset(result)
