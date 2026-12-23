"""Regression checks for the service identity and fresh-launch probe."""

import os
import plistlib
import runpy
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path

from whatsapp_mcp.db import probe_chat_storage

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def test_runtime_check_rejects_another_executable_with_same_name(tmp_path):
    project = tmp_path / "sample project"
    scripts = project / "scripts"
    scripts.mkdir(parents=True)
    script = scripts / "ensure-fda-python.sh"
    shutil.copy2(SCRIPTS / script.name, script)
    venv = project / ".venv/bin"
    venv.mkdir(parents=True)
    runtime = tmp_path / "runtime"
    pinned = runtime / "bin/whatsapp-mcp-python"
    pinned.parent.mkdir(parents=True)
    pinned.touch(mode=0o700)
    other = tmp_path / pinned.name
    other.touch(mode=0o700)
    env = dict(os.environ, WHATSAPP_MCP_RUNTIME_DIR=str(runtime))
    for alias in ("python", "python3"):
        (venv / alias).symlink_to(pinned)
    check = ["bash", str(script), "--check"]
    assert subprocess.check_output(check, env=env, text=True).strip() == str(pinned.resolve())
    for alias in ("python", "python3"):
        link = venv / alias
        link.unlink()
        link.symlink_to(other)
        assert subprocess.run(check, env=env, capture_output=True).returncode == 1
        assert link.resolve() == other.resolve()
        link.unlink()
        link.symlink_to(pinned)


def test_schema_probe_never_creates_missing_database(tmp_path):
    path = tmp_path / "ChatStorage #1.sqlite"
    assert probe_chat_storage(path) == "missing" and not path.exists()
    with sqlite3.connect(path) as conn:
        conn.execute("CREATE TABLE ZWACHATSESSION (Z_PK INTEGER PRIMARY KEY)")
    before = path.read_bytes()
    assert probe_chat_storage(path) == "ok" and path.read_bytes() == before


def test_background_probe_cleans_up_on_timeout(tmp_path, monkeypatch):
    module = runpy.run_path(str(SCRIPTS / "check-whatsapp-access.py"))
    calls = []
    monkeypatch.setenv("WHATSAPP_DB_DIR", str(tmp_path))
    monkeypatch.setenv("OPENROUTER_API_KEY", "ignored-value")

    def fake_launchctl(args, **kwargs):
        calls.append(args)
        if args[1] == "bootstrap":
            job = plistlib.loads(Path(args[3]).read_bytes())
            assert job["ProgramArguments"][:2] == [sys.executable, "-I"]
            assert job["EnvironmentVariables"] == {"HOME": str(Path.home()), "WHATSAPP_DB_DIR": str(tmp_path)}
            assert not job.get("KeepAlive")

    monkeypatch.setattr(subprocess, "run", fake_launchctl)
    assert module["check_launch"](timeout=0) == "timeout"
    start, stop = calls
    plist = Path(start[3])
    assert stop == ["launchctl", "bootout", f"{start[2]}/{plist.stem}"]
    assert not plist.exists()
