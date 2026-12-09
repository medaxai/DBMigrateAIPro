"""Apply the BANKCORE schema to Oracle and report what failed.

    python demo/banking_core/apply.py                 # everything, starting by dropping BANKCORE
    python demo/banking_core/apply.py --from 07       # re-run files 07* onwards (no drop)
    python demo/banking_core/apply.py --only 09_pkg_posting.sql

File conventions: PL/SQL units, CREATE TYPE / JAVA and anonymous blocks end
with a line holding only "/"; every other statement ends with ";" at the end
of a line. 00_user.sql runs as the DBA account, the rest as BANKCORE.

Connection (local development database; test credentials):
    ORA_DSN (localhost:1521/migret)  ORA_DBA_USER/ORA_DBA_PASS (eras/eras)
    BANKCORE password: bankcore (set in sql/00_user.sql)
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from pathlib import Path

import oracledb

HERE = Path(__file__).resolve().parent
SQL = HERE / "sql"
DSN = os.environ.get("ORA_DSN", "localhost:1521/migret")
PLSQL_START = re.compile(
    r"^\s*(CREATE\s+(OR\s+REPLACE\s+)?((NON)?EDITIONABLE\s+)?(AND\s+(RESOLVE|COMPILE)\s+)?"
    r"(PACKAGE|PROCEDURE|FUNCTION|TRIGGER|TYPE|JAVA|LIBRARY)\b|BEGIN\b|DECLARE\b)", re.I)


def statements(text: str):
    buf, plsql, start = [], False, 0
    for n, line in enumerate(text.splitlines(), 1):
        if not buf:
            if not line.strip() or line.strip().startswith("--"):
                continue
            plsql, start = bool(PLSQL_START.match(line)), n
        if plsql:
            if line.strip() == "/":
                yield start, "\n".join(buf).rstrip()
                buf = []
            else:
                buf.append(line)
        else:
            buf.append(line)
            if line.rstrip().endswith(";"):
                yield start, "\n".join(buf).rstrip()[:-1]
                buf = []
    if buf:
        yield start, "\n".join(buf).rstrip().rstrip(";/")


def run_file(conn, path: Path, errors: list) -> int:
    cur = conn.cursor()
    count = 0
    for line, stmt in statements(path.read_text(encoding="utf-8")):
        count += 1
        try:
            cur.execute(stmt)
        except oracledb.DatabaseError as exc:
            msg = str(exc).splitlines()[0]
            head = " ".join(stmt.split())[:90]
            errors.append((path.name, line, msg, head))
    conn.commit()
    return count


def main(argv=None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--from", dest="start", default="00")
    ap.add_argument("--only", default="")
    a = ap.parse_args(argv)
    files = sorted(SQL.glob("*.sql"))
    if a.only:
        files = [SQL / a.only]
    else:
        files = [f for f in files if f.name[:2] >= a.start]
    errors: list = []
    t0 = time.time()
    bank = None
    for f in files:
        if f.name.startswith("00"):
            dba = oracledb.connect(user=os.environ.get("ORA_DBA_USER", "eras"),
                                   password=os.environ.get("ORA_DBA_PASS", "eras"), dsn=DSN)
            n = run_file(dba, f, errors)
            dba.close()
        else:
            bank = bank or oracledb.connect(user="bankcore", password="bankcore", dsn=DSN)
            n = run_file(bank, f, errors)
        print(f"  {f.name:<34} {n:>5} statements")
    bank = bank or oracledb.connect(user="bankcore", password="bankcore", dsn=DSN)
    cur = bank.cursor()
    cur.execute("BEGIN DBMS_UTILITY.COMPILE_SCHEMA(schema => 'BANKCORE', compile_all => FALSE); END;")
    print(f"\n{len(errors)} statement error(s) in {time.time() - t0:.0f}s")
    for e in errors[:80]:
        print(f"  {e[0]}:{e[1]}  {e[2]}\n      {e[3]}")
    cur.execute("SELECT object_type, COUNT(*), SUM(CASE WHEN status = 'INVALID' THEN 1 ELSE 0 END) "
                "FROM user_objects WHERE object_name NOT LIKE 'SYS\\_%' ESCAPE '\\' "
                "AND object_name NOT LIKE 'BIN$%' GROUP BY object_type ORDER BY 1")
    print("\nobject_type                   count  invalid")
    total = invalid = 0
    for t, c, i in cur:
        print(f"  {t:<26} {c:>6} {i:>8}")
        total, invalid = total + c, invalid + i
    print(f"  {'TOTAL':<26} {total:>6} {invalid:>8}")
    cur.execute("SELECT name, type, line, text FROM user_errors WHERE attribute = 'ERROR' ORDER BY name, sequence")
    errs = cur.fetchall()
    if errs:
        print(f"\n{len(errs)} compile error line(s):")
        for name, typ, ln, text in errs[:60]:
            print(f"  {typ} {name}:{ln}  {text.strip()[:150]}")
    return 1 if errors or invalid else 0


if __name__ == "__main__":
    sys.exit(main())
