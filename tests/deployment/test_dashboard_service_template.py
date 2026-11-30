"""Protect systemd unit rendering from Jinja whitespace-trimming regressions."""
from tests.support import REPO_ROOT
from pathlib import Path
import shlex

import pytest
from jinja2 import Environment, FileSystemLoader

TEMPLATES = REPO_ROOT / "ansible" / "templates"


@pytest.mark.parametrize("zones", [[], ["America/Monterrey"], ["America/Monterrey", "UTC"]])
def test_dashboard_service_execstart_stays_separate_from_restart(zones):
    # Ansible enables trim_blocks: an endfor at end-of-line otherwise consumes
    # the newline, appending Restart=on-failure to the --port argument.
    environment = Environment(loader=FileSystemLoader(TEMPLATES), trim_blocks=True)
    environment.filters["quote"] = shlex.quote
    unit = environment.get_template("ocpp-reports-dashboard.service.j2").render(
        reports_cli_link="/usr/local/bin/ocpp-reports-ci",
        reports_dashboard_timezones=zones,
    )
    lines = unit.splitlines()
    exec_lines = [line for line in lines if line.startswith("ExecStart=")]
    assert len(exec_lines) == 1
    assert "Restart=on-failure" in lines
    assert "RestartSec=5" in lines
    assert "Restart=" not in exec_lines[0]
    argv = shlex.split(exec_lines[0].removeprefix("ExecStart="))
    assert argv[:8] == [
        "/usr/local/bin/ocpp-reports-ci", "serve", "--database",
        "/var/lib/ocpp-reports/warehouse.sqlite", "--host", "127.0.0.1",
        "--port", "8080",
    ]
    assert argv[8:10] == ["--timezone-file", "/etc/ocpp-reports/dashboard.timezones.json"]
    assert argv[10:] == [item for zone in zones for item in ("--timezone", zone)]


@pytest.mark.parametrize("zones", [[], ["America/Monterrey", "UTC"]])
def test_rendered_dashboard_systemd_unit_verifies(zones, tmp_path):
    """Validate the rendered unit, not just its source template."""
    import shutil
    import subprocess

    if shutil.which("systemd-analyze") is None:
        pytest.skip("systemd-analyze unavailable (non-systemd platform)")
    environment = Environment(loader=FileSystemLoader(TEMPLATES), trim_blocks=True)
    environment.filters["quote"] = shlex.quote
    rendered = environment.get_template("ocpp-reports-dashboard.service.j2").render(
        reports_cli_link="/usr/bin/true",
        reports_dashboard_timezones=zones,
    )
    unit = tmp_path / "ocpp-reports-dashboard-preflight.service"
    unit.write_text(rendered, encoding="utf-8")
    result = subprocess.run(
        ["systemd-analyze", "verify", str(unit)],
        capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, (
        f"Rendered systemd unit invalid:\n{rendered}\n"
        f"stdout: {result.stdout}\nstderr: {result.stderr}"
    )
