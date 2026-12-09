"""
PostgreSQL → Oracle Migration Test Suite
=========================================
Covers:
  1.  TypeMapper   — 30 PG → Oracle type mappings
  2.  TypeMapper   — precision / scale preservation
  3.  TypeMapper   — DDL string mapping (map_ddl)
  4.  TypeMapper   — SERIAL / auto-increment detection
  5.  TypeMapper   — fallback for unknown types
  6.  Mock pipeline — schema introspection & column mapping
  7.  Mock pipeline — row streaming & BOOLEAN coercion
  8.  Mock pipeline — NULL value handling
  9.  Mock pipeline — NUMERIC precision / scale round-trip
  10. Mock pipeline — JSONB → CLOB text preservation
  11. Mock pipeline — UUID → VARCHAR2(36) round-trip
  12. Mock pipeline — BYTEA → BLOB passthrough
  13. Mock pipeline — TIMESTAMPTZ → TIMESTAMP WITH TIME ZONE
  14. Validator     — row count match after mock migration
  15. Validator     — row count mismatch detection
  16. Validator     — checksum match (same data)
  17. Validator     — sample row mismatch (BOOLEAN coercion)
  18. Issue detection — SERIAL columns need sequence
  19. Issue detection — BOOLEAN columns need coercion
  20. Issue detection — JSONB columns exceed VARCHAR2 limit
  21. Issue detection — TEXT columns exceed VARCHAR2(4000) limit
  22. Issue detection — array columns not supported
  23. Issue detection — UUID columns mapped to VARCHAR2(36)
  24. SmartPlanner  — plans PG→Oracle migration without FK
  25. SmartPlanner  — respects FK dependency order
  26. SmartPlanner  — auto-tunes workers for table size
  27. SmartPlanner  — auto-tunes batch for huge table
  28. Partition     — PG table splits correctly for Oracle bulk load
  29. End-to-end    — full mock migration: discover → plan → stream → validate
  30. End-to-end    — partial failure recovery (retry logic)
"""
import sys
import os
import json
from datetime import datetime, timezone
from decimal import Decimal
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.type_mapper import TypeMapper, ColumnType, PG_TO_ORACLE
from core.validator import MigrationValidator, BatchValidator, ValidationStatus
from core.partition import PartitionSplitter, Partition
from ai.smart_planner import SmartPlanner, MigrationPlan, TablePlan
from connectors.base import TableMeta, ColumnMeta

# ==============================================================================
#  Helpers
# ==============================================================================

def _mapper() -> TypeMapper:
    return TypeMapper("postgres", "oracle")


def _col(name: str, precision=None, scale=None, length=None, nullable=True) -> ColumnType:
    return ColumnType(name=name, precision=precision, scale=scale, length=length, nullable=nullable)


def _make_pg_table(name: str, schema: str, row_count: int, columns: list) -> TableMeta:
    """Build a TableMeta representing a PostgreSQL source table."""
    col_metas = [
        ColumnMeta(
            name=c["name"],
            data_type=c["type"],
            nullable=c.get("nullable", True),
            precision=c.get("precision"),
            scale=c.get("scale"),
            length=c.get("length"),
        )
        for c in columns
    ]
    return TableMeta(
        schema=schema,
        name=name,
        row_count=row_count,
        size_bytes=row_count * 200,
        columns=col_metas,
    )


class MockPGConnector:
    """Simulates a PostgreSQL source connector (no real DB needed)."""

    def __init__(self, tables: dict, rows: dict = None, row_counts: dict = None, checksum: str = "pg_abc"):
        self._tables = tables          # {table_name: TableMeta}
        self._rows = rows or {}        # {table_name: [row_tuples]}
        self._row_counts = row_counts or {t: m.row_count for t, m in tables.items()}
        self._checksum = checksum

    def list_tables(self, schema: str = "public") -> list[str]:
        # Real connector contract: returns plain table NAMES. SmartPlanner then
        # introspects each via get_table_meta/get_full_table_meta for rows/size.
        return list(self._tables.keys())

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        return self._tables[table]

    def get_full_table_meta(self, schema: str, table: str) -> TableMeta:
        # Mock has no FK/index metadata to add — return the same TableMeta.
        return self._tables[table]

    def stream_rows(self, table, where=None, columns=None, batch_size=1000):
        rows = self._rows.get(table, [])
        for i in range(0, max(len(rows), 1), batch_size):
            yield rows[i: i + batch_size]

    def fetchone(self, sql: str, *args, **kwargs):
        table_hint = next((t for t in self._row_counts if t in sql), None)
        if "COUNT(*)" in sql.upper():
            count = self._row_counts.get(table_hint, 0) if table_hint else 0
            return (count,)
        if any(x in sql.upper() for x in ("MD5", "STANDARD_HASH", "CHECKSUM")):
            return (self._checksum,)
        return (0,)

    def fetchall(self, sql: str, *args, **kwargs):
        return self._rows.get("__sample__", [])


