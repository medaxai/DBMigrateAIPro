"""Every run writes the tool log — the only trace a double-click launch leaves."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from core import app_logging

ROOT = Path(__file__).resolve().parent.parent


def test_log_dir_defaults_under_home(monkeypatch):
    monkeypatch.delenv(app_logging.LOG_DIR_ENV, raising=False)
    assert app_logging.log_dir() == Path.home() / ".dbmigratepro" / "logs"


def test_log_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv(app_logging.LOG_DIR_ENV, str(tmp_path))
    assert app_logging.log_dir() == tmp_path


def test_a_run_writes_a_dated_log_file(tmp_path):
    env = {**os.environ, app_logging.LOG_DIR_ENV: str(tmp_path / "logs")}
    out = subprocess.run([sys.executable, str(ROOT / "main.py"), "--version"],
                         cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr
    files = list((tmp_path / "logs").glob("dbmigratepro_*.log"))
    assert len(files) == 1
    assert "DBMigrate Pro" in files[0].read_text(encoding="utf-8")


def test_unwritable_log_dir_does_not_stop_startup(monkeypatch, tmp_path):
    blocker = tmp_path / "file"
    blocker.write_text("x")
    monkeypatch.setenv(app_logging.LOG_DIR_ENV, str(blocker / "logs"))
    monkeypatch.setattr(app_logging, "_sink_id", None)
    assert app_logging.setup_file_logging("t") is None


def test_shipped_icon_exists():
    assert (ROOT / "assets" / "dbmigratepro.ico").stat().st_size > 1000
