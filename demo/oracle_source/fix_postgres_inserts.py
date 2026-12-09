"""
fix_postgres_inserts.py — convert PG-style multi-row INSERT to Oracle INSERT ALL.

Background
──────────
The early demo data generator (generate.py before 2026-05-23) emitted
PostgreSQL/MySQL-style multi-row INSERT:

    INSERT INTO date_dim (col1, col2, ...) VALUES
      (row1...),
      (row2...),
      ...
      (rowN...);

Oracle (any version, including 23ai) rejects this with ORA-00933.  The
generator has since been patched to emit Oracle's INSERT ALL form, but
SQL files produced by the old generator still need conversion.

What this script does
─────────────────────
For each multi-row INSERT block in the input file, emit the equivalent
``INSERT ALL ... SELECT 1 FROM DUAL`` (with the batch broken at every
500 rows to stay well under Oracle's INSERT ALL limit).

Other statements (SET DEFINE OFF, ALTER SESSION, COMMIT, comments) pass
through unchanged.

Usage
─────
    python demo/oracle_source/fix_postgres_inserts.py \\
        D:\\ora_db\\sql\\07_data_lookup.sql \\
        D:\\ora_db\\sql\\07_data_lookup.oracle.sql

If the second argument is omitted, ``.oracle.sql`` is appended to the
input filename and a sibling file is written.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path


# Force UTF-8 on Windows so summary output with arrows / box-drawing doesn't
# crash on cp1252-default consoles.  Same trick the generator + main app use.
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")           # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8")           # type: ignore[attr-defined]
    except (AttributeError, OSError):
        pass


# Detects:  INSERT INTO <table> (<cols>) VALUES\n  (<row1>),\n  (<row2>),\n ... ;
# DOTALL because the row block spans many lines.
_INSERT_RE = re.compile(
    r"INSERT\s+INTO\s+(\w+)\s*\(([^)]*)\)\s*VALUES\s*\n"
    r"\s*(\(.*?\))\s*;",
    re.DOTALL | re.IGNORECASE,
)

# Splits the rows-block on `,\n  (` — the exact separator the old generator
# emitted between rows.  Using this is safer than balanced-paren parsing
# because string literals in the row values can contain '(' / ',' / ')'.
_ROW_SEP_RE = re.compile(r"\),\s*\n\s*\(")


# INSERT ALL has historically been safe up to a few thousand entries per
# statement.  500 keeps each statement small enough to stream into sqlplus
# without running into "PLS-00123: program too large" style errors on the
# parser, and matches the old generator's batch size.
INSERT_ALL_BATCH = 500


def _split_rows(rows_block: str) -> list[str]:
    """
    Given the rows portion of a multi-row INSERT (e.g. ``(r1), (r2), (r3)``),
    return a list of individual row tuples, each still wrapped in parens.

    We split on `),\\n  (` and then re-wrap.
    """
    inner = rows_block.strip()
    # Strip leading '(' and trailing ')' so the splitter sees clean separators
    if inner.startswith("("):
        inner = inner[1:]
    if inner.endswith(")"):
        inner = inner[:-1]
    parts = _ROW_SEP_RE.split(inner)
    return [f"({p.strip()})" for p in parts]


def _emit_insert_all(table: str, cols: str, rows: list[str]) -> str:
    """Build one INSERT ALL ... SELECT 1 FROM DUAL statement."""
    body = "\n".join(f"  INTO {table} ({cols}) VALUES {r}" for r in rows)
    return f"INSERT ALL\n{body}\nSELECT 1 FROM DUAL;\n"


def convert_text(sql_text: str) -> tuple[str, dict]:
    """
    Convert all multi-row INSERTs in ``sql_text`` to Oracle INSERT ALL form.

    Returns (converted_sql, stats_dict) where stats_dict has counts of how
    many INSERTs and rows were converted.
    """
    inserts_converted = 0
    rows_total = 0

    def _replace(m: re.Match) -> str:
        nonlocal inserts_converted, rows_total
        table     = m.group(1)
        col_list  = m.group(2).strip()
        rows_blk  = m.group(3)

        rows = _split_rows(rows_blk)
        rows_total += len(rows)

        # Break into chunks of INSERT_ALL_BATCH so each INSERT ALL stays small.
        out_chunks = []
        for i in range(0, len(rows), INSERT_ALL_BATCH):
            sub = rows[i:i + INSERT_ALL_BATCH]
            out_chunks.append(_emit_insert_all(table, col_list, sub))
            inserts_converted += 1
        return "".join(out_chunks)

    converted = _INSERT_RE.sub(_replace, sql_text)
    return converted, {
        "inserts_converted": inserts_converted,
        "rows_total":        rows_total,
    }


def convert_file(src: Path, dst: Path) -> dict:
    text = src.read_text(encoding="utf-8")
    out, stats = convert_text(text)
    dst.write_text(out, encoding="utf-8")
    stats["src_bytes"] = len(text.encode("utf-8"))
    stats["dst_bytes"] = len(out.encode("utf-8"))
    return stats


def main(argv: list | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    p.add_argument("input",  type=Path, help="Source .sql file (will not be modified)")
    p.add_argument("output", type=Path, nargs="?",
                   help="Destination .sql file (default: <input>.oracle.sql)")
    args = p.parse_args(argv)

    if not args.input.exists():
        print(f"input not found: {args.input}", file=sys.stderr)
        return 2

    dst = args.output or args.input.with_suffix(args.input.suffix + ".oracle")
    if dst == args.input:
        print("refusing to overwrite the input in place", file=sys.stderr)
        return 2

    stats = convert_file(args.input, dst)
    print(
        f"converted {stats['inserts_converted']:,} INSERT statements "
        f"covering {stats['rows_total']:,} rows  "
        f"({stats['src_bytes']:,} → {stats['dst_bytes']:,} bytes)  "
        f"→ {dst}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
