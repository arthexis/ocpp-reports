"""Status changes, connection observations, and collector freshness are separate."""
from datetime import datetime, timedelta, timezone

import pytest

from ocpp_reports import web
from tests.dashboard_html import DashboardHTML


def _has_badge(page, cell, text=None, css=None, titled=False):
    return any(
        (text is None or badge["text"].strip() == text)
        and (css is None or css in badge["attrs"].get("class", "").split())
        and (not titled or bool(badge["attrs"].get("title")))
        for badge in page.cell_badges(cell)
    )


def _html(dashboard_client_factory, data):
    response = dashboard_client_factory(data).get("/")
    assert response.status_code == 200
    return DashboardHTML(response.text)


def test_unchanged_51_hour_status_with_recent_source_and_connected_stays_available(dashboard_client_factory, dashboard_snapshot_factory):
    data = dashboard_snapshot_factory()
    html = _html(dashboard_client_factory, data)
    assert _has_badge(html, "Estado", "Disponible", "status--ok")
    assert _has_badge(html, "Conectado", css="status--ok", titled=True)
    assert not _has_badge(html, "Estado", "Origen atrasado")
    assert not _has_badge(html, "Estado", "Estado sin fecha")
    assert html.count("Disponibles") == "1 estación · 1 conector"
    assert any(web.display_date(data["connectors"][0]["status_observed_at"], "UTC") in node["text"] for node in html.elements)


def test_recent_source_with_observed_disconnection_is_not_available(dashboard_client_factory, dashboard_snapshot_factory):
    html = _html(dashboard_client_factory, dashboard_snapshot_factory(connected=False))
    assert _has_badge(html, "Estado", "Disponible", "status--historic")
    assert _has_badge(html, "Conectado", css="status--off", titled=True)
    assert html.count("Disponibles") == "0 estaciones · 0 conectores"
    assert html.count("Datos antiguos") == "1 estación · 1 conector"


def test_old_source_stays_neutral_despite_last_connected_true(dashboard_client_factory, dashboard_snapshot_factory):
    html = _html(dashboard_client_factory, dashboard_snapshot_factory(source_age_seconds=3600))
    assert _has_badge(html, "Estado", "Disponible", "status--historic")
    assert _has_badge(html, "Conectado", "Sin datos", css="status--warn", titled=True)
    assert not _has_badge(html, "Estado", "Origen atrasado")
    assert html.count("Disponibles") == "0 estaciones · 0 conectores"


def test_missing_status_timestamp_does_not_invent_new_status(dashboard_client_factory, dashboard_snapshot_factory):
    html = _html(dashboard_client_factory, dashboard_snapshot_factory(status_timestamp=False))
    assert _has_badge(html, "Estado", "Estado sin fecha")
    assert not _has_badge(html, "Estado", "Origen atrasado")
    assert _has_badge(html, "Estado", "Disponible", "status--ok")


def test_absent_source_evidence_does_not_claim_live_connectivity(dashboard_client_factory, dashboard_snapshot_factory):
    html = _html(dashboard_client_factory, dashboard_snapshot_factory(source_age_seconds=None))
    assert not _has_badge(html, "Estado", "Origen sin fecha")
    assert _has_badge(html, "Conectado", "Sin datos", css="status--warn", titled=True)


def test_timestamp_validation_and_pipeline_freshness_are_distinct():
    now = datetime.now(timezone.utc)
    fresh = (now - timedelta(seconds=20)).isoformat()
    old = (now - timedelta(hours=51)).isoformat()
    assert web._source_freshness({"last_ingested_at": fresh}, now) == "fresh"
    assert web._source_freshness({"last_ingested_at": old}, now) == "old"
    assert web._source_freshness({"last_ingested_at": None}, now) == "unknown"
    assert web._source_freshness({
        "last_ingested_at": None,
        "last_replication_received_at": fresh,
    }, now) == "fresh"
    assert web._freshness("2026-10-29T15:35:00", now) == "unknown"