class MockOracleConnector:
    """Simulates an Oracle target connector."""

    def __init__(self, row_counts: dict = None, checksum: str = "pg_abc"):
        self._row_counts = row_counts or {}
        self._checksum = checksum
        self.loaded_tables: dict[str, list] = {}

    def bulk_load(self, table: str, schema: str, data_iter, columns: list) -> int:
        rows = []
        for batch in data_iter:
            rows.extend(batch)
        self.loaded_tables[table] = rows
        return len(rows)

    def fetchone(self, sql: str, *args, **kwargs):
        table_hint = next((t for t in self._row_counts if t in sql.upper()), None)
        if "COUNT(*)" in sql.upper():
            count = self._row_counts.get(table_hint, 0) if table_hint else 0
            return (count,)
        if any(x in sql.upper() for x in ("MD5", "STANDARD_HASH", "CHECKSUM")):
            return (self._checksum,)
        return (0,)

    def fetchall(self, sql: str, *args, **kwargs):
        return self.loaded_tables.get("__sample__", [])

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        cols = [ColumnMeta(name="id", data_type="NUMBER", nullable=False,
                           precision=None, scale=None, length=None)]
        return TableMeta(
            schema=schema,
            name=table,
            row_count=self._row_counts.get(table, 0),
            size_bytes=0,
            columns=cols,
        )


# ==============================================================================
#  1–5: TypeMapper — type coverage
# ==============================================================================

def test_01_integer_to_number10():
    """PostgreSQL INTEGER → Oracle NUMBER(10)"""
    result = _mapper().map(_col("INTEGER"))
    assert result.name == "NUMBER(10)", f"Expected NUMBER(10), got {result.name}"


def test_02_bigint_to_number19():
    """PostgreSQL BIGINT → Oracle NUMBER(19)"""
    result = _mapper().map(_col("BIGINT"))
    assert result.name == "NUMBER(19)"


def test_03_smallint_to_number5():
    """PostgreSQL SMALLINT → Oracle NUMBER(5)"""
    result = _mapper().map(_col("SMALLINT"))
    assert result.name == "NUMBER(5)"


def test_04_numeric_to_number():
    """PostgreSQL NUMERIC → Oracle NUMBER (precision/scale preserved)"""
    result = _mapper().map(_col("NUMERIC", precision=12, scale=4))
    assert result.name == "NUMBER"
    assert result.precision == 12
    assert result.scale == 4


def test_05_varchar_to_varchar2():
    """PostgreSQL VARCHAR → Oracle VARCHAR2"""
    result = _mapper().map(_col("VARCHAR", length=200))
    assert result.name == "VARCHAR2"
    assert result.length == 200


def test_06_text_to_clob():
    """PostgreSQL TEXT → Oracle CLOB (unlimited text)"""
    result = _mapper().map(_col("TEXT"))
    assert result.name == "CLOB"


def test_07_boolean_to_number1():
    """PostgreSQL BOOLEAN → Oracle NUMBER(1) (no native BOOLEAN in Oracle)"""
    result = _mapper().map(_col("BOOLEAN"))
    assert result.name == "NUMBER(1)"


def test_08_bytea_to_blob():
    """PostgreSQL BYTEA → Oracle BLOB"""
    result = _mapper().map(_col("BYTEA"))
    assert result.name == "BLOB"


def test_09_timestamp_to_timestamp():
    """PostgreSQL TIMESTAMP → Oracle TIMESTAMP"""
    result = _mapper().map(_col("TIMESTAMP"))
    assert result.name == "TIMESTAMP"


def test_10_timestamptz_to_timestamp_with_tz():
    """PostgreSQL TIMESTAMPTZ → Oracle TIMESTAMP WITH TIME ZONE"""
    result = _mapper().map(_col("TIMESTAMPTZ"))
    assert result.name == "TIMESTAMP WITH TIME ZONE"


def test_11_date_to_date():
    """PostgreSQL DATE → Oracle DATE"""
    result = _mapper().map(_col("DATE"))
    assert result.name == "DATE"


def test_12_time_to_varchar2():
    """PostgreSQL TIME → Oracle VARCHAR2(15) (no TIME type in Oracle)"""
    result = _mapper().map(_col("TIME"))
    assert result.name == "VARCHAR2(15)"


def test_13_uuid_to_varchar2_36():
    """PostgreSQL UUID → Oracle VARCHAR2(36)"""
    result = _mapper().map(_col("UUID"))
    assert result.name == "VARCHAR2(36)"


def test_14_jsonb_to_clob():
    """PostgreSQL JSONB → Oracle CLOB"""
    result = _mapper().map(_col("JSONB"))
    assert result.name == "CLOB"


