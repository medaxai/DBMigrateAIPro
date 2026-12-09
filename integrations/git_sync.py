"""
Git/GitHub sync for migration projects (v1.3).

Version-controls a migration project's *artifacts* — the assessment, schema DDL,
converted code objects, and the validation/Merkle proof — so a migration is
reviewable in a PR and auditable forever. It deliberately does NOT commit the
bulk data (04_data_migration, dumps, CSV/parquet) — those are large and
reproducible, not source.

Pure subprocess git; no third-party deps. ``export_project`` works offline
(init + commit); ``push=True`` adds the network step. The committer identity is
passed per-commit (``-c user.*``) so we never mutate the user's global git config.
"""

from __future__ import annotations

import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from loguru import logger

_COMMITTER_NAME = "DBMigrateAIPro"
_COMMITTER_EMAIL = "copilot@medaxai.com"

# Artifacts we version vs bulk data we don't.
_GITIGNORE = """# DBMigrateAIPro — version migration artifacts, not bulk data.
# Schema DDL, converted code, and the validation PROOF are tracked;
# the actual data and large dumps are reproducible and excluded.
04_data_migration/
*.dmp
*.dump
*.csv
*.tsv
*.parquet
*.bak
*.log
__pycache__/
*.pyc
"""


@dataclass
class ExportResult:
    project_dir: str
    committed: bool
    commit_hash: Optional[str] = None
    files_committed: int = 0
    branch: str = "main"
    pushed: bool = False
    message: str = ""
    error: Optional[str] = None
    notes: List[str] = field(default_factory=list)


