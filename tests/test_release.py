"""
Tests for scripts/release.py — the version-bump automation.

We test the pure-Python parts (Version dataclass, file rewriters in dry-run
mode against a fixture tree). We do NOT exercise the git or pytest paths
because those would mutate the real repo.
"""
from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

# Load scripts/release.py as a module — it's not in any package
_RELEASE_PY = Path(__file__).parent.parent / "scripts" / "release.py"
spec = importlib.util.spec_from_file_location("release", _RELEASE_PY)
release = importlib.util.module_from_spec(spec)
sys.modules["release"] = release
spec.loader.exec_module(release)


# ── Version dataclass ─────────────────────────────────────────────────────────

class TestVersion:
    def test_parse_valid(self):
        v = release.Version.parse("1.2.3")
        assert (v.major, v.minor, v.patch) == (1, 2, 3)

    def test_parse_strips_whitespace(self):
        v = release.Version.parse("  1.0.0  ")
        assert v.patch == 0

    @pytest.mark.parametrize("bad", ["1.0", "v1.0.0", "1.0.0-rc1", "1.0.0.4", "abc"])
    def test_parse_rejects_invalid(self, bad):
        with pytest.raises(ValueError):
            release.Version.parse(bad)

    def test_bump_patch(self):
        assert str(release.Version.parse("1.0.0").bump("patch")) == "1.0.1"
        assert str(release.Version.parse("1.0.99").bump("patch")) == "1.0.100"

    def test_bump_minor_resets_patch(self):
        assert str(release.Version.parse("1.0.5").bump("minor")) == "1.1.0"

    def test_bump_major_resets_minor_and_patch(self):
        assert str(release.Version.parse("1.5.7").bump("major")) == "2.0.0"

    def test_bump_unknown_kind_raises(self):
        with pytest.raises(ValueError):
            release.Version.parse("1.0.0").bump("hotfix")

    def test_str(self):
        assert str(release.Version(1, 2, 3)) == "1.2.3"


# ── read_current_version ──────────────────────────────────────────────────────