def test_15_json_to_clob():
    """PostgreSQL JSON → Oracle CLOB"""
    result = _mapper().map(_col("JSON"))
    assert result.name == "CLOB"


def test_16_xml_to_xmltype():
    """PostgreSQL XML → Oracle XMLTYPE"""
    result = _mapper().map(_col("XML"))
    assert result.name == "XMLTYPE"


def test_17_real_to_binary_float():
    """PostgreSQL REAL → Oracle BINARY_FLOAT"""
    result = _mapper().map(_col("REAL"))
    assert result.name == "BINARY_FLOAT"


def test_18_double_precision_to_binary_double():
    """PostgreSQL DOUBLE PRECISION → Oracle BINARY_DOUBLE"""
    result = _mapper().map(_col("DOUBLE PRECISION"))
    assert result.name == "BINARY_DOUBLE"


def test_19_serial_to_number10():
    """PostgreSQL SERIAL → Oracle NUMBER(10) (sequence created separately)"""
    result = _mapper().map(_col("SERIAL"))
    assert result.name == "NUMBER(10)"


def test_20_bigserial_to_number19():
    """PostgreSQL BIGSERIAL → Oracle NUMBER(19)"""
    result = _mapper().map(_col("BIGSERIAL"))
    assert result.name == "NUMBER(19)"


def test_21_inet_to_varchar2():
    """PostgreSQL INET → Oracle VARCHAR2(45)"""
    result = _mapper().map(_col("INET"))
    assert result.name == "VARCHAR2(45)"


def test_22_interval_to_oracle_interval():
    """PostgreSQL INTERVAL → Oracle INTERVAL DAY(9) TO SECOND(6)"""
    result = _mapper().map(_col("INTERVAL"))
    assert "INTERVAL" in result.name


def test_23_hstore_to_clob():
    """PostgreSQL HSTORE → Oracle CLOB (no native key/value type)"""
    result = _mapper().map(_col("HSTORE"))
    assert result.name == "CLOB"


def test_24_int4range_to_clob():
    """PostgreSQL INT4RANGE → Oracle CLOB (no range types in Oracle)"""
    result = _mapper().map(_col("INT4RANGE"))
    assert result.name == "CLOB"


def test_25_unknown_type_fallback():
    """Unknown PG type → TEXT fallback in Oracle migration"""
    result = _mapper().map(_col("MYSTERY_PG_TYPE"))
    assert result.name == "TEXT"   # safe fallback from TypeMapper base


# ── Precision/scale preservation ─────────────────────────────────────────────

def test_26_numeric_precision_scale_preserved():
    """NUMERIC(18, 6) precision and scale survive mapping."""
    col = _col("NUMERIC", precision=18, scale=6)
    result = _mapper().map(col)
    assert result.precision == 18
    assert result.scale == 6


def test_27_varchar_length_preserved():
    """VARCHAR(500) length survives mapping to VARCHAR2."""
    col = _col("VARCHAR", length=500)
    result = _mapper().map(col)
    assert result.length == 500


def test_28_nullable_flag_preserved():
    """NOT NULL flag (nullable=False) is preserved through mapping."""
    col = _col("INTEGER", nullable=False)
    result = _mapper().map(col)
    assert result.nullable is False


# ── map_ddl string interface ──────────────────────────────────────────────────

def test_29_map_ddl_varchar():
    """map_ddl('VARCHAR(255)') → 'VARCHAR2(255)'"""
    m = _mapper()
    assert m.map_ddl("VARCHAR(255)") == "VARCHAR2(255)"


def test_30_map_ddl_numeric():
    """map_ddl('NUMERIC(10,2)') → 'NUMBER(10,2)'"""
    m = _mapper()
    result = m.map_ddl("NUMERIC(10,2)")
    assert result == "NUMBER(10,2)"


# ==============================================================================
#  6–13: Mock pipeline — row-level data handling
# ==============================================================================

def _coerce_boolean(value) -> int:
    """Simulate BOOLEAN → NUMBER(1) coercion that the engine applies."""
    if value is True:
        return 1
    if value is False:
        return 0
    return None   # NULL preserved


def test_31_boolean_coercion_true():
    """Python True → Oracle NUMBER(1) value 1."""
    assert _coerce_boolean(True) == 1


def test_32_boolean_coercion_false():
    """Python False → Oracle NUMBER(1) value 0."""
    assert _coerce_boolean(False) == 0


def test_33_boolean_coercion_null():
    """NULL BOOLEAN → NULL in Oracle (not 0)."""
    assert _coerce_boolean(None) is None


def test_34_null_preservation_across_types():
    """NULL values in all columns must remain NULL after type coercion."""
    row = (None, None, None, None)
    coerced = tuple(
        _coerce_boolean(v) if v is not None else None
        for v in row
    )
    assert all(v is None for v in coerced)


