"""Offline owner recipe preview, no node access."""
from pathlib import Path
import runpy
from types import SimpleNamespace

import pytest


def test_quality_preview(tmp_path, monkeypatch, capsys):
    import json

    script = Path(__file__).resolve().parents[1] / "quality-deploy"
    main = runpy.run_path(str(script))["main"]
    env = main.__globals__
    sha = "a" * 40
    root = tmp_path / ".local/share" / env["REPO"] / "checkouts" / sha
    root.mkdir(parents=True)
    for name in ("quality-deploy", "deploy.sh"):
        (root / name).touch(mode=0o755)
    monkeypatch.setitem(env, "ROOT", root)
    monkeypatch.setitem(env, "HOME", tmp_path)
    monkeypatch.setitem(env, "socket", SimpleNamespace(gethostname=lambda: "gway-004"))
    monkeypatch.setitem(env, "os", SimpleNamespace(geteuid=lambda: 1001, access=lambda *_: True, X_OK=1))
    original = Path.lstat

    def info(path):
        actual = original(path)
        return SimpleNamespace(st_uid=1001, st_mode=actual.st_mode & ~0o022)

    monkeypatch.setattr(Path, "lstat", info)
    monkeypatch.setattr(Path, "read_text", lambda self: "satellite")
    responses = {"rev-parse": sha, "status": "", "ls-files": "quality-deploy",
                 "config": "https://github.com/arthexis/" + env["REPO"] + ".git"}
    monkeypatch.setitem(env, "output", lambda *cmd: responses[cmd[1]])
    main(["--preview"])
    assert json.loads(capsys.readouterr().out) == {
        "schema": 1, "revision": sha, "checkout": str(root), "runner": str(root / "quality-deploy")}
    responses["status"] = " M deploy.sh"
    with pytest.raises(SystemExit):
        main(["--preview"])
    responses["status"] = ""
    monkeypatch.setitem(env, "socket", SimpleNamespace(gethostname=lambda: "gway-002"))
    with pytest.raises(SystemExit):
        main(["--preview"])
