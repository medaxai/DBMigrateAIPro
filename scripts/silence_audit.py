#!/usr/bin/env python
"""
Find every place this code can fail without telling anyone.

Asked why defects keep surfacing one user report at a time, the measurable
answer is that 5 of 135 test files touch a real database. The suite checks the
code against itself; the product meets reality only when someone points it at
a schema. The mechanism that turns a real failure into silence is an exception
handler that discards what it caught.

Nearly every defect found by hand in this project was this shape:

    chunks_failed incremented in two places, read in none      silent shortfall
    cdc_status.json said RUNNING five hours after the process died
    blog_backlog.md said "0 owed" while the script computed 38
    the object picker dropped keyless tables without saying so
    "See the log for each chunk's error" — never logged

Not unrelated bugs. One mistake — *reporting an outcome nobody verified* —
repeated. This finds the remaining instances before a user does.

    python scripts/silence_audit.py                # ranked report
    python scripts/silence_audit.py --json         # machine-readable
    python scripts/silence_audit.py --max-critical 0   # gate: fail on any

Severity is about what the silence costs, not how it is written:

  critical  a data-path or verification module swallows entirely. A wrong
            answer can reach the user with nothing logged.
  high      swallowed, or logged only at DEBUG, in a module that decides
            whether something succeeded.
  medium    swallowed in supporting code — recoverable, but unexplained.
  low       cleanup paths (disconnect, close, unlink) where failing to tidy
            up genuinely does not matter.
"""
from __future__ import annotations

import ast
import json
import sys
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Optional

ROOT = Path(__file__).resolve().parents[1]

#: Modules whose job is to move or vouch for data. Silence here is a wrong
#: answer, not a missing log line.
DATA_PATH = ("core/", "cdc/", "connectors/", "schema/")
#: Supporting code: a swallowed error degrades a feature without corrupting
#: anything.
SUPPORTING = ("ai/", "api/", "scripts/", "ui/")

#: Calls whose failure genuinely does not matter — releasing something that is
#: already gone, or tidying up on the way out.
CLEANUP_HINTS = (
    "disconnect", "close", "unlink", "rmtree", "remove", "cleanup",
    "rollback", "stop", "terminate", "kill", "deleteLater", "quit",
)

#: Verification verbs. A handler inside one of these is the worst case: the
#: function exists to decide whether something is correct.
VERIFY_HINTS = (
    "verify", "validate", "check", "count", "compare", "assert", "audit",
)


@dataclass
class Finding:
    path: str
    line: int
    function: str
    severity: str
    kind: str
    detail: str


def _is_cleanup(node: ast.Try) -> bool:
    """True when the guarded body is only tidying up."""
    names = []
    for n in ast.walk(node):
        if isinstance(n, ast.Call):
            f = n.func
            if isinstance(f, ast.Attribute):
                names.append(f.attr)
            elif isinstance(f, ast.Name):
                names.append(f.id)
    if not names:
        return False
    return all(any(h in nm.lower() for h in CLEANUP_HINTS) for nm in names)


def _handler_kind(h: ast.ExceptHandler) -> Optional[tuple[str, str]]:
    """Classify what a handler does with what it caught."""
    body = [s for s in h.body if not isinstance(s, ast.Pass)]

    # Re-raising or returning a described failure is not silence.
    for s in ast.walk(h):
        if isinstance(s, ast.Raise):
            return None

    if not body:
        return "swallowed", "discards the exception entirely"

    logged_at = None
    only_logging = True
    for stmt in body:
        found_log = False
        for n in ast.walk(stmt):
            if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute):
                owner = getattr(n.func.value, "id", "")
                if owner in ("logger", "log", "_log"):
                    logged_at = n.func.attr.lower()
                    found_log = True
        if not found_log and not isinstance(stmt, (ast.Pass, ast.Expr)):
            only_logging = False

    if logged_at in ("debug", "trace") and only_logging:
        return "debug_only", f"logged at {logged_at} — invisible by default"
    if logged_at:
        return None          # warning/error/info: the failure is visible
    return "swallowed", "caught, and nothing is logged or raised"


def _severity(rel: str, func: str, kind: str, cleanup: bool) -> str:
    if cleanup:
        return "low"
    in_data = rel.replace("\\", "/").startswith(DATA_PATH)
    verifying = any(v in func.lower() for v in VERIFY_HINTS)
    if in_data and (kind == "swallowed" or verifying):
        return "critical" if kind == "swallowed" else "high"
    if in_data:
        return "high"
    if verifying:
        return "high"
    return "medium"


def scan(path: Path) -> list[Finding]:
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except (SyntaxError, UnicodeDecodeError):
        return []
    rel = str(path.relative_to(ROOT))
    out: list[Finding] = []

    func_at: dict[int, str] = {}

    def walk(node: ast.AST, fn: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                walk(child, child.name)
            elif isinstance(child, ast.ClassDef):
                walk(child, fn)
            else:
                if isinstance(child, ast.Try):
                    func_at[child.lineno] = fn
                walk(child, fn)

    walk(tree, "<module>")

    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        cleanup = _is_cleanup(node)
        fn = func_at.get(node.lineno, "<module>")
        for h in node.handlers:
            k = _handler_kind(h)
            if k is None:
                continue
            kind, detail = k
            out.append(Finding(
                path=rel, line=h.lineno, function=fn,
                severity=_severity(rel, fn, kind, cleanup),
                kind=kind, detail=detail,
            ))
    return out


def main() -> int:
    files: list[Path] = []
    for pkg in DATA_PATH + SUPPORTING:
        files.extend(sorted((ROOT / pkg.rstrip("/")).rglob("*.py")))

    findings: list[Finding] = []
    for f in files:
        # Match against the path *relative to the repo*, never the absolute
        # one. Testing `".claude" in str(f)` excluded every file when the
        # checkout happens to live under a .claude worktree directory, and the
        # audit then reported "0 handlers hide a failure" — a clean bill of
        # health produced by scanning nothing. Exactly the failure mode this
        # script exists to find.
        rel = f.relative_to(ROOT).as_posix()
        if "test" in f.name or rel.startswith(".claude/"):
            continue
        findings.extend(scan(f))

    order = {"critical": 0, "high": 1, "medium": 2, "low": 3}
    findings.sort(key=lambda f: (order[f.severity], f.path, f.line))

    if "--json" in sys.argv:
        print(json.dumps([asdict(f) for f in findings], indent=2))
        return 0

    counts = {s: sum(1 for f in findings if f.severity == s) for s in order}
    print("Silent-failure audit")
    print(f"  files scanned : {len(files)}")
    print(f"  handlers that hide a failure : {len(findings)}")
    for s in order:
        print(f"    {s:<9} {counts[s]}")

    for sev in ("critical", "high"):
        rows = [f for f in findings if f.severity == sev]
        if not rows:
            continue
        print(f"\n{sev.upper()} — {len(rows)}")
        for f in rows[:40]:
            print(f"  {f.path}:{f.line}  {f.function}()")
            print(f"      {f.detail}")
        if len(rows) > 40:
            print(f"  … and {len(rows) - 40} more")

    cap = None
    for i, a in enumerate(sys.argv):
        if a == "--max-critical" and i + 1 < len(sys.argv):
            cap = int(sys.argv[i + 1])
    if cap is not None and counts["critical"] > cap:
        print(f"\nFAIL: {counts['critical']} critical > allowed {cap}")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
