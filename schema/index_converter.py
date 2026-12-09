"""
IndexConverter — Oracle index DDL → PostgreSQL equivalents.

Handles the most common Oracle index variants:

  • B-tree (NORMAL)            → identical
  • UNIQUE                     → identical
  • DESCENDING                 → identical (PG supports DESC natively)
  • FUNCTION-BASED             → identical (PG supports expression indexes)
  • BITMAP                     → no PG equivalent → BRIN suggestion + B-tree fallback
  • REVERSE-key                → no PG equivalent → B-tree fallback + warning
  • Index-Organized Table (IOT) → not an index — heap table + CLUSTER suggestion
  • CASE/DECODE "partial-like"  → translated into PG WHERE-clause partial index when
                                  the predicate is recoverable, otherwise kept as
                                  expression index with a refactor suggestion
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional


# ── Result ────────────────────────────────────────────────────────────────────

@dataclass
class IndexResult:
    name:            str
    table:           str
    index_kind:      str            # NORMAL / UNIQUE / BITMAP / FUNCTION-BASED /
                                     # DESCENDING / REVERSE / IOT / PARTIAL_LIKE
    pg_sql:          str
    warnings:        List[str] = field(default_factory=list)
    suggestions:     List[str] = field(default_factory=list)
    auto_translated: bool      = True

    def __str__(self) -> str:
        return self.pg_sql


# ── Converter ─────────────────────────────────────────────────────────────────

class IndexConverter:
    """
    Convert one Oracle CREATE INDEX (or ORGANIZATION INDEX) statement at a time.

    Usage::

        c = IndexConverter()
        result = c.convert("CREATE BITMAP INDEX idx ON t(col)")
    """

    # ── Public API ────────────────────────────────────────────────────────────

    def convert(self, ddl: str) -> IndexResult:
        ddl = self._strip_leading_comments(ddl).strip().rstrip(";")
        upper = ddl.upper()

        if "ORGANIZATION INDEX" in upper:
            return self._convert_iot(ddl)
        if upper.lstrip().startswith("CREATE BITMAP INDEX"):
            return self._convert_bitmap(ddl)
        if upper.endswith(" REVERSE"):
            return self._convert_reverse(ddl)
        if self._is_partial_like(ddl):
            return self._convert_partial_like(ddl)
        if self._is_function_based(ddl):
            return self._convert_function_based(ddl)
        return self._convert_plain(ddl)

    # ── Helpers ──────────────────────────────────────────────────────────────

    @staticmethod
    def _strip_leading_comments(ddl: str) -> str:
        """Drop any leading '--' lines or blank lines so detection sees real DDL."""
        lines = ddl.splitlines()
        while lines and (not lines[0].strip() or lines[0].lstrip().startswith("--")):
            lines.pop(0)
        return "\n".join(lines)

    _NAME_RE = re.compile(
        r"CREATE\s+(?:UNIQUE\s+)?(?:BITMAP\s+)?INDEX\s+([A-Z0-9_\.]+)\s+ON\s+([A-Z0-9_\.]+)\s*\(",
        re.IGNORECASE,
    )

    def _name_and_table(self, ddl: str) -> tuple:
        m = self._NAME_RE.search(ddl)
        if not m:
            return ("", "")
        return (m.group(1).lower(), m.group(2).lower())

    def _column_list(self, ddl: str) -> str:
        """Return the parenthesised column expression after ON table(...)."""
        m = re.search(r"ON\s+[A-Z0-9_\.]+\s*\(", ddl, re.IGNORECASE)
        if not m:
            return ""
        start = m.end() - 1               # position of the '('
        depth = 0
        for i, ch in enumerate(ddl[start:], start):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return ddl[start:i + 1]
        return ""

    def _is_function_based(self, ddl: str) -> bool:
        cols = self._column_list(ddl)
        # Heuristic: a function-based index contains a '(' inside the column list
        # *other than* the wrapping one.
        if not cols:
            return False
        return cols.count("(") > 1

    def _is_partial_like(self, ddl: str) -> bool:
        cols = self._column_list(ddl).upper()
        # CASE WHEN ... THEN ... ELSE NULL END is the canonical partial-like idiom.
        return ("CASE" in cols and "ELSE NULL" in cols) or "DECODE(" in cols

    # ── Plain B-tree / UNIQUE / DESCENDING ──────────────────────────────────

    def _convert_plain(self, ddl: str) -> IndexResult:
        name, table = self._name_and_table(ddl)
        pg_sql = ddl + ";"
        kind = "DESCENDING" if " DESC" in ddl.upper() else (
            "UNIQUE" if "UNIQUE INDEX" in ddl.upper() else "NORMAL"
        )
        return IndexResult(
            name=name, table=table, index_kind=kind, pg_sql=pg_sql,
            auto_translated=True,
        )

    # ── Function-based ──────────────────────────────────────────────────────

    def _convert_function_based(self, ddl: str) -> IndexResult:
        name, table = self._name_and_table(ddl)
        # PG supports expression indexes natively. The DDL is identical except
        # column expressions sometimes need parens around them. We emit verbatim.
        pg_sql = ddl + ";"
        return IndexResult(
            name=name, table=table, index_kind="FUNCTION-BASED",
            pg_sql=pg_sql, auto_translated=True,
        )

    # ── Bitmap ──────────────────────────────────────────────────────────────

    def _convert_bitmap(self, ddl: str) -> IndexResult:
        name, table = self._name_and_table(ddl)
        cols = self._column_list(ddl)
        warnings = ["PostgreSQL has no BITMAP index — falling back to B-tree."]
        suggestions = [
            "For low-cardinality columns, consider a BRIN index instead: "
            f"CREATE INDEX {name} ON {table} USING BRIN {cols};",
            "PG can also build a bitmap *plan* on top of a regular B-tree at query "
            "time, so a plain B-tree often performs comparably for filter queries.",
        ]
        pg_sql = (
            f"-- Original Oracle index was BITMAP — see suggestions for BRIN alternative.\n"
            f"CREATE INDEX {name} ON {table} {cols};"
        )
        return IndexResult(
            name=name, table=table, index_kind="BITMAP",
            pg_sql=pg_sql, warnings=warnings, suggestions=suggestions,
            auto_translated=False,
        )

    # ── Reverse-key ─────────────────────────────────────────────────────────

    def _convert_reverse(self, ddl: str) -> IndexResult:
        # Strip trailing REVERSE keyword
        body = re.sub(r"\s+REVERSE$", "", ddl, flags=re.IGNORECASE)
        name, table = self._name_and_table(body)
        warnings = [
            "PostgreSQL has no REVERSE-key index — falling back to B-tree."
        ]
        suggestions = [
            "Reverse-key indexes are typically used in Oracle to combat "
            "right-hand index contention on monotonically-increasing keys. "
            "In PostgreSQL, this is rarely an issue thanks to lighter-weight "
            "page locking; a plain B-tree is usually sufficient.",
        ]
        pg_sql = (
            f"-- Original Oracle index used REVERSE — falling back to plain B-tree.\n"
            f"{body};"
        )
        return IndexResult(
            name=name, table=table, index_kind="REVERSE",
            pg_sql=pg_sql, warnings=warnings, suggestions=suggestions,
            auto_translated=False,
        )

    # ── IOT (Index-Organized Table) ─────────────────────────────────────────

    def _convert_iot(self, ddl: str) -> IndexResult:
        # Strip the ORGANIZATION INDEX clause, keep the table definition.
        cleaned = re.sub(
            r"\)\s*ORGANIZATION\s+INDEX\b",
            ")",
            ddl, flags=re.IGNORECASE,
        )
        m = re.search(r"CREATE\s+TABLE\s+([A-Z0-9_\.]+)", ddl, re.IGNORECASE)
        table = m.group(1).lower() if m else "unknown"
        warnings = [
            "PostgreSQL has no IOT (Index-Organized Table) — emitting a heap table."
        ]
        suggestions = [
            f"After loading data, run CLUSTER {table} USING <pk_index>; to "
            "physically order rows by the primary key. PG will not maintain that "
            "order automatically — re-CLUSTER periodically if order matters.",
            "Consider also a covering index (INCLUDE) to mimic IOT's "
            "index-only-scan benefits.",
        ]
        pg_sql = (
            f"-- Original was an Oracle IOT (index-organised heap).\n"
            f"-- PG has no equivalent — see suggestions for CLUSTER + covering index.\n"
            f"{cleaned.rstrip(';')};"
        )
        return IndexResult(
            name="", table=table, index_kind="IOT",
            pg_sql=pg_sql, warnings=warnings, suggestions=suggestions,
            auto_translated=False,
        )

    # ── Partial-like (CASE / DECODE) ────────────────────────────────────────

    _PARTIAL_CASE_RE = re.compile(
        r"\(\s*CASE\s+WHEN\s+(.+?)\s+THEN\s+([A-Z0-9_]+)\s+ELSE\s+NULL\s+END\s*\)",
        re.IGNORECASE | re.DOTALL,
    )

    def _convert_partial_like(self, ddl: str) -> IndexResult:
        name, table = self._name_and_table(ddl)
        cols = self._column_list(ddl)
        m = self._PARTIAL_CASE_RE.search(cols)
        warnings: list[str] = []
        suggestions: list[str] = []

        if m:
            predicate = m.group(1).strip()
            indexed_col = m.group(2).strip()
            pg_sql = (
                f"-- Original Oracle CASE…ELSE NULL END idiom translated to "
                f"PG partial index.\n"
                f"CREATE INDEX {name} ON {table} ({indexed_col}) "
                f"WHERE {predicate};"
            )
            return IndexResult(
                name=name, table=table, index_kind="PARTIAL_LIKE",
                pg_sql=pg_sql, auto_translated=True,
            )

        # Fallback — keep as expression index, recommend manual partial rewrite.
        warnings.append(
            "Partial-like CASE/DECODE idiom detected but predicate not auto-recoverable."
        )
        suggestions.append(
            "Rewrite as a PG partial index: "
            f"CREATE INDEX {name} ON {table} (<col>) WHERE <predicate>;"
        )
        return IndexResult(
            name=name, table=table, index_kind="PARTIAL_LIKE",
            pg_sql=ddl + ";",
            warnings=warnings, suggestions=suggestions,
            auto_translated=False,
        )
