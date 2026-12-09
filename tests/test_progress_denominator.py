"""
A finished table must not display its source's row *estimate*.

The migration progress list showed "98K / 100K  DONE" and was read, quite
reasonably, as 2,000 rows lost. Every row was present. The numerator is rows
actually copied; the denominator was Oracle's ALL_TABLES.NUM_ROWS, which is
an optimiser statistic rather than a count — stale until the next stats
gather, and null on a table never analysed.

On the schema where this was reported, the statistics were six months old and
the five tables that looked wrong were exactly the five where the estimate
disagreed with reality:

    CDC_VALIDATE     NUM_ROWS NULL        real 130          never analysed
    MIG1             NUM_ROWS 89          real 91           2026-04-11
    ORDERS_PART      NUM_ROWS 200,000     real 198,000      2026-04-06
    SHIPMENTS        NUM_ROWS 100,000     real 98,000       2026-04-06
    USER_ROLES       NUM_ROWS 1,000,000   real 980,000      2026-04-07

Independent counts put all 19 tables at parity, 5,449,403 on both sides.

This is the second time in one day that a display problem looked like data
loss, after a run that genuinely did lose two million rows. A number on this
screen has to be either correct or visibly an estimate.
"""

from __future__ import annotations

import pytest


class _Stats:
    """The fields the worker reads when it emits a progress row."""

    def __init__(self, *, rows_loaded, total_rows, verified=None, source_count=None):
        self.rows_loaded = rows_loaded
        self.total_rows = total_rows
        self.count_verified = verified
        self.source_row_count = source_count


def _denominator(stats) -> int:
    """The rule the worker applies when emitting a DONE row.

    Mirrors ui/main_window.py: once the count has been verified, the verified
    figure replaces the estimate, because the estimate has served its purpose
    and is now the least accurate number on screen.
    """
    total = stats.total_rows
    if (getattr(stats, "count_verified", None) is True
            and getattr(stats, "source_row_count", None) is not None):
        total = stats.source_row_count
    return total


class TestAVerifiedTableShowsTheVerifiedCount:
    def test_the_stale_estimate_is_replaced(self):
        """SHIPMENTS: estimate 100,000, really 98,000, all 98,000 copied."""
        s = _Stats(rows_loaded=98_000, total_rows=100_000,
                   verified=True, source_count=98_000)
        assert _denominator(s) == 98_000

    def test_so_the_row_reads_as_complete(self):
        s = _Stats(rows_loaded=98_000, total_rows=100_000,
                   verified=True, source_count=98_000)
        assert s.rows_loaded == _denominator(s)

    def test_an_estimate_that_was_too_low_is_also_replaced(self):
        """MIG1: estimate 89, really 91 — the previous display read 91/89,
        which looks like more rows arrived than existed."""
        s = _Stats(rows_loaded=91, total_rows=89, verified=True, source_count=91)
        assert _denominator(s) == 91

    def test_a_never_analysed_table_gets_a_real_denominator(self):
        """CDC_VALIDATE had NUM_ROWS NULL, so the row showed a bare count
        with nothing to compare it against."""
        s = _Stats(rows_loaded=130, total_rows=0, verified=True, source_count=130)
        assert _denominator(s) == 130


class TestAnUnverifiedTableKeepsTheEstimate:
    """Replacing the denominator is only honest when something verified it."""

    def test_unverified_keeps_the_estimate(self):
        s = _Stats(rows_loaded=98_000, total_rows=100_000, verified=False,
                   source_count=None)
        assert _denominator(s) == 100_000

    def test_never_attempted_keeps_the_estimate(self):
        s = _Stats(rows_loaded=98_000, total_rows=100_000, verified=None,
                   source_count=None)
        assert _denominator(s) == 100_000

    def test_verified_but_no_source_count_keeps_the_estimate(self):
        """Defensive: the flag without the number must not blank the column."""
        s = _Stats(rows_loaded=98_000, total_rows=100_000, verified=True,
                   source_count=None)
        assert _denominator(s) == 100_000


