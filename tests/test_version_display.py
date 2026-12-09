"""
The displayed version must be the real one.

The window title hardcoded "v1.0" and the header badge hardcoded "v2.0", while
the actual APP_VERSION was 1.0.0 and website/public/version.json advertised
1.0.0 as latest. Three literals, three answers, and a release bump moved none
of them. These tests pin the version to a single source.
"""

from __future__ import annotations

import json

import pytest
import re
from pathlib import Path

from core.version import app_version, display_version

REPO = Path(__file__).resolve().parents[1]
MAIN_PY = REPO / "main.py"


class TestVersionAccessor:
    def test_reads_app_version_from_main(self):
        declared = re.search(
            r'APP_VERSION\s*=\s*["\']([^"\']+)["\']',
            MAIN_PY.read_text(encoding="utf-8"),
        )
        assert declared, "main.py must declare APP_VERSION"
        assert app_version() == declared.group(1)

    def test_display_version_is_v_prefixed(self):
        assert display_version() == f"v{app_version()}"

    def test_missing_main_py_does_not_raise(self, tmp_path):
        """A GUI must still open if the version can't be read."""
        assert app_version(tmp_path / "nope.py") == "0.0.0"

    def test_malformed_main_py_does_not_raise(self, tmp_path):
        bad = tmp_path / "main.py"
        bad.write_text("# no version here\n", encoding="utf-8")
        assert app_version(bad) == "0.0.0"

    def test_reads_an_arbitrary_version(self, tmp_path):
        """Proves it tracks the constant rather than returning a baked-in value."""
        fake = tmp_path / "main.py"
        fake.write_text('APP_VERSION = "9.8.7"\n', encoding="utf-8")
        assert app_version(fake) == "9.8.7"
        assert display_version(fake) == "v9.8.7"


class TestNoHardcodedVersionsInUI:
    """Guards against a literal creeping back into the chrome.

    This originally checked main_window.py alone, which is exactly how it
    missed two more literals in migration_builder.py — that screen's header
    said "v1.0" while the main window said "v1.0.0". The sweep now covers
    every UI module, because the defect is "a version typed by hand
    anywhere", not "a version typed by hand in one known file".
    """

    LITERAL = re.compile(r'["\']v\d+\.\d+(?:\.\d+)?[^"\']*["\']')

    def test_no_ui_module_hardcodes_a_version(self):
        offenders = {}
        for path in sorted((REPO / "ui").rglob("*.py")):
            found = self.LITERAL.findall(path.read_text(encoding="utf-8"))
            if found:
                offenders[path.name] = found
        assert not offenders, (
            f"hardcoded version literal(s) — derive from core.version: {offenders}"
        )

    def test_window_title_and_badge_use_the_accessor(self):
        source = (REPO / "ui" / "main_window.py").read_text(encoding="utf-8")
        assert source.count("display_version()") >= 2, (
            "both the window title and the header badge must derive the version"
        )

    def test_migration_builder_uses_the_accessor(self):
        source = (REPO / "ui" / "migration_builder.py").read_text(encoding="utf-8")
        assert source.count("display_version()") >= 2, (
            "the builder's header badge and status bar must derive the version"
        )


class TestPublishedVersionAgrees:
    def test_version_json_latest_matches_app_version(self):
        """The update checker compares APP_VERSION against this file; if they
        disagree, every install thinks it is out of date (or ahead of) latest."""
        vj = REPO / "website" / "public" / "version.json"
        if not vj.exists():
            pytest.skip("the website is not part of the public source snapshot")
        published = json.loads(vj.read_text(encoding="utf-8"))
        assert published["latest"] == app_version()

    def test_changelog_documents_the_current_version(self):
        changelog = (REPO / "CHANGELOG.md").read_text(encoding="utf-8")
        assert f"## [{app_version()}]" in changelog


class TestUpdateCheckerUsesSharedAccessor:
    def test_update_checker_agrees(self):
        from core.update_checker import _current_version

        assert _current_version() == app_version()
