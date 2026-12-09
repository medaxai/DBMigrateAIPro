"""Assessment report: the type-mapping Notes column only says "Automatic"
when nothing is lost, and PostgreSQL xml survives a PG→PG migration."""

from __future__ import annotations

from core.type_mapper import ColumnType, TypeMapper
from schema.assessor import type_mapping_note


def test_pg_to_pg_keeps_xml():
    assert TypeMapper("postgres", "postgres").map(ColumnType(name="xml")).name == "XML"


def test_text_fallback_for_a_non_text_type_is_flagged():
    assert type_mapping_note("xml", "TEXT") != "Automatic"
    assert type_mapping_note("SDO_GEOMETRY", "TEXT") != "Automatic"
    assert type_mapping_note("NUMBER", "TEXT") != "Automatic"


def test_text_to_text_is_automatic():
    for src in ("text", "character varying", "CLOB", "NCLOB", "LONG", "citext"):
        assert type_mapping_note(src, "TEXT") == "Automatic", src


def test_known_hard_types_still_need_review():
    assert type_mapping_note("XMLTYPE", "XML", {"XMLTYPE"}) == "Review required"


def test_preserved_types_are_automatic():
    assert type_mapping_note("timestamp without time zone", "TIMESTAMP") == "Automatic"
    assert type_mapping_note("xml", "XML") == "Automatic"
