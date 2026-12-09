"""
Phase-1 destination coverage (mission docs/MISSION.md):
    Oracle → PostgreSQL / EDB / AWS Aurora PostgreSQL / Azure PostgreSQL / AlloyDB

Every one of those targets must resolve through the connector registry to the
PostgreSQL connector (they're all PG wire-compatible), and the Oracle source must
resolve to the Oracle connector. These are pure-registry checks — no DB needed.
"""
import pytest

from connectors import CONNECTOR_REGISTRY, OracleConnector, PostgresConnector, get_connector

# Canonical key + the shorthands a user/UI might pass → expected connector class.
PHASE1_TARGETS = {
    "postgres":       PostgresConnector,
    "postgresql":     PostgresConnector,
    "edb":            PostgresConnector,
    "enterprisedb":   PostgresConnector,
    "epas":           PostgresConnector,
    "aws_aurora_pg":  PostgresConnector,
    "aurora_pg":      PostgresConnector,
    "azure_pg":       PostgresConnector,
    "gcp_alloydb":    PostgresConnector,
    "alloydb":        PostgresConnector,
}


@pytest.mark.parametrize("db_type,expected", sorted(PHASE1_TARGETS.items()))
def test_phase1_target_resolves_to_postgres(db_type, expected):
    assert get_connector(db_type) is expected


@pytest.mark.parametrize("db_type", sorted(PHASE1_TARGETS))
def test_phase1_target_is_case_insensitive(db_type):
    assert get_connector(db_type.upper()) is PostgresConnector


def test_oracle_source_resolves():
    assert get_connector("oracle") is OracleConnector
    assert get_connector("ORACLE") is OracleConnector


def test_edb_and_alloydb_are_registered_first_class():
    # Not just aliases — present as canonical registry keys.
    assert CONNECTOR_REGISTRY.get("edb") is PostgresConnector
    assert CONNECTOR_REGISTRY.get("gcp_alloydb") is PostgresConnector


def test_unknown_target_raises():
    with pytest.raises(ValueError):
        get_connector("db2_zos")


# ── db_family normalization ──────────────────────────────────────────────────
from connectors import db_family  # noqa: E402


@pytest.mark.parametrize("db_type,family", [
    ("postgres", "postgres"), ("postgresql", "postgres"), ("edb", "postgres"),
    ("aws_aurora_pg", "postgres"), ("aurora_pg", "postgres"), ("azure_pg", "postgres"),
    ("gcp_alloydb", "postgres"), ("alloydb", "postgres"), ("gcp_cloudsql_pg", "postgres"),
    ("oracle", "oracle"), ("oci_oracle", "oracle"), ("aws_rds_oracle", "oracle"),
    ("aws_rds_mysql", "mysql"), ("azure_sql", "mssql"),
    ("snowflake", "snowflake"), ("mongodb", "mongodb"),
])
def test_db_family(db_type, family):
    assert db_family(db_type) == family


# ── type mapper treats PG-family targets like postgres (no TEXT fallback) ─────
from core.type_mapper import TypeMapper  # noqa: E402


@pytest.mark.parametrize("target", ["edb", "aws_aurora_pg", "azure_pg", "gcp_alloydb", "alloydb"])
def test_type_mapper_pg_family_uses_postgres_map(target):
    tm = TypeMapper("oracle", target)
    baseline = TypeMapper("oracle", "postgres")
    assert tm.target_db == "postgres"          # normalized
    assert tm._map and tm._map == baseline._map  # real Oracle→PG map, not empty/TEXT

