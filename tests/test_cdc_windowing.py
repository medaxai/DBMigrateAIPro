"""CDC mining windows start at the oldest open transaction, so a transaction
open across a window boundary (or a restart) arrives whole — and the commit
watermark keeps re-read redo from being applied twice."""

from __future__ import annotations

from datetime import datetime

from cdc.logminer import CDCEvent, CDCOperation, LogMinerReader


class _R(LogMinerReader):
    """Reader with the database replaced by a script of windows."""
    def __init__(self, bounds, windows):
        super().__init__(config={}, tables=["S.T"], poll_interval=0)
        self.bounds, self.windows, self.mined = list(bounds), list(windows), []
        self._conn = object()
    def _get_connection(self): return self._conn
    def get_current_scn(self): return 0
    def _window_bounds(self, conn):
        if not self.bounds:
            self._stop_event.set()
            return 0, None, None
        return self.bounds.pop(0)
    def _register_logs(self, conn, s, e): return 1
    def _start_logminer(self, conn, s, e): self.mined.append((s, e))
    def _end_logminer(self, conn): pass
    def _poll_iter(self, conn, last_commit):
        for ev in self.windows.pop(0):
            if ev.commit_scn > last_commit:
                yield ev


def _ev(commit, xid="X"):
    return CDCEvent(scn=commit, timestamp=datetime.now(), operation=CDCOperation.INSERT,
                    schema="S", table="T", row_data={"ID": commit}, old_data={},
                    tx_id=xid, commit_scn=commit)


def test_next_window_starts_at_the_oldest_open_transaction():
    # window 1 ends at 200 with a transaction open since 150;
    # window 2 must start at 150, not 200.
    r = _R(bounds=[(200, 150, None), (300, None, None)],
           windows=[[_ev(180, "A")], [_ev(250, "LONG")]])
    out = [e for e in r.stream(start_scn=100) if e.table]
    assert r.mined == [(100, 200), (150, 300)]
    assert [e.commit_scn for e in out] == [180, 250]
    assert out[1].restart_scn == 150                      # stored with its checkpoint


def test_overlapping_windows_never_emit_a_transaction_twice():
    # 180 committed in window 1; window 2 re-reads from 150 and sees it again
    r = _R(bounds=[(200, 150, None), (300, None, None)],
           windows=[[_ev(180, "A")], [_ev(180, "A"), _ev(250, "LONG")]])
    out = [e for e in r.stream(start_scn=100) if e.table]
    assert [e.commit_scn for e in out] == [180, 250]


def test_restart_mines_from_the_checkpoint_restart_scn():
    r = _R(bounds=[(400, None, None)], windows=[[_ev(350, "LONG")]])
    out = [e for e in r.stream(start_scn=300, restart_scn=250) if e.table]
    assert r.mined == [(250, 400)]
    assert [e.commit_scn for e in out] == [350]


def test_mining_start_never_moves_backwards():
    r = _R(bounds=[(200, 150, None), (300, 120, None), (400, None, None)],
           windows=[[], [], []])
    list(r.stream(start_scn=100))
    assert r.mined == [(100, 200), (150, 300), (150, 400)]


def test_without_v_transaction_reader_says_so(monkeypatch):
    msgs = []
    monkeypatch.setattr("cdc.logminer.logger.error", lambda m: msgs.append(m))
    class Conn:
        def cursor(self):
            class C:
                def execute(self, *a, **k): raise RuntimeError("ORA-00942: table or view does not exist")
            return C()
    r = LogMinerReader(config={})
    r.get_current_scn = lambda: 500
    assert r._window_bounds(Conn()) == (500, None, None)
    assert msgs and "WILL BE LOST" in msgs[0]
