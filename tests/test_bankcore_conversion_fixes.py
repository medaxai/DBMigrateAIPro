"""Converter defects found by converting the BANKCORE enterprise test schema
(demo/banking_core, PR #164) — each test pins one fix."""

import re

from connectors.base import CheckConstraintMeta, ColumnMeta, FullTableMeta, IndexMeta, UniqueConstraintMeta
from schema.metadata_migrator import MetadataMigrator
from schema.package_converter import PackageConverter
from schema.partitioning import OraclePartition, PartitionSpec, check_keys, pg_literal, pg_statements
from schema.transpiler import PLSQLTranspiler
from schema.view_converter import mview_ddl


def _mm():
    m = MetadataMigrator(None, None, "oracle", "postgres")
    m._pg_major = lambda: 17
    m._pg_version = lambda: 170000
    return m


Q = lambda c: f'"{c.lower()}"'


# ── D2 partitioning ─────────────────────────────────────────────────────────

def test_bound_literals():
    assert pg_literal("TO_DATE(' 2025-01-01 00:00:00', 'SYYYY-MM-DD HH24:MI:SS', 'NLS_CALENDAR=GREGORIAN')") \
        == "'2025-01-01 00:00:00'"
    assert pg_literal("TIMESTAMP' 2025-01-01 00:00:00'") == "'2025-01-01 00:00:00'"
    assert pg_literal("MAXVALUE") == "MAXVALUE" and pg_literal("'ATM'") == "'ATM'" and pg_literal("100") == "100"


def test_range_interval_gets_default_partition_and_note():
    spec = PartitionSpec("RANGE", ["EVENT_TS"], [OraclePartition("P0", "TIMESTAMP' 2025-01-01 00:00:00'", 1),
                                                 OraclePartition("P1", "TIMESTAMP' 2025-02-01 00:00:00'", 2)],
                         interval="NUMTOYMINTERVAL(1,'MONTH')")
    clause, stmts, notes = pg_statements(spec, "s", "audit", Q)
    assert clause == ' PARTITION BY RANGE ("event_ts")'
    assert "FOR VALUES FROM (MINVALUE) TO ('2025-01-01 00:00:00')" in stmts[0]
    assert "FROM ('2025-01-01 00:00:00') TO ('2025-02-01 00:00:00')" in stmts[1]
    assert stmts[2].endswith("PARTITION OF \"s\".\"audit\" DEFAULT") and "pg_partman" in notes[0]


def test_list_default_hash_and_composite():
    lst = PartitionSpec("LIST", ["CH"], [OraclePartition("A", "'ATM'", 1), OraclePartition("O", "DEFAULT", 2)])
    _, st, _ = pg_statements(lst, "s", "t", Q)
    assert "FOR VALUES IN ('ATM')" in st[0] and st[1].endswith(" DEFAULT")
    hsh = PartitionSpec("HASH", ["ID"], [OraclePartition(f"H{i}", "", i + 1) for i in range(4)])
    _, st, _ = pg_statements(hsh, "s", "t", Q)
    assert "MODULUS 4, REMAINDER 3" in st[3]
    comp = PartitionSpec("RANGE", ["D"], [OraclePartition("P", "MAXVALUE", 1, [OraclePartition("S1", "", 1),
                                                                               OraclePartition("S2", "", 2)])],
                         sub_method="HASH", sub_keys=["ID"])
    _, st, _ = pg_statements(comp, "s", "t", Q)
    assert st[0].endswith('PARTITION BY HASH ("id")') and 'PARTITION OF "s"."t_p"' in st[1]


def test_key_without_partition_column():
    spec = PartitionSpec("RANGE", ["POSTING_DATE"], [], referenced=True)
    assert check_keys(spec, ["TXN_ID"], []) == [] and "UNPARTITIONED" in spec.skip_reason
    spec = PartitionSpec("RANGE", ["RATE_DATE"], [], referenced=False)
    assert check_keys(spec, ["RATE_ID"], [["A", "RATE_DATE"]]) == [["RATE_ID"]] and not spec.skip_reason


def test_partitioned_pk_is_widened_and_reported():
    meta = FullTableMeta(schema="S", name="FX", row_count=0, size_bytes=0,
                         columns=[ColumnMeta("ID", "NUMBER", nullable=False, precision=18, scale=0), ColumnMeta("RATE_DATE", "DATE", nullable=False)],
                         primary_key=["ID"])
    meta.partitioning = PartitionSpec("RANGE", ["RATE_DATE"], [OraclePartition("P", "MAXVALUE", 1)], widen=[["ID"]])
    out = _mm().collect_all_sql(meta, "s", "fx")
    assert 'PRIMARY KEY ("id", "rate_date")' in out["primary_keys"][0]
    assert any("widened" in n for n in out["notes"])


# ── D3 function-based indexes, D1 SYS_GUID, DATE arithmetic ──────────────────

def test_index_expressions():
    m = _mm()
    assert m._index_expr('UPPER("TAX_NAME")') == '(UPPER("tax_name"))'
    assert m._index_expr('"OPENED_ON"') == '"opened_on"'
    assert m._index_expr('SYS_EXTRACT_UTC("REQUEST_TS")') == '"request_ts"'
    j = m._index_expr("""JSON_VALUE("APPLICATION_DATA" FORMAT JSON , '$.employment.employer' RETURNING VARCHAR2(200) ERROR ON ERROR NULL ON EMPTY)""")
    assert j == """(("application_data"::jsonb #>> '{employment,employer}'))"""


