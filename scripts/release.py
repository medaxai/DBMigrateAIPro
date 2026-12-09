#!/usr/bin/env python3
"""
DBMigrate Pro — Release Automation
==================================

Bumps the version in lock-step across the four places where it lives:

  1. main.py                       APP_VERSION = "X.Y.Z"
  2. CHANGELOG.md                  new section header + entries
  3. website/public/version.json   {latest, released_at, notes, ...}
  4. git                           commit + annotated tag

The GUI is NOT in that list on purpose — the window title and header badge
read main.py through ``core.version``, so bumping (1) moves them too. They
used to carry their own literals and drifted out of sync with the release.

Usage::

    # Bump patch (1.0.0 -> 1.0.1)
    python scripts/release.py --bump patch --notes "Fix executemany on PG."

    # Bump minor (1.0.x -> 1.1.0)
    python scripts/release.py --bump minor --notes "Merkle validation."

    # Bump major (1.x.x -> 2.0.0)
    python scripts/release.py --bump major --notes "Snapshot-from-CDC."

    # Set an exact version
    python scripts/release.py --version 1.2.3 --notes "..."

    # Preview without writing
    python scripts/release.py --bump patch --notes "..." --dry-run

    # Beta channel
    python scripts/release.py --bump patch --channel beta --notes "..."

    # Mark a critical update (forces banner; not dismissable)
    python scripts/release.py --bump patch --notes "Data corruption fix" --critical

By default the script:
  • Refuses to run on a dirty working tree.
  • Refuses to run if `pytest` fails.
  • Refuses to push automatically — prints the commands instead.

That last bit is intentional: pushing main + tags is a "needs human"
action even with full project authority. Use --push to override.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parent.parent

MAIN_PY      = ROOT / "main.py"
CHANGELOG    = ROOT / "CHANGELOG.md"
VERSION_JSON = ROOT / "website" / "public" / "version.json"


# ── Version helpers ──────────────────────────────────────────────────────────

@dataclass(frozen=True)
class Version:
    major: int
    minor: int
    patch: int

    @classmethod
    def parse(cls, s: str) -> "Version":
        m = re.fullmatch(r"(\d+)\.(\d+)\.(\d+)", s.strip())
        if not m:
            raise ValueError(f"Not a valid SemVer: {s!r}")
        return cls(int(m.group(1)), int(m.group(2)), int(m.group(3)))

    def bump(self, kind: str) -> "Version":
        if kind == "patch":
            return Version(self.major, self.minor, self.patch + 1)
        if kind == "minor":
            return Version(self.major, self.minor + 1, 0)
        if kind == "major":
            return Version(self.major + 1, 0, 0)
        raise ValueError(f"Unknown bump kind: {kind}")

    def __str__(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"


# ── File operations ──────────────────────────────────────────────────────────

def read_current_version() -> Version:
    text = MAIN_PY.read_text(encoding="utf-8")
    m = re.search(r'APP_VERSION\s*=\s*["\'](\d+\.\d+\.\d+)["\']', text)
    if not m:
        raise SystemExit(f"Could not find APP_VERSION in {MAIN_PY}")
    return Version.parse(m.group(1))


def update_main_py(new_version: Version, dry_run: bool) -> None:
    text = MAIN_PY.read_text(encoding="utf-8")
    new_text = re.sub(
        r'(APP_VERSION\s*=\s*)["\']\d+\.\d+\.\d+["\']',
        rf'\g<1>"{new_version}"',
        text,
        count=1,
    )
    if text == new_text:
        raise SystemExit(
            f"main.py: APP_VERSION assignment was not modified. "
            "Pattern mismatch? Check the file format."
        )
    if dry_run:
        print(f"[dry-run] would update main.py: APP_VERSION -> {new_version}")
        return
    MAIN_PY.write_text(new_text, encoding="utf-8")
    print(f"  [ok] main.py: APP_VERSION -> {new_version}")


def update_version_json(
    new_version: Version,
    notes: str,
    channel: str,
    critical: bool,
    dry_run: bool,
) -> None:
    """
    Update website/public/version.json so the in-app update banner sees
    the new release within 6 hours of the customer's next launch.
    """
    if VERSION_JSON.exists():
        try:
            payload = json.loads(VERSION_JSON.read_text(encoding="utf-8"))
        except json.JSONDecodeError:
            payload = {}
    else:
        payload = {}

    payload["latest"]            = str(new_version)
    payload["channel"]           = channel
    payload["released_at"]       = _dt.datetime.utcnow().strftime("%Y-%m-%dT%H:%M:%SZ")
    payload["download_url"]      = (
        "https://github.com/rakeshmamidaladba/DBMigrateAIPro/releases/latest"
    )
    payload["release_notes_url"] = (
        f"https://medaxai.com/changelog#v{str(new_version).replace('.', '-')}"
    )
    payload["notes"]             = notes
    payload["schema_version"]    = 1
    if critical:
        # Forces the banner to render with the "⚠ Critical update" prefix.
        payload["min_supported"] = str(new_version)
    elif "min_supported" in payload and channel == "stable":
        # Don't churn an existing min_supported on a non-critical release.
        pass

    body = json.dumps(payload, indent=2) + "\n"
    if dry_run:
        try:
            display = VERSION_JSON.relative_to(ROOT)
        except ValueError:
            display = VERSION_JSON
        print(f"[dry-run] would write {display}:")
        for line in body.splitlines():
            print(f"           {line}")
        return
    VERSION_JSON.write_text(body, encoding="utf-8")
    print(f"  [ok] version.json: latest -> {new_version}")


def update_changelog(
    new_version: Version,
    notes: str,
    channel: str,
    dry_run: bool,
) -> None:
    """
    Insert a new section header at the top (after the first H1 + intro
    paragraph). Existing sections are left untouched.
    """
    if not CHANGELOG.exists():
        raise SystemExit(f"{CHANGELOG} not found")

    text = CHANGELOG.read_text(encoding="utf-8")
    today = _dt.date.today().strftime("%Y-%m-%d")

    section_header = (
        f"## [{new_version}] — {today}"
        + (f" ({channel})" if channel != "stable" else "")
    )
    new_section = f"""---

