"""COPY pipe speed-ups must not change a single byte of output."""

from __future__ import annotations

import random

from core.flash_pipe import (
    _PG_ESCAPE, _escape_text, _fmt_value, fmt_temporal, rows_to_pg_copy_bytes,
)


def test_escape_matches_translate_on_random_text():
    rnd = random.Random(7)
    alphabet = "ab\\\n\r\t\"'é€\U0001F600 0"
    for _ in range(5000):
        s = "".join(rnd.choice(alphabet) for _ in range(rnd.randint(0, 40)))
        assert _escape_text(s) == s.translate(_PG_ESCAPE), repr(s)


def test_backslash_is_escaped_before_the_others():
    # "\" then "n" must stay two characters, not become a newline escape
    assert _escape_text("a\\nb") == "a\\\\nb"
    assert _escape_text("tab\there") == "tab\\there"


def test_plain_string_is_returned_unchanged():
    s = "AUDIT" + "@" * 3995
    assert _escape_text(s) is s


def test_hinted_and_subclassed_strings_keep_their_formatting():
    assert _fmt_value("x", "json") == '"x"'          # json column: JSON string
    class S(str):
        pass
    assert _fmt_value(S("a\tb")) == "a\\tb"


def test_temporal_formatting_is_byte_for_byte_what_strftime_produced():
    """
    fmt_temporal moved from strftime to isoformat(timespec="microseconds") for
    a measured 3.9x speed-up on temporal rows. The fixed 6-digit fraction and
    the +HH:MM offset must survive exactly, or every migrated timestamp
    changes representation.
    """
    import datetime as dt
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))

    assert fmt_temporal(dt.datetime(2025, 4, 8, 14, 30)) == "2025-04-08 14:30:00.000000"
    assert fmt_temporal(dt.datetime(2020, 5, 17, 13, 45, 2, 123456)) == \
        "2020-05-17 13:45:02.123456"
    assert fmt_temporal(dt.datetime(2025, 4, 8, 14, 30, tzinfo=ist)) == \
        "2025-04-08 14:30:00.000000+05:30"
    assert fmt_temporal(dt.datetime(2025, 4, 8, 14, 30, tzinfo=dt.timezone.utc)) == \
        "2025-04-08 14:30:00.000000+00:00"
    # Years below 1000 stay zero-padded to four digits.
    assert fmt_temporal(dt.datetime(20, 1, 2, 3, 4, 5)) == "0020-01-02 03:04:05.000000"
    # date, not datetime — must not pick up a time component.
    assert fmt_temporal(dt.date(2025, 4, 8)) == "2025-04-08"
    assert fmt_temporal(dt.time(9, 30)) == "09:30:00"


def test_sub_minute_utc_offset_is_not_mangled():
    """
    The old "%z"-slicing built off[:3] + ":" + off[3:], which turned a
    +05:30:45 offset into "+05:3045" — a value PostgreSQL rejects. Historical
    zones really do carry sub-minute offsets, so keep this correct.
    """
    import datetime as dt
    odd = dt.timezone(dt.timedelta(hours=5, minutes=30, seconds=45))
    out = fmt_temporal(dt.datetime(2025, 4, 8, 14, 30, tzinfo=odd))
    assert out == "2025-04-08 14:30:00.000000+05:30:45"
    assert "+05:3045" not in out


def test_fmt_temporal_returns_none_for_non_temporal_values():
    """_fmt_value relies on None to mean 'not my type' and fall through."""
    assert fmt_temporal("2025-04-08") is None
    assert fmt_temporal(42) is None
    assert fmt_temporal(None) is None


def test_copy_bytes_unchanged_for_mixed_rows():
    rows = [(1, "plain", None, "multi\nline\\path"), (2, "", 3.5, "t\tab")]
    assert rows_to_pg_copy_bytes(rows) == (
        b"1\tplain\t\\N\tmulti\\nline\\\\path\n2\t\t3.5\tt\\tab\n")


