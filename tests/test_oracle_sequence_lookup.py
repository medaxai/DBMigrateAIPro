"""
Oracle sequences were never migrated at all.

get_full_table_meta looked for a table's sequences with an EXISTS subquery
doing UPPER(c.DATA_DEFAULT) LIKE '%' || s.SEQUENCE_NAME || '%'. But
ALL_TAB_COLUMNS.DATA_DEFAULT is a LONG, and Oracle refuses UPPER/LIKE on
one:

    ORA-00932: inconsistent datatypes: expected CHAR got LONG

The query therefore failed for every table on every Oracle source, and a
bare `except Exception: seq_rows = []` reported that as "this table has no
sequences". Found after a fully verified 5,449,273-row load into PostgreSQL
left a schema with no sequences whatsoever.

The driver hands back the same LONG as a string without complaining, so the
comparison belongs on the client side — which is also where it can be
tested.
"""

from __future__ import annotations

from connectors.oracle import OracleConnector


_belongs = OracleConnector._sequence_belongs_to_table


class TestASequenceNamedInAColumnDefaultIsFound:
    def test_a_plain_reference_matches(self):
        assert _belongs("SEQ_EMP_ID", '"ERAS"."SEQ_EMP_ID".NEXTVAL')

    def test_matching_ignores_case(self):
        assert _belongs("seq_emp_id", '"ERAS"."SEQ_EMP_ID".NEXTVAL')

    def test_an_unreferenced_sequence_does_not_match(self):
        """A sequence the application drives itself cannot be attributed to
        any one table, so a per-table migration will not carry it."""
        assert not _belongs("SEQ_EMP_ID", '"ERAS"."SEQ_ORDER_ID".NEXTVAL')

    def test_no_defaults_at_all_matches_nothing(self):
        assert not _belongs("SEQ_EMP_ID", "")


class TestIdentityBackingSequencesAreExcluded:
    """Oracle calls them ISEQ$$_<objnum> and they do appear in the column
    default. GENERATED ... AS IDENTITY creates its own in the target, so
    copying these over would collide or duplicate."""

    def test_an_iseq_is_skipped_even_though_the_default_names_it(self):
        blob = '"ERAS"."ISEQ$$_73056".NEXTVAL'
        assert not _belongs("ISEQ$$_73056", blob)

    def test_a_user_sequence_is_still_found_alongside_one(self):
        blob = '"ERAS"."ISEQ$$_73056".NEXTVAL "ERAS"."SEQ_EMP_ID".NEXTVAL'
        assert not _belongs("ISEQ$$_73056", blob)
        assert _belongs("SEQ_EMP_ID", blob)


class TestNoCrashOnOddInput:
    def test_an_empty_name_is_not_a_match(self):
        assert not _belongs("", "anything")

    def test_none_is_tolerated(self):
        assert not _belongs(None, None)