{section_header}

{notes.strip()}

"""

    # Insert before the first existing "## [..." header. If none exist,
    # append after the first --- separator.
    m = re.search(r"^## \[", text, flags=re.MULTILINE)
    if m:
        new_text = text[:m.start()] + new_section + text[m.start():]
    else:
        # No prior versioned section — append after the first horizontal rule
        m2 = re.search(r"^---\s*$", text, flags=re.MULTILINE)
        if m2:
            insert_at = m2.end() + 1
            new_text = text[:insert_at] + "\n" + new_section + text[insert_at:]
        else:
            new_text = text + "\n" + new_section

    if dry_run:
        print(f"[dry-run] would prepend to CHANGELOG.md:")
        for line in new_section.splitlines():
            print(f"           {line}")
        return
    CHANGELOG.write_text(new_text, encoding="utf-8")
    print(f"  [ok] CHANGELOG.md: prepended v{new_version} section")


# ── Git helpers ──────────────────────────────────────────────────────────────

def _run(cmd: list[str], check: bool = True, capture: bool = False) -> str:
    result = subprocess.run(
        cmd, cwd=ROOT, check=check,
        capture_output=capture, text=True,
    )
    return (result.stdout or "").strip()


def assert_clean_tree() -> None:
    out = _run(["git", "status", "--porcelain"], capture=True)
    if out:
        raise SystemExit(
            "Refusing to release: working tree is dirty.\n"
            "Commit, stash, or clean up first:\n"
            f"{out}"
        )


def assert_tests_pass() -> None:
    print("  • Running test suite...")
    try:
        out = subprocess.run(
            ["python", "-m", "pytest", "--tb=no", "-q", "-p", "no:warnings"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
    except FileNotFoundError as e:
        raise SystemExit(f"Could not run pytest: {e}")
    last = (out.stdout or out.stderr).splitlines()[-1] if (out.stdout or out.stderr) else ""
    if out.returncode != 0:
        print(out.stdout)
        print(out.stderr, file=sys.stderr)
        raise SystemExit(f"Refusing to release: tests failed. ({last})")
    print(f"    [ok] {last}")


def commit_and_tag(new_version: Version, notes: str, dry_run: bool) -> None:
    files = [
        str(MAIN_PY.relative_to(ROOT)),
        str(CHANGELOG.relative_to(ROOT)),
        str(VERSION_JSON.relative_to(ROOT)),
    ]
    msg = f"release: v{new_version}\n\n{notes.strip()}"
    tag = f"v{new_version}"

    if dry_run:
        print(f"[dry-run] would: git add {' '.join(files)}")
        print(f"[dry-run] would: git commit -m {msg!r}")
        print(f"[dry-run] would: git tag -a {tag} -m {msg!r}")
        return

    _run(["git", "add", *files])
    _run(["git", "commit", "-m", msg])
    _run(["git", "tag", "-a", tag, "-m", msg])
    print(f"  [ok] git: committed + tagged {tag}")


def maybe_push(new_version: Version, push: bool, dry_run: bool) -> None:
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], capture=True)
    tag = f"v{new_version}"
    if dry_run:
        print(f"[dry-run] would push branch {branch!r} and tag {tag!r}")
        return
    if push:
        _run(["git", "push", "origin", branch])
        _run(["git", "push", "origin", tag])
        print(f"  [ok] pushed {branch} + {tag} to origin")
    else:
        print()
        print("  Skipping push by default. To publish:")
        print(f"      git push origin {branch}")
        print(f"      git push origin {tag}")


# ── Entry point ──────────────────────────────────────────────────────────────

def main() -> None:
    ap = argparse.ArgumentParser(
        description="Bump the DBMigrate Pro release version in lock-step.",
    )
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--bump", choices=["patch", "minor", "major"],
                   help="Bump the current version by one level.")
    g.add_argument("--version", help="Set an exact version (e.g. 1.2.3).")
    ap.add_argument("--notes", required=True,
                    help="Release notes (1–3 sentences). Used in CHANGELOG, "
                         "version.json, commit, and tag.")
    ap.add_argument("--channel", choices=["stable", "beta"], default="stable",
                    help="Release channel. (default: stable)")
    ap.add_argument("--critical", action="store_true",
                    help="Mark as critical: bumps min_supported = latest. "
                         "Forces the in-app banner to show even on dismissed "
                         "versions.")
    ap.add_argument("--push", action="store_true",
                    help="Auto-push branch + tag to origin after commit.")
    ap.add_argument("--dry-run", action="store_true",
                    help="Print every action without modifying files or git.")
    ap.add_argument("--skip-tests", action="store_true",
                    help="Skip the pre-release pytest run. (use sparingly)")
    args = ap.parse_args()

    current = read_current_version()
    if args.version:
        try:
            new = Version.parse(args.version)
        except ValueError as e:
            raise SystemExit(str(e))
        if (new.major, new.minor, new.patch) <= (current.major, current.minor, current.patch):
            raise SystemExit(
                f"Refusing: explicit --version {new} is not newer than "
                f"current {current}. Use --bump or pass a higher number."
            )
    else:
        new = current.bump(args.bump)

    print()
    print(f"  Releasing DBMigrate Pro  {current} -> {new}  ({args.channel})")
    if args.critical:
        print("  [CRITICAL]  min_supported will be bumped — banner forced.")
    print()

    if not args.dry_run:
        assert_clean_tree()
    if not args.skip_tests:
        assert_tests_pass()

    update_main_py(new, args.dry_run)
    update_version_json(new, args.notes, args.channel, args.critical, args.dry_run)
    update_changelog(new, args.notes, args.channel, args.dry_run)
    commit_and_tag(new, args.notes, args.dry_run)
    maybe_push(new, args.push, args.dry_run)

    print()
    print(f"  Done.  v{new}  ready.")
    print()


if __name__ == "__main__":
    main()
