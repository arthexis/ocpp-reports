"""Isolate deploy dispatch tests from the real controller and host."""
import shutil

import pytest

from tests.support import REPO_ROOT


@pytest.fixture
def deploy_dispatch(tmp_path, monkeypatch):
    """Test the production shell dispatcher with a disposable controller stub."""
    root = tmp_path / "checkout"
    bootstrap = root / "bootstrap"
    bootstrap.mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "deploy.sh", root / "deploy.sh")
    launcher = bootstrap / "run-playbook.sh"
    launcher.write_text('#!/bin/sh\nexec ansible-playbook "$@"\n')
    launcher.chmod(0o755)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    return root / "deploy.sh"
