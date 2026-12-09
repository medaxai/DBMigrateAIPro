"""Due diligence and assessment report accuracy — each test pins a defect
found by checking the reports against the live ERAS schema."""

from __future__ import annotations

import datetime as dt

from ai.due_diligence import DDSeverity, DueDiligenceEngine, DueDiligenceReport
from schema.assessor import (AssessmentReport, CodeObject, SchemaAssessor, TableInfo)
from schema.oracle_sizes import oracle_table_sizes


class _Conn:
    """Fake connector: answers by the first matching SQL substring."""
    def __init__(self, answers):
        self.answers = answers
    def _hit(self, sql):
        s = " ".join(sql.split()).upper()
        for key, val in self.answers.items():
            if key.upper() in s:
                if isinstance(val, Exception):
                    raise val
                return val
        raise AssertionError(f"unexpected SQL: {s[:90]}")
    def fetchall(self, sql, params=None):
        return list(self._hit(sql))
    def fetchone(self, sql, params=None):
        rows = self._hit(sql)
        return rows[0] if rows else None


# ── shared size helper ────────────────────────────────────────────────────────

def test_sizes_include_lob_segments():
    sizes, src = oracle_table_sizes(_Conn({"DBA_SEGMENTS": [("AUDIT_LOG", 141_000_000, 14_280_000_000)]}), "ERAS")
    assert src == "DBA_SEGMENTS" and sizes["AUDIT_LOG"] == (141_000_000, 14_280_000_000)


def test_sizes_fall_back_to_user_segments_for_the_owner():
    conn = _Conn({"DBA_SEGMENTS": RuntimeError("ORA-00942"), "SELECT USER FROM DUAL": [("ERAS",)],
                  "USER_SEGMENTS": [("T", 10, 20)]})
    assert oracle_table_sizes(conn, "eras") == ({"T": (10, 20)}, "USER_SEGMENTS")


def test_sizes_unknown_is_none_not_zero():
    conn = _Conn({"DBA_SEGMENTS": RuntimeError("ORA-00942"), "SELECT USER FROM DUAL": [("OTHER",)]})
    sizes, reason = oracle_table_sizes(conn, "ERAS")
    assert sizes is None and "not connected as the schema owner" in reason


# ── due diligence ─────────────────────────────────────────────────────────────

def _dd(answers):
    return DueDiligenceEngine(_Conn(answers), "oracle", "ERAS")


def test_unreadable_size_is_reported_unknown_not_zero():
    eng = _dd({"FROM DBA_SEGMENTS": RuntimeError("ORA-00942"), "FROM USER_SEGMENTS": RuntimeError("x"),
               "COUNT(*), SUM(NVL(NUM_ROWS": [(3, 10, None, 0)], "ALL_INDEXES": [(1,)],
               "SELECT USER FROM DUAL": [("X",)], "TABLE_NAME, NVL(NUM_ROWS,0) FROM": [],
               "BLOCKS": []})
    rep = DueDiligenceReport("oracle", "", "ERAS")
    f = eng._analyze_size(rep)
    assert any(x.value == "UNKNOWN" and x.severity is DDSeverity.WARNING for x in f)


def test_rows_are_labelled_as_statistics_estimates():
    # More specific keys first: the fake answers the first substring match.
    eng = _dd({"DBA_LOBS": [("AUDIT_LOG", 141_000_000, 14_280_000_000)],
               "FROM DBA_SEGMENTS WHERE OWNER": [(32.1,)],
               "COUNT(*), SUM(NVL(NUM_ROWS": [(22, 5_473_417, dt.datetime(2026, 4, 6), 0)],
               "ALL_INDEXES": [(27,)],
               "TABLE_NAME, NVL(NUM_ROWS,0) FROM": [("AUDIT_LOG", 1_683_000)]})
    rep = DueDiligenceReport("oracle", "", "ERAS")
    f = eng._analyze_size(rep)
    total = next(x for x in f if x.title == "Total Database Size")
    assert "~5,473,417 rows (estimated from optimizer statistics (oldest gathered 2026-04-06))" in total.description
    top = next(x for x in f if x.title.startswith("Top 5"))
    assert "AUDIT_LOG: 1,683,000 rows, 13,752.9 MB (of which LOB 13,618.5 MB)" in top.description
    assert round(rep.lob_size_gb, 1) == 13.3


def test_pii_matches_name_parts_not_substrings():
    cols = [("CUST", "FIRST_NAME"), ("CUST", "LAST_NAME"), ("CUST", "GENDER"), ("CUST", "CONTACT_EMAIL"),
            ("ORG", "COMPANY_NAME"), ("ORDERS", "CANCELLED_FLAG"), ("ORG", "BUSINESS_UNIT"),
            ("LOG", "STATEMENT_TEXT"), ("HOTEL", "HOTEL_ID"), ("ORDERS", "STATUS")]
    rep = DueDiligenceReport("oracle", "", "ERAS")
    f = _dd({"ALL_TAB_COLUMNS": cols})._analyze_pii(rep)
    flagged = " ".join(x.value for x in f)
    for c in ("FIRST_NAME", "LAST_NAME", "GENDER", "CONTACT_EMAIL"):
        assert c in flagged
    for c in ("COMPANY_NAME", "CANCELLED_FLAG", "BUSINESS_UNIT", "STATEMENT_TEXT", "HOTEL_ID", "STATUS"):
        assert c not in flagged
    assert rep.pii_columns == 4


