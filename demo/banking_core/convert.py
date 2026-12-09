"""Convert BANKCORE (Oracle) to PostgreSQL with the tool's own desktop pipeline.

Runs ui.main_window.MigrationWorker headless with scope "schema": tables
created empty, then keys, indexes, foreign keys, triggers, sequences and every
PL/SQL object. Nothing is converted by this script itself. Afterwards it
compares what exists on each side and writes the run log and a JSON summary.

    python demo/banking_core/convert.py                  # into dbm_perf.bankcore
    BANK_PG_DB=other python demo/banking_core/convert.py

Local development databases only (test credentials).
"""

from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import oracledb  # noqa: E402
import psycopg2  # noqa: E402

from connectors import get_connector  # noqa: E402
from connectors.base import ConnectionConfig  # noqa: E402

OUT = Path(__file__).resolve().parent / "out"
ORA = dict(host="localhost", port=1521, database="migret", username="bankcore", password="bankcore")
PG = dict(host="127.0.0.1", port=5432, database=os.environ.get("BANK_PG_DB", "dbm_perf"),
          username="postgres", password="postgres")
SRC, TGT = "BANKCORE", os.environ.get("BANK_PG_SCHEMA", "bankcore")


def oracle_inventory(cur) -> dict:
    cur.execute("""
        SELECT object_type, COUNT(*) FROM user_objects
        WHERE object_name NOT LIKE 'SYS\\_%' ESCAPE '\\' AND object_name NOT LIKE 'DR$%'
          AND object_name NOT LIKE 'AQ$%' AND object_name NOT LIKE 'BIN$%'
          AND object_type NOT IN ('INDEX PARTITION', 'INDEX SUBPARTITION', 'TABLE PARTITION', 'TABLE SUBPARTITION',
                                  'LOB', 'LOB PARTITION', 'JAVA CLASS', 'EVALUATION CONTEXT', 'RULE', 'RULE SET')
        GROUP BY object_type ORDER BY 1""")
    return dict(cur.fetchall())


def pg_inventory(cur) -> dict:
    q = {
        "TABLE": "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relkind IN ('r','p') AND NOT c.relispartition",
        "PARTITION": "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relispartition",
        "VIEW": "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relkind='v'",
        "MATERIALIZED VIEW": "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relkind='m'",
        "INDEX": "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relkind IN ('i','I') AND NOT c.relispartition",
        "SEQUENCE": "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND c.relkind='S'",
        "PRIMARY KEY": "SELECT count(*) FROM pg_constraint k JOIN pg_namespace n ON n.oid=k.connamespace WHERE n.nspname=%s AND k.contype='p' AND k.conislocal",
        "FOREIGN KEY": "SELECT count(*) FROM pg_constraint k JOIN pg_namespace n ON n.oid=k.connamespace WHERE n.nspname=%s AND k.contype='f' AND k.conislocal",
        "UNIQUE": "SELECT count(*) FROM pg_constraint k JOIN pg_namespace n ON n.oid=k.connamespace WHERE n.nspname=%s AND k.contype='u' AND k.conislocal",
        "CHECK": "SELECT count(*) FROM pg_constraint k JOIN pg_namespace n ON n.oid=k.connamespace WHERE n.nspname=%s AND k.contype='c' AND k.conislocal",
        "FUNCTION/PROCEDURE": "SELECT count(*) FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace WHERE n.nspname=%s",
        "TRIGGER": "SELECT count(*) FROM pg_trigger t JOIN pg_class c ON c.oid=t.tgrelid JOIN pg_namespace n ON n.oid=c.relnamespace WHERE n.nspname=%s AND NOT t.tgisinternal",
        "TYPE (composite/domain)": "SELECT count(*) FROM pg_type t JOIN pg_namespace n ON n.oid=t.typnamespace WHERE n.nspname=%s AND t.typtype IN ('c','d','e') AND NOT EXISTS (SELECT 1 FROM pg_class c WHERE c.oid=t.typrelid AND c.relkind<>'c')",
    }
    out = {}
    for k, sql in q.items():
        cur.execute(sql, [TGT])
        out[k] = cur.fetchone()[0]
    return out