def _git(args: List[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=str(cwd),
        capture_output=True, text=True,
    )


def is_git_repo(path: str | Path) -> bool:
    p = Path(path)
    if not p.is_dir():
        return False
    r = _git(["rev-parse", "--is-inside-work-tree"], p)
    return r.returncode == 0 and r.stdout.strip() == "true"


def export_project(
    project_dir: str | Path,
    *,
    message: Optional[str] = None,
    branch: str = "main",
    push: bool = False,
    remote: Optional[str] = None,
    write_gitignore: bool = True,
) -> ExportResult:
    """Commit a migration project's artifacts to Git; optionally push.

    Parameters
    ----------
    message:  commit message (defaults to a timestamped one).
    branch:   branch name to use for a fresh repo.
    push:     if True and a remote is available, push after committing.
    remote:   git remote URL (e.g. https://github.com/org/repo.git). If given and
              no 'origin' exists yet, it is added.
    """
    p = Path(project_dir)
    res = ExportResult(project_dir=str(p), committed=False, branch=branch)
    if not p.is_dir():
        res.error = f"project dir does not exist: {p}"
        return res

    # 1. Init repo if needed (force the branch name on the unborn HEAD).
    if not is_git_repo(p):
        init = _git(["init"], p)
        if init.returncode != 0:
            res.error = f"git init failed: {init.stderr.strip()}"
            return res
        _git(["symbolic-ref", "HEAD", f"refs/heads/{branch}"], p)
        res.notes.append("initialised new git repository")

    # 2. Drop in the migration .gitignore (version artifacts, not data).
    if write_gitignore:
        gi = p / ".gitignore"
        if not gi.exists():
            gi.write_text(_GITIGNORE, encoding="utf-8")
            res.notes.append("wrote .gitignore (excludes bulk data)")

    # 3. Stage everything (gitignore filters the data out).
    add = _git(["add", "-A"], p)
    if add.returncode != 0:
        res.error = f"git add failed: {add.stderr.strip()}"
        return res

    # Anything staged?
    staged = _git(["diff", "--cached", "--name-only"], p)
    files = [f for f in staged.stdout.splitlines() if f.strip()]
    if not files:
        res.message = "nothing to commit (no artifact changes)"
        res.notes.append(res.message)
        return res

    # 4. Commit with a per-commit identity (no global config mutation).
    from datetime import datetime, timezone
    msg = message or f"migration artifacts — {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}"
    commit = _git(
        ["-c", f"user.name={_COMMITTER_NAME}", "-c", f"user.email={_COMMITTER_EMAIL}",
         "commit", "-m", msg],
        p,
    )
    if commit.returncode != 0:
        res.error = f"git commit failed: {commit.stderr.strip() or commit.stdout.strip()}"
        return res

    res.committed = True
    res.files_committed = len(files)
    res.message = msg
    rev = _git(["rev-parse", "HEAD"], p)
    res.commit_hash = rev.stdout.strip()[:12] if rev.returncode == 0 else None
    logger.info(f"[git-sync] committed {len(files)} artifact file(s) in {p} ({res.commit_hash})")

    # 5. Optional push (network).
    if push:
        if remote:
            has_origin = _git(["remote", "get-url", "origin"], p).returncode == 0
            _git(["remote", "set-url" if has_origin else "add", "origin", remote], p)
        pushed = _git(["push", "-u", "origin", branch], p)
        if pushed.returncode == 0:
            res.pushed = True
            logger.info(f"[git-sync] pushed {branch} → origin")
        else:
            res.notes.append(f"push failed: {pushed.stderr.strip()[:200]}")
            logger.warning(f"[git-sync] push failed: {pushed.stderr.strip()[:200]}")

    return res


# ── PR automation (v1.3 step 2, via the `gh` CLI) ────────────────────────────

@dataclass
class PRResult:
    ok: bool
    url: Optional[str] = None
    error: Optional[str] = None
    notes: List[str] = field(default_factory=list)


def gh_available() -> bool:
    """True if the GitHub CLI is installed."""
    try:
        return subprocess.run(["gh", "--version"], capture_output=True, text=True).returncode == 0
    except FileNotFoundError:
        return False


def _gh(args: List[str], cwd: Path) -> subprocess.CompletedProcess:
    return subprocess.run(["gh", *args], cwd=str(cwd), capture_output=True, text=True)


def validation_summary(project_dir: str | Path) -> str:
    """One-line data-integrity verdict from 05_validation/compare_report.json."""
    import json
    path = Path(project_dir) / "05_validation" / "compare_report.json"
    if not path.is_file():
        return "Validation: no proof found (run a migration with validation enabled)."
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return "Validation: report present but unreadable."
    partitions = data.get("partitions") or data.get("tables") or []
    mism = [p for p in partitions if isinstance(p, dict) and not p.get("match", True)]
    if partitions and not mism:
        return f"Validation: ✓ VERIFIED — all {len(partitions)} partitions match."
    if mism:
        return f"Validation: ✗ DATA MISMATCH — {len(mism)} partition(s) diverged. Do not merge."
    status = data.get("status") or data.get("result")
    return f"Validation: {status}" if status else "Validation: report present (no clear verdict)."


def create_pull_request(
    project_dir: str | Path,
    *,
    base: str = "main",
    head: Optional[str] = None,
    title: Optional[str] = None,
    body: Optional[str] = None,
    repo: Optional[str] = None,
) -> PRResult:
    """Open a PR for the migration via `gh pr create`. Body carries the verdict."""
    p = Path(project_dir)
    if not gh_available():
        return PRResult(False, error="GitHub CLI (gh) not found — install it and run `gh auth login`.")
    title = title or f"Migration: {p.name}"
    body = body or (
        "Automated migration PR from DBMigrateAIPro — review the converted schema, "
        "code, and validation proof before merging.\n\n" + validation_summary(p)
    )
    args = ["pr", "create", "--base", base, "--title", title, "--body", body]
    if head:
        args += ["--head", head]
    if repo:
        args += ["--repo", repo]
    r = _gh(args, p)
    if r.returncode == 0:
        url = (r.stdout.strip().splitlines() or [""])[-1].strip() or None
        logger.info(f"[git-sync] opened PR: {url}")
        return PRResult(True, url=url)
    return PRResult(False, error=(r.stderr.strip() or r.stdout.strip())[:300])


def publish_to_github(
    project_dir: str | Path,
    *,
    remote: str,
    branch: str = "migration",
    base: str = "main",
    message: Optional[str] = None,
    title: Optional[str] = None,
    body: Optional[str] = None,
) -> dict:
    """End-to-end: commit artifacts → push to *remote* on *branch* → open a PR."""
    export = export_project(project_dir, message=message, branch=branch, push=True, remote=remote)
    pr = PRResult(False, error="skipped (nothing committed/pushed)")
    if export.committed and export.pushed:
        pr = create_pull_request(project_dir, base=base, head=branch, title=title, body=body)
    return {"export": export, "pr": pr}