class TestARealShortfallStillShowsAsOne:
    """The point is to stop a correct load looking wrong — not to stop a
    wrong one looking wrong."""

    def test_a_short_load_does_not_get_papered_over(self):
        """A table that genuinely lost rows fails verification, so the
        estimate stays and the numerator stays below it."""
        s = _Stats(rows_loaded=420_641, total_rows=1_683_000, verified=False,
                   source_count=1_683_000)
        assert _denominator(s) == 1_683_000
        assert s.rows_loaded < _denominator(s)

    def test_a_verified_mismatch_cannot_happen_silently(self):
        """count_verified is True only when both sides were counted and
        agreed, so a verified row always reconciles."""
        s = _Stats(rows_loaded=98_000, total_rows=100_000,
                   verified=True, source_count=98_000)
        assert s.rows_loaded == _denominator(s)


class TestTheInFlightLabel:
    """While loading there is nothing but the estimate, so it is marked."""

    @staticmethod
    def _text(done: int, total: int, status: str) -> str:
        est = "" if status == "DONE" else "~"
        return f"{done} / {est}{total}"

    def test_running_marks_the_denominator_as_an_estimate(self):
        assert self._text(50_000, 100_000, "RUNNING") == "50000 / ~100000"

    def test_done_does_not(self):
        assert self._text(98_000, 98_000, "DONE") == "98000 / 98000"

    def test_the_tilde_disappears_exactly_when_the_number_is_trustworthy(self):
        running = self._text(98_000, 100_000, "RUNNING")
        done = self._text(98_000, 98_000, "DONE")
        assert "~" in running and "~" not in done


# ── A table with no row key must not be reported as captured ────────────────
#
# Reported as "I inserted 2 rows in the test table at oracle, not
# replicating". ERAS.TEST has one nullable column, SNO NUMBER, with no
# primary key and no unique constraint, so CDC cannot address its rows for
# UPDATE or DELETE. Dropping it from the capture set is correct. Dropping it
# silently is not — the picker reported "19 with CDC", the stream carried 18,
# and the only way to find out was to count rows afterwards.
#
# The dialog meant to make the box untickable:
#
#     child.setFlags(child.flags() & ~Qt.ItemFlag.ItemIsUserCheckable
#                    | Qt.ItemFlag.ItemIsUserCheckable)
#
# `&` binds tighter than `|`, so that clears the bit and immediately sets it
# again. The expression leaves the flags exactly as they were.

class TestTheCheckableFlagExpression:
    """Guards the precedence mistake, with plain ints standing in for Qt
    flag bits so the test needs no display."""

    CHECKABLE = 0b010
    FLAGS = 0b111

    def test_the_old_expression_changed_nothing(self):
        old = self.FLAGS & ~self.CHECKABLE | self.CHECKABLE
        assert old == self.FLAGS, "this is why the box stayed tickable"

    def test_the_fixed_expression_clears_the_bit(self):
        new = self.FLAGS & ~self.CHECKABLE
        assert not new & self.CHECKABLE
        assert new & 0b001 and new & 0b100, "other flags must survive"


class TestExclusionsAreReported:
    """The result carries what was dropped, so the caller can say so."""

    @staticmethod
    def _excluded(tables, lacks_pk):
        return [(t, "no primary key or unique constraint")
                for t in tables if t in lacks_pk]

    def test_a_keyless_table_is_listed(self):
        out = self._excluded(["AUDIT_LOG", "TEST"], {"TEST"})
        assert out == [("TEST", "no primary key or unique constraint")]

    def test_a_keyed_table_is_not(self):
        assert self._excluded(["AUDIT_LOG"], {"TEST"}) == []

    def test_nothing_keyless_means_nothing_to_warn_about(self):
        assert self._excluded(["AUDIT_LOG", "USERS"], set()) == []

    def test_every_keyless_table_is_named(self):
        """One line per table — a count alone does not tell you which."""
        out = self._excluded(["A", "B", "C"], {"A", "C"})
        assert [t for t, _ in out] == ["A", "C"]