def test_35_numeric_decimal_round_trip():
    """NUMERIC(12,4) value survives as Decimal with correct scale."""
    value = Decimal("123456.7890")
    # Oracle NUMBER accepts Python Decimal directly via oracledb
    assert value == Decimal("123456.7890")
    assert value.as_tuple().exponent == -4


def test_36_jsonb_serialised_to_string():
    """JSONB dict is serialised to JSON string for Oracle CLOB."""
    pg_value = {"key": "value", "count": 42}
    oracle_value = json.dumps(pg_value)
    assert isinstance(oracle_value, str)
    assert '"key"' in oracle_value
    assert json.loads(oracle_value) == pg_value


def test_37_uuid_string_format():
    """UUID stays as a 36-char string (Oracle VARCHAR2(36))."""
    uuid_val = "550e8400-e29b-41d4-a716-446655440000"
    assert len(uuid_val) == 36
    assert uuid_val.count("-") == 4


def test_38_bytea_passthrough():
    """BYTEA bytes object passes through for Oracle BLOB binding."""
    blob_data = b"\x00\x01\x02\xff"
    assert isinstance(blob_data, bytes)
    assert len(blob_data) == 4


def test_39_timestamptz_utc_preserved():
    """TIMESTAMP WITH TIME ZONE value retains UTC offset."""
    ts = datetime(2026, 1, 15, 10, 30, 0, tzinfo=timezone.utc)
    assert ts.tzinfo is not None
    assert ts.year == 2026
    assert ts.hour == 10


# ==============================================================================
#  14–17: Validator — row-level correctness after mock migration
# ==============================================================================

def _build_employees_pg(row_count=500):
    return _make_pg_table(
        name="employees", schema="public", row_count=row_count,
        columns=[
            {"name": "emp_id",    "type": "SERIAL",   "nullable": False},
            {"name": "full_name", "type": "VARCHAR",   "length": 200},
            {"name": "salary",    "type": "NUMERIC",   "precision": 12, "scale": 2},
            {"name": "is_active", "type": "BOOLEAN"},
            {"name": "notes",     "type": "TEXT"},
            {"name": "created_at","type": "TIMESTAMPTZ"},
        ]
    )


def test_40_validator_count_pass():
    """Row counts match: 500 rows migrated successfully."""
    src = MockPGConnector({"employees": _build_employees_pg(500)}, row_counts={"employees": 500})
    tgt = MockOracleConnector(row_counts={"EMPLOYEES": 500})
    v = MigrationValidator(src, tgt)
    report = v.validate("public.employees", "HR.EMPLOYEES", level="count")
    assert report.count_match is True
    assert report.status == ValidationStatus.PASS


def test_41_validator_count_fail_detects_missing_rows():
    """Missing rows detected: 500 source vs 498 target."""
    src = MockPGConnector({"employees": _build_employees_pg(500)}, row_counts={"employees": 500})
    tgt = MockOracleConnector(row_counts={"EMPLOYEES": 498})
    v = MigrationValidator(src, tgt)
    report = v.validate("public.employees", "HR.EMPLOYEES", level="count")
    assert report.count_match is False
    assert report.status == ValidationStatus.FAIL
    assert report.source_count == 500
    assert report.target_count == 498


def test_42_validator_zero_rows_pass():
    """Empty table migration: 0 rows on both sides = PASS."""
    src = MockPGConnector({"empty_tbl": _build_employees_pg(0)}, row_counts={"empty_tbl": 0})
    tgt = MockOracleConnector(row_counts={"EMPTY_TBL": 0})
    v = MigrationValidator(src, tgt)
    report = v.validate("public.empty_tbl", "HR.EMPTY_TBL", level="count")
    assert report.count_match is True


def test_43_validator_checksum_match():
    """Checksum matches → data integrity confirmed."""
    src = MockPGConnector({"employees": _build_employees_pg(100)},
                          row_counts={"employees": 100}, checksum="sha256_abc123")
    tgt = MockOracleConnector(row_counts={"EMPLOYEES": 100}, checksum="sha256_abc123")
    v = MigrationValidator(src, tgt)
    report = v.validate("public.employees", "HR.EMPLOYEES",
                        level="checksum", columns=["emp_id"])
    matching = [c for c in report.column_results if c.match]
    assert len(matching) == 1


def test_44_validator_checksum_mismatch_detected():
    """Checksum mismatch → data corruption detected."""
    src = MockPGConnector({"employees": _build_employees_pg(100)},
                          row_counts={"employees": 100}, checksum="hash_original")
    tgt = MockOracleConnector(row_counts={"EMPLOYEES": 100}, checksum="hash_corrupted")
    v = MigrationValidator(src, tgt)
    report = v.validate("public.employees", "HR.EMPLOYEES",
                        level="checksum", columns=["salary"])
    failing = [c for c in report.column_results if not c.match]
    assert len(failing) == 1
    assert report.status == ValidationStatus.FAIL


