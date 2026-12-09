"""Defects found by the 2026-10-15 demo dry run on the real ERAS schema."""

from __future__ import annotations

import datetime as dt
from collections import namedtuple

from core.flash_pipe import _fmt_value, fmt_temporal
from core.type_mapper import ColumnType, TypeMapper


def test_oracle_bracketed_temporal_types_keep_their_meaning():
    m = TypeMapper("oracle", "postgres")
    assert m.map(ColumnType(name="TIMESTAMP(6) WITH TIME ZONE")).name == "TIMESTAMPTZ"
    assert m.map(ColumnType(name="TIMESTAMP(6) WITH LOCAL TIME ZONE")).name == "TIMESTAMPTZ"
    assert m.map(ColumnType(name="INTERVAL DAY(2) TO SECOND(6)")).name == "INTERVAL"
    assert m.map(ColumnType(name="INTERVAL YEAR(3) TO MONTH")).name == "INTERVAL"
    assert m.map(ColumnType(name="TIMESTAMP(6)")).name == "TIMESTAMP"


def test_intervals_are_written_as_postgres_intervals():
    IntervalYM = namedtuple("IntervalYM", "years months")
    assert fmt_temporal(IntervalYM(5, 6)) == "5 years 6 mons"
    assert fmt_temporal(IntervalYM(-1, -6)) == "-1 years -6 mons"
    assert fmt_temporal(dt.timedelta(days=8, seconds=30600)) == "8 days 30600.000000 seconds"
    assert fmt_temporal(dt.timedelta(hours=-1)) == "-1 days 82800.000000 seconds"   # = -1h


def test_tz_aware_datetimes_keep_their_offset():
    ist = dt.timezone(dt.timedelta(hours=5, minutes=30))
    assert _fmt_value(dt.datetime(2025, 4, 8, 14, 30, tzinfo=ist)) == "2025-04-08 14:30:00.000000+05:30"
    assert _fmt_value(dt.datetime(2025, 4, 8, 14, 30)) == "2025-04-08 14:30:00.000000"


def test_oracle_stream_offers_tz_as_text():
    import inspect
    from connectors.oracle import OracleConnector
    assert "tz_as_text" in inspect.signature(OracleConnector.stream_rows).parameters


def test_column_comments_use_target_case():
    from types import SimpleNamespace as NS
    from schema.metadata_migrator import MetadataMigrator
    mm = MetadataMigrator.__new__(MetadataMigrator)
    mm.src_db, mm.tgt_db = "oracle", "postgres"
    meta = NS(table_comment="", column_comments={"EMP_ID": "employee id"},
              primary_key=None, unique_constraints=[], check_constraints=[], indexes=[],
              foreign_keys=[], triggers=[], sequences=[], columns=[], column_defaults={})
    out = mm.collect_all_sql(meta, "s", "employee_master")
    assert out["comments"] == ['COMMENT ON COLUMN "s"."employee_master"."emp_id" IS \'employee id\';']