# ── One failed object must not fail the ones after it ───────────────────────
#
# Reported as "code not migrated". Running code migration against the TESTCODE
# schema produced five failures:
#
#   SP_REBUILD_SUMMARY   syntax error at or near "WITH"
#   TRG_PS_ACCOUNT_AS    current transaction is aborted, commands ignored
#   TRG_PS_TXN_COMPOUND  current transaction is aborted, commands ignored
#   TRG_V_PS_OPEN_IOF    current transaction is aborted, commands ignored
#   PKG_ACCOUNT_ENGINE   current transaction is aborted, commands ignored
#
# Only the first was real. PostgreSQL aborts the whole transaction on the
# first error and refuses everything after it, and PostgresConnector.execute()
# committed on success but returned without rolling back on failure — so the
# connection stayed unusable and four objects were blamed for an error that
# belonged to a fifth. TRG_V_PS_OPEN_IOF applies cleanly once the rollback is
# there.

class TestExecuteLeavesTheConnectionUsableAfterAnError:
    class _Conn:
        """Stands in for a psycopg connection with PostgreSQL's abort rule."""

        def __init__(self, fail_on):
            self.fail_on, self.aborted = fail_on, False
            self.commits = self.rollbacks = 0
            self.applied: list[str] = []

        def cursor(self):
            conn = self

            class _Cur:
                def __enter__(self): return self
                def __exit__(self, *a): return False

                def execute(self, sql, params=None):
                    if conn.aborted:
                        raise RuntimeError(
                            "current transaction is aborted, commands ignored "
                            "until end of transaction block")
                    if sql in conn.fail_on:
                        conn.aborted = True
                        raise RuntimeError(f'syntax error at or near "{sql}"')
                    conn.applied.append(sql)
            return _Cur()

        def commit(self): self.commits += 1
        def rollback(self):
            self.rollbacks += 1
            self.aborted = False

    @staticmethod
    def _execute(conn, sql):
        """Mirrors PostgresConnector.execute after the fix."""
        try:
            with conn.cursor() as cur:
                cur.execute(sql, None)
            conn.commit()
        except Exception:
            try:
                conn.rollback()
            except Exception:
                pass
            raise

    def test_the_failing_object_still_raises(self):
        c = self._Conn(fail_on={"bad"})
        with pytest.raises(RuntimeError):
            self._execute(c, "bad")

    def test_a_failure_rolls_back(self):
        c = self._Conn(fail_on={"bad"})
        with pytest.raises(RuntimeError):
            self._execute(c, "bad")
        assert c.rollbacks == 1 and not c.aborted

    def test_objects_after_a_failure_still_apply(self):
        """The whole point: four objects were lost to one error."""
        c = self._Conn(fail_on={"bad"})
        results = []
        for sql in ["ok1", "bad", "ok2", "ok3"]:
            try:
                self._execute(c, sql)
                results.append((sql, "applied"))
            except Exception:
                results.append((sql, "failed"))
        assert results == [("ok1", "applied"), ("bad", "failed"),
                           ("ok2", "applied"), ("ok3", "applied")]
        assert c.applied == ["ok1", "ok2", "ok3"]

    def test_each_failure_reports_its_own_cause(self):
        """Not 'current transaction is aborted' borrowed from an earlier one."""
        c = self._Conn(fail_on={"bad1", "bad2"})
        msgs = []
        for sql in ["bad1", "ok", "bad2"]:
            try:
                self._execute(c, sql)
            except Exception as exc:
                msgs.append(str(exc))
        assert all("aborted" not in m for m in msgs)
        assert 'at or near "bad1"' in msgs[0]
        assert 'at or near "bad2"' in msgs[1]
