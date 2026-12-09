"""
Sequence reconciliation — the #1 go-live failure.

The pre-existing implementation inside autopilot had three defects, each of
which produces a silent failure discovered only when a user hits a duplicate
key: it queried only column-owned sequences (so the bare sequences an Oracle
conversion produces were skipped entirely), it wrapped each sequence in
`except Exception: pass`, and on an empty table it called setval(seq, 1, true)
— which makes the next value 2 and burns 1.

Driven against a fake PostgreSQL connection.
"""

from __future__ import annotations

import pytest

from core.sequence_reconcile import SeqStatus, SequenceReconciler


class _FakeCursor:
    def __init__(self, db):
        self.db = db
        self._rows = []

    def execute(self, sql, params=None):
        s = " ".join(sql.split())
        self.db.executed.append(s)

        if "pg_depend" in s:
            self._rows = self.db.owned
        elif "relkind = 'S'" in s:
            self._rows = self.db.sequences
        elif s.lower().startswith("select max("):
            col = s.split('max("')[1].split('"')[0]
            tbl = s.split('FROM "')[1].split('"')[-2] if 'FROM "' in s else ""
            self._rows = [(self.db.maxes.get((tbl, col)),)]
        elif "last_value" in s:
            seq = s.split("FROM ")[1].strip()
            self._rows = [self.db.seq_state.get(seq, (1, False))]
        elif "setval" in s:
            self.db.setvals.append((s, params))
            self._rows = [(1,)]
        else:
            self._rows = []

    def fetchone(self):
        return self._rows[0] if self._rows else None

    def fetchall(self):
        return list(self._rows)


class _FakeDB:
    def __init__(self, sequences, owned, maxes, seq_state=None, fail_on=None):
        self.sequences = sequences
        self.owned = owned
        self.maxes = maxes
        self.seq_state = seq_state or {}
        self.fail_on = fail_on
        self.executed: list = []
        self.setvals: list = []
        self.committed = False

    def cursor(self):
        if self.fail_on:
            return _FailingCursor(self, self.fail_on)
        return _FakeCursor(self)

    def commit(self):
        self.committed = True


class _FailingCursor(_FakeCursor):
    def __init__(self, db, trigger):
        super().__init__(db)
        self.trigger = trigger

    def execute(self, sql, params=None):
        if self.trigger in sql:
            raise RuntimeError("permission denied for sequence")
        super().execute(sql, params)


def _result(report, name_fragment):
    return next(r for r in report.results if name_fragment in r.sequence)


class TestColumnOwnedSequences:
    def _db(self, max_value, seq_state=None):
        return _FakeDB(
            sequences=[("public", "emp_id_seq")],
            owned=[("public", "emp_id_seq", "public", "employees", "id")],
            maxes={("employees", "id"): max_value},
            seq_state=seq_state or {'"public"."emp_id_seq"': (1, False)},
        )

    def test_sequence_behind_the_data_is_moved(self):
        db = self._db(500)
        r = _result(SequenceReconciler(db, "public").run(), "emp_id_seq")
        assert r.status is SeqStatus.RECONCILED
        assert r.max_value == 500
        assert r.next_value == 501

    def test_setval_is_called_with_the_max(self):
        db = self._db(500)
        SequenceReconciler(db, "public").run()
        assert any("setval" in s and p == (500,) for s, p in db.setvals)

    def test_sequence_already_ahead_is_left_alone(self):
        """Moving it backwards would reintroduce the collision."""
        db = self._db(500, seq_state={'"public"."emp_id_seq"': (900, True)})
        r = _result(SequenceReconciler(db, "public").run(), "emp_id_seq")
        assert r.status is SeqStatus.ALREADY_OK
        assert db.setvals == []


class TestEmptyTable:
    def test_empty_table_resets_so_next_value_is_one(self):
        """setval(seq, 1, true) would make the next value 2 and burn 1."""
        db = _FakeDB(
            sequences=[("public", "emp_id_seq")],
            owned=[("public", "emp_id_seq", "public", "employees", "id")],
            maxes={("employees", "id"): None},
        )
        r = _result(SequenceReconciler(db, "public").run(), "emp_id_seq")
        assert r.status is SeqStatus.RESET_EMPTY
        assert r.next_value == 1
        assert any(", 1, false)" in s for s, _ in db.setvals)


class TestStandaloneSequences:
    """An Oracle sequence becomes a bare CREATE SEQUENCE with no owning
    column. A pg_depend-only query skips exactly those."""

    def test_unowned_sequence_is_reported_not_skipped(self):
        db = _FakeDB(
            sequences=[("public", "order_seq")],
            owned=[],
            maxes={},
        )
        report = SequenceReconciler(db, "public").run()
        r = _result(report, "order_seq")
        assert r.status is SeqStatus.UNOWNED
        assert report.ok is False, "an unhandled sequence must not read as success"

    def test_unowned_appears_in_the_rendered_report(self):
        db = _FakeDB(sequences=[("public", "order_seq")], owned=[], maxes={})
        out = SequenceReconciler(db, "public").run().render()
        assert "order_seq" in out and "no owning column" in out


class TestFailuresAreNotSwallowed:
    def test_a_failing_sequence_is_reported(self):
        db = _FakeDB(
            sequences=[("public", "emp_id_seq")],
            owned=[("public", "emp_id_seq", "public", "employees", "id")],
            maxes={("employees", "id"): 10},
            fail_on="max(",
        )
        report = SequenceReconciler(db, "public").run()
        assert len(report.failed) == 1
        assert "permission denied" in report.failed[0].error
        assert report.ok is False

    def test_failure_blocks_go_live_in_the_report(self):
        db = _FakeDB(
            sequences=[("public", "emp_id_seq")],
            owned=[("public", "emp_id_seq", "public", "employees", "id")],
            maxes={("employees", "id"): 10},
            fail_on="max(",
        )
        assert "do not go live" in SequenceReconciler(db, "public").run().render()


class TestDryRun:
    def test_dry_run_changes_nothing(self):
        db = _FakeDB(
            sequences=[("public", "emp_id_seq")],
            owned=[("public", "emp_id_seq", "public", "employees", "id")],
            maxes={("employees", "id"): 500},
        )
        report = SequenceReconciler(db, "public", dry_run=True).run()
        assert db.setvals == []
        assert _result(report, "emp_id_seq").status is SeqStatus.RECONCILED
        assert "dry run" in report.render()

    def test_verify_does_not_write(self):
        db = _FakeDB(
            sequences=[("public", "emp_id_seq")],
            owned=[("public", "emp_id_seq", "public", "employees", "id")],
            maxes={("employees", "id"): 500},
        )
        SequenceReconciler(db, "public").verify()
        assert db.setvals == []


class TestReportSummary:
    def test_clean_run_says_every_sequence_is_clear(self):
        db = _FakeDB(
            sequences=[("public", "emp_id_seq")],
            owned=[("public", "emp_id_seq", "public", "employees", "id")],
            maxes={("employees", "id"): 42},
        )
        report = SequenceReconciler(db, "public").run()
        assert report.ok is True
        assert "every sequence is clear" in report.render()
