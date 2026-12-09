"""
Binary COPY for the Oracle -> PostgreSQL pipe.

Binary is the default because it measured 2.7-9x faster than text on the write
stage, but it is unforgiving: a wrong layout corrupts data silently where text
would have been parsed by the server. So the tests here are mostly about the
guard rails — which tables are allowed to use it, and what happens when it
fails anyway.

The live round-trip tests need a PostgreSQL to talk to and skip without one.
Set DBMIGRATE_PG_TEST_DSN to run them, e.g.
    postgresql://postgres@localhost:5432/dbm_perf
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from types import SimpleNamespace as NS

import pytest

from core.flash_pipe import (
    BINARY_COPY_TYPES,
    FlashDirectPipe,
    plan_binary_copy,
    resolve_target_types,
    rows_to_pg_copy_bytes,
)
from core.partition import Partition

LIVE_DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN", "")
requires_pg = pytest.mark.skipif(
    not LIVE_DSN, reason="set DBMIGRATE_PG_TEST_DSN to run live COPY tests")


# ── Which types may go binary ─────────────────────────────────────────────────

class TestSupportedTypes:

    @pytest.mark.parametrize("udt", [
        "int2", "int4", "int8", "numeric", "float4", "float8", "bool",
        "text", "varchar", "bpchar", "date", "timestamp", "timestamptz",
        "time", "bytea", "uuid",
    ])
    def test_common_scalars_are_binary_safe(self, udt):
        assert udt in BINARY_COPY_TYPES

    @pytest.mark.parametrize("udt", [
        "json",        # needs an explicit Json wrapper psycopg will not infer
        "jsonb",
        "interval",    # Oracle hands back driver-specific IntervalYM objects
        "_int4",       # arrays: the text literal builder already handles these
        "_text",
        "xml",
        "point",
        "hstore",
    ])
    def test_risky_types_are_excluded(self, udt):
        assert udt not in BINARY_COPY_TYPES


# ── Planning ──────────────────────────────────────────────────────────────────

class TestPlanning:

    def test_all_scalar_columns_choose_binary(self):
        types, reason = plan_binary_copy(
            ["int8", "numeric", "varchar", "timestamp", "bool"])
        assert types == ["int8", "numeric", "varchar", "timestamp", "bool"]
        assert "binary-safe" in reason

    def test_unresolved_types_choose_text(self):
        types, reason = plan_binary_copy(None)
        assert types is None
        assert "could not be resolved" in reason

    @pytest.mark.parametrize("bad", ["jsonb", "interval", "_int4", "xml"])
    def test_one_unsupported_column_sends_the_whole_table_to_text(self, bad):
        types, reason = plan_binary_copy(["int8", bad])
        assert types is None
        assert bad in reason

    def test_json_hint_chooses_text(self):
        """The text path serialises the dict itself; binary would not."""
        types, reason = plan_binary_copy(["int8", "text"], [None, "json"])
        assert types is None
        assert "json" in reason

    def test_array_hint_chooses_text(self):
        types, reason = plan_binary_copy(["int8", "text"], [None, "array"])
        assert types is None
        assert "array" in reason

    def test_empty_hints_do_not_block_binary(self):
        types, _ = plan_binary_copy(["int8", "text"], [None, None])
        assert types is not None

    def test_tz_as_text_blocks_only_tables_with_a_timestamptz(self):
        """
        The Oracle connector selects TIMESTAMP WITH TIME ZONE as UTC text, so
        those values arrive as str. Tables without such a column are unaffected.
        """
        blocked, reason = plan_binary_copy(
            ["int8", "timestamptz"], None, tz_as_text=True)
        assert blocked is None
        assert "time-zone" in reason

        allowed, _ = plan_binary_copy(
            ["int8", "timestamp"], None, tz_as_text=True)
        assert allowed is not None

    def test_timestamptz_is_fine_when_the_source_sends_datetimes(self):
        types, _ = plan_binary_copy(["int8", "timestamptz"], None,
                                    tz_as_text=False)
        assert types is not None

    def test_plan_does_not_alias_the_input_list(self):
        source = ["int8", "text"]
        types, _ = plan_binary_copy(source)
        types.append("bogus")
        assert source == ["int8", "text"]

    def test_empty_column_list_is_binary_safe(self):
        types, _ = plan_binary_copy([])
        assert types == []


# ── Target type resolution ────────────────────────────────────────────────────

def _target(rows, raises=False):
    """A minimal connector stand-in exposing just what resolution touches."""
    class Cur:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def execute(self, sql, params=None):
            if raises:
                raise RuntimeError("no catalogue for you")
        def fetchall(self): return rows
    return NS(_conn=NS(cursor=lambda: Cur()))


class TestResolveTargetTypes:

    def test_types_come_back_in_requested_column_order(self):
        tgt = _target([("id", "int8"), ("name", "varchar"), ("ts", "timestamp")])
        assert resolve_target_types(tgt, "s", "t", ["ts", "id", "name"]) == \
            ["timestamp", "int8", "varchar"]

    def test_column_names_are_matched_case_insensitively(self):
        """Oracle hands over upper-case names; PostgreSQL stores lower-case."""
        tgt = _target([("empno", "int8"), ("ename", "varchar")])
        assert resolve_target_types(tgt, "s", "t", ["EMPNO", "ENAME"]) == \
            ["int8", "varchar"]

    def test_quoted_column_names_are_matched(self):
        tgt = _target([("id", "int8")])
        assert resolve_target_types(tgt, "s", "t", ['"ID"']) == ["int8"]

    def test_a_missing_column_gives_up_rather_than_guessing(self):
        tgt = _target([("id", "int8")])
        assert resolve_target_types(tgt, "s", "t", ["id", "absent"]) is None

    def test_an_empty_catalogue_result_gives_up(self):
        assert resolve_target_types(_target([]), "s", "t", ["id"]) is None

    def test_a_failing_query_gives_up_instead_of_raising(self):
        """Planning must never break a migration — text always works."""
        assert resolve_target_types(_target([], raises=True),
                                    "s", "t", ["id"]) is None


# ── The COPY loop ─────────────────────────────────────────────────────────────
#
# These drive _pipe_partition with stand-in connectors, the same approach the
# lz4 rollback test in test_pipe_perf.py uses.


class Sink:
    def __init__(self, conn, sql):
        self.conn, self.sql = conn, sql
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def set_types(self, types):
        self.conn.types = list(types)
        if self.conn.fail_on_set_types:
            raise RuntimeError("cannot set binary types")
    def write_row(self, row):
        if self.conn.fail_on_write_row:
            raise RuntimeError("binary encode failed")
        self.conn.rows.append(tuple(row))
    def write(self, data):
        self.conn.written.append(data)


class Cur:
    def __init__(self, conn): self.conn = conn
    def __enter__(self): return self
    def __exit__(self, *a): return False
    def execute(self, sql, *a):
        self.conn.statements.append(sql)
    def copy(self, sql):
        self.conn.copy_sql.append(sql)
        return Sink(self.conn, sql)


class PgConn:
    def __init__(self):
        self.statements, self.copy_sql = [], []
        self.rows, self.written, self.types = [], [], None
        self.fail_on_set_types = False
        self.fail_on_write_row = False
        self.commits = 0
    def cursor(self): return Cur(self)
    def rollback(self): pass
    def commit(self): self.commits += 1


class Tgt:
    instances: list = []
    fail_on_set_types = False
    fail_on_write_row = False
    def __init__(self, cfg):
        self._conn = PgConn()
        self._conn.fail_on_set_types = Tgt.fail_on_set_types
        self._conn.fail_on_write_row = Tgt.fail_on_write_row
        Tgt.instances.append(self)
    def connect(self): pass
    def disconnect(self): pass


class Src:
    BATCH = [(1, "a"), (2, "b"), (3, "c")]
    def __init__(self, cfg): pass
    def connect(self): pass
    def disconnect(self): pass
    def stream_rows(self, table, where, cols, batch):
        yield list(Src.BATCH)


@pytest.fixture(autouse=True)
def _reset_stubs():
    Tgt.instances = []
    Tgt.fail_on_set_types = False
    Tgt.fail_on_write_row = False
    yield


def _run(monkeypatch, binary_types, row_cb=None):
    from core import flash_pipe
    monkeypatch.setattr("connectors.base.ConnectionConfig", lambda **k: k)
    return flash_pipe._pipe_partition(
        Partition(0, "S.T", ""), Src, {}, Tgt, {}, "s", "t",
        ["ID", "V"], ["id", "v"], 100,
        False, None, "", row_cb, binary_types)


class TestCopyLoop:

    def test_text_mode_writes_formatted_bytes(self, monkeypatch):
        result = _run(monkeypatch, None)
        conn = Tgt.instances[-1]._conn
        assert result.rows_copied == 3
        assert b"".join(conn.written) == rows_to_pg_copy_bytes(Src.BATCH)
        assert conn.rows == []
        assert "FORMAT BINARY" not in conn.copy_sql[0]

    def test_binary_mode_writes_rows_and_declares_the_format(self, monkeypatch):
        result = _run(monkeypatch, ["int8", "text"])
        conn = Tgt.instances[-1]._conn
        assert result.rows_copied == 3
        assert conn.rows == Src.BATCH
        assert conn.written == []
        assert "FORMAT BINARY" in conn.copy_sql[0]

    def test_binary_mode_sets_the_column_types(self, monkeypatch):
        """Without set_types psycopg would infer, and could pick the wrong one."""
        _run(monkeypatch, ["int8", "text"])
        assert Tgt.instances[-1]._conn.types == ["int8", "text"]

    def test_binary_mode_still_commits(self, monkeypatch):
        _run(monkeypatch, ["int8", "text"])
        assert Tgt.instances[-1]._conn.commits == 1


class TestTextFallback:
    """
    Binary failure must degrade, not fail the chunk. Nothing is committed until
    the whole chunk has streamed, so re-streaming cannot duplicate rows.
    """

    def test_set_types_failure_falls_back_to_text(self, monkeypatch):
        Tgt.fail_on_set_types = True
        result = _run(monkeypatch, ["int8", "text"])
        assert result.error == ""
        assert result.rows_copied == 3
        # Second attempt is a fresh connector using the text path.
        assert b"".join(Tgt.instances[-1]._conn.written) == \
            rows_to_pg_copy_bytes(Src.BATCH)

    def test_write_row_failure_falls_back_to_text(self, monkeypatch):
        Tgt.fail_on_write_row = True
        result = _run(monkeypatch, ["int8", "text"])
        assert result.error == ""
        assert result.rows_copied == 3
        assert b"".join(Tgt.instances[-1]._conn.written) == \
            rows_to_pg_copy_bytes(Src.BATCH)

    def test_the_fallback_commits_exactly_once(self, monkeypatch):
        """The failed binary attempt must not have committed anything."""
        Tgt.fail_on_write_row = True
        _run(monkeypatch, ["int8", "text"])
        assert sum(t._conn.commits for t in Tgt.instances) == 1

    def test_the_retry_does_not_use_binary_again(self, monkeypatch):
        Tgt.fail_on_write_row = True
        _run(monkeypatch, ["int8", "text"])
        assert all("FORMAT BINARY" not in sql
                   for sql in Tgt.instances[-1]._conn.copy_sql)

    def test_text_failure_is_reported_rather_than_retried_forever(self, monkeypatch):
        """A text failure has nowhere to fall back to, so it must surface."""
        from core import flash_pipe
        monkeypatch.setattr("connectors.base.ConnectionConfig", lambda **k: k)

        class Exploding(Tgt):
            def __init__(self, cfg):
                super().__init__(cfg)
                self._conn.copy = None      # make the copy call blow up

        class Boom:
            def __init__(self, cfg): raise RuntimeError("target unreachable")
            def connect(self): pass
            def disconnect(self): pass

        result = flash_pipe._pipe_partition(
            Partition(0, "S.T", ""), Src, {}, Boom, {}, "s", "t",
            ["ID"], ["id"], 100, False, None, "", None, None)
        assert "target unreachable" in result.error
        assert result.rows_copied == 0

    def test_progress_is_not_double_counted_across_the_fallback(self, monkeypatch):
        """
        The failed attempt may already have reported rows. Without a correction
        the retry would report them again and the UI total would exceed the
        table's row count.
        """
        Tgt.fail_on_write_row = False
        reported = []

        class HalfWay(Tgt):
            """Fails only after the first row has been written and counted."""
            def __init__(self, cfg):
                super().__init__(cfg)
                if len(Tgt.instances) == 1:
                    self._conn.fail_on_write_row = True

        from core import flash_pipe
        monkeypatch.setattr("connectors.base.ConnectionConfig", lambda **k: k)
        result = flash_pipe._pipe_partition(
            Partition(0, "S.T", ""), Src, {}, HalfWay, {}, "s", "t",
            ["ID", "V"], ["id", "v"], 100, False, None, "",
            reported.append, ["int8", "text"])

        assert result.rows_copied == 3
        # Whatever intermediate values were reported, the net total must equal
        # the rows actually loaded.
        assert sum(reported) == 3


# ── Pipe-level planning ───────────────────────────────────────────────────────

class TestPipePlanning:

    def _pipe(self, **kw):
        return FlashDirectPipe(
            Src, {}, Tgt, {}, "s", "t", ["ID", "V"], ["id", "v"], **kw)

    def test_binary_is_the_default(self):
        assert self._pipe().binary_copy is True

    def test_env_override_forces_text_for_every_table(self, monkeypatch):
        """Field escape hatch — no code change needed to fall back."""
        for value in ("0", "false", "off"):
            monkeypatch.setenv("DBMIGRATE_BINARY_COPY", value)
            assert self._pipe().binary_copy is False

    def test_env_override_ignores_other_values(self, monkeypatch):
        monkeypatch.setenv("DBMIGRATE_BINARY_COPY", "1")
        assert self._pipe().binary_copy is True
        monkeypatch.setenv("DBMIGRATE_BINARY_COPY", "")
        assert self._pipe().binary_copy is True

    def test_binary_can_be_turned_off_per_table(self, monkeypatch):
        monkeypatch.setattr("connectors.base.ConnectionConfig", lambda **k: k)
        pipe = self._pipe(binary_copy=False)
        list(pipe.run([Partition(0, "S.T", "")]))
        assert pipe.binary_types is None

    def test_planning_failure_falls_back_to_text_without_raising(self, monkeypatch):
        monkeypatch.setattr("connectors.base.ConnectionConfig", lambda **k: k)

        class NoCatalogue(Tgt):
            def connect(self): raise RuntimeError("cannot probe")

        pipe = FlashDirectPipe(
            Src, {}, NoCatalogue, {}, "s", "t", ["ID"], ["id"])
        # The run still completes; the chunk itself fails on its own connector.
        list(pipe.run([Partition(0, "S.T", "")]))
        assert pipe.binary_types is None

    def test_source_tz_capability_is_detected_from_the_class(self):
        pipe = self._pipe()
        assert pipe._source_streams_tz_as_text() is False

        class TzSrc(Src):
            def stream_rows(self, table, where, cols, batch, tz_as_text=False):
                yield []

        tz_pipe = FlashDirectPipe(
            TzSrc, {}, Tgt, {}, "s", "t", ["ID"], ["id"])
        assert tz_pipe._source_streams_tz_as_text() is True


# ── Live round trip ───────────────────────────────────────────────────────────

@requires_pg
class TestLiveRoundTrip:
    """
    The only check that really matters for a binary wire format: the data in
    the target is identical to what the text path would have produced.
    """

    COLS = [("id", "bigint"), ("amount", "numeric(12,2)"),
            ("name", "varchar(40)"), ("created", "timestamp"),
            ("d", "date"), ("flag", "boolean"), ("payload", "bytea"),
            ("body", "text")]

    def _rows(self):
        import datetime as dt
        import decimal
        base = dt.datetime(2021, 3, 4, 5, 6, 7, 891011)
        return [
            (1, decimal.Decimal("12345.67"), "ascii name",
             base, base.date(), True, b"\x00\x01\xfe\xff", "plain"),
            (2, decimal.Decimal("-0.01"), "unicode é€日",
             base + dt.timedelta(days=1), dt.date(1999, 12, 31), False,
             bytes(range(256)), "tab\there\nnewline\\backslash"),
            (3, None, None, None, None, None, None, None),
            (4, decimal.Decimal("0.00"), "", base, base.date(), True, b"",
             ""),
        ]

    @pytest.fixture()
    def conn(self):
        import psycopg
        c = psycopg.connect(LIVE_DSN)
        yield c
        with c.cursor() as cur:
            cur.execute("DROP TABLE IF EXISTS bincopy_text, bincopy_binary")
        c.commit()
        c.close()

    def _load(self, conn, table, binary):
        import psycopg
        body = ", ".join(f"{c} {t}" for c, t in self.COLS)
        names = [c for c, _ in self.COLS]
        with conn.cursor() as cur:
            cur.execute(f"DROP TABLE IF EXISTS {table}")
            cur.execute(f"CREATE TABLE {table} ({body})")
        conn.commit()
        rows = self._rows()
        with conn.cursor() as cur:
            if binary:
                with cur.copy(f"COPY {table} FROM STDIN (FORMAT BINARY)") as cp:
                    cp.set_types(["int8", "numeric", "varchar", "timestamp",
                                  "date", "bool", "bytea", "text"])
                    for r in rows:
                        cp.write_row(r)
            else:
                with cur.copy(f"COPY {table} FROM STDIN") as cp:
                    cp.write(rows_to_pg_copy_bytes(rows))
        conn.commit()
        return names

    def test_binary_and_text_store_identical_values(self, conn):
        names = self._load(conn, "bincopy_text", binary=False)
        self._load(conn, "bincopy_binary", binary=True)
        cast = ", ".join(f"{c}::text" for c in names)
        with conn.cursor() as cur:
            cur.execute(f"SELECT {cast} FROM bincopy_text ORDER BY id")
            text_rows = cur.fetchall()
            cur.execute(f"SELECT {cast} FROM bincopy_binary ORDER BY id")
            binary_rows = cur.fetchall()
        assert text_rows == binary_rows

    def test_nulls_survive_binary_copy(self, conn):
        self._load(conn, "bincopy_binary", binary=True)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM bincopy_binary "
                        "WHERE amount IS NULL AND name IS NULL "
                        "AND created IS NULL AND payload IS NULL")
            assert cur.fetchone()[0] == 1

    def test_empty_string_is_not_turned_into_null(self, conn):
        """The Oracle-to-PostgreSQL empty-string trap, on the wire format."""
        self._load(conn, "bincopy_binary", binary=True)
        with conn.cursor() as cur:
            cur.execute("SELECT count(*) FROM bincopy_binary "
                        "WHERE name = '' AND body = ''")
            assert cur.fetchone()[0] == 1

    def test_binary_bytea_round_trips_every_byte_value(self, conn):
        self._load(conn, "bincopy_binary", binary=True)
        with conn.cursor() as cur:
            cur.execute("SELECT payload FROM bincopy_binary WHERE id = 2")
            assert bytes(cur.fetchone()[0]) == bytes(range(256))

    def test_unicode_survives_binary_copy(self, conn):
        self._load(conn, "bincopy_binary", binary=True)
        with conn.cursor() as cur:
            cur.execute("SELECT name FROM bincopy_binary WHERE id = 2")
            assert cur.fetchone()[0] == "unicode é€日"

    def test_numeric_scale_is_preserved(self, conn):
        import decimal
        self._load(conn, "bincopy_binary", binary=True)
        with conn.cursor() as cur:
            cur.execute("SELECT amount FROM bincopy_binary WHERE id = 1")
            assert cur.fetchone()[0] == decimal.Decimal("12345.67")
