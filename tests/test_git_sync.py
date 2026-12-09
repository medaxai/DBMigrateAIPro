"""Tests for integrations/git_sync.py — uses a local temp git repo, no network."""

from __future__ import annotations

from pathlib import Path

import json
from types import SimpleNamespace as NS

from integrations import git_sync
from integrations.git_sync import (
    create_pull_request,
    export_project,
    is_git_repo,
    publish_to_github,
    validation_summary,
)


def _make_project(root: Path) -> Path:
    """A mini migration project: artifacts + bulk data."""
    proj = root / "proj_hr"
    (proj / "01_assessment").mkdir(parents=True)
    (proj / "02_schema_ddl" / "02_tables").mkdir(parents=True)
    (proj / "05_validation").mkdir(parents=True)
    (proj / "04_data_migration").mkdir(parents=True)
    (proj / "01_assessment" / "report.json").write_text('{"ok": true}', encoding="utf-8")
    (proj / "02_schema_ddl" / "02_tables" / "employees.sql").write_text("CREATE TABLE ...", encoding="utf-8")
    (proj / "05_validation" / "compare_report.json").write_text('{"partitions": []}', encoding="utf-8")
    # bulk data that must NOT be committed
    (proj / "04_data_migration" / "employees.csv").write_text("a,b,c\n1,2,3\n", encoding="utf-8")
    (proj / "big.dmp").write_text("x" * 1000, encoding="utf-8")
    return proj


class TestExportProject:
    def test_init_and_commit_artifacts(self, tmp_path):
        proj = _make_project(tmp_path)
        res = export_project(proj, message="initial migration")
        assert res.committed and res.commit_hash
        assert is_git_repo(proj)
        assert res.branch == "main"
        assert res.files_committed >= 4  # .gitignore + 3 artifacts

    def test_excludes_bulk_data(self, tmp_path):
        proj = _make_project(tmp_path)
        export_project(proj)
        import subprocess
        tracked = subprocess.run(
            ["git", "ls-files"], cwd=str(proj), capture_output=True, text=True
        ).stdout
        assert "02_schema_ddl/02_tables/employees.sql" in tracked
        assert "05_validation/compare_report.json" in tracked   # proof IS versioned
        assert "04_data_migration/employees.csv" not in tracked  # data excluded
        assert "big.dmp" not in tracked                          # dump excluded
        assert ".gitignore" in tracked

    def test_second_export_no_changes(self, tmp_path):
        proj = _make_project(tmp_path)
        export_project(proj)
        res2 = export_project(proj)
        assert res2.committed is False
        assert "nothing to commit" in res2.message

    def test_second_export_with_new_artifact(self, tmp_path):
        proj = _make_project(tmp_path)
        export_project(proj)
        (proj / "02_schema_ddl" / "01_sequences").mkdir(parents=True)
        (proj / "02_schema_ddl" / "01_sequences" / "seq.sql").write_text("CREATE SEQUENCE ...", encoding="utf-8")
        res2 = export_project(proj, message="add sequences")
        assert res2.committed and res2.files_committed >= 1

    def test_missing_dir(self, tmp_path):
        res = export_project(tmp_path / "nope")
        assert res.committed is False and "does not exist" in (res.error or "")

    def test_push_without_remote_is_safe(self, tmp_path):
        proj = _make_project(tmp_path)
        res = export_project(proj, push=True)  # no remote → commit ok, push skipped/failed gracefully
        assert res.committed and res.pushed is False


class TestValidationSummary:
    def test_verified(self, tmp_path):
        v = tmp_path / "05_validation"; v.mkdir()
        (v / "compare_report.json").write_text(json.dumps({"partitions": [{"match": True}, {"match": True}]}), encoding="utf-8")
        assert "VERIFIED" in validation_summary(tmp_path) and "2 partitions" in validation_summary(tmp_path)

    def test_mismatch(self, tmp_path):
        v = tmp_path / "05_validation"; v.mkdir()
        (v / "compare_report.json").write_text(json.dumps({"partitions": [{"match": False}]}), encoding="utf-8")
        assert "DATA MISMATCH" in validation_summary(tmp_path)

    def test_missing(self, tmp_path):
        assert "no proof found" in validation_summary(tmp_path)


class TestCreatePullRequest:
    def test_builds_gh_command_and_parses_url(self, tmp_path, monkeypatch):
        captured = {}
        monkeypatch.setattr(git_sync, "gh_available", lambda: True)
        def fake_gh(args, cwd):
            captured["args"] = args
            return NS(returncode=0, stdout="https://github.com/org/repo/pull/7\n", stderr="")
        monkeypatch.setattr(git_sync, "_gh", fake_gh)
        res = create_pull_request(tmp_path, base="main", head="migration", title="T", body="B")
        assert res.ok and res.url == "https://github.com/org/repo/pull/7"
        a = captured["args"]
        assert a[:2] == ["pr", "create"]
        assert "--base" in a and "main" in a and "--head" in a and "migration" in a
        assert "--title" in a and "--body" in a

    def test_gh_missing(self, tmp_path, monkeypatch):
        monkeypatch.setattr(git_sync, "gh_available", lambda: False)
        res = create_pull_request(tmp_path)
        assert res.ok is False and "gh" in (res.error or "").lower()

    def test_gh_failure_reports_error(self, tmp_path, monkeypatch):
        monkeypatch.setattr(git_sync, "gh_available", lambda: True)
        monkeypatch.setattr(git_sync, "_gh", lambda args, cwd: NS(returncode=1, stdout="", stderr="no auth"))
        res = create_pull_request(tmp_path)
        assert res.ok is False and "no auth" in (res.error or "")

    def test_default_body_includes_validation_verdict(self, tmp_path, monkeypatch):
        v = tmp_path / "05_validation"; v.mkdir()
        (v / "compare_report.json").write_text(json.dumps({"partitions": [{"match": True}]}), encoding="utf-8")
        captured = {}
        monkeypatch.setattr(git_sync, "gh_available", lambda: True)
        def fake_gh(args, cwd):
            captured["args"] = args
            return NS(returncode=0, stdout="https://x/pull/1", stderr="")
        monkeypatch.setattr(git_sync, "_gh", fake_gh)
        create_pull_request(tmp_path)
        body = captured["args"][captured["args"].index("--body") + 1]
        assert "VERIFIED" in body


class TestGitSyncCLI:
    def test_commit_only_via_cli(self, tmp_path):
        from click.testing import CliRunner
        from main import cli
        proj = _make_project(tmp_path)
        res = CliRunner().invoke(cli, ["git-sync", str(proj)])
        assert res.exit_code == 0
        assert "committed" in res.output and "artifact file" in res.output

    def test_pr_without_remote_errors(self, tmp_path):
        from click.testing import CliRunner
        from main import cli
        proj = _make_project(tmp_path)
        res = CliRunner().invoke(cli, ["git-sync", str(proj), "--pr"])
        assert "--pr requires --remote" in res.output
