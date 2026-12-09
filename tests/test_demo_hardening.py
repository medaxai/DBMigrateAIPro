"""Defects found by a live Oracle -> PostgreSQL run of SCOTT tables.

* Every trigger failed on the single-table path with `syntax error at or near
  ":"` — its `\\b:NEW\\.` rewrite never matched — and the body had no RETURN.
* Five corrupt DATE values (TO_CHAR shows 00000-00-00) made the driver raise
  mid-fetch, failing all four partitions of a 515,498-row table.
* Content verification then ran on the failed load, crashed on the same row,
  and its error replaced the load's own in the final report.
"""

from __future__ import annotations

import pytest

from connectors.base import TriggerMeta
from connectors.oracle import DATE_IN_RANGE_SQL, count_out_of_range_dates, guarded_date_select
from core.content_verify import VerifyResult
from schema.metadata_migrator import MetadataMigrator


# ── triggers ────────────────────────────────────────────────────────────────

class _Tgt:
    def __init__(self):
        self.sql = []

    def fetchall(self, sql):
        self.sql.append(sql)
        return []


def _fn_body(body, timing="BEFORE"):
    trig = TriggerMeta(name="CSC_TRAN_ID_TRIGGER", timing=timing, events=["INSERT"], body=body)
    mm = MetadataMigrator(None, _Tgt(), "oracle", "postgres")
    return mm._build_trigger_ddl(trig, "demo", "cl_sick_certificate")[0]


class TestOracleTriggerOnSingleTablePath:
    # The real SCOTT trigger, verbatim (USER_TRIGGERS.TRIGGER_BODY).
    SCOTT = "BEGIN \n  SELECT cl_sick_certificate_seq.NEXTVAL INTO :new.csc_tran_id FROM dual; \nEND; \n"

    def test_bind_style_new_is_rewritten(self):
        fn = _fn_body(self.SCOTT)
        assert ":new" not in fn.lower()
        assert "NEW.csc_tran_id := nextval('cl_sick_certificate_seq');" in fn

    def test_function_returns_a_row(self):
        assert "RETURN COALESCE(NEW, OLD);" in _fn_body(self.SCOTT)

    def test_declare_section_is_kept_ahead_of_begin(self):
        fn = _fn_body("DECLARE v NUMBER; BEGIN v := 1; :NEW.x := v; END;")
        assert fn.index("DECLARE") < fn.index("BEGIN")
        assert "v NUMERIC;" in fn and "NEW.x := v;" in fn

    def test_variable_conflict_directive_opens_the_body(self):
        fn = _fn_body(self.SCOTT)
        body = fn.split("$trigger_body$")[1].lstrip()
        assert body.startswith("#variable_conflict use_column")

    def test_postgres_to_postgres_body_is_untouched(self):
        trig = TriggerMeta(name="t", timing="BEFORE", events=["INSERT"],
                           body="BEGIN NEW.x := 1; RETURN NEW; END;")
        mm = MetadataMigrator(None, _Tgt(), "postgres", "postgres")
        fn = mm._build_trigger_ddl(trig, "s", "t")[0]
        assert "BEGIN NEW.x := 1; RETURN NEW; END;" in fn
        assert "COALESCE(NEW, OLD)" not in fn

    @pytest.mark.parametrize("text", [" :NEW.a := 1;", "(:new.a)", "x||:Old.b"])
    def test_legacy_translator_matches_after_space_and_punctuation(self, text):
        out = MetadataMigrator._translate_trigger_body(None, text)
        assert ":" not in out.replace(":=", "")


# ── out-of-range dates ──────────────────────────────────────────────────────

class TestOutOfRangeDates:
    def test_guard_reads_the_value_only_inside_the_python_span(self):
        sql = guarded_date_select("CSC_FITNESS_DATE")
        assert sql == ('CASE WHEN "CSC_FITNESS_DATE" ' + DATE_IN_RANGE_SQL
                       + ' THEN "CSC_FITNESS_DATE" END')
        assert "DATE '0001-01-01'" in DATE_IN_RANGE_SQL and "9999-12-31" in DATE_IN_RANGE_SQL

    def test_count_is_one_scan_and_drops_clean_columns(self):
        executed = []

        class _Cur:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def execute(self, sql):
                executed.append(sql)

            def fetchone(self):
                return (0, 5)

        class _Conn:
            def cursor(self):
                return _Cur()

        out = count_out_of_range_dates(_Conn(), "SCOTT", "CL_SICK_CERTIFICATE",
                                       ["CSC_TRAN_DATE", "CSC_FITNESS_DATE"])
        assert out == {"CSC_FITNESS_DATE": 5}
        assert len(executed) == 1 and 'FROM "SCOTT"."CL_SICK_CERTIFICATE"' in executed[0]

    def test_no_date_columns_means_no_query(self):
        assert count_out_of_range_dates(None, "S", "T", []) == {}

    def test_a_match_still_names_the_nulled_values(self):
        r = VerifyResult(table="SCOTT.CL_SICK_CERTIFICATE", rows_source=3, rows_target=3,
                         digest_source="d", digest_target="d", columns_compared=["A"],
                         columns_excluded=[], mismatched_buckets=[], differing_keys=[],
                         elapsed_sec=0.1, key_columns=[],
                         out_of_range_dates={"CSC_FITNESS_DATE": 5})
        assert r.match
        assert "5 date value(s) outside 0001-9999" in r.summary()
        assert "CSC_FITNESS_DATE (5)" in r.summary()
        assert r.to_dict()["out_of_range_dates"] == {"CSC_FITNESS_DATE": 5}