def test_read_current_version_extracts_from_main_py(tmp_path, monkeypatch):
    fake_main = tmp_path / "main.py"
    fake_main.write_text(
        'APP_NAME = "DBMigrate Pro"\nAPP_VERSION = "1.2.3"\n# more...\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(release, "MAIN_PY", fake_main)
    v = release.read_current_version()
    assert (v.major, v.minor, v.patch) == (1, 2, 3)


def test_read_current_version_raises_if_missing(tmp_path, monkeypatch):
    fake_main = tmp_path / "main.py"
    fake_main.write_text("# no APP_VERSION here", encoding="utf-8")
    monkeypatch.setattr(release, "MAIN_PY", fake_main)
    with pytest.raises(SystemExit):
        release.read_current_version()


# ── update_main_py ────────────────────────────────────────────────────────────

def test_update_main_py_writes_new_version(tmp_path, monkeypatch):
    fake_main = tmp_path / "main.py"
    fake_main.write_text('APP_VERSION = "1.0.0"\n', encoding="utf-8")
    monkeypatch.setattr(release, "MAIN_PY", fake_main)

    release.update_main_py(release.Version(1, 0, 1), dry_run=False)
    assert 'APP_VERSION = "1.0.1"' in fake_main.read_text(encoding="utf-8")


def test_update_main_py_dry_run_doesnt_write(tmp_path, monkeypatch, capsys):
    fake_main = tmp_path / "main.py"
    fake_main.write_text('APP_VERSION = "1.0.0"\n', encoding="utf-8")
    monkeypatch.setattr(release, "MAIN_PY", fake_main)

    release.update_main_py(release.Version(1, 0, 1), dry_run=True)
    captured = capsys.readouterr()
    assert "[dry-run]" in captured.out
    assert 'APP_VERSION = "1.0.0"' in fake_main.read_text(encoding="utf-8")


def test_update_main_py_handles_single_quotes(tmp_path, monkeypatch):
    fake_main = tmp_path / "main.py"
    fake_main.write_text("APP_VERSION = '1.0.0'\n", encoding="utf-8")
    monkeypatch.setattr(release, "MAIN_PY", fake_main)

    release.update_main_py(release.Version(1, 0, 1), dry_run=False)
    text = fake_main.read_text(encoding="utf-8")
    assert "1.0.1" in text


# ── update_version_json ───────────────────────────────────────────────────────

def test_update_version_json_writes_full_payload(tmp_path, monkeypatch):
    fake_json = tmp_path / "version.json"
    monkeypatch.setattr(release, "VERSION_JSON", fake_json)

    release.update_version_json(
        release.Version(1, 1, 0),
        notes="New thing.",
        channel="stable",
        critical=False,
        dry_run=False,
    )
    payload = json.loads(fake_json.read_text(encoding="utf-8"))
    assert payload["latest"]    == "1.1.0"
    assert payload["channel"]   == "stable"
    assert payload["notes"]     == "New thing."
    assert "released_at"        in payload
    assert "min_supported"      not in payload  # non-critical → don't bump


def test_update_version_json_critical_bumps_min_supported(tmp_path, monkeypatch):
    fake_json = tmp_path / "version.json"
    monkeypatch.setattr(release, "VERSION_JSON", fake_json)

    release.update_version_json(
        release.Version(1, 0, 1),
        notes="Data corruption fix.",
        channel="stable",
        critical=True,
        dry_run=False,
    )
    payload = json.loads(fake_json.read_text(encoding="utf-8"))
    assert payload["min_supported"] == "1.0.1"


def test_update_version_json_release_notes_url_uses_anchor(tmp_path, monkeypatch):
    fake_json = tmp_path / "version.json"
    monkeypatch.setattr(release, "VERSION_JSON", fake_json)
    release.update_version_json(
        release.Version(1, 2, 3), notes="x", channel="stable",
        critical=False, dry_run=False,
    )
    payload = json.loads(fake_json.read_text(encoding="utf-8"))
    assert payload["release_notes_url"].endswith("#v1-2-3")


def test_update_version_json_dry_run_doesnt_write(tmp_path, monkeypatch, capsys):
    fake_json = tmp_path / "version.json"
    monkeypatch.setattr(release, "VERSION_JSON", fake_json)
    release.update_version_json(
        release.Version(1, 0, 1), notes="x", channel="stable",
        critical=False, dry_run=True,
    )
    assert not fake_json.exists()
    assert "[dry-run]" in capsys.readouterr().out


# ── update_changelog ──────────────────────────────────────────────────────────

def test_update_changelog_prepends_section(tmp_path, monkeypatch):
    fake_cl = tmp_path / "CHANGELOG.md"
    fake_cl.write_text(
        "# Changelog\n\nIntro.\n\n---\n\n## [1.0.0] — 2026-05-01 (Launch)\n\nThe initial release.\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(release, "CHANGELOG", fake_cl)

    release.update_changelog(
        release.Version(1, 0, 1), notes="Hotfix.", channel="stable",
        dry_run=False,
    )
    text = fake_cl.read_text(encoding="utf-8")
    # New entry appears BEFORE the v1.0.0 section
    idx_new = text.find("## [1.0.1]")
    idx_old = text.find("## [1.0.0]")
    assert 0 < idx_new < idx_old
    assert "Hotfix." in text


def test_update_changelog_handles_no_prior_section(tmp_path, monkeypatch):
    fake_cl = tmp_path / "CHANGELOG.md"
    fake_cl.write_text("# Changelog\n\n---\n", encoding="utf-8")
    monkeypatch.setattr(release, "CHANGELOG", fake_cl)
    release.update_changelog(
        release.Version(1, 0, 0), notes="First!", channel="stable",
        dry_run=False,
    )
    assert "## [1.0.0]" in fake_cl.read_text(encoding="utf-8")


def test_update_changelog_marks_beta_channel(tmp_path, monkeypatch):
    fake_cl = tmp_path / "CHANGELOG.md"
    fake_cl.write_text("# Changelog\n\n---\n\n## [1.0.0] — 2026-05-01\n\nx\n",
                       encoding="utf-8")
    monkeypatch.setattr(release, "CHANGELOG", fake_cl)
    release.update_changelog(
        release.Version(1, 1, 0), notes="Beta of v1.1.", channel="beta",
        dry_run=False,
    )
    assert "(beta)" in fake_cl.read_text(encoding="utf-8")


def test_update_changelog_dry_run_doesnt_write(tmp_path, monkeypatch):
    fake_cl = tmp_path / "CHANGELOG.md"
    original = "# Changelog\n\n---\n\n## [1.0.0] — 2026-05-01\n\nx\n"
    fake_cl.write_text(original, encoding="utf-8")
    monkeypatch.setattr(release, "CHANGELOG", fake_cl)
    release.update_changelog(
        release.Version(1, 0, 1), notes="x", channel="stable", dry_run=True,
    )
    assert fake_cl.read_text(encoding="utf-8") == original