@pytest.mark.parametrize(
    ("raw_flag", "badge", "status_class", "available_count", "uncertain_count"),
    [
        (1, "Sí", "status--ok", "1 estación · 1 conector", "0 estaciones · 0 conectores"),
        (0, "No", "status--historic", "0 estaciones · 0 conectores", "1 estación · 1 conector"),
        (None, "Sin datos", "status--historic", "0 estaciones · 0 conectores", "1 estación · 1 conector"),
        ("1", "Sin datos", "status--historic", "0 estaciones · 0 conectores", "1 estación · 1 conector"),
        (2, "Sin datos", "status--historic", "0 estaciones · 0 conectores", "1 estación · 1 conector"),
    ],
)
def test_sqlite_connection_flags_drive_badges_and_counts(
        dashboard_client_factory, dashboard_snapshot_factory, raw_flag, badge, status_class,
        available_count, uncertain_count):
    # Model the SQLite snapshot's integer column rather than a boolean fixture.
    data = dashboard_snapshot_factory(connected=raw_flag)
    html = _html(dashboard_client_factory, data)
    assert _has_badge(html, "Estado", "Disponible", status_class)
    assert _has_badge(html, "Conectado", badge)
    assert html.count("Disponibles") == available_count
    assert html.count("Datos antiguos") == uncertain_count
    assert any(web.display_date(data["connectors"][0]["status_observed_at"], "UTC") in node["text"] for node in html.elements)


@pytest.mark.parametrize(
    ("raw_flag", "expected"),
    [(True, True), (False, False), (1, True), (0, False),
     (None, None), ("1", None), (2, None)],
)
def test_connection_flag_normalization_is_strict(raw_flag, expected):
    assert web._connection_flag(raw_flag) is expected


def test_sqlite_snapshot_api_retains_raw_connection_flag(dashboard_client_factory, dashboard_snapshot_factory):
    data = dashboard_snapshot_factory(connected=1)
    client = dashboard_client_factory(data)
    assert client.get("/").status_code == 200
    assert client.get("/api/snapshot").json()["connectors"][0]["connected"] == 1


@pytest.mark.parametrize("search", ["Available", "Garage", "charger-a"])
def test_connector_search_preserves_original_source_freshness(dashboard_client_factory, dashboard_snapshot_factory, search):
    data = dashboard_snapshot_factory(connected=1)
    client = dashboard_client_factory(data)
    page = client.get("/", params={"filter": search, "connector_view": "individual", "tz": "UTC"})
    assert page.status_code == 200
    assert _has_badge(DashboardHTML(page.text), "Estado", "Disponible", "status--ok")
    assert _has_badge(DashboardHTML(page.text), "Conectado", css="status--ok", titled=True)
    assert DashboardHTML(page.text).count("Disponibles") == "1 estación · 1 conector"
    assert not _has_badge(DashboardHTML(page.text), "Estado", "Origen sin fecha")
    assert not _has_badge(DashboardHTML(page.text), "Estado", "Origen atrasado")
    assert web.display_date(data["connectors"][0]["status_observed_at"], "UTC") in page.text
    assert "Sin tarjetas RFID" in page.text
    assert "Sincronización" not in page.text
    assert client.get("/api/snapshot").json()["sources"][0]["source_id"] == "site-a"


def test_filtered_connector_displays_unknown_connection_for_old_source(dashboard_client_factory, dashboard_snapshot_factory):
    data = dashboard_snapshot_factory(connected=1, source_age_seconds=3600)
    html = DashboardHTML(dashboard_client_factory(data).get(
        "/", params={"filter": "Available"}).text)
    assert not _has_badge(html, "Estado", "Origen atrasado")
    assert _has_badge(html, "Estado", "Disponible", "status--historic")


def test_filtered_connector_does_not_widen_source_authorization(dashboard_client_factory, dashboard_snapshot_factory):
    data = dashboard_snapshot_factory(connected=1)
    client = dashboard_client_factory(data, allowed_source_ids=("site-a",))
    assert client.get("/", params={"filter": "Available"}).status_code == 200
    assert client.get("/", params={"source_id": "other", "filter": "Available"}).status_code == 403


@pytest.mark.parametrize(
    ("age_seconds", "expected"),
    [(0, "fresh"), (59, "fresh"), (60, "fresh"),
     (120, "fresh"), (180, "fresh"), (181, "old")],
)
def test_charger_activity_allows_three_heartbeat_intervals(age_seconds, expected):
    now = datetime.now(timezone.utc)
    activity = (now - timedelta(seconds=age_seconds)).isoformat()
    assert web._charger_activity_freshness(activity, now) == expected


def test_charger_activity_does_not_use_status_notification_age(dashboard_client_factory, dashboard_snapshot_factory):
    data = dashboard_snapshot_factory(status_age_hours=51)
    data["connectors"][0]["last_activity_at"] = datetime.now(timezone.utc).isoformat()
    html = _html(dashboard_client_factory, data)
    assert _has_badge(html, "Estado", "Disponible", "status--ok")


