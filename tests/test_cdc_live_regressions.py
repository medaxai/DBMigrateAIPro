"""
Regressions for bugs found during live Oracle 19c -> PostgreSQL CDC validation.
All no-database (crafted redo + a fake cursor emulating a lower-case target).

Parser (cdc/logminer.py):
  * PRINT_PRETTY_SQL INSERT form ('insert into T values "C" = v, ...') parses.
  * the trailing ';' never leaks into the last value.
  * UPDATE before-image (old_data) comes from the redo WHERE and carries the PK.
  * DELETE before-image carries the full key.

Applier (cdc/chain.py):
  * Oracle upper-case identifiers map to the target's actual column case.
  * UPDATE / DELETE key on the primary key, not an arbitrary column.
  * a COMMIT signal flushes the trailing (end-of-batch) transaction.

Run: python tests/test_cdc_live_regressions.py
"""
import sys
import types
from datetime import datetime
from decimal import Decimal
from pathlib import Path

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
from cdc.logminer import LogMinerReader, CDCOperation, CDCEvent  # noqa: E402
from cdc.chain import PostgresApplier  # noqa: E402

_R = LogMinerReader(config={}, tables=[])


def _row(op, redo):
    return _R._parse_row(1, 100, datetime.now(), op, "TEST1", "CDC_DEMO", redo, "", "x")


# ── Parser regressions ────────────────────────────────────────────────────────

def test_insert_pretty_format():
    redo = ('insert into "TEST1"."CDC_DEMO"  values     "ID" = 6,     '
            '"NAME" = \'frank\',     "AMT" = 500,     "UPDATED_AT" = \'01-SEP-26\';')
    e = _row("INSERT", redo)
    assert e.row_data == {"ID": 6, "NAME": "frank", "AMT": 500, "UPDATED_AT": "01-SEP-26"}, e.row_data
    print("[PASS] PRINT_PRETTY_SQL INSERT parses to the full row")


def test_trailing_semicolon_stripped():
    e = _row("INSERT", 'insert into "T"."X" values "ID" = 1, "V" = \'a\';')
    assert e.row_data["V"] == "a", e.row_data      # not "a';"
    print("[PASS] trailing ';' stripped from the last value")


def test_update_before_image_has_pk():
    redo = ('update "TEST1"."CDC_DEMO" set "AMT" = 999.99 '
            'where "ID" = 2 and "NAME" = \'bob\' and "AMT" = 250;')
    e = _row("UPDATE", redo)
    assert e.row_data == {"AMT": Decimal("999.99")}, e.row_data   # SET = new values, exact
    assert e.old_data.get("ID") == 2, e.old_data              # WHERE = before-image incl PK
    print("[PASS] UPDATE new=SET, old=WHERE before-image (incl PK)")


def test_delete_before_image():
    e = _row("DELETE", 'delete from "T"."X" where "ID" = 3 and "NAME" = \'carol\';')
    assert e.old_data.get("ID") == 3, e.old_data
    print("[PASS] DELETE before-image carries the key")


# ── Applier regressions (case mapping + PK keying + batch flush) ───────────────

class _Cur:
    """Fake cursor emulating a lower-case target with PK 'id'."""
    def __init__(self, log):
        self.log = log
        self._res = []

    def execute(self, sql, params=None):
        self.log.append((sql, list(params) if params else []))
        s = sql.lower()
        if "indisprimary" in s:
            self._res = [("id",)]
        elif "pg_attribute" in s:
            self._res = [("id",), ("name",), ("amt",)]
        else:
            self._res = []

    def executemany(self, sql, seq):
        for params in seq:
            self.execute(sql, params)

    def fetchall(self):
        return self._res

    def fetchone(self):
        return None


class _Conn:
    def __init__(self, log):
        self.log = log

    def cursor(self):
        return _Cur(self.log)

    def commit(self):
        self.log.append(("COMMIT", None))

    def rollback(self):
        self.log.append(("ROLLBACK", None))


def _ap():
    log = []
    a = PostgresApplier({}, checkpoint=False, defer_constraints=False)
    a._conn = _Conn(log)
    return a, log


def _stmts(log, verb):
    return [s for s, _ in log if s.strip().lower().startswith(verb)]


def test_insert_maps_case_and_upserts_on_pk():
    a, log = _ap()
    e = CDCEvent(scn=1, timestamp=datetime.now(), operation=CDCOperation.INSERT,
                 schema="T", table="X", row_data={"ID": 6, "NAME": "frank", "AMT": 500},
                 old_data={}, tx_id="t")
    a.apply(e, "public.cdc_demo")
    a.commit()
    ins = _stmts(log, "insert")[0]
    assert '"id"' in ins and '"ID"' not in ins, ins
    assert 'on conflict ("id")' in ins.lower(), ins
    print("[PASS] INSERT maps UPPER->target case, upserts on the real PK")


def test_update_maps_case_and_keys_on_pk():
    a, log = _ap()
    e = CDCEvent(scn=1, timestamp=datetime.now(), operation=CDCOperation.UPDATE,
                 schema="T", table="X", row_data={"AMT": 999.99},
                 old_data={"ID": 2, "NAME": "bob", "AMT": 250}, tx_id="t")
    a.apply(e, "public.cdc_demo")
    a.commit()
    up = _stmts(log, "update")[0]
    assert 'set "amt" = %s' in up.lower(), up
    assert up.lower().rstrip().endswith('where "id" = %s'), up   # keyed on PK only
    print("[PASS] UPDATE maps case and keys on PK (not an arbitrary column)")


def test_delete_maps_case_and_keys_on_pk():
    a, log = _ap()
    e = CDCEvent(scn=1, timestamp=datetime.now(), operation=CDCOperation.DELETE,
                 schema="T", table="X", row_data={},
                 old_data={"ID": 3, "NAME": "carol", "AMT": 99.99}, tx_id="t")
    a.apply(e, "public.cdc_demo")
    a.commit()
    de = _stmts(log, "delete")[0]
    assert de.lower().rstrip().endswith('where "id" = %s'), de
    print("[PASS] DELETE maps case and keys on PK")


def test_batch_commit_flushes_trailing_txn():
    a, log = _ap()
    ins = CDCEvent(scn=1, timestamp=datetime.now(), operation=CDCOperation.INSERT,
                   schema="T", table="X", row_data={"ID": 9, "NAME": "ivan", "AMT": 900},
                   old_data={}, tx_id="t9")
    a.apply(ins, "public.cdc_demo")
    assert ("COMMIT", None) not in log, "committed mid-transaction"
    flush = CDCEvent(scn=2, timestamp=datetime.now(), operation=CDCOperation.COMMIT,
                     schema="", table="", row_data={}, old_data={}, tx_id="")
    a.apply(flush, "")     # COMMIT signal = end-of-batch flush
    assert ("COMMIT", None) in log, "batch flush did not commit the trailing txn"
    print("[PASS] end-of-batch COMMIT flushes the trailing transaction")


ALL = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]

if __name__ == "__main__":
    n = 0
    for t in ALL:
        t()
        n += 1
    print(f"\nRESULT: {n}/{len(ALL)} passed, 0 failed")
