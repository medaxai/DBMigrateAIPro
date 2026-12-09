"""
PartitionConverter — Oracle partition DDL → PostgreSQL declarative partitioning.

Handles RANGE, LIST, HASH, REFERENCE, INTERVAL, and COMPOSITE strategies.
Produces a `PartitionResult` that includes:

  • pg_sql           — the converted PostgreSQL DDL (parent + child partitions)
  • strategy         — one of: RANGE / LIST / HASH / REFERENCE / INTERVAL / COMPOSITE
  • column           — the partitioning column(s)
  • subpartitions    — count and strategy if composite
  • warnings         — surfaced issues (e.g. INTERVAL maps to pg_partman)
  • suggestions      — recommended workarounds for non-translatable bits
  • auto_translated  — True if the conversion is mechanical, False otherwise
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import List, Optional


# ── Result ────────────────────────────────────────────────────────────────────

@dataclass
class PartitionResult:
    table:           str
    strategy:        str            # RANGE / LIST / HASH / REFERENCE / INTERVAL / COMPOSITE
    column:          str
    pg_sql:          str
    subpartitions:   int = 0
    sub_strategy:    str = ""
    warnings:        List[str] = field(default_factory=list)
    suggestions:     List[str] = field(default_factory=list)
    auto_translated: bool = True

    def __str__(self) -> str:
        return self.pg_sql


# ── Converter ─────────────────────────────────────────────────────────────────

class PartitionConverter:
    """
    Convert an Oracle CREATE TABLE … PARTITION BY … statement into PostgreSQL
    declarative partitioning syntax.

    Usage::

        converter = PartitionConverter()
        result = converter.convert(oracle_ddl)
        print(result.pg_sql)
    """

    # ── Public API ────────────────────────────────────────────────────────────

    def convert(self, ddl: str) -> PartitionResult:
        ddl = ddl.strip().rstrip(";")
        table = self._extract_table_name(ddl)
        body  = self._extract_create_body(ddl)
        partition_clause = self._extract_partition_clause(ddl)

        if partition_clause is None:
            return PartitionResult(
                table=table, strategy="NONE", column="",
                pg_sql=ddl + ";",
                warnings=["No PARTITION BY clause found — passed through."],
                auto_translated=True,
            )

        strategy = self._detect_strategy(partition_clause)
        if strategy == "RANGE_INTERVAL":
            return self._convert_interval(table, body, partition_clause)
        if strategy == "RANGE":
            return self._convert_range(table, body, partition_clause)
        if strategy == "LIST":
            return self._convert_list(table, body, partition_clause)
        if strategy == "HASH":
            return self._convert_hash(table, body, partition_clause)
        if strategy == "REFERENCE":
            return self._convert_reference(table, body, partition_clause)
        if strategy == "COMPOSITE":
            return self._convert_composite(table, body, partition_clause)

        # Fallback — pass through with a warning
        return PartitionResult(
            table=table, strategy="UNKNOWN", column="",
            pg_sql=ddl + ";",
            warnings=[f"Unrecognised PARTITION clause: {partition_clause[:80]}…"],
            auto_translated=False,
        )

    # ── Parsing ───────────────────────────────────────────────────────────────

    def _extract_table_name(self, ddl: str) -> str:
        m = re.search(r"CREATE\s+TABLE\s+([A-Z0-9_\.]+)", ddl, re.IGNORECASE)
        return m.group(1).lower() if m else "unknown"

    def _extract_create_body(self, ddl: str) -> str:
        """Return the column-list block — the part inside the first balanced (...)."""
        start = ddl.find("(")
        if start < 0:
            return ""
        depth = 0
        for i, ch in enumerate(ddl[start:], start):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return ddl[start:i + 1]
        return ""

    def _extract_partition_clause(self, ddl: str) -> Optional[str]:
        m = re.search(r"PARTITION\s+BY\b", ddl, re.IGNORECASE)
        if not m:
            return None
        return ddl[m.start():]

    def _detect_strategy(self, clause: str) -> str:
        u = clause.upper()
        if "SUBPARTITION BY" in u:
            return "COMPOSITE"
        if "PARTITION BY REFERENCE" in u:
            return "REFERENCE"
        if "INTERVAL" in u and "PARTITION BY RANGE" in u:
            return "RANGE_INTERVAL"
        if "PARTITION BY RANGE" in u:
            return "RANGE"
        if "PARTITION BY LIST" in u:
            return "LIST"
        if "PARTITION BY HASH" in u:
            return "HASH"
        return "UNKNOWN"

    def _extract_partition_column(self, clause: str) -> str:
        m = re.search(
            r"PARTITION\s+BY\s+(?:RANGE|LIST|HASH)\s*\(\s*([A-Z0-9_]+)\s*\)",
            clause, re.IGNORECASE,
        )
        return m.group(1).lower() if m else ""

    # ── RANGE ────────────────────────────────────────────────────────────────

    def _convert_range(self, table: str, body: str, clause: str) -> PartitionResult:
        col = self._extract_partition_column(clause)
        children = self._extract_range_partitions(clause)
        warnings: list[str] = []
        suggestions: list[str] = []

        parent = (
            f"-- RANGE-partitioned table\n"
            f"CREATE TABLE {table} {body}\n"
            f"PARTITION BY RANGE ({col});"
        )

        child_ddls: list[str] = []
        prev_high: Optional[str] = None
        for name, high in children:
            low = prev_high if prev_high is not None else "MINVALUE"
            child_ddls.append(
                f"CREATE TABLE {table}_{name.lower()} "
                f"PARTITION OF {table} "
                f"FOR VALUES FROM ({low}) TO ({high});"
            )
            prev_high = high

        if not child_ddls:
            warnings.append("No partition definitions found in clause.")
            suggestions.append(
                "Add per-range partitions explicitly, or migrate via pg_partman."
            )

        pg_sql = parent + "\n\n" + "\n".join(child_ddls) + "\n"
        return PartitionResult(
            table=table, strategy="RANGE", column=col,
            pg_sql=pg_sql, warnings=warnings, suggestions=suggestions,
            auto_translated=bool(child_ddls),
        )

    def _extract_range_partitions(self, clause: str) -> List[tuple]:
        """Return [(name, high_value_expr), …] from VALUES LESS THAN clauses.
        Walks the string with a balanced-paren reader so nested calls like
        TO_DATE('2025-04-01','YYYY-MM-DD') don't split early on the inner ')'.
        """
        results: list[tuple] = []
        i = 0
        upper = clause.upper()
        while True:
            m = re.search(
                r"PARTITION\s+([A-Z0-9_]+)\s+VALUES\s+LESS\s+THAN\s*\(",
                upper[i:],
            )
            if not m:
                break
            name_start = i + m.start(1)
            name_end   = i + m.end(1)
            name = clause[name_start:name_end]
            paren_start = i + m.end()      # position right after the '('
            depth = 1
            j = paren_start
            while j < len(clause) and depth:
                if clause[j] == "(":
                    depth += 1
                elif clause[j] == ")":
                    depth -= 1
                j += 1
            if depth != 0:                  # unbalanced — give up
                break
            value_expr = clause[paren_start:j - 1].strip()
            results.append((name, self._translate_value_expr(value_expr)))
            i = j
        return results

    def _translate_value_expr(self, expr: str) -> str:
        """Translate Oracle date/value expressions to PG equivalents."""
        e = expr.strip()
        # TO_DATE('2025-01-01','YYYY-MM-DD') → DATE '2025-01-01'
        m = re.match(
            r"TO_DATE\s*\(\s*'([^']+)'\s*,\s*'[^']+'\s*\)",
            e, re.IGNORECASE,
        )
        if m:
            return f"DATE '{m.group(1)}'"
        if e.upper() == "MAXVALUE":
            return "MAXVALUE"
        return e

    # ── LIST ────────────────────────────────────────────────────────────────

    def _convert_list(self, table: str, body: str, clause: str) -> PartitionResult:
        col = self._extract_partition_column(clause)
        children = self._extract_list_partitions(clause)
        warnings: list[str] = []

        parent = (
            f"-- LIST-partitioned table\n"
            f"CREATE TABLE {table} {body}\n"
            f"PARTITION BY LIST ({col});"
        )

        child_ddls: list[str] = []
        for name, values in children:
            if values.strip().upper() == "DEFAULT":
                child_ddls.append(
                    f"CREATE TABLE {table}_{name.lower()} "
                    f"PARTITION OF {table} DEFAULT;"
                )
            else:
                child_ddls.append(
                    f"CREATE TABLE {table}_{name.lower()} "
                    f"PARTITION OF {table} FOR VALUES IN ({values});"
                )

        pg_sql = parent + "\n\n" + "\n".join(child_ddls) + "\n"
        return PartitionResult(
            table=table, strategy="LIST", column=col,
            pg_sql=pg_sql, warnings=warnings,
            auto_translated=bool(child_ddls),
        )

    def _extract_list_partitions(self, clause: str) -> List[tuple]:
        pattern = (
            r"PARTITION\s+([A-Z0-9_]+)\s+VALUES\s*\(\s*([^)]+)\s*\)"
        )
        return [
            (m.group(1), m.group(2).strip())
            for m in re.finditer(pattern, clause, re.IGNORECASE)
        ]

    # ── HASH ────────────────────────────────────────────────────────────────

    def _convert_hash(self, table: str, body: str, clause: str) -> PartitionResult:
        col = self._extract_partition_column(clause)
        m = re.search(r"PARTITIONS\s+(\d+)", clause, re.IGNORECASE)
        n = int(m.group(1)) if m else 0

        parent = (
            f"-- HASH-partitioned table ({n} partitions)\n"
            f"CREATE TABLE {table} {body}\n"
            f"PARTITION BY HASH ({col});"
        )
        children = "\n".join(
            f"CREATE TABLE {table}_p{i} PARTITION OF {table} "
            f"FOR VALUES WITH (MODULUS {n}, REMAINDER {i});"
            for i in range(n)
        )
        pg_sql = parent + ("\n\n" + children + "\n" if n else "\n")
        return PartitionResult(
            table=table, strategy="HASH", column=col,
            pg_sql=pg_sql, auto_translated=n > 0,
            warnings=[] if n else ["No PARTITIONS N specified."],
        )

    # ── INTERVAL (auto-extension of RANGE) ───────────────────────────────────

    def _convert_interval(self, table: str, body: str, clause: str) -> PartitionResult:
        col = self._extract_partition_column(clause)
        m = re.search(
            r"INTERVAL\s*\(\s*NUMTO(?:Y|D|YM|DS)INTERVAL\s*\(\s*(\d+)\s*,\s*'([^']+)'\s*\)\s*\)",
            clause, re.IGNORECASE,
        )
        every = f"{m.group(1)} {m.group(2).lower()}" if m else "1 day"

        parent = (
            f"-- INTERVAL partitioning — PG has no native auto-extend; use pg_partman\n"
            f"CREATE TABLE {table} {body}\n"
            f"PARTITION BY RANGE ({col});\n"
            f"\n-- After loading pg_partman:\n"
            f"-- SELECT partman.create_parent(\n"
            f"--     p_parent_table => 'public.{table}',\n"
            f"--     p_control      => '{col}',\n"
            f"--     p_type         => 'native',\n"
            f"--     p_interval     => '{every}'\n"
            f"-- );"
        )

        warnings = [
            "INTERVAL partitioning has no native PostgreSQL equivalent.",
        ]
        suggestions = [
            "Install pg_partman (or pg_cron) and call partman.create_parent() for "
            f"auto-creation every {every}. The seed RANGE table is generated above.",
        ]
        return PartitionResult(
            table=table, strategy="INTERVAL", column=col,
            pg_sql=parent + "\n",
            warnings=warnings, suggestions=suggestions,
            auto_translated=False,
        )

    # ── REFERENCE ────────────────────────────────────────────────────────────

    def _convert_reference(self, table: str, body: str, clause: str) -> PartitionResult:
        m = re.search(
            r"PARTITION\s+BY\s+REFERENCE\s*\(\s*([A-Z0-9_]+)\s*\)",
            clause, re.IGNORECASE,
        )
        fk_name = m.group(1) if m else ""

        warnings = [
            "REFERENCE partitioning has no PostgreSQL equivalent.",
        ]
        suggestions = [
            f"Determine the parent table from the FK constraint '{fk_name}', "
            "look up its partitioning strategy, and replicate it on this table "
            "(typically RANGE or LIST on the matching column).",
        ]
        pg_sql = (
            f"-- REFERENCE partitioning is not supported in PostgreSQL.\n"
            f"-- Replicate the parent's partitioning manually on {table}.\n"
            f"CREATE TABLE {table} {body};\n"
        )
        return PartitionResult(
            table=table, strategy="REFERENCE", column="",
            pg_sql=pg_sql,
            warnings=warnings, suggestions=suggestions,
            auto_translated=False,
        )

    # ── COMPOSITE (RANGE/LIST/HASH × HASH/LIST) ─────────────────────────────

    def _convert_composite(self, table: str, body: str, clause: str) -> PartitionResult:
        u = clause.upper()
        primary = "RANGE" if "PARTITION BY RANGE" in u else (
                  "LIST" if "PARTITION BY LIST" in u else "HASH")
        sub = "HASH" if "SUBPARTITION BY HASH" in u else (
              "LIST" if "SUBPARTITION BY LIST" in u else "RANGE")

        col = self._extract_partition_column(clause)
        sub_col_m = re.search(
            r"SUBPARTITION\s+BY\s+(?:RANGE|LIST|HASH)\s*\(\s*([A-Z0-9_]+)\s*\)",
            clause, re.IGNORECASE,
        )
        sub_col = sub_col_m.group(1).lower() if sub_col_m else ""

        sub_n_m = re.search(r"SUBPARTITIONS\s+(\d+)", clause, re.IGNORECASE)
        sub_n = int(sub_n_m.group(1)) if sub_n_m else 0

        parent = (
            f"-- COMPOSITE partitioning: {primary} on {col}, then {sub} on {sub_col}\n"
            f"CREATE TABLE {table} {body}\n"
            f"PARTITION BY {primary} ({col});"
        )

        children: list[str] = []
        # Generate primary partitions (re-using RANGE/LIST extractors)
        if primary == "RANGE":
            prim_parts = self._extract_range_partitions(clause)
            prev_high: Optional[str] = None
            for name, high in prim_parts:
                low = prev_high if prev_high is not None else "MINVALUE"
                child = (
                    f"CREATE TABLE {table}_{name.lower()} "
                    f"PARTITION OF {table} "
                    f"FOR VALUES FROM ({low}) TO ({high}) "
                    f"PARTITION BY {sub} ({sub_col});"
                )
                children.append(child)
                # Sub-partitions (HASH N): expand mechanically
                if sub == "HASH" and sub_n:
                    for i in range(sub_n):
                        children.append(
                            f"CREATE TABLE {table}_{name.lower()}_p{i} "
                            f"PARTITION OF {table}_{name.lower()} "
                            f"FOR VALUES WITH (MODULUS {sub_n}, REMAINDER {i});"
                        )
                prev_high = high

        warnings = []
        if not children:
            warnings.append(
                "Composite layout detected but inner partitions could not be enumerated."
            )
        return PartitionResult(
            table=table, strategy="COMPOSITE", column=col,
            sub_strategy=sub, subpartitions=sub_n,
            pg_sql=parent + "\n\n" + "\n".join(children) + "\n",
            warnings=warnings,
            auto_translated=bool(children),
        )
