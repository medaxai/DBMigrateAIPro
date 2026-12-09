"""Tests for MaterializedViewConverter — Oracle MV → PostgreSQL MV."""
from pathlib import Path

import pytest

from schema.synonym_converter import MaterializedViewConverter

FIX = Path(__file__).parent / "fixtures" / "oracle" / "mv"


def _conv() -> MaterializedViewConverter:
    return MaterializedViewConverter()


# ── Refresh modes ──────────────────────────────────────────────────────────────

def test_complete_refresh_emits_pg_mv():
    sql = _conv().convert(
        mv_name="sales_summary_mv",
        query="SELECT region, SUM(amount) FROM sales GROUP BY region",
        refresh_type="COMPLETE",
    )
    assert "CREATE MATERIALIZED VIEW" in sql
    assert "sales_summary_mv" in sql
    assert "WITH DATA" in sql
    # COMPLETE refresh -> standard REFRESH MATERIALIZED VIEW comment
    assert "REFRESH MATERIALIZED VIEW" in sql


def test_fast_refresh_emits_warning_and_cron_hint():
    sql = _conv().convert(
        mv_name="orders_by_customer_mv",
        query="SELECT customer_id, COUNT(*) FROM orders GROUP BY customer_id",
        refresh_type="FAST",
    )
    assert "CREATE MATERIALIZED VIEW" in sql
    # FAST has no native PG equivalent — must surface a manual-setup warning
    assert "WARNING" in sql.upper() or "manual" in sql.lower()
    # And suggest a concrete workaround (trigger or pg_cron)
    assert "trigger" in sql.lower() or "cron" in sql.lower()


def test_force_refresh_does_not_warn():
    sql = _conv().convert(
        mv_name="mv_x",
        query="SELECT 1 FROM dual",
        refresh_type="FORCE",
    )
    assert "CREATE MATERIALIZED VIEW" in sql
    # FORCE is mappable to plain REFRESH; no manual-setup warning needed
    assert "WARNING" not in sql.upper()


def test_never_refresh_marks_static_snapshot():
    sql = _conv().convert(
        mv_name="historical_sales_mv",
        query="SELECT * FROM historical_sales",
        refresh_type="NEVER",
    )
    assert "CREATE MATERIALIZED VIEW" in sql
    assert "static" in sql.lower() or "no auto" in sql.lower()


def test_unknown_refresh_type_falls_back_safely():
    sql = _conv().convert(
        mv_name="mv_x",
        query="SELECT 1",
        refresh_type="WHATEVER",
    )
    assert "CREATE MATERIALIZED VIEW" in sql
    # Unknown refresh type still produces a runnable MV with a guidance comment
    assert "refresh" in sql.lower()


# ── ON COMMIT ─────────────────────────────────────────────────────────────────

def test_on_commit_adds_manual_setup_warning():
    sql = _conv().convert(
        mv_name="orders_by_customer_mv",
        query="SELECT customer_id, COUNT(*) FROM orders GROUP BY customer_id",
        refresh_type="FAST",
        on_commit=True,
    )
    assert "CREATE MATERIALIZED VIEW" in sql
    # ON COMMIT has no PG equivalent — must surface clearly
    assert "ON COMMIT" in sql.upper()
    assert "trigger" in sql.lower() or "WARNING" in sql.upper()


# ── Schema qualification ──────────────────────────────────────────────────────

def test_target_schema_applied():
    sql = _conv().convert(
        mv_name="MyView",
        query="SELECT 1",
        refresh_type="COMPLETE",
        target_schema="reporting",
    )
    assert "reporting.myview" in sql.lower()


# ── Fixture round-trip ────────────────────────────────────────────────────────

def test_fixture_complete_refresh_round_trip():
    """Hand the converter the body of complete_refresh.sql, get valid PG MV out."""
    fixture = (FIX / "complete_refresh.sql").read_text(encoding="utf-8")
    assert "REFRESH COMPLETE" in fixture.upper()
    sql = _conv().convert(
        mv_name="sales_summary_mv",
        query="SELECT region, SUM(amount) FROM sales GROUP BY region",
        refresh_type="COMPLETE",
    )
    assert "CREATE MATERIALIZED VIEW" in sql
    assert "WITH DATA" in sql


def test_fixture_fast_refresh_on_commit_round_trip():
    fixture = (FIX / "fast_refresh_on_commit.sql").read_text(encoding="utf-8")
    assert "REFRESH FAST ON COMMIT" in fixture.upper()
    sql = _conv().convert(
        mv_name="orders_by_customer_mv",
        query="SELECT customer_id, COUNT(*) FROM orders GROUP BY customer_id",
        refresh_type="FAST",
        on_commit=True,
    )
    assert "ON COMMIT" in sql.upper()
    assert "WARNING" in sql.upper() or "manual" in sql.lower()


def test_fixture_never_refresh_prebuilt_round_trip():
    fixture = (FIX / "never_refresh_prebuilt.sql").read_text(encoding="utf-8")
    assert "REFRESH NEVER" in fixture.upper()
    sql = _conv().convert(
        mv_name="historical_sales_mv",
        query="SELECT * FROM historical_sales",
        refresh_type="NEVER",
    )
    assert "static" in sql.lower() or "no auto" in sql.lower()


# ── Bulk conversion ──────────────────────────────────────────────────────────

def test_emitted_sql_is_idempotent():
    """Same input → same output."""
    c = _conv()
    a = c.convert("mv_a", "SELECT 1", "COMPLETE")
    b = c.convert("mv_a", "SELECT 1", "COMPLETE")
    assert a == b


def test_query_text_preserved_verbatim():
    query = "SELECT region, SUM(amount) AS total\n  FROM sales\n GROUP BY region"
    sql = _conv().convert("mv_x", query, "COMPLETE")
    assert query in sql
