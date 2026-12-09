"""
Temporal values through CDC.

Both bugs here were found by running CDC against a live Oracle 19c source and
comparing the rows, not by reading the code — and neither raised an error that
pointed at the cause.

1. An Oracle DATE arrived on the target as midnight. LogMiner renders DATE
   using the mining session's NLS_DATE_FORMAT, whose default 'DD-MON-RR' has
   no time component, so 15:45:02 was destroyed in the redo rendering before
   any of our parsing ran. Row counts matched, other columns matched, and
   every timestamp was silently wrong.

2. A TIMESTAMP column arrived as a bare Oracle-formatted string and
   PostgreSQL rejected the whole row with "invalid input syntax for type
   timestamp". The change was dropped and the checkpoint stopped advancing.
"""

from __future__ import annotations

import datetime

import pytest

from cdc.logminer import LogMinerReader, parse_oracle_datetime


class TestOracleDatetimeParsing:
    @pytest.mark.parametrize(
        "literal,expected",
        [
            ("10-OCT-26 03.36.36.690000 PM",
             datetime.datetime(2026, 10, 10, 15, 36, 36, 690000)),
            ("10-OCT-2026 11.05.00.000000 AM",
             datetime.datetime(2026, 10, 10, 11, 5)),
            ("10-OCT-26", datetime.datetime(2026, 10, 10)),
            ("2026-10-10 15:36:36", datetime.datetime(2026, 10, 10, 15, 36, 36)),
            ("2026-10-10", datetime.datetime(2026, 10, 10)),
        ],
    )
    def test_oracle_renderings_parse(self, literal, expected):
        assert parse_oracle_datetime(literal) == expected

    def test_quoted_literal_is_accepted(self):
        assert parse_oracle_datetime("'10-OCT-26'") == datetime.datetime(2026, 10, 10)

    @pytest.mark.parametrize("literal", ["", None, "not a date", "N/A"])
    def test_unrecognised_returns_none_rather_than_raising(self, literal):
        """None lets the caller pass the text through; a value the target
        happens to accept beats losing the row."""
        assert parse_oracle_datetime(literal) is None

    def test_month_name_parsing_does_not_depend_on_locale(self):
        """strptime's %b follows the host locale; Oracle's month names do not."""
        for month, num in (("JAN", 1), ("MAR", 3), ("DEC", 12)):
            assert parse_oracle_datetime(f"05-{month}-26") == \
                datetime.datetime(2026, num, 5)


class TestIsoFastPath:
    """The ISO fast path must answer exactly as the ordered strptime loop."""

    @staticmethod
    def _slow(text):
        from cdc.logminer import _ORACLE_DT_FORMATS
        for fmt in _ORACLE_DT_FORMATS:
            try:
                return datetime.datetime.strptime(text, fmt)
            except ValueError:
                continue
        return None

    @pytest.mark.parametrize("literal", [
        "2026-10-21", "2026-10-21 10:15:30", "2026-10-21 23:59:59.5",
        "2026-10-21 00:00:00.000001", "2026-10-21 10:15:30.123456",
        "1999-01-01 00:00:00", "2024-02-29 12:00:00", "2026-13-01", "2026-02-30 10:00:00",
    ])
    def test_same_answer_as_strptime(self, literal):
        assert parse_oracle_datetime(literal) == self._slow(literal)

    def test_pinned_renderings_take_the_fast_path(self, monkeypatch):
        import cdc.logminer as lm
        # with no strptime formats left, only the fast path can answer
        monkeypatch.setattr(lm, "_ORACLE_DT_FORMATS", ())
        assert parse_oracle_datetime("2026-10-21 10:15:30.25") == \
            datetime.datetime(2026, 10, 21, 10, 15, 30, 250000)


class TestNlsFormatsArePinned:
    """The root cause of the truncated DATE, and the only place it is fixable."""

    def test_date_format_carries_a_time_component(self):
        stmts = " ".join(LogMinerReader._NLS_SESSION_FORMATS).upper()
        assert "NLS_DATE_FORMAT" in stmts
        assert "HH24:MI:SS" in stmts, (
            "without a time component in NLS_DATE_FORMAT, LogMiner renders "
            "every Oracle DATE as midnight"
        )

    def test_timestamp_formats_are_pinned_too(self):
        stmts = " ".join(LogMinerReader._NLS_SESSION_FORMATS).upper()
        assert "NLS_TIMESTAMP_FORMAT" in stmts
        assert "NLS_TIMESTAMP_TZ_FORMAT" in stmts

    def test_formats_are_applied_to_the_session(self):
        executed = []

        class _Cur:
            def execute(self, sql):
                executed.append(sql)

        class _Conn:
            def cursor(self):
                return _Cur()

        LogMinerReader._set_nls_formats(_Conn())
        assert len(executed) == len(LogMinerReader._NLS_SESSION_FORMATS)

    def test_a_failed_alter_does_not_stop_the_stream(self):
        """Losing precision is bad; refusing to start is worse."""
        class _Cur:
            def execute(self, sql):
                raise RuntimeError("ORA-01031: insufficient privileges")

        class _Conn:
            def cursor(self):
                return _Cur()

        LogMinerReader._set_nls_formats(_Conn())      # must not raise


class TestApplierCoercesTemporalText:
    """LogMiner emits a TIMESTAMP column as a bare quoted literal, so the
    reader cannot distinguish it from any other VARCHAR. Only the target
    column's type settles it."""

    def _applier(self, types):
        from cdc.chain import PostgresApplier

        a = PostgresApplier.__new__(PostgresApplier)
        a._col_cache = {"t": {"WHEN": "when_col"}}
        a._type_cache = {"t": types}
        return a

    def test_text_for_a_timestamp_column_becomes_a_datetime(self):
        a = self._applier({"WHEN": "timestamp without time zone"})
        out = a._coerce_temporal("t", "WHEN", "10-OCT-26 03.36.36.690000 PM")
        assert out == datetime.datetime(2026, 10, 10, 15, 36, 36, 690000)

    def test_text_for_a_date_column_becomes_a_datetime(self):
        a = self._applier({"WHEN": "date"})
        assert a._coerce_temporal("t", "WHEN", "10-OCT-26") == \
            datetime.datetime(2026, 10, 10)

    def test_text_for_a_varchar_column_is_left_alone(self):
        """A genuine string that looks like a date must not be converted."""
        a = self._applier({"WHEN": "character varying(40)"})
        assert a._coerce_temporal("t", "WHEN", "10-OCT-26") == "10-OCT-26"

    def test_unparseable_text_passes_through_rather_than_dropping_the_row(self):
        a = self._applier({"WHEN": "timestamp without time zone"})
        assert a._coerce_temporal("t", "WHEN", "whenever") == "whenever"

    def test_non_string_values_are_untouched(self):
        a = self._applier({"WHEN": "timestamp without time zone"})
        now = datetime.datetime(2026, 1, 1)
        assert a._coerce_temporal("t", "WHEN", now) is now
        assert a._coerce_temporal("t", "WHEN", None) is None

    def test_unknown_column_type_is_left_alone(self):
        a = self._applier({})
        assert a._coerce_temporal("t", "WHEN", "10-OCT-26") == "10-OCT-26"
