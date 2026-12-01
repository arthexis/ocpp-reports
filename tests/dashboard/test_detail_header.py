"""Shared header navigation labels must describe the actual destination."""
from jinja2 import Environment, FileSystemLoader, select_autoescape

from tests.support import REPO_ROOT


def test_detail_header_default_and_explicit_destinations():
    env = Environment(
        loader=FileSystemLoader(REPO_ROOT / "src/ocpp_reports/templates"),
        autoescape=select_autoescape(default=True),
    )
    header = env.get_template("detail_header.html.j2").module.detail_header
    for href in ("/", "/?tz=UTC#transactions", "/?tz=UTC#rfid-cards",
                 "/?tz=UTC#connectors"):
        default = header("Reports", href)
        explicit = header("Reports", href, "Dashboard")
        assert default == explicit
        assert f'href="{href}">← Dashboard</a>' in default
    charger = header("Reports", "/chargers/a/cp", "Cargador")
    assert 'href="/chargers/a/cp">← Cargador</a>' in charger
