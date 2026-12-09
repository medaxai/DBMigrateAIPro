"""
Unit tests for the LogMiner redo-SQL value parser (cdc/logminer.py).

These lock in the fix for the paren-splitting / type-coercion bug: LogMiner
pretty-print SQL wraps typed values in TO_DATE(...)/HEXTORAW(...), whose inner
commas must NOT split the value list.

Run: python -m pytest tests/test_logminer_parser.py   (or: python tests/test_logminer_parser.py)
"""
import datetime
from decimal import Decimal
import sys
import types
from pathlib import Path

# Stub loguru if absent so the module imports standalone.
try:
    import loguru  # noqa: F401
except ImportError:
    m = types.ModuleType("loguru")

    class _L:
        def __getattr__(self, _):
            return lambda *a, **k: None

    m.logger = _L()
    sys.modules["loguru"] = m

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cdc.logminer import LogMinerReader, CDCOperation  # noqa: E402

R = LogMinerReader(config={}, tables=[])

# NOTE: Oracle LogMiner emits NUMBER/FLOAT columns UNQUOTED and CHAR/VARCHAR
# columns single-quoted. The parser deliberately keeps quoted values as strings
# (so a VARCHAR zip code '00701' is NOT mangled into an int) and coerces only
# unquoted numeric literals. The cases below mirror real SQL_REDO output.
CASES = [
    ("simple insert", CDCOperation.INSERT,
     'INSERT INTO "HR"."EMPLOYEES"("EMP_ID","NAME") VALUES (101,\'Alice\')',
     {"EMP_ID": 101, "NAME": "Alice"}),

    ("insert w/ TO_DATE (inner comma)", CDCOperation.INSERT,
     'INSERT INTO "HR"."EMPLOYEES"("EMP_ID","HIRED","NAME") VALUES '
     "(101,TO_DATE('2020-01-15','YYYY-MM-DD'),'Alice')",
     # A real datetime, not the literal text. Passing Oracle's rendering
     # through as a string is what made PostgreSQL reject the row with
     # "invalid input syntax for type timestamp".
     {"EMP_ID": 101, "HIRED": datetime.datetime(2020, 1, 15), "NAME": "Alice"}),

    ("insert w/ comma inside string", CDCOperation.INSERT,
     'INSERT INTO "HR"."T"("ID","ADDR") VALUES (1,\'12 Main St, Apt 4\')',
     {"ID": 1, "ADDR": "12 Main St, Apt 4"}),

    ("insert w/ NULL + decimal", CDCOperation.INSERT,
     'INSERT INTO "HR"."T"("ID","BONUS","NOTE") VALUES (7,1234.56,NULL)',
     {"ID": 7, "BONUS": Decimal("1234.56"), "NOTE": None}),

    # NUMBER keeps 38 digits; a float kept ~16 and changed the value.
    ("38-digit NUMBER stays exact", CDCOperation.INSERT,
     'INSERT INTO "HR"."T"("ID","AMT") VALUES (8,12345678901234567.1234567891)',
     {"ID": 8, "AMT": Decimal("12345678901234567.1234567891")}),

    ("varchar that looks numeric stays string", CDCOperation.INSERT,
     'INSERT INTO "HR"."T"("ID","ZIP") VALUES (5,\'00701\')',
     {"ID": 5, "ZIP": "00701"}),

    ("insert w/ HEXTORAW", CDCOperation.INSERT,
     'INSERT INTO "HR"."T"("ID","BLOB") VALUES (9,HEXTORAW(\'DEADBEEF\'))',
     {"ID": 9, "BLOB": bytes.fromhex("DEADBEEF")}),

    ("insert w/ escaped quote", CDCOperation.INSERT,
     'INSERT INTO "HR"."T"("ID","NAME") VALUES (3,\'O\'\'Brien\')',
     {"ID": 3, "NAME": "O'Brien"}),

    ("update w/ timestamp", CDCOperation.UPDATE,
     'UPDATE "HR"."EMPLOYEES" SET "SALARY" = 5000, '
     "\"UPDATED\" = TO_TIMESTAMP('2020-01-15 10:30:00','YYYY-MM-DD HH24:MI:SS') "
     'WHERE "EMP_ID" = 101',
     {"SALARY": 5000, "UPDATED": datetime.datetime(2020, 1, 15, 10, 30)}),

    ("delete multi-key", CDCOperation.DELETE,
     'DELETE FROM "HR"."EMPLOYEES" WHERE "EMP_ID" = 101 AND "NAME" = \'Alice\'',
     {"EMP_ID": 101, "NAME": "Alice"}),
]


def run():
    fails = 0
    for label, op, redo, expected in CASES:
        got = R._parse_sql_values(redo, op)
        ok = got == expected
        if not ok:
            fails += 1
        print(f"[{'PASS' if ok else 'FAIL'}] {label}")
        if not ok:
            print(f"       expected: {expected}")
            print(f"       got     : {got}")
    print(f"\nRESULT: {len(CASES) - fails}/{len(CASES)} passed, {fails} failed")
    return fails


def test_logminer_parser():
    assert run() == 0


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
