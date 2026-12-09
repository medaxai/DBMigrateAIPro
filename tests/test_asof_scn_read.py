"""
No-database tests for the AS OF SCN consistent-snapshot read (oracle.py).

When the migrate flow passes a snapshot SCN via ConnectionConfig.extra_params,
stream_rows must read the table AS OF exactly that SCN (Oracle Flashback Query),
placed before WHERE/ORDER BY. With no SCN, behaviour is unchanged. A non-integer
SCN must be rejected (injection guard), never interpolated.

Run: python tests/test_asof_scn_read.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from connectors.oracle import OracleConnector       # noqa: E402
from connectors.base import ConnectionConfig         # noqa: E402


class FakeCursor:
    def __init__(self):
        self.executed = []
        self.arraysize = 0
        self.prefetchrows = 0

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql):
        self.executed.append(sql)

    def fetchmany(self, _n):
        return []


class FakeConn:
    def __init__(self, cur):
        self._cur = cur

    def cursor(self):
        return self._cur


def _sql_for(as_of=None, where=""):
    ep = {"as_of_scn": as_of} if as_of is not None else {}
    conn = OracleConnector(ConnectionConfig(
        host="h", port=1521, database="d", username="u", password="p",
        extra_params=ep,
    ))
    cur = FakeCursor()
    conn._conn = FakeConn(cur)
    list(conn.stream_rows("HR.EMP", where, ["ID", "NAME"], batch_size=100))
    return cur.executed[0]


def test_no_scn_unchanged():
    sql = _sql_for()
    assert "AS OF SCN" not in sql, sql
    assert sql.startswith('SELECT "ID", "NAME" FROM HR.EMP'), sql
    print("[PASS] no SCN -> unchanged SELECT, no AS OF clause")


def test_scn_injected_before_where():
    sql = _sql_for(as_of=987654, where="DEPT_ID = 10")
    assert "FROM HR.EMP AS OF SCN 987654 WHERE DEPT_ID = 10" in sql, sql
    print("[PASS] AS OF SCN 987654 placed before WHERE")


def test_scn_accepts_numeric_string():
    sql = _sql_for(as_of="987654")
    assert "AS OF SCN 987654" in sql, sql
    print("[PASS] numeric string SCN coerced to int")


def test_injection_rejected():
    try:
        _sql_for(as_of="1 OR 1=1; DROP TABLE HR.EMP")
    except (ValueError, TypeError):
        print("[PASS] non-integer SCN rejected (int() guard), never interpolated")
        return
    raise AssertionError("expected ValueError for non-integer SCN")


def run():
    fails = 0
    for fn in (test_no_scn_unchanged, test_scn_injected_before_where,
               test_scn_accepts_numeric_string, test_injection_rejected):
        try:
            fn()
        except AssertionError as e:
            fails += 1
            print(f"[FAIL] {fn.__name__}: {e}")
    print(f"\nRESULT: {4 - fails}/4 passed, {fails} failed")
    return fails


if __name__ == "__main__":
    sys.exit(1 if run() else 0)