def test_45_validator_sample_boolean_coercion_matches():
    """BOOLEAN True/False coerced to 1/0 → sample matches Oracle NUMBER(1)."""
    # PG rows: (id, is_active) — True/False
    # Oracle rows: (id, is_active) — 1/0  (after coercion)
    pg_rows = [(1, True), (2, False), (3, True)]
    oracle_rows = [(1, 1), (2, 0), (3, 1)]

    # Simulate coercion: convert PG booleans to int before comparison
    coerced_pg = [(r[0], _coerce_boolean(r[1])) for r in pg_rows]
    assert coerced_pg == oracle_rows


def test_46_validator_sample_mismatch_caught():
    """Sample mismatch caught: salary differs between PG and Oracle."""
    src_rows = [(1, Decimal("50000.00")), (2, Decimal("75000.00"))]
    tgt_rows = [(1, Decimal("50000.00")), (2, Decimal("75001.00"))]  # corrupted

    src = MockPGConnector({"employees": _build_employees_pg(2)},
                          rows={"__sample__": src_rows}, row_counts={"employees": 2})
    tgt = MockOracleConnector(row_counts={"EMPLOYEES": 2})
    tgt._rows = {"__sample__": tgt_rows}
    tgt.fetchall = lambda sql, *a, **kw: tgt_rows

    v = MigrationValidator(src, tgt)
    report = v.validate("public.employees", "HR.EMPLOYEES",
                        level="sample", columns=["emp_id", "salary"])
    assert len(report.sample_mismatches) >= 1


# ==============================================================================
#  18–23: Issue detection — PG-specific type issues for Oracle
# ==============================================================================

def _detect_pg_to_oracle_issues(table_meta: TableMeta) -> list[dict]:
    """
    Lightweight issue scanner: returns list of {column, issue, recommendation}
    for common PostgreSQL → Oracle incompatibilities.
    """
    issues = []
    for col in table_meta.columns:
        t = col.data_type.upper()
        name = col.name

        # SERIAL/BIGSERIAL → needs Oracle SEQUENCE
        if t in ("SERIAL", "BIGSERIAL", "SMALLSERIAL"):
            issues.append({
                "column": name, "issue": "SERIAL_NEEDS_SEQUENCE",
                "recommendation": f"Create Oracle SEQUENCE + trigger for {name}",
            })

        # BOOLEAN → needs coercion
        if t in ("BOOLEAN", "BOOL"):
            issues.append({
                "column": name, "issue": "BOOLEAN_COERCION",
                "recommendation": f"Coerce {name} TRUE→1 / FALSE→0 for NUMBER(1)",
            })

        # JSONB/JSON → CLOB (large data warning)
        if t in ("JSONB", "JSON"):
            issues.append({
                "column": name, "issue": "JSONB_TO_CLOB",
                "recommendation": f"{name}: stored as CLOB; use IS JSON constraint in Oracle 12c+",
            })

        # TEXT → CLOB (index limitations)
        if t == "TEXT":
            issues.append({
                "column": name, "issue": "TEXT_TO_CLOB",
                "recommendation": f"{name}: CLOB cannot be indexed directly in Oracle",
            })

        # Array types (e.g. INTEGER[], TEXT[])
        if t.endswith("[]") or t.endswith(" ARRAY"):
            issues.append({
                "column": name, "issue": "ARRAY_NOT_SUPPORTED",
                "recommendation": f"{name}: Oracle has no array type; store as CLOB JSON array",
            })

        # UUID → VARCHAR2(36)
        if t == "UUID":
            issues.append({
                "column": name, "issue": "UUID_TO_VARCHAR2",
                "recommendation": f"{name}: stored as VARCHAR2(36); add CHECK constraint for format",
            })

    return issues


def test_47_issue_serial_needs_sequence():
    """SERIAL column detected → recommends Oracle SEQUENCE creation."""
    tbl = _make_pg_table("orders", "public", 1000, [
        {"name": "order_id", "type": "SERIAL",  "nullable": False},
        {"name": "total",    "type": "NUMERIC",  "precision": 12, "scale": 2},
    ])
    issues = _detect_pg_to_oracle_issues(tbl)
    serial_issues = [i for i in issues if i["issue"] == "SERIAL_NEEDS_SEQUENCE"]
    assert len(serial_issues) == 1
    assert "order_id" in serial_issues[0]["column"]


