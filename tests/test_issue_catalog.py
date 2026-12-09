"""Every catalogued conversion keeps converting (no database needed).

scripts/catalog_check.py also compiles each entry on PostgreSQL; this test
re-checks the text expectations on every commit so a converter change cannot
silently break a documented conversion."""
import pytest

from schema.conversion_catalog import CATALOG, DOC_STATUS, FIXTURE_TYPES, SOURCES, is_doc_only
from schema.type_converter import build_catalog
from scripts.catalog_check import convert_entry

_CAT = build_catalog(FIXTURE_TYPES)
_CHECKED = [e for e in CATALOG if not is_doc_only(e) and (e["expect"] or e["reject"])]


def test_catalog_is_well_formed():
    ids = [e["id"] for e in CATALOG]
    assert len(ids) == len(set(ids)), "duplicate catalog ids"
    for e in CATALOG:
        assert e["sources"] and set(e["sources"]) <= set(SOURCES), e["id"]
        assert e["title"] and e["postgres"], e["id"]
    assert set(DOC_STATUS) <= set(ids)
    assert len(CATALOG) >= 140


@pytest.mark.parametrize("entry", _CHECKED, ids=[e["id"] for e in _CHECKED])
def test_catalog_entry_converts(entry):
    stmts, _, problem = convert_entry(entry, _CAT)
    text = "\n".join(stmts)
    assert not problem, problem
    for want in entry["expect"]:
        assert want in text, f"{entry['id']}: expected {want!r}\n{text}"
    for bad in entry["reject"]:
        assert bad not in text, f"{entry['id']}: still contains {bad!r}\n{text}"
