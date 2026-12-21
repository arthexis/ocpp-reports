from datetime import datetime, timedelta, timezone

from ocpp_reports.web import _current_charger_connectors, project_dashboard_connectors


NOW = datetime(2026, 12, 17, 19, 48, tzinfo=timezone.utc)


def at(seconds):
    return (NOW - timedelta(seconds=seconds)).isoformat()


def snapshot():
    rows = []
    for source, connected, age in (("gway-004", 0, 86400), ("gway-003", 1, 10)):
        for connector in range(3):
            rows.append(dict(source_id=source, charger_id="shared", connector_id=connector,
                             status="Available", connected=connected, observed_at=at(age),
                             last_activity_at=at(age), location="Audi San Pedro"))
    return dict(connectors=rows, lineage={("gway-003", "shared"): ("gway-003", "gway-004")}, sources=[
        dict(source_id="gway-004", last_replication_received_at=at(86400)),
        dict(source_id="gway-003", last_replication_received_at=at(2)),
    ], transactions=[dict(source_id="gway-004"), dict(source_id="gway-003")], events=[])


def test_migrated_charger_is_counted_once_without_losing_history():
    data = snapshot()
    projected = project_dashboard_connectors(data, now=NOW)
    assert {r["source_id"] for r in projected["connectors"]} == {"gway-003"}
    assert len(projected["connectors"]) == 3
    assert projected["status_counts"]["available"] == {"stations": 1, "connectors": 2}
    assert len(data["connectors"]) == 6
    assert len(data["transactions"]) == 2


def test_configured_source_wins_even_when_archive_is_newer():
    data = snapshot()
    data["sources"][0]["last_replication_received_at"] = at(1)
    for row in data["connectors"][:3]:
        row.update(connected=1, last_activity_at=at(1), observed_at=at(1))
    assert {r["source_id"] for r in _current_charger_connectors(data, NOW)} == {"gway-003"}


def test_stale_activity_keeps_configured_station():
    data = snapshot()
    for row in data["connectors"][3:]:
        row["last_activity_at"] = at(1000)
    assert len(_current_charger_connectors(data, NOW)) == 3


def test_unlinked_serial_is_not_a_handover():
    data = snapshot()
    del data["lineage"]
    assert len(_current_charger_connectors(data, NOW)) == 6


def test_explicit_historical_scope_remains_visible():
    data = snapshot()
    data["connectors"] = data["connectors"][:3]
    data["sources"] = data["sources"][:1]
    assert len(_current_charger_connectors(data, NOW)) == 3


def test_missing_activity_keeps_configured_origin():
    data = snapshot()
    for row in data["connectors"][3:]:
        del row["last_activity_at"]
    assert {r["source_id"] for r in _current_charger_connectors(data, NOW)} == {"gway-003"}


def test_distinct_charger_is_not_hidden():
    data = snapshot()
    data["connectors"][0]["charger_id"] = "unrelated"
    assert len(_current_charger_connectors(data, NOW)) == 4