def test_index_variants_in_ddl():
    meta = FullTableMeta(schema="S", name="T", row_count=0, size_bytes=0,
                         columns=[ColumnMeta("A", "VARCHAR2")], indexes=[
                             IndexMeta("FX", ["SYS_NC00011$"], expressions=['UPPER("A")']),
                             IndexMeta("DX", ["B", "SYS_NC00012$"], expressions=[None, '"C"'], descending=[False, True]),
                             IndexMeta("TXT", ["A"], index_type="GIN"),
                             IndexMeta("BJX", ["X"], skip_reason="bitmap join index"),
                             IndexMeta("NT", ["SYS_NC00003$"])])
    out = _mm().collect_all_sql(meta, "s", "t")
    idx = "\n".join(out["indexes"])
    assert '(UPPER("a"))' in idx and '"b", "c" DESC' in idx and "to_tsvector('simple', \"a\")" in idx
    assert "BJX" not in idx and "SYS_NC" not in idx.upper()
    assert any("bitmap join" in n for n in out["notes"]) and any("hidden column" in n for n in out["notes"])


def test_date_minus_days_in_check():
    meta = FullTableMeta(schema="S", name="T", row_count=0, size_bytes=0,
                         columns=[ColumnMeta("VALUE_DATE", "DATE"),
                                  ColumnMeta("POSTING_DATE", "DATE")],
                         check_constraints=[CheckConstraintMeta("CK", "value_date >= posting_date - 30")])
    ck = _mm().collect_all_sql(meta, "s", "t")["check_constraints"][0]
    assert "posting_date - 30 * INTERVAL '1 day'" in ck


def test_hidden_column_unique_skipped():
    meta = FullTableMeta(schema="S", name="T", row_count=0, size_bytes=0, columns=[],
                         unique_constraints=[UniqueConstraintMeta("SYS_C1", ["SYS_NC0000400005$"])])
    out = _mm().collect_all_sql(meta, "s", "t")
    assert out["unique_constraints"] == [] and any("hidden" in n for n in out["notes"])


# ── package bodies, headers, cross-package exceptions ───────────────────────

BODY = """PACKAGE BODY pkg AS
  g_n PLS_INTEGER := 0;
  FUNCTION f (p NUMBER) RETURN customer.customer_no%TYPE;
  PROCEDURE run (p_d DATE DEFAULT TRUNC(SYSDATE)) IS
    CURSOR c IS SELECT CASE WHEN 1 = 1 THEN 'a' END AS x FROM dual;
    PROCEDURE local_add (s VARCHAR2) IS BEGIN NULL; END local_add;
  BEGIN
    CASE WHEN p_d IS NULL THEN NULL; ELSE NULL; END CASE;
    IF TRUE THEN NULL; END IF;
    FOR r IN c LOOP NULL; END LOOP;
  END run;
  FUNCTION f (p NUMBER) RETURN customer.customer_no%TYPE IS
  BEGIN
    RETURN 'x';
  END f;
BEGIN
  g_n := 1;
END pkg;"""


def test_members_by_block_depth():
    members = PackageConverter._members(BODY)
    assert [n for n, _ in members] == ["run", "f"]
    run = members[0][1]
    assert "local_add" in run and run.rstrip().endswith("END run;")


def test_header_with_call_in_default_is_converted():
    out = PLSQLTranspiler().transpile(
        "PROCEDURE p (p_date DATE DEFAULT TRUNC(SYSDATE), p_n NUMBER := 1) IS BEGIN NULL; END;").converted
    assert out.lstrip().startswith("CREATE OR REPLACE FUNCTION p(")


def test_cross_package_exception_maps_to_spec_code():
    exc = PackageConverter.exceptions_by_package(
        {"PKG_ERRORS": "PACKAGE pkg_errors AS e_funds EXCEPTION; PRAGMA EXCEPTION_INIT(e_funds, -20101); END;"})
    assert exc == {"PKG_ERRORS.E_FUNDS": "-20101"}
    out = PLSQLTranspiler(package_exceptions=exc).transpile(
        "PROCEDURE p IS BEGIN RAISE pkg_errors.e_funds; EXCEPTION WHEN pkg_errors.e_funds THEN NULL; END;").converted
    assert "ERRCODE = 'U0101'" in out and "SQLSTATE 'U0101'" in out and "pkg_errors.e_funds" not in out.lower()


# ── D5 materialized views ───────────────────────────────────────────────────

def test_mview_ddl_drops_rowid_columns_and_reports_refresh():
    mv = {"text": "SELECT c.ROWID AS c_rid, c.customer_id FROM customer c", "columns": ["C_RID", "CUSTOMER_ID"],
          "refresh_mode": "COMMIT", "refresh_method": "FAST", "rewrite": True}
    ddl, warns = mview_ddl("MV_X", mv, "s")
    assert ddl.startswith('CREATE MATERIALIZED VIEW IF NOT EXISTS "s"."mv_x" ("customer_id")')
    assert "ROWID" not in ddl.upper() and ddl.rstrip().endswith("WITH DATA")
    assert any("ON COMMIT" in w for w in warns) and any("QUERY REWRITE" in w for w in warns)