def test_tz_stream_still_fetches_lobs_inline():
    """The time-zone handler is cursor-level, which replaces the connection's
    LOB-as-value handler. It must repeat that rule, or every CLOB arrives as a
    locator and costs one server round trip to read — the regression that
    halved COPY speed on CLOB tables."""
    import oracledb
    from types import SimpleNamespace as NS
    from connectors.oracle import OracleConnector

    made = []

    class Cur:
        arraysize = 0
        outputtypehandler = None
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, *a): pass
        def fetchmany(self, n): return []
        def var(self, typ, arraysize=0, outconverter=None):
            made.append(typ); return typ

    cur = Cur()
    conn = OracleConnector.__new__(OracleConnector)
    conn._conn = NS(cursor=lambda: cur)
    conn.config = NS(extra_params={})
    list(conn.stream_rows("S.T", "", ["C"], 500, tz_as_text=True))
    h = cur.outputtypehandler
    assert h(cur, NS(type_code=oracledb.DB_TYPE_CLOB)) is oracledb.DB_TYPE_LONG
    assert h(cur, NS(type_code=oracledb.DB_TYPE_NCLOB)) is oracledb.DB_TYPE_LONG_NVARCHAR
    assert h(cur, NS(type_code=oracledb.DB_TYPE_BLOB)) is oracledb.DB_TYPE_LONG_RAW
    # Time zones are converted to UTC text in the SELECT (SYS_EXTRACT_UTC), not
    # by the driver; NUMBER comes back as Decimal so no digits are lost.
    import decimal
    assert h(cur, NS(type_code=oracledb.DB_TYPE_TIMESTAMP_TZ)) is None
    assert h(cur, NS(type_code=oracledb.DB_TYPE_NUMBER)) is decimal.Decimal


def test_lz4_rejection_is_rolled_back_before_the_copy(monkeypatch):
    """A server without lz4 rejects the SET, which aborts the transaction;
    the pipe must roll back so the COPY still runs."""
    from core import flash_pipe
    from core.partition import Partition

    log = []

    class Cur:
        def __init__(self, conn): self.conn = conn
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, *a):
            if self.conn.aborted:
                raise RuntimeError("current transaction is aborted")
            log.append(sql)
            if "lz4" in sql:
                self.conn.aborted = True
                raise RuntimeError('invalid value for parameter "default_toast_compression"')
        def copy(self, sql):
            if self.conn.aborted:
                raise RuntimeError("current transaction is aborted")
            log.append(sql)
            conn = self.conn
            class Sink:
                def __enter__(s): return s
                def __exit__(s, *a): return False
                def write(s, data): conn.written.append(data)
            return Sink()

    class PgConn:
        def __init__(self): self.aborted = False; self.written = []
        def cursor(self): return Cur(self)
        def rollback(self): self.aborted = False; log.append("ROLLBACK")
        def commit(self): log.append("COMMIT")

    class Tgt:
        def __init__(self, cfg): self._conn = PgConn(); Tgt.last = self
        def connect(self): pass
        def disconnect(self): pass

    class Src:
        def __init__(self, cfg): pass
        def connect(self): pass
        def disconnect(self): pass
        def stream_rows(self, table, where, cols, batch):
            yield [(1, "a"), (2, "b")]

    monkeypatch.setattr("connectors.base.ConnectionConfig", lambda **k: k)
    r = flash_pipe._pipe_partition(
        Partition(0, "S.T", ""), Src, {}, Tgt, {}, "s", "t", ["ID", "V"], ["id", "v"], 100)
    assert r.error == "", r.error
    assert r.rows_copied == 2
    assert log.index("ROLLBACK") < next(i for i, s in enumerate(log) if s.startswith("COPY"))
    assert b"".join(Tgt.last._conn.written) == b"1\ta\n2\tb\n"
