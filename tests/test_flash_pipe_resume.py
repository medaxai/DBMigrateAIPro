"""
Unit tests for the resume done-marker helpers in core/flash_pipe.

These guard the idempotency logic that stops a resume from re-copying a chunk
whose data already committed (which would duplicate rows on a no-PK table).
A fake connection backs the marker store with an in-memory set so the helpers'
SQL semantics (param order, ON CONFLICT skip, fresh-run clear) are exercised
without a real database.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

from core.flash_pipe import (
    ensure_control_table, _chunk_marked_done, _mark_chunk_done,
)


class _FakeCursor:
    def __init__(self, store):
        self.store = store
        self._res = None

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, params=None):
        s = " ".join(sql.lower().split())
        if s.startswith("create table"):
            return
        if s.startswith("delete"):
            job, tbl = params
            for k in list(self.store):
                if k[0] == job and k[1] == tbl:
                    self.store.discard(k)
        elif s.startswith("insert"):
            self.store.add(tuple(params))            # ON CONFLICT DO NOTHING == set add
        elif s.startswith("select 1"):
            job, tbl, cid = params
            self._res = (1,) if (job, tbl, cid) in self.store else None

    def fetchone(self):
        return self._res


class _FakeConn:
    def __init__(self, store):
        self.store = store

    def cursor(self):
        return _FakeCursor(self.store)

    def commit(self):
        pass

    def rollback(self):
        pass


class _FakeTgt:
    def __init__(self, store):
        self._conn = _FakeConn(store)


def test_mark_then_detect():
    store = set()
    tgt = _FakeTgt(store)
    assert _chunk_marked_done(tgt, "app", "t", "job1", 0) is False
    _mark_chunk_done(tgt, "app", "t", "job1", 0)
    assert _chunk_marked_done(tgt, "app", "t", "job1", 0) is True
    # a different chunk is still not done
    assert _chunk_marked_done(tgt, "app", "t", "job1", 1) is False


def test_mark_is_idempotent():
    store = set()
    tgt = _FakeTgt(store)
    _mark_chunk_done(tgt, "app", "t", "job1", 0)
    _mark_chunk_done(tgt, "app", "t", "job1", 0)
    assert len(store) == 1


def test_fresh_run_clears_markers():
    store = {("job1", "t", 0), ("job1", "t", 1), ("job1", "other", 0)}
    tgt = _FakeTgt(store)
    ensure_control_table(tgt, "app", "job1", "t", is_resume=False)
    # markers for (job1, t) cleared; the other table's marker is untouched
    assert ("job1", "t", 0) not in store
    assert ("job1", "t", 1) not in store
    assert ("job1", "other", 0) in store


def test_resume_run_keeps_markers():
    store = {("job1", "t", 0)}
    tgt = _FakeTgt(store)
    ensure_control_table(tgt, "app", "job1", "t", is_resume=True)
    assert ("job1", "t", 0) in store