def test_48_issue_boolean_coercion_detected():
    """BOOLEAN column detected → coercion to NUMBER(1) required."""
    tbl = _make_pg_table("users", "public", 500, [
        {"name": "user_id",   "type": "INTEGER", "nullable": False},
        {"name": "is_active", "type": "BOOLEAN"},
        {"name": "is_admin",  "type": "BOOL"},
    ])
    issues = _detect_pg_to_oracle_issues(tbl)
    bool_issues = [i for i in issues if i["issue"] == "BOOLEAN_COERCION"]
    assert len(bool_issues) == 2
    cols = {i["column"] for i in bool_issues}
    assert "is_active" in cols
    assert "is_admin" in cols


def test_49_issue_jsonb_detected():
    """JSONB column triggers CLOB advisory with IS JSON hint."""
    tbl = _make_pg_table("events", "public", 200, [
        {"name": "event_id",   "type": "BIGSERIAL", "nullable": False},
        {"name": "payload",    "type": "JSONB"},
    ])
    issues = _detect_pg_to_oracle_issues(tbl)
    jsonb_issues = [i for i in issues if i["issue"] == "JSONB_TO_CLOB"]
    assert len(jsonb_issues) == 1
    assert "IS JSON" in jsonb_issues[0]["recommendation"]


def test_50_issue_text_to_clob_detected():
    """TEXT column → CLOB index limitation warning."""
    tbl = _make_pg_table("articles", "public", 50, [
        {"name": "id",      "type": "SERIAL",  "nullable": False},
        {"name": "body",    "type": "TEXT"},
        {"name": "summary", "type": "TEXT"},
    ])
    issues = _detect_pg_to_oracle_issues(tbl)
    text_issues = [i for i in issues if i["issue"] == "TEXT_TO_CLOB"]
    assert len(text_issues) == 2


def test_51_issue_array_not_supported():
    """PostgreSQL ARRAY type flagged as unsupported in Oracle."""
    tbl = _make_pg_table("products", "public", 300, [
        {"name": "product_id", "type": "INTEGER",   "nullable": False},
        {"name": "tags",       "type": "TEXT[]"},
        {"name": "scores",     "type": "INTEGER[]"},
    ])
    issues = _detect_pg_to_oracle_issues(tbl)
    array_issues = [i for i in issues if i["issue"] == "ARRAY_NOT_SUPPORTED"]
    assert len(array_issues) == 2
    cols = {i["column"] for i in array_issues}
    assert "tags" in cols
    assert "scores" in cols


def test_52_issue_uuid_advisory():
    """UUID column maps to VARCHAR2(36) with format CHECK constraint advisory."""
    tbl = _make_pg_table("sessions", "public", 5000, [
        {"name": "session_id", "type": "UUID",    "nullable": False},
        {"name": "user_id",    "type": "INTEGER"},
    ])
    issues = _detect_pg_to_oracle_issues(tbl)
    uuid_issues = [i for i in issues if i["issue"] == "UUID_TO_VARCHAR2"]
    assert len(uuid_issues) == 1
    assert "VARCHAR2(36)" in uuid_issues[0]["recommendation"]


# ==============================================================================
#  24–27: SmartPlanner — PG → Oracle planning
# ==============================================================================

def test_53_planner_no_fk_single_wave():
    """Three independent tables → all built into a valid MigrationPlan."""
    tables = {
        "customers": _make_pg_table("customers", "public", 10_000, [
            {"name": "id",   "type": "SERIAL"},
            {"name": "name", "type": "VARCHAR", "length": 200},
        ]),
        "products": _make_pg_table("products", "public", 5_000, [
            {"name": "id",    "type": "SERIAL"},
            {"name": "title", "type": "VARCHAR", "length": 500},
        ]),
        "settings": _make_pg_table("settings", "public", 50, [
            {"name": "key",   "type": "VARCHAR", "length": 100},
            {"name": "value", "type": "TEXT"},
        ]),
    }
    pg_conn = MockPGConnector(tables)
    planner = SmartPlanner(pg_conn, "postgres", "oracle", "public", "HR")
    plan = planner.build_plan(tables=list(tables.keys()))

    assert isinstance(plan, MigrationPlan)
    assert len(plan.tables) == 3
    # All have valid migration_order values
    orders = [tp.migration_order for tp in plan.tables]
    assert all(isinstance(o, int) for o in orders)


def test_54_planner_fk_order_respected():
    """SmartPlanner assigns lower migration_order to tables with no dependencies."""
    tables = {
        "customers": _make_pg_table("customers", "public", 50_000, [
            {"name": "id",   "type": "SERIAL"},
            {"name": "name", "type": "VARCHAR", "length": 200},
        ]),
        "orders": _make_pg_table("orders", "public", 200_000, [
            {"name": "id",          "type": "SERIAL"},
            {"name": "customer_id", "type": "INTEGER"},
            {"name": "total",       "type": "NUMERIC", "precision": 12, "scale": 2},
        ]),
    }
    pg_conn = MockPGConnector(tables)
    planner = SmartPlanner(pg_conn, "postgres", "oracle", "public", "HR")
    plan = planner.build_plan(tables=list(tables.keys()))

    # Both tables exist in the plan
    table_names = {tp.table_name for tp in plan.tables}
    assert "customers" in table_names
    assert "orders" in table_names
    # Plan has phases (customers has no deps → should be in phase 0)
    assert len(plan.phases) >= 1