def test_old_charger_activity_overrides_recent_pipeline(dashboard_client_factory, dashboard_snapshot_factory):
    data = dashboard_snapshot_factory()
    data["connectors"][0]["last_activity_at"] = (
        datetime.now(timezone.utc) - timedelta(seconds=240)
    ).isoformat()
    html = _html(dashboard_client_factory, data)
    assert _has_badge(html, "Estado", "Disponible", "status--historic")
    assert html.count("Disponibles") == "0 estaciones · 0 conectores"


def test_missing_charger_activity_preserves_legacy_behavior(dashboard_client_factory, dashboard_snapshot_factory):
    html = _html(dashboard_client_factory, dashboard_snapshot_factory())
    assert _has_badge(html, "Estado", "Disponible", "status--ok")


@pytest.mark.parametrize("timestamp", [
    None, "", "not-a-date", "2026-11-05T03:00:00",
])
def test_charger_activity_without_valid_utc_evidence_is_unknown(timestamp):
    assert web._charger_activity_freshness(
        timestamp, datetime.now(timezone.utc)
    ) == "unknown"


def test_recent_charger_activity_cannot_hide_stale_replication(dashboard_client_factory, dashboard_snapshot_factory):
    data = dashboard_snapshot_factory(source_age_seconds=3600)
    data["connectors"][0]["last_activity_at"] = datetime.now(timezone.utc).isoformat()
    html = _html(dashboard_client_factory, data)
    assert _has_badge(html, "Estado", "Disponible", "status--historic")
    assert html.count("Disponibles") == "0 estaciones · 0 conectores"


def test_activity_metadata_does_not_change_raw_snapshot(dashboard_client_factory, dashboard_snapshot_factory):
    data = dashboard_snapshot_factory()
    data["connectors"][0]["last_activity_at"] = datetime.now(timezone.utc).isoformat()
    client = dashboard_client_factory(data)
    connector = client.get("/api/snapshot").json()["connectors"][0]
    assert connector["last_activity_at"] == data["connectors"][0]["last_activity_at"]
    assert "activity_freshness" not in connector
    assert "stale" not in connector


@pytest.mark.parametrize("view", ["individual", "station", "combined"])
@pytest.mark.parametrize("age,flag,expected", [(3600, True, "Sin datos"), (3600, False, "Sin datos"), (None, True, "Sin datos"), (0, True, "Sí"), (0, False, "No"), (0, None, "Sin datos")])
def test_connection_indicator_across_views(dashboard_client_factory, dashboard_snapshot_factory, view, age, flag, expected):
    data = dashboard_snapshot_factory(source_age_seconds=age, connected=flag)
    if view == "station":
        data["connectors"][0]["connector_id"] = 0
    page = dashboard_client_factory(data).get("/", params={"connector_view": view})
    html = DashboardHTML(page.text)
    assert _has_badge(html, "Conectado", expected, {"Sí": "status--ok", "No": "status--off", "Sin datos": "status--warn"}[expected])
    assert not _has_badge(html, "Estado", "Origen atrasado")
    assert not _has_badge(html, "Estado", "Origen sin fecha")


def test_report_activity_and_status_ages_are_distinct(dashboard_client_factory, dashboard_snapshot_factory):
    data = dashboard_snapshot_factory(status_age_hours=51)
    data["connectors"][0]["last_activity_at"] = datetime.now(timezone.utc).isoformat()
    page = dashboard_client_factory(data).get("/")
    assert page.status_code == 200
    assert "Conectado" in page.text
    assert 'data-source-age="Hace' in page.text
    assert 'data-activity-age="Hace' in page.text
    assert 'data-status-age="Hace 2 d"' in page.text
    html = DashboardHTML(page.text)
    for label in ("Conectado", "Recibido"):
        cell = html.find("td", data_label=label)[0]
        assert not any(t in cell["text"] for t in ("Reporte", "Actividad", "Último estado"))
    assert html.find("dialog", id="connector-telemetry")
    assert html.find("button", aria_controls="connector-telemetry")
    assert _has_badge(DashboardHTML(page.text), "Estado", "Disponible", "status--ok")


def test_age_labels_and_status_localization_preserve_evidence():
    now = datetime.now(timezone.utc)
    assert web._age_seconds((now - timedelta(hours=49)).isoformat(), now) == 176400
    assert web._age_seconds("invalid", now) is None
    assert web._age_seconds((now + timedelta(seconds=1)).isoformat(), now) is None
    assert web._age_label(None) == "Sin fecha válida"
    assert web._age_label(176400) == "Hace 2 d"
    assert web._status_label("Available") == "Disponible"
    assert web._status_label("Warning") == "Advertencia"
    assert web._status_label("stopped") == "Finalizada"
