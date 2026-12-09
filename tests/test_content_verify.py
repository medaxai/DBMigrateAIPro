"""Content verification by reading both databases back, and the load-path
fixes it found (exact NUMBER, region time zones, parallel control table)."""

from __future__ import annotations

import datetime as dt
import decimal
from types import SimpleNamespace as NS

from core.content_verify import _accumulate, _f32, _norm_value, row_fingerprint


def test_digest_is_order_independent():
    rows = [(1, "a"), (2, "b"), (3, "c")]
    a, _ = _accumulate(rows, [0], 16)
    b, _ = _accumulate(list(reversed(rows)), [0], 16)
    assert a.digest() == b.digest() and a.rows == 3


def test_one_changed_value_changes_the_digest_and_only_its_bucket():
    a, _ = _accumulate([(1, "a"), (2, "b"), (3, "c")], [0], 16)
    b, _ = _accumulate([(1, "a"), (2, "B"), (3, "c")], [0], 16)
    assert a.digest() != b.digest()
    bad = [i for i in range(16) if a.sums[i] != b.sums[i] or a.counts[i] != b.counts[i]]
    assert len(bad) == 1


def test_duplicate_rows_are_counted_not_cancelled():
    # XOR would cancel a duplicated row; count + sum does not
    a, _ = _accumulate([(1, "a")], [], 4)
    b, _ = _accumulate([(1, "a"), (1, "a"), (1, "a")], [], 4)
    assert a.digest() != b.digest()


def test_drilldown_names_rows_in_mismatched_buckets():
    rows = [(i, f"v{i}") for i in range(50)]
    acc, kept = _accumulate(rows, [0], 8, keep_buckets=set(range(8)))
    assert len(kept) == 50 and (7,) in kept


def test_oracle_and_postgres_values_canonicalise_alike():
    pairs = [
        (decimal.Decimal("10002"), decimal.Decimal("10002")),            # NUMBER / numeric
        (decimal.Decimal("0.10"), decimal.Decimal("0.1")),               # trailing zeros
        (decimal.Decimal("85000"), 85000),
        (dt.datetime(2025, 4, 8, 9, 0, tzinfo=dt.timezone.utc),          # TSTZ as UTC
         dt.datetime(2025, 4, 8, 14, 30, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30)))),
        (b"\x00\x01", memoryview(b"\x00\x01")),                          # BLOB / bytea
    ]
    for a, b in pairs:
        assert row_fingerprint([_norm_value(a)]) == row_fingerprint([_norm_value(b)]), (a, b)


def test_precision_loss_is_detected():
    exact = decimal.Decimal("7298.951585042265625")
    as_float_loaded = decimal.Decimal("7298.951585042266")
    assert row_fingerprint([_norm_value(exact)]) != row_fingerprint([_norm_value(as_float_loaded)])


def test_binary_float_compares_at_32_bit_precision():
    assert _f32(87.30000305175781) == _f32(87.3)
    assert _f32(87.3) != _f32(87.4)


def test_null_and_empty_string_differ():
    assert row_fingerprint([None]) != row_fingerprint([""])


def test_stream_rows_converts_time_zones_in_sql():
    """Region zones ('America/New_York') were lost when the driver formatted
    the value; the SELECT now converts to UTC inside Oracle."""
    from connectors.oracle import OracleConnector
    seen = {}

    class Cur:
        arraysize = 0
        outputtypehandler = None
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, **kw):
            if "all_tab_columns" in sql:
                self._rows = [("MEETING_TZ", "TIMESTAMP(6) WITH TIME ZONE"),
                              ("HIRED", "DATE")]
            else:
                seen["sql"] = sql
                self._rows = []
        def fetchall(self): return self._rows
        def fetchmany(self, n): return []

    conn = OracleConnector.__new__(OracleConnector)
    conn._conn = NS(cursor=lambda: Cur())
    conn.config = NS(extra_params={})
    list(conn.stream_rows("ERAS.EMP", "", ["ID", "MEETING_TZ", "HIRED"], 100, tz_as_text=True))
    assert 'SYS_EXTRACT_UTC("MEETING_TZ")' in seen["sql"]
    assert "WHEN \"MEETING_TZ\" IS NULL THEN NULL" in seen["sql"]     # NULL stays NULL
    assert seen["sql"].startswith('SELECT "ID", CASE')
    # A corrupt DATE must not sink the fetch (see test_demo_hardening).
    assert "CASE WHEN \"HIRED\" BETWEEN DATE '0001-01-01'" in seen["sql"]


def test_control_table_creation_is_serialised():
    """Parallel tables each create the resume table; concurrent CREATE TABLE
    IF NOT EXISTS raced on a fresh schema and failed tables at random."""
    from core.flash_pipe import ensure_control_table
    sql = []

    class C:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, s, *a): sql.append(s)

    tgt = NS(_conn=NS(cursor=lambda: C(), commit=lambda: None))
    ensure_control_table(tgt, "s", "job", "t", is_resume=False)
    assert "pg_advisory_xact_lock" in sql[0] and "CREATE TABLE IF NOT EXISTS" in sql[1]