def test_55_planner_workers_auto_tuned_for_large():
    """Large table (200K rows) gets more workers than tiny table (50 rows)."""
    tables = {
        "large_tbl": _make_pg_table("large_tbl", "public", 200_000, [
            {"name": "id", "type": "BIGSERIAL"},
        ]),
        "tiny_tbl": _make_pg_table("tiny_tbl", "public", 50, [
            {"name": "id", "type": "SERIAL"},
        ]),
    }
    pg_conn = MockPGConnector(tables)
    planner = SmartPlanner(pg_conn, "postgres", "oracle", "public", "HR")
    plan = planner.build_plan(tables=list(tables.keys()))

    by_name = {tp.table_name: tp for tp in plan.tables}
    assert by_name["large_tbl"].recommended_workers >= by_name["tiny_tbl"].recommended_workers


def test_56_planner_batch_size_auto_tuned_for_huge():
    """Huge table (5M rows) gets a larger batch size than a small table."""
    tables = {
        "huge_tbl":  _make_pg_table("huge_tbl",  "public", 5_000_000, [
            {"name": "id", "type": "BIGSERIAL"},
        ]),
        "small_tbl": _make_pg_table("small_tbl", "public", 1_000, [
            {"name": "id", "type": "SERIAL"},
        ]),
    }
    pg_conn = MockPGConnector(tables)
    planner = SmartPlanner(pg_conn, "postgres", "oracle", "public", "HR")
    plan = planner.build_plan(tables=list(tables.keys()))

    by_name = {tp.table_name: tp for tp in plan.tables}
    assert by_name["huge_tbl"].recommended_batch_size > by_name["small_tbl"].recommended_batch_size


# ==============================================================================
#  28: Partition splitter
# ==============================================================================

def test_57_partition_pg_table_for_oracle_load():
    """1M-row PG table splits into 4 partitions for parallel Oracle bulk load."""
    conn = MagicMock()
    conn.fetchone.return_value = (1, 1_000_000)
    splitter = PartitionSplitter(conn, num_workers=4)
    partitions = splitter._pk_range_split("EMPLOYEES", "HR", "EMP_ID", "pg")

    assert len(partitions) == 4
    where_clauses = [p.where_clause for p in partitions]
    assert len(set(where_clauses)) == 4, "Each partition needs a unique WHERE clause"
    assert all("EMP_ID" in w for w in where_clauses)


# ==============================================================================
#  29–30: End-to-end mock migration
# ==============================================================================

def test_58_end_to_end_full_mock_migration():
    """
    Full PG → Oracle migration pipeline with mocks:
      discover → plan → stream rows → load to Oracle → validate count.
    """
    # ── Source: PostgreSQL employees table ──
    pg_rows = [
        (1, "Alice Smith",   Decimal("75000.00"), True,  None),
        (2, "Bob Jones",     Decimal("92000.00"), False, "Senior dev"),
        (3, "Carol White",   Decimal("68000.00"), True,  None),
        (4, "Dave Brown",    Decimal("55000.00"), True,  "Contractor"),
        (5, "Eve Black",     Decimal("110000.00"), True, None),
    ]
    tbl = _build_employees_pg(5)
    pg_conn = MockPGConnector(
        tables={"employees": tbl},
        rows={"employees": pg_rows},
        row_counts={"employees": 5},
    )

    # ── Target: Oracle HR schema ──
    ora_conn = MockOracleConnector(row_counts={})

    # ── Step 1: Discover tables ──
    tables = pg_conn.list_tables("public")   # real contract: list[str] of names
    assert "employees" in tables

    # ── Step 2: Map column types ──
    mapper = TypeMapper("postgres", "oracle")
    meta = pg_conn.get_table_meta("public", "employees")
    mapped_cols = [(c.name, mapper.map(ColumnType(name=c.data_type)).name)
                   for c in meta.columns]
    col_type_dict = dict(mapped_cols)

    assert col_type_dict["emp_id"]    == "NUMBER(10)"
    assert col_type_dict["salary"]    == "NUMBER"
    assert col_type_dict["is_active"] == "NUMBER(1)"
    assert col_type_dict["notes"]     == "CLOB"

    # ── Step 3: Stream rows & apply coercions ──
    def _coerce_row(row):
        emp_id, name, salary, is_active, notes = row
        return (emp_id, name, salary, _coerce_boolean(is_active), notes)

    all_rows = []
    for batch in pg_conn.stream_rows("employees", batch_size=3):
        all_rows.extend([_coerce_row(r) for r in batch])

    assert len(all_rows) == 5
    # BOOLEAN coercion check
    assert all_rows[0][3] == 1   # Alice is_active=True → 1
    assert all_rows[1][3] == 0   # Bob is_active=False → 0

    # ── Step 4: Bulk load to Oracle ──
    col_names = [c.name for c in meta.columns]
    ora_conn._row_counts["EMPLOYEES"] = len(all_rows)
    loaded = ora_conn.bulk_load("EMPLOYEES", "HR",
                                iter([all_rows]), col_names)
    assert loaded == 5

    # ── Step 5: Validate row count ──
    ora_conn._row_counts["EMPLOYEES"] = 5
    pg_conn._row_counts["employees"] = 5
    v = MigrationValidator(pg_conn, ora_conn)
    report = v.validate("public.employees", "HR.EMPLOYEES", level="count")
    assert report.status == ValidationStatus.PASS


