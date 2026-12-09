"""Composite unique keys with NULLs: Oracle's rule on PostgreSQL.

Oracle rejects a second (1, NULL) under UNIQUE (a, b); PostgreSQL's default
treats NULLs as distinct and accepts it. Rows whose key is entirely NULL are
allowed by both. The migrator keeps the plain constraint (foreign keys can
reference it) and adds a partial NULLS NOT DISTINCT unique index on PG 15+.
Verified live on PostgreSQL 17: (1,NULL)x2 rejected, (NULL,NULL)x2 accepted.
"""
from connectors.base import ColumnMeta, FullTableMeta, UniqueConstraintMeta
from schema.metadata_migrator import MetadataMigrator


def _meta(nullable_b=True, cols=("A", "B")):
    return FullTableMeta(
        schema="APP", name="T", row_count=0, size_bytes=0,
        columns=[ColumnMeta("A", "NUMBER", nullable=True),
                 ColumnMeta("B", "NUMBER", nullable=nullable_b)],
        unique_constraints=[UniqueConstraintMeta("UK_AB", list(cols))],
    )


def _mig(pg_major):
    m = MetadataMigrator(None, None, "oracle", "postgres")
    m._pg_major_cache = pg_major
    return m


def test_partly_null_composite_key_gets_nulls_not_distinct_index():
    sql = _mig(17).collect_all_sql(_meta(), "app", "t")
    uq = sql["unique_constraints"]
    assert any('UNIQUE ("a", "b")' in s for s in uq)
    idx = [s for s in uq if "CREATE UNIQUE INDEX" in s]
    assert len(idx) == 1
    assert "NULLS NOT DISTINCT" in idx[0]
    assert 'WHERE ("a" IS NOT NULL OR "b" IS NOT NULL)' in idx[0]


def test_single_column_key_is_unchanged():
    sql = _mig(17).collect_all_sql(_meta(cols=("A",)), "app", "t")
    assert not any("CREATE UNIQUE INDEX" in s for s in sql["unique_constraints"])


def test_old_postgres_gets_a_note_not_an_index():
    sql = _mig(14).collect_all_sql(_meta(), "app", "t")
    assert not any("CREATE UNIQUE INDEX" in s for s in sql["unique_constraints"])
    assert any("NULLS NOT DISTINCT needs 15+" in n for n in sql["notes"])
