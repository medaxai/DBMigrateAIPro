"""
No-database tests for the 19c-compatible LogMiner start path.

Verifies that CONTINUOUS_MINE is gone and that the manual redo-log registration
(the replacement for it) behaves correctly: archived+online logs are registered
in SCN order, the first uses DBMS_LOGMNR.NEW and the rest DBMS_LOGMNR.ADDFILE,
duplicates are skipped, and the mining window is bound [STARTSCN, ENDSCN].

Run: python tests/test_logminer_registration.py
"""
import sys
import types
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
from cdc.logminer import LogMinerReader  # noqa: E402


class FakeCursor:
    def __init__(self, script):
        self.script = script
        self.executed = []      # (sql, kwargs)
        self._rows = []
        self.arraysize = 1

    def execute(self, sql, **kw):
        self.executed.append((sql, kw))
        self._rows = self.script(sql, kw)

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return self._rows[0] if self._rows else None


class FakeConn:
    def __init__(self, cursor):
        self._c = cursor
        self.autocommit = True

    def cursor(self):
        return self._c


def _script(sql, kw):
    # Rows are (THREAD#, SEQUENCE#, NAME/MEMBER, FIRST_CHANGE#) for both queries.
    s = sql.upper()
    if "V$ARCHIVED_LOG" in s:
        return [(1, 100, "/arch/1_100.arc", 100), (1, 200, "/arch/1_200.arc", 200)]
    if "V$LOGFILE" in s or "V$LOG " in s:
        # seq 300 is new; seq 200 duplicates an archived SEQUENCE# under a
        # different filename — registering both raises ORA-01289, so the online
        # seq-200 copy must be skipped.
        return [(1, 300, "/redo/redo03.log", 300), (1, 200, "/redo/redo02.log", 200)]
    return []


def _rac_script(sql, kw):
    # Two-node RAC: each instance numbers its own thread from 1, so both
    # threads have a sequence 100 and 101. Thread 2's logs are different redo.
    # The same thread-1 log archived to a second destination is a true dup.
    s = sql.upper()
    if "V$ARCHIVED_LOG" in s:
        return [(1, 100, "+FRA/arch/thread_1_seq_100", 100),
                (2, 100, "+FRA/arch/thread_2_seq_100", 105),
                (1, 100, "+FRA2/arch/thread_1_seq_100", 100)]
    if "V$LOGFILE" in s or "V$LOG " in s:
        return [(1, 101, "+DATA/redo/group_1.log", 200),
                (2, 101, "+DATA/redo/group_3.log", 210)]
    return []


def test_no_continuous_mine():
    assert "CONTINUOUS_MINE" not in LogMinerReader._START_SQL
    assert "ENDSCN" in LogMinerReader._START_SQL
    print("[PASS] _START_SQL has no CONTINUOUS_MINE and uses ENDSCN")


def test_registration_order_and_options():
    cur = FakeCursor(_script)
    conn = FakeConn(cur)
    reader = LogMinerReader(config={}, tables=["HR.EMP"])

    n = reader._register_logs(conn, 50, 350)
    assert n == 3, f"expected 3 unique logs, got {n}"

    adds = [(sql, kw) for (sql, kw) in cur.executed if "ADD_LOGFILE" in sql]
    names = [kw["fname"] for _, kw in adds]
    assert names == ["/arch/1_100.arc", "/arch/1_200.arc", "/redo/redo03.log"], names
    assert "/redo/redo02.log" not in names, "same-sequence online dup must be skipped (ORA-01289 guard)"
    assert "DBMS_LOGMNR.NEW" in adds[0][0], "first log must use NEW"
    assert all("DBMS_LOGMNR.ADDFILE" in sql for sql, _ in adds[1:]), "rest must use ADDFILE"
    print("[PASS] logs registered in SCN order; NEW first, ADDFILE rest; same-sequence dupes skipped")


def test_rac_threads_are_all_registered():
    cur = FakeCursor(_rac_script)
    reader = LogMinerReader(config={}, tables=["HR.EMP"])
    n = reader._register_logs(FakeConn(cur), 50, 350)
    names = [kw["fname"] for (sql, kw) in cur.executed if "ADD_LOGFILE" in sql]
    assert names == ["+FRA/arch/thread_1_seq_100", "+FRA/arch/thread_2_seq_100",
                     "+DATA/redo/group_1.log", "+DATA/redo/group_3.log"], names
    assert n == 4
    print("[PASS] RAC: every thread's logs registered; same-thread second archive copy skipped")


def test_start_binds_window():
    cur = FakeCursor(lambda sql, kw: [])
    conn = FakeConn(cur)
    reader = LogMinerReader(config={}, tables=[])
    reader._start_logminer(conn, 50, 350)
    sql, kw = cur.executed[-1]
    assert kw == {"start_scn": 50, "end_scn": 350}, kw
    assert "START_LOGMNR" in sql
    print("[PASS] START_LOGMNR bound to [start_scn, end_scn]")


def run():
    fails = 0
    tests = (test_no_continuous_mine, test_registration_order_and_options,
             test_rac_threads_are_all_registered, test_start_binds_window)
    for fn in tests:
        try:
            fn()
        except AssertionError as e:
            fails += 1
            print(f"[FAIL] {fn.__name__}: {e}")
    print(f"\nRESULT: {len(tests) - fails}/{len(tests)} passed, {fails} failed")
    return fails


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
