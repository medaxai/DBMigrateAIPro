"""
`logger` has to be resolvable wherever a UI module uses it.

ui/main_window.py imported loguru locally, inside each function that needed
it, rather than once at module level. That convention holds right up until
someone adds a log line and forgets the import — which is what happened in
the CDC picker work:

    if self._cdc_tables:
        logger.info(f"Picker: mode={self._migration_mode}, ...")

NameError: name 'logger' is not defined, raised from _on_flash_clicked the
moment a migration started. The guard made it worse than a plain crash: the
call sits behind `if self._cdc_tables`, so it only fired once tables had been
marked for CDC — the feature failed on precisely the path it was added for,
and the global handler turned it into "the application will continue" with
the migration abandoned.

Nothing caught it. The handler is a Qt slot, so no unit test calls it, and
the module imports and compiles perfectly: an unresolved name inside a
function body is only an error when that line runs.

This test resolves the name statically instead. It is narrow by design —
`logger` only — because that is the name this codebase keeps reaching for
without binding it. Install pyflakes and run it over ui/ if you want the
general case.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

UI_DIR = Path(__file__).resolve().parents[1] / "ui"


def _ui_modules() -> list[Path]:
    return sorted(p for p in UI_DIR.glob("*.py") if p.name != "__init__.py")


def _binds_logger(node: ast.AST) -> bool:
    """True when *node*'s own body binds the name ``logger``.

    Counts the forms that actually make the name available: importing it
    from loguru under its own name or an alias of ``logger``, assigning to
    it, or receiving it as a parameter.
    """
    for n in ast.walk(node):
        if isinstance(n, ast.ImportFrom):
            for a in n.names:
                if (a.asname or a.name) == "logger":
                    return True
        elif isinstance(n, ast.Import):
            for a in n.names:
                if (a.asname or a.name.split(".")[0]) == "logger":
                    return True
        elif isinstance(n, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
            targets = getattr(n, "targets", None) or [getattr(n, "target", None)]
            for t in targets:
                if isinstance(t, ast.Name) and t.id == "logger":
                    return True
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        args = node.args
        names = [a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)]
        if args.vararg:
            names.append(args.vararg.arg)
        if args.kwarg:
            names.append(args.kwarg.arg)
        if "logger" in names:
            return True
    return False


def _module_binds_logger(tree: ast.Module) -> bool:
    """Module-level binding only — not one nested inside a function."""
    for stmt in tree.body:
        if isinstance(stmt, (ast.ImportFrom, ast.Import, ast.Assign, ast.AnnAssign)):
            if _binds_logger(stmt):
                return True
    return False


def _offenders(path: Path) -> list[tuple[str, int]]:
    """(function, lineno) for each use of ``logger`` that cannot resolve."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    if _module_binds_logger(tree):
        return []

    bad: list[tuple[str, int]] = []

    # Walk functions outermost-first, carrying whether an enclosing scope
    # bound the name — a nested helper inherits its parent's import.
    def walk(node: ast.AST, bound: bool, label: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                here = bound or _binds_logger(child)
                if not here:
                    for n in ast.walk(child):
                        if isinstance(n, ast.Name) and n.id == "logger" and \
                                isinstance(n.ctx, ast.Load):
                            bad.append((f"{label}{child.name}", n.lineno))
                            break
                walk(child, here, f"{label}{child.name}.")
            elif isinstance(child, ast.ClassDef):
                walk(child, bound, f"{child.name}.")
            else:
                walk(child, bound, label)

    walk(tree, False, "")
    return bad


@pytest.mark.parametrize("path", _ui_modules(), ids=lambda p: p.name)
def test_logger_is_resolvable_everywhere_it_is_used(path: Path) -> None:
    bad = _offenders(path)
    assert not bad, (
        f"{path.name} uses `logger` where the name is not bound — this raises "
        f"NameError only when the line runs, so it will not show up in an "
        f"import test:\n"
        + "\n".join(f"    {fn} (line {ln})" for fn, ln in bad)
        + "\nAdd `from loguru import logger` at module level, or inside the "
          "function."
    )


class TestTheCheckItselfWorks:
    """A detector that cannot fail is not a gate."""

    @staticmethod
    def _write(tmp_path: Path, body: str) -> Path:
        p = tmp_path / "sample.py"
        p.write_text(body, encoding="utf-8")
        return p

    def test_catches_the_real_defect(self, tmp_path):
        p = self._write(tmp_path, "def go(self):\n    logger.info('x')\n")
        assert _offenders(p) == [("go", 2)]

    def test_accepts_a_module_level_import(self, tmp_path):
        p = self._write(
            tmp_path, "from loguru import logger\n\ndef go():\n    logger.info('x')\n"
        )
        assert _offenders(p) == []

    def test_accepts_a_local_import(self, tmp_path):
        p = self._write(
            tmp_path, "def go():\n    from loguru import logger\n    logger.info('x')\n"
        )
        assert _offenders(p) == []

    def test_accepts_an_aliased_import(self, tmp_path):
        p = self._write(
            tmp_path,
            "def go():\n    from loguru import logger as logger\n    logger.info('x')\n",
        )
        assert _offenders(p) == []

    def test_a_nested_helper_inherits_the_outer_import(self, tmp_path):
        p = self._write(
            tmp_path,
            "def outer():\n"
            "    from loguru import logger\n"
            "    def inner():\n"
            "        logger.info('x')\n"
            "    inner()\n",
        )
        assert _offenders(p) == []

    def test_a_sibling_function_does_not_inherit_it(self, tmp_path):
        """The import in one method says nothing about the next one — which is
        exactly how the real defect slipped in."""
        p = self._write(
            tmp_path,
            "class W:\n"
            "    def a(self):\n"
            "        from loguru import logger\n"
            "        logger.info('x')\n"
            "    def b(self):\n"
            "        logger.info('y')\n",
        )
        assert _offenders(p) == [("W.b", 6)]

    def test_a_logger_parameter_counts_as_bound(self, tmp_path):
        p = self._write(tmp_path, "def go(logger):\n    logger.info('x')\n")
        assert _offenders(p) == []

    def test_an_assigned_logger_counts_as_bound(self, tmp_path):
        p = self._write(
            tmp_path,
            "def go():\n    logger = make()\n    logger.info('x')\n",
        )
        assert _offenders(p) == []