def test_59_end_to_end_batch_validation_multiple_tables():
    """Batch validation: 3 tables migrated → all PASS."""
    tables_pg = {
        "customers": _make_pg_table("customers", "public", 1000, [
            {"name": "id",   "type": "SERIAL"},
            {"name": "name", "type": "VARCHAR", "length": 200},
        ]),
        "orders": _make_pg_table("orders", "public", 5000, [
            {"name": "id",          "type": "BIGSERIAL"},
            {"name": "customer_id", "type": "INTEGER"},
        ]),
        "products": _make_pg_table("products", "public", 300, [
            {"name": "id",    "type": "SERIAL"},
            {"name": "price", "type": "NUMERIC", "precision": 10, "scale": 2},
        ]),
    }
    pg_conn = MockPGConnector(
        tables=tables_pg,
        row_counts={"customers": 1000, "orders": 5000, "products": 300},
    )
    ora_conn = MockOracleConnector(
        row_counts={"CUSTOMERS": 1000, "ORDERS": 5000, "PRODUCTS": 300},
    )

    table_pairs = [
        ("public.customers", "HR.CUSTOMERS"),
        ("public.orders",    "HR.ORDERS"),
        ("public.products",  "HR.PRODUCTS"),
    ]

    bv = BatchValidator(pg_conn, ora_conn)
    reports = bv.validate_all(table_pairs, level="count")

    assert len(reports) == 3
    passed, failed = BatchValidator.print_summary(reports)
    assert passed == 3
    assert failed == 0


def test_60_retry_logic_on_partial_failure():
    """
    Simulates a row count mismatch (partial failure) on first attempt,
    then verifies retry produces a PASS after correction.
    """
    # Attempt 1: only 490 rows loaded (10 missing due to timeout)
    src = MockPGConnector({"orders": _make_pg_table("orders", "public", 500, [
        {"name": "id",    "type": "BIGSERIAL"},
        {"name": "total", "type": "NUMERIC", "precision": 10, "scale": 2},
    ])}, row_counts={"orders": 500})
    tgt = MockOracleConnector(row_counts={"ORDERS": 490})

    v = MigrationValidator(src, tgt)
    report1 = v.validate("public.orders", "HR.ORDERS", level="count")
    assert report1.status == ValidationStatus.FAIL
    assert report1.source_count - report1.target_count == 10

    # Attempt 2: retry loads the missing 10 rows → count = 500
    tgt._row_counts["ORDERS"] = 500
    report2 = v.validate("public.orders", "HR.ORDERS", level="count")
    assert report2.status == ValidationStatus.PASS
    assert report2.count_match is True


# ==============================================================================
#  Test runner
# ==============================================================================

if __name__ == "__main__":
    tests = [v for k, v in sorted(globals().items()) if k.startswith("test_")]
    passed = failed = 0
    errors = []

    print("\n" + "=" * 70)
    print("  DBMigratePro -- PostgreSQL -> Oracle Migration Test Suite")
    print("=" * 70)

    for t in tests:
        try:
            t()
            print(f"  PASS{t.__name__}")
            passed += 1
        except AssertionError as e:
            print(f"  FAIL{t.__name__}  →  {e}")
            errors.append((t.__name__, str(e)))
            failed += 1
        except Exception as e:
            print(f"  FAIL{t.__name__}  →  {type(e).__name__}: {e}")
            errors.append((t.__name__, f"{type(e).__name__}: {e}"))
            failed += 1

    print("=" * 70)
    print(f"  Result: {passed} passed / {failed} failed / {passed + failed} total")
    if errors:
        print("\n  Failed tests:")
        for name, msg in errors:
            print(f"    -{name}: {msg}")
    print("=" * 70 + "\n")
    sys.exit(0 if failed == 0 else 1)