def test_sizing_uses_non_lob_data_and_safe_work_mem():
    rep = DueDiligenceReport("oracle", "", "ERAS", total_size_gb=32.1, total_tables=22,
                             total_rows=5_473_417, lob_size_gb=31.6, user_sessions=3)
    s = _dd({})._recommend_target_sizing(rep)
    assert s.ram_gb == 8 and s.cpu_cores == 4                 # was 128 GB / 8 cores
    assert s.cloud_instance.startswith("AWS r6g.xlarge")
    assert s.pg_shared_buffers == "2GB" and s.pg_work_mem == "20MB"
    assert s.pg_max_connections == 100
    assert "confidence LOW" in s.rationale and "31.6 GB of it LOB" in s.rationale


def test_sizing_without_lobs_still_scales_with_data():
    rep = DueDiligenceReport("oracle", "", "X", total_size_gb=200, total_tables=10, user_sessions=300)
    s = _dd({})._recommend_target_sizing(rep)
    assert s.cpu_cores == 16 and s.ram_gb == 512 and s.pg_max_connections == 500
    assert int(s.pg_work_mem.rstrip("MB")) * 500 <= 512 * 1024 * 0.25


# ── assessment ───────────────────────────────────────────────────────────────

def _rpt(**kw):
    return AssessmentReport(schema="ERAS", source_db_type="oracle", source_host="h",
                            generated_at="now", **kw)


def test_lob_volume_views_and_lob_table_advice():
    rpt = _rpt()
    gb = 1024 ** 3
    rpt.tables = [TableInfo(name="AUDIT_LOG", size_bytes=int(13.4 * gb), lob_bytes=int(13.3 * gb),
                            pk_columns=[]),
                  TableInfo(name="BIGFACT", size_bytes=12 * gb, pk_columns=["ID"]),
                  TableInfo(name="EMP", size_bytes=600_000, lob_bytes=500_000, pk_columns=["ID"])]
    rpt.views = ["V_PS_OPEN_ACCOUNT"]
    rpt.size_source = "DBA_SEGMENTS"
    a = SchemaAssessor.__new__(SchemaAssessor)
    a._detect_issues(rpt)
    a._generate_manual_items(rpt)
    text = " ".join(rpt.issues)
    assert "13.3 GB</b> of LOB data" in text and "EMP" not in text.split("LOB data")[1].split(".")[0]
    assert "AUDIT_LOG</b> is 13.4 GB, mostly LOB data" in text            # not "more workers"
    assert "BIGFACT</b> is 12.0 GB — consider increasing Worker Threads" in text
    assert "CDC cannot apply UPDATE/DELETE" in text
    assert "views are <b>not migrated automatically</b>" in text
    assert any(m.object_name == "VIEW: V_PS_OPEN_ACCOUNT" for m in rpt.manual_items)


def test_estimated_sizes_are_flagged():
    rpt = _rpt()
    rpt.size_source = "estimate: table blocks only, LOB storage not included (DBA_SEGMENTS: ORA-00942)"
    a = SchemaAssessor.__new__(SchemaAssessor)
    a._detect_issues(rpt)
    assert any("Table sizes are <b>estimates</b>" in i for i in rpt.issues)


def test_package_item_describes_what_the_tool_does():
    rpt = _rpt()
    rpt.packages = ["PKG_ACCOUNT_ENGINE"]
    a = SchemaAssessor.__new__(SchemaAssessor)
    a._generate_manual_items(rpt)
    item = next(m for m in rpt.manual_items if m.object_name == "PACKAGE: PKG_ACCOUNT_ENGINE")
    assert "converted automatically" in item.description
    assert "no direct PostgreSQL equivalent" not in item.description


def test_compound_and_instead_of_triggers_are_not_simple():
    src = {"TRG_C": "TRIGGER TRG_C FOR INSERT ON T COMPOUND TRIGGER BEFORE STATEMENT IS BEGIN NULL; END",
           "TRG_V": "TRIGGER TRG_V INSTEAD OF UPDATE ON V FOR EACH ROW BEGIN NULL; END",
           "TRG_OK": "TRIGGER TRG_OK BEFORE INSERT ON T FOR EACH ROW BEGIN :NEW.X := 1; END"}
    conn = _Conn({
        "V$VERSION": [("Oracle Database 19c",)],
        "FROM ALL_INDEXES I": [],
        "COUNT(*) LINE_COUNT": [(n, "TRIGGER", 5) for n in src],
        "LISTAGG": [(n, "TRIGGER", s) for n, s in src.items()],
        "BASE_OBJECT_TYPE = 'VIEW'": [("TRG_V", "V")],
        "FROM ALL_TAB_COLUMNS": [], "ALL_PART_TABLES": [], "ALL_USERS": [],
    })
    a = SchemaAssessor.__new__(SchemaAssessor)
    a.conn, a.schema = conn, "ERAS"
    rpt = _rpt()
    a._scan_oracle_extended(rpt)
    by = {c.name: c for c in rpt.code_objects}
    assert by["TRG_C"].complexity == "COMPLEX" and not by["TRG_C"].auto_convertible
    assert by["TRG_V"].complexity == "MEDIUM" and not by["TRG_V"].auto_convertible
    assert any("view V" in w for w in by["TRG_V"].warnings)
    assert by["TRG_OK"].complexity == "SIMPLE" and by["TRG_OK"].auto_convertible
