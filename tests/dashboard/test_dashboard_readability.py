"""Presentation-only regressions for the combined dashboard."""
from tests.support import REPO_ROOT
from pathlib import Path

from jinja2 import Environment


def test_stale_observations_never_look_live(dashboard_source):
    source = dashboard_source
    assert "Último: " not in source
    assert "último registro" not in source
    assert "Origen atrasado</span>" not in source
    assert ".status--historic" in source
    Environment().parse(source)


def test_desktop_table_scrolls_within_panel_and_mobile_is_compact(dashboard_source):
    source = dashboard_source
    assert ".connectors-panel .scroll{width:100%;max-width:100%;min-width:0;overflow-x:auto" in source
    assert ".connectors-panel table{min-width:1140px}" in source
    assert 'class="transactions-heading table-panel-heading"' in source
    assert '{% include "table_panel.css.j2" %}' in source
    assert ".connectors-panel tbody tr{padding:.4rem;margin-bottom:.45rem}" in source


def test_summary_count_meaning_is_visible_without_help(dashboard_source):
    source = dashboard_source
    assert 'class="operational-counts"' in source
    assert "estaciones" in source and "conectores" in source
    assert "Solo lectura · Refresco de pantalla cada 5 s" in source


def test_admin_timezone_inventory_example_is_explicit():
    doc = (REPO_ROOT / "docs/dashboard.md").read_text()
    assert '"timezones": ["America/Monterrey", "UTC"]' in doc
