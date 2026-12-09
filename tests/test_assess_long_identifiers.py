"""Assessment flags names over PostgreSQL's 63-byte limit, and blocks on collisions."""

from __future__ import annotations

from types import SimpleNamespace as NS

from schema.assessor import AssessmentReport, SchemaAssessor, _calculate_risk

LONG_A = "CUSTOMER_LIFETIME_VALUE_ADJUSTED_FOR_REGIONAL_INFLATION_AND_FX_RATE_Q1"
LONG_B = "CUSTOMER_LIFETIME_VALUE_ADJUSTED_FOR_REGIONAL_INFLATION_AND_FX_RATE_Q2"
assert LONG_A[:63] == LONG_B[:63] and len(LONG_A) > 63


class _Conn:
    def __init__(self, long_rows, tables, columns):
        self.long_rows, self.tables, self.columns = long_rows, tables, columns
        self.config = NS(host="h")
    def fetchall(self, sql, params=None):
        s = " ".join(sql.split()).upper()
        if "LENGTHB" in s:
            return self.long_rows
        if "FROM ALL_TABLES" in s:
            return [(t,) for t in self.tables]
        if "FROM ALL_TAB_COLUMNS" in s:
            return [(c,) for c in self.columns.get(params["t"], [])]
        raise AssertionError(sql)


def _run(conn):
    a = SchemaAssessor.__new__(SchemaAssessor)
    a.conn, a.schema = conn, "ERAS"
    rpt = AssessmentReport(schema="ERAS", source_db_type="oracle", source_host="h", generated_at="now")
    a._scan_long_identifiers(rpt)
    return rpt


def test_no_long_names_reports_nothing():
    rpt = _run(_Conn([], ["ORDERS"], {}))
    assert rpt.issues == [] and rpt.manual_items == [] and rpt.name_collisions == 0


def test_long_name_without_collision_is_informational():
    rpt = _run(_Conn([("FACT", LONG_A)], ["FACT"], {"FACT": ["ID", LONG_A]}))
    assert rpt.name_collisions == 0 and rpt.manual_items == []
    assert "exceed PostgreSQL's 63-byte limit" in rpt.issues[0]


def test_column_collision_is_a_critical_blocker():
    rpt = _run(_Conn([("FACT", LONG_A), ("FACT", LONG_B)], ["FACT"],
                     {"FACT": ["ID", LONG_A, LONG_B]}))
    assert rpt.name_collisions == 1
    item = rpt.manual_items[0]
    assert item.severity == "CRITICAL" and LONG_A in item.description and LONG_B in item.description
    assert "become the same name" in rpt.issues[0]


def test_table_collision_against_a_short_neighbour():
    long_t = "X" * 63 + "_ARCHIVE"
    rpt = _run(_Conn([(long_t, None)], ["X" * 63, long_t], {}))
    assert rpt.name_collisions == 1


def test_collision_raises_risk_to_at_least_high():
    rpt = AssessmentReport(schema="S", source_db_type="oracle", source_host="h", generated_at="now")
    assert _calculate_risk(rpt) == "LOW"
    rpt.name_collisions = 1
    assert _calculate_risk(rpt) == "HIGH"