# ── Oracle FLOAT precision ──────────────────────────────────────────────────

class TestOracleFloatKeepsItsDigits:
    """DEMO_SRC.BIG_DATA_TYPES.FLOAT_COL (FLOAT, precision 126) held
    .74787837308240439162093398746609619413 and landed as 0.7478783730824043
    in a DOUBLE PRECISION column — on every one of 51,000 rows."""

    @staticmethod
    def _map(precision):
        from core.type_mapper import ColumnType, TypeMapper
        return TypeMapper("oracle", "postgres").map(
            ColumnType(name="FLOAT", precision=precision, scale=None))

    @pytest.mark.parametrize("p", [126, 50, None])
    def test_wide_float_becomes_unbounded_numeric(self, p):
        t = self._map(p)
        assert t.name == "NUMERIC" and t.precision is None and t.scale is None

    @pytest.mark.parametrize("p", [1, 24, 49])
    def test_narrow_float_stays_double(self, p):
        assert self._map(p).name == "DOUBLE PRECISION"

    @pytest.mark.parametrize("ddl,want", [("FLOAT", "NUMERIC"), ("FLOAT(126)", "NUMERIC"),
                                          ("FLOAT(24)", "DOUBLE PRECISION")])
    def test_string_path_agrees(self, ddl, want):
        from core.type_mapper import TypeMapper
        assert TypeMapper("oracle", "postgres").map_ddl(ddl) == want

    def test_binary_double_is_unchanged(self):
        from core.type_mapper import ColumnType, TypeMapper
        t = TypeMapper("oracle", "postgres").map(ColumnType(name="BINARY_DOUBLE"))
        assert t.name == "DOUBLE PRECISION"


# ── XMLType is data, not a virtual column ───────────────────────────────────

class TestXmlTypeIsLoaded:
    """Binary-XML storage flags the XMLType column VIRTUAL_COLUMN = 'YES'.
    DEMO_SRC.BIG_DATA_TYPES.XML_COL (51,000 documents) was left off the
    target, and verification — skipping virtual columns — said MATCH."""

    def test_virtual_lookup_excludes_xmltype(self):
        from connectors.oracle import OracleConnector
        seen = []

        conn = OracleConnector.__new__(OracleConnector)

        def fetchall(sql, params=None):
            seen.append(sql)
            return []

        conn.fetchall = fetchall
        conn.fetchone = lambda sql, params=None: None
        try:
            conn.get_table_meta("DEMO_SRC", "BIG_DATA_TYPES")
        except Exception:
            pass
        virt = [s for s in seen if "VIRTUAL_COLUMN = 'YES'" in s]
        assert virt, "the virtual-column lookup must run"
        assert all("NOT LIKE '%XMLTYPE'" in s for s in virt)

    def test_verifier_keeps_xmltype_in_view(self):
        import inspect
        from core import content_verify
        src = inspect.getsource(content_verify.verify_table)
        assert "v.data_type NOT LIKE '%XMLTYPE'" in src
        assert "XMLTYPE" in content_verify.EXCLUDED_TYPES   # listed as not comparable


# ── no passwords in the log ─────────────────────────────────────────────────

class TestStartupLineMasksSecrets:
    """`DBMigrate Pro ... started: migrate --source-pass <clear text>` was
    written to the log file on every CLI run."""

    def test_flag_values_are_hidden(self):
        from core.app_logging import mask_argv
        argv = ["migrate", "--source-user", "scott", "--source-pass", "tiger",
                "--target-pass=s3cret", "--api-key", "sk-1", "--token", "t",
                "--source-host", "db.corp"]
        out = " ".join(mask_argv(argv))
        for secret in ("tiger", "s3cret", "sk-1", " t "):
            assert secret not in out + " "
        assert "--source-user scott" in out and "--source-host db.corp" in out
        assert "--source-pass ***" in out and "--target-pass=***" in out

    def test_url_password_is_hidden(self):
        from core.app_logging import mask_argv
        out = mask_argv(["--dsn", "postgresql://pg_user:hunter2@127.0.0.1/db"])
        assert out[1] == "postgresql://pg_user:***@127.0.0.1/db"

    def test_password_flag_at_the_end_is_safe(self):
        from core.app_logging import mask_argv
        assert mask_argv(["--source-pass"]) == ["--source-pass"]


# ── target encoding ─────────────────────────────────────────────────────────

class TestNonUtf8TargetWarning:
    @staticmethod
    def _conn(enc=None, boom=False):
        class _C:
            def fetchall(self, sql):
                if boom:
                    raise RuntimeError("no")
                assert sql == "SHOW server_encoding"
                return [(enc,)]
        return _C()

    def test_win1252_is_named(self):
        from core.engine import _warn_non_utf8_target
        assert _warn_non_utf8_target(self._conn("WIN1252"), "j") == "WIN1252"

    @pytest.mark.parametrize("enc", ["UTF8", "utf8"])
    def test_utf8_is_quiet(self, enc):
        from core.engine import _warn_non_utf8_target
        assert _warn_non_utf8_target(self._conn(enc), "j") is None

    def test_a_failed_probe_never_stops_the_load(self):
        from core.engine import _warn_non_utf8_target
        assert _warn_non_utf8_target(self._conn(boom=True), "j") is None