def oracle_constraints(cur) -> dict:
    cur.execute("""SELECT constraint_type, COUNT(*) FROM user_constraints
                   WHERE table_name NOT LIKE 'BIN$%' AND table_name NOT LIKE 'DR$%' AND table_name NOT LIKE 'AQ$%'
                     AND constraint_name NOT LIKE 'SYS\\_%' ESCAPE '\\' GROUP BY constraint_type""")
    return dict(cur.fetchall())


def source_tables() -> list[str]:
    """The tables the tool itself would migrate: the Oracle connector's
    list_tables, which leaves out tables Oracle keeps for other objects
    (MV containers and logs, nested-table storage, Oracle Text, AQ, the
    recycle bin). A list written here could drift from what a user of the
    tool gets."""
    conn = get_connector("oracle")(ConnectionConfig(**ORA))
    conn.connect()
    try:
        return conn.list_tables(SRC)
    finally:
        conn.disconnect()


class CodeDump:
    """Stands in for the desktop project manager: writes every converted
    routine (and its Oracle original) to out/code/ so a failure can be read."""

    def __init__(self, d: Path):
        self.d = d
        d.mkdir(parents=True, exist_ok=True)

    def _write(self, name: str, text: str) -> None:
        (self.d / name.replace("/", "_").replace("\\", "_")).write_text(text or "", encoding="utf-8")

    def save_converted_code(self, kind, obj, text, warnings=None):
        self._write(f"{kind}__{obj}.sql", text)

    def save_original_code(self, kind, obj, text):
        self._write(f"orig__{kind}__{obj}.sql", text)

    def __getattr__(self, name):    # every other project-manager call is a no-op
        return lambda *a, **k: None


def main() -> int:
    from PyQt6.QtCore import QCoreApplication
    from core.engine import MigrationConfig
    from ui.main_window import MigrationWorker

    OUT.mkdir(exist_ok=True)
    ora = oracledb.connect(user=ORA["username"], password=ORA["password"], dsn=f"{ORA['host']}:{ORA['port']}/{ORA['database']}")
    ocur = ora.cursor()
    tables = source_tables()
    src_inv, src_cons = oracle_inventory(ocur), oracle_constraints(ocur)

    pg = psycopg2.connect(host=PG["host"], port=PG["port"], dbname=PG["database"], user=PG["username"], password=PG["password"])
    pg.autocommit = True
    pg.cursor().execute(f'DROP SCHEMA IF EXISTS "{TGT}" CASCADE')

    QCoreApplication.instance() or QCoreApplication(sys.argv)
    cfg = MigrationConfig(
        source_connector_cls=get_connector("oracle"), source_config=dict(ORA), source_schema=SRC, source_table=tables[0],
        target_connector_cls=get_connector("postgres"), target_config=dict(PG), target_schema=TGT,
        target_table=tables[0].lower(), source_db_type="oracle", target_db_type="postgres", num_workers=8,
    )
    w = MigrationWorker(cfg, tables, [t.lower() for t in tables], recreate_tables=[t.lower() for t in tables], scope="schema")
    w._extra_objects = getattr(w, "_extra_objects", {}) or {}
    w._project_manager = CodeDump(OUT / "code")
    lines: list[str] = []
    w.log_line.connect(lines.append)
    t0 = time.time()
    w.run()
    elapsed = time.time() - t0
    (OUT / "convert_run.log").write_text("\n".join(lines), encoding="utf-8")

    tgt_inv = pg_inventory(pg.cursor())
    problems = [l for l in lines if any(m in l for m in ("✕", "FAILED", "failed", "ERROR", "[FATAL]", "skipped", "not converted"))]
    summary = {"elapsed_s": round(elapsed, 1), "source_tables_selected": len(tables), "oracle": src_inv,
               "oracle_constraints": src_cons, "postgres": tgt_inv, "problem_lines": len(problems)}
    (OUT / "convert_summary.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    print(json.dumps(summary, indent=2))
    print(f"\n{len(lines)} log lines, {len(problems)} flagged; full log: {OUT / 'convert_run.log'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
