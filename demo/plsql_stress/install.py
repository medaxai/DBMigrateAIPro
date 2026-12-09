"""
Install the stress corpus into Oracle and report what compiled.

The point of running it against a real database first: a conversion test over
PL/SQL that Oracle itself rejects proves nothing. Anything reported here as
INVALID is a defect in the corpus, not in the converter.

Usage:
    python demo/plsql_stress/install.py            # install, then report
    python demo/plsql_stress/install.py --status   # report only
    python demo/plsql_stress/install.py --drop     # remove everything
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from connectors import get_connector                      # noqa: E402
from connectors.base import ConnectionConfig              # noqa: E402

HERE = Path(__file__).resolve().parent
FILES = ["01_schema.sql", "02_package.sql", "03_standalone.sql",
         "04_triggers.sql", "05_anonymous.sql"]

#: Objects the corpus creates, for status and teardown.
OBJECTS = [
    ("PACKAGE BODY", "PKG_ACCOUNT_ENGINE"),
    ("PACKAGE", "PKG_ACCOUNT_ENGINE"),
    ("FUNCTION", "FN_RISK_SCORE"),
    ("PROCEDURE", "SP_REBUILD_SUMMARY"),
    ("TRIGGER", "TRG_PS_ACCOUNT_BIU"),
    ("TRIGGER", "TRG_PS_ACCOUNT_AS"),
    ("TRIGGER", "TRG_PS_TXN_COMPOUND"),
    ("TRIGGER", "TRG_V_PS_OPEN_IOF"),
    ("VIEW", "V_PS_OPEN_ACCOUNT"),
    ("SEQUENCE", "PS_TXN_SEQ"),
    ("TABLE", "PS_TXN"),
    ("TABLE", "PS_AUDIT"),
    ("TABLE", "PS_ACCOUNT"),
]


def connect():
    c = get_connector("oracle")(ConnectionConfig(
        host=os.environ.get("ORA_HOST", "DESKTOP-U3NHLLG"),
        port=int(os.environ.get("ORA_PORT", "1521")),
        database=os.environ.get("ORA_DB", "migret"),
        username=os.environ.get("ORA_USER", "eras"),
        password=os.environ.get("ORA_PASS", "eras"),
    ))
    c.connect()
    return c


def statements(sql: str):
    """Split a script into executable statements.

    PL/SQL is terminated by a lone `/` because its body contains semicolons.
    Everything else splits on `;`. SQL*Plus directives are not statements.
    """
    for chunk in re.split(r"^\s*/\s*$", sql, flags=re.MULTILINE):
        chunk = chunk.strip()
        if not chunk:
            continue
        # Drop SQL*Plus directives from the head of the chunk, looking past the
        # file's comment banner to find them. Two narrow misses either side of
        # this: testing only the very first line left the directives glued to
        # the first CREATE (ORA-00900), and stripping every matching line
        # anywhere deleted the SET clause of each UPDATE (ORA-00971). They are
        # a preamble, so only the preamble is examined.
        lines = chunk.splitlines()
        i = 0
        while i < len(lines):
            probe = lines[i].strip()
            if not probe or probe.startswith("--"):
                i += 1
                continue
            if probe.upper().startswith(
                    ("SET ", "SHOW ", "SPOOL ", "PROMPT ", "WHENEVER ")):
                lines[i] = ""
                i += 1
                continue
            break        # first real statement — the preamble is over
        chunk = "\n".join(lines).strip()
        if not chunk:
            continue
        # Strip leading comments and blank lines before deciding what this
        # is. A chunk opening with a `--` banner is still a package body, and
        # testing the raw text sent those down the split-on-semicolon path,
        # which truncates every PL/SQL body at its first statement.
        body = "\n".join(
            ln for ln in chunk.splitlines()
            if ln.strip() and not ln.strip().startswith("--")
        ).lstrip()
        is_block = bool(re.match(
            r"^(DECLARE|BEGIN)\b", body, re.I)) or bool(re.match(
            r"^CREATE\s+(OR\s+REPLACE\s+)?"
            r"(PACKAGE|FUNCTION|PROCEDURE|TRIGGER|TYPE)\b", body, re.I))
        if is_block:
            yield chunk
        else:
            for s in chunk.split(";"):
                s = s.strip()
                if s:
                    yield s


def install(conn) -> None:
    for name in FILES:
        path = HERE / name
        print(f"\n--- {name}")
        for stmt in statements(path.read_text(encoding="utf-8")):
            label = " ".join(stmt.split()[:5])[:62]
            try:
                with conn._conn.cursor() as cur:
                    cur.execute(stmt)
                conn._conn.commit()
                print(f"    ok    {label}")
            except Exception as exc:
                msg = str(exc).splitlines()[0][:90]
                print(f"    FAIL  {label}\n          {msg}")


def status(conn) -> int:
    """Report compile status. Returns the number of invalid objects."""
    rows = conn.fetchall("""
        SELECT object_type, object_name, status
          FROM user_objects
         WHERE object_name LIKE 'PS\\_%' ESCAPE '\\'
            OR object_name IN ('PKG_ACCOUNT_ENGINE','FN_RISK_SCORE',
                               'SP_REBUILD_SUMMARY','V_PS_OPEN_ACCOUNT')
            OR object_name LIKE 'TRG\\_%' ESCAPE '\\'
         ORDER BY object_type, object_name
    """)
    print("\n%-14s %-24s %s" % ("TYPE", "NAME", "STATUS"))
    print("-" * 52)
    bad = 0
    for otype, oname, st in rows:
        print("%-14s %-24s %s" % (otype, oname, st))
        if st != "VALID":
            bad += 1
    if bad:
        print(f"\n{bad} invalid object(s) — compile errors:")
        for otype, oname, st in rows:
            if st == "VALID":
                continue
            errs = conn.fetchall("""
                SELECT line, position, text FROM user_errors
                 WHERE name = :n ORDER BY sequence""", {"n": oname})
            for ln, pos, text in errs[:6]:
                print(f"   {oname} line {ln}:{pos}  {str(text).strip()[:88]}")
    else:
        print("\nall objects VALID")
    return bad


def drop(conn) -> None:
    for otype, oname in OBJECTS:
        kw = "PACKAGE BODY" if otype == "PACKAGE BODY" else otype
        sql = f"DROP {kw} {oname}"
        if otype == "TABLE":
            sql += " CASCADE CONSTRAINTS PURGE"
        try:
            with conn._conn.cursor() as cur:
                cur.execute(sql)
            print(f"   dropped {otype} {oname}")
        except Exception as exc:
            if "ORA-00942" in str(exc) or "ORA-04043" in str(exc) \
                    or "ORA-02289" in str(exc):
                continue
            print(f"   skip {otype} {oname}: {str(exc).splitlines()[0][:70]}")
    conn._conn.commit()


def main() -> int:
    conn = connect()
    try:
        if "--drop" in sys.argv:
            drop(conn)
            return 0
        if "--status" not in sys.argv:
            install(conn)
        return 1 if status(conn) else 0
    finally:
        conn.disconnect()


if __name__ == "__main__":
    raise SystemExit(main())
