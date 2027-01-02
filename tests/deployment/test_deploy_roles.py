"""Deployment role selection regression tests (no Ansible installation required)."""
import os
import subprocess

import pytest



def deploy(tmp_path, deploy_dispatch, role=None, *, installed=False, marker=None):
    root = tmp_path / "install"
    root.mkdir(exist_ok=True)
    if installed:
        (root / "releases").mkdir(exist_ok=True)
    if marker is not None:
        (root / "role").write_text(marker)
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir(exist_ok=True)
    executable = fake_bin / "ansible-playbook"
    executable.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\"\n")
    executable.chmod(0o755)
    env = dict(os.environ, OCPP_REPORTS_INSTALL_ROOT=str(root),
               OCPP_REPORTS_CLI_LINK=str(tmp_path / "cli"),
               PATH=f"{fake_bin}:{os.environ['PATH']}")
    args = ["sh", str(deploy_dispatch)] + ([role] if role else [])
    return subprocess.run(args, env=env, capture_output=True, text=True)


@pytest.mark.parametrize("role", ["terminal", "satellite", "watchtower", "control"])
def test_initial_explicit_role(tmp_path, deploy_dispatch, role):
    result = deploy(tmp_path, deploy_dispatch, "--" + role)
    assert result.returncode == 0
    assert "reports_role=" + role in result.stdout


def test_initial_default_terminal(tmp_path, deploy_dispatch):
    result = deploy(tmp_path, deploy_dispatch)
    assert result.returncode == 0
    assert "reports_role=terminal" in result.stdout


def test_reinstall_reuses_persisted_role(tmp_path, deploy_dispatch):
    result = deploy(tmp_path, deploy_dispatch, installed=True, marker="satellite\n")
    assert result.returncode == 0
    assert "reports_role=satellite" in result.stdout


def test_repeating_role_is_idempotent(tmp_path, deploy_dispatch):
    result = deploy(tmp_path, deploy_dispatch, "--watchtower", installed=True, marker="watchtower\n")
    assert result.returncode == 0
    assert "reports_role=watchtower" in result.stdout


def test_role_change_rejected(tmp_path, deploy_dispatch):
    result = deploy(tmp_path, deploy_dispatch, "--control", installed=True, marker="terminal\n")
    assert result.returncode != 0
    assert "uninstall" in result.stderr


def test_partial_install_requires_explicit_role(tmp_path, deploy_dispatch):
    result = deploy(tmp_path, deploy_dispatch, installed=True)
    assert result.returncode != 0
    assert "requires an explicit role" in result.stderr


def test_partial_install_resumes_with_explicit_role(tmp_path, deploy_dispatch):
    result = deploy(tmp_path, deploy_dispatch, "--satellite", installed=True)
    assert result.returncode == 0
    assert "reports_role=satellite" in result.stdout


def test_invalid_marker_rejected(tmp_path, deploy_dispatch):
    result = deploy(tmp_path, deploy_dispatch, marker="unknown")
    assert result.returncode != 0
    assert "Invalid existing" in result.stderr
