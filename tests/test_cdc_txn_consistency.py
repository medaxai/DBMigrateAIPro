"""
Transaction-consistency tests for the Postgres CDC applier (no database).

Layer 1 — atomic per-source-transaction apply: the applier commits on the
SOURCE transaction boundary (XID change), applies a whole transaction before
committing it, never commits mid-transaction, flushes the last transaction on
commit(), and splits only pathologically large transactions via a safety cap.

Layer 2 — commit ordering: the LogMiner reader orders by COMMIT_SCN so a
transaction's changes arrive as one contiguous group, and CDCEvent carries the
commit_scn used for grouping/checkpointing.

Run: python tests/test_cdc_txn_consistency.py
"""
import sys
import types
from datetime import datetime
from pathlib import Path

try:
    import loguru  # noqa: F401
except ImportError:
    m = types.ModuleType("loguru")

    class _L:
        def __getattr__(self, _):
            return lambda *a, **k: None

    m.logger = _L()
    sys.modules["loguru"] = m

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cdc.chain import PostgresApplier  # noqa: E402
from cdc.logminer import CDCEvent, CDCOperation, LogMinerReader  # noqa: E402


# ── Fakes that record the target's transaction activity ───────────────────────

class FakeCursor:
    def __init__(self, log):
        self._log = log

    def execute(self, sql, params=None):
        token = sql.strip().split()[0].upper()
        self._log.append(("execute", token, sql, list(params) if params else []))

    def executemany(self, sql, seq):
        for params in seq:
            self.execute(sql, params)

    def fetchall(self):
        return []            # e.g. PK lookup → unknown PK → INSERT falls back

    def fetchone(self):
        return None

    def close(self):
        pass


class FakeConn:
    def __init__(self, log):
        self._log = log

    def cursor(self):
        return FakeCursor(self._log)

    def commit(self):
        self._log.append(("commit", None))

    def rollback(self):
        self._log.append(("rollback", None))


def _ev(op, xid, commit_scn, scn, pk):
    data = {"ID": pk, "V": pk}
    return CDCEvent(
        scn=scn, timestamp=datetime.now(), operation=op,
        schema="HR", table="EMP", row_data=data, old_data=data,
        tx_id=xid, commit_scn=commit_scn,
    )


def _applier(defer=False, checkpoint=False, link_name="", batch_size=10000):
    log = []
    a = PostgresApplier({}, batch_size=batch_size, link_name=link_name,
                        defer_constraints=defer, checkpoint=checkpoint)
    a._conn = FakeConn(log)   # inject fake conn so _get_conn returns it
    return a, log


def _commits(log):
    return [x for x in log if x[0] == "commit"]


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_commits_on_txn_boundary_not_midway():
    a, log = _applier()
    for i in range(3):                                   # T1: 3 rows
        assert a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 100 + i, i), "emp")
    assert _commits(log) == [], f"committed mid-transaction: {log}"
    a.apply(_ev(CDCOperation.INSERT, "T2", 2000, 200, 9), "emp")   # boundary
    assert len(_commits(log)) == 1, f"expected 1 boundary commit: {log}"
    a.commit()                                           # flush last txn
    assert len(_commits(log)) == 2, f"last txn not flushed: {log}"
    print("[PASS] commits on txn boundary, never mid-transaction")


def test_whole_transaction_applied_before_its_commit():
    a, log = _applier()
    for i in range(3):
        a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 100 + i, i), "emp")
    a.apply(_ev(CDCOperation.INSERT, "T2", 2000, 200, 9), "emp")
    idx = next(i for i, x in enumerate(log) if x[0] == "commit")
    dml_before = [x for x in log[:idx]
                  if x[0] == "execute" and x[1] in ("INSERT", "UPDATE", "DELETE")]
    assert len(dml_before) == 3, f"T1 not fully applied before commit: {log}"
    print("[PASS] whole transaction applied before its commit (atomic)")


def test_three_transactions_three_commits():
    a, log = _applier()
    a.apply(_ev(CDCOperation.INSERT, "A", 10, 1, 1), "emp")
    a.apply(_ev(CDCOperation.UPDATE, "B", 20, 2, 1), "emp")
    a.apply(_ev(CDCOperation.DELETE, "C", 30, 3, 1), "emp")
    a.commit()
    # A→B boundary, B→C boundary, then final commit() = 3
    assert len(_commits(log)) == 3, f"expected one commit per source txn: {log}"
    print("[PASS] N source transactions -> N target commits, in order")


def test_oversized_txn_cap_flushes():
    a, log = _applier()
    a.batch_size = 5
    for i in range(12):                                  # one 12-row txn, cap 5
        a.apply(_ev(CDCOperation.INSERT, "BIG", 3000, 300 + i, i), "emp")
    assert len(_commits(log)) == 2, f"expected 2 cap flushes (rows 5,10): {log}"
    print("[PASS] oversized-transaction safety cap flushes to bound footprint")


def test_error_rolls_back_and_resets_xid():
    a, log = _applier()

    class BoomCursor(FakeCursor):
        def execute(self, sql, params=None):
            raise RuntimeError("boom")

    class BoomConn(FakeConn):
        def cursor(self):
            return BoomCursor(self._log)

    a._conn = BoomConn(log)
    # Rows are buffered until the transaction commits, so a dead connection
    # surfaces at the flush — which must roll back and clear the state.
    assert a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 100, 1), "emp")
    try:
        a.commit()
        raise AssertionError("connection failure was swallowed")
    except RuntimeError:
        pass
    assert ("rollback", None) in log
    assert a._cur_xid is None, "txn state not cleared after error"
    assert a._stmts == [] and a._pending == 0
    print("[PASS] apply error rolls back and clears txn state")


def test_rows_of_a_txn_are_sent_as_one_batch_in_order():
    a, log = _applier()
    batches = []

    class CountingCursor(FakeCursor):
        def executemany(self, sql, seq):
            seq = list(seq)
            batches.append((sql.split()[0], len(seq)))
            super().executemany(sql, seq)

    class CountingConn(FakeConn):
        def cursor(self):
            return CountingCursor(self._log)

    a._conn = CountingConn(log)
    for i in range(5):
        a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 100 + i, i), "emp")
    a.apply(_ev(CDCOperation.DELETE, "T1", 1000, 200, 0), "emp")
    for i in range(3):
        a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 300 + i, 10 + i), "emp")
    assert not [x for x in log if x[0] == "execute" and x[1] in ("INSERT", "DELETE")], \
        "DML sent before the commit"
    a.commit()
    assert batches == [("INSERT", 5), ("INSERT", 3)], batches
    verbs = [x[1] for x in log if x[0] == "execute" and x[1] != "SELECT"]
    assert verbs == ["INSERT"] * 5 + ["DELETE"] + ["INSERT"] * 3, verbs
    print("[PASS] a transaction's rows go as pipelined runs, order kept")


def test_failed_batch_replays_and_reports_only_bad_rows():
    a, log = _applier()
    failed = []
    a.on_error = lambda ev, exc: failed.append(ev.row_data["ID"])

    class PickyCursor(FakeCursor):
        def executemany(self, sql, seq):
            raise RuntimeError("batch failed")

        def execute(self, sql, params=None):
            if params and params[0] == 2:
                raise RuntimeError("row 2 violates a constraint")
            super().execute(sql, params)

    class PickyConn(FakeConn):
        def cursor(self):
            return PickyCursor(self._log)

    a._conn = PickyConn(log)
    for i in range(4):
        a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 100 + i, i), "emp")
    a.commit()
    assert failed == [2], failed
    kept = [x[3][0] for x in log if x[0] == "execute" and x[1] == "INSERT"]
    assert kept == [0, 1, 3], kept
    assert [x[2] for x in log if x[0] == "execute" and x[1] == "ROLLBACK"] == \
        ["ROLLBACK TO SAVEPOINT dbm_cdc_row"]
    assert log[-1] == ("commit", None)
    print("[PASS] failed batch: good rows kept, only the bad row reported")


def test_layer2_ordering_and_event_field():
    assert "COMMIT_SCN" in LogMinerReader._CONTENTS_SQL, "COMMIT_SCN not selected"
    assert "ORDER BY COMMIT_SCN" in LogMinerReader._CONTENTS_SQL, "not ordered by COMMIT_SCN"
    e = CDCEvent(scn=1, timestamp=datetime.now(), operation=CDCOperation.INSERT,
                 schema="HR", table="EMP", row_data={}, old_data={}, commit_scn=42)
    assert e.commit_scn == 42
    print("[PASS] reader orders by COMMIT_SCN; CDCEvent carries commit_scn")


def test_deferred_constraints_once_per_txn():
    a, log = _applier(defer=True)
    a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 1, 1), "emp")
    a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 2, 2), "emp")   # same txn
    a.apply(_ev(CDCOperation.INSERT, "T2", 2000, 3, 3), "emp")   # boundary → new txn
    a.commit()
    sets = [x for x in log if x[0] == "execute" and x[1] == "SET"]
    assert len(sets) == 2, f"expected SET CONSTRAINTS once per txn (2): {log}"
    print("[PASS] SET CONSTRAINTS ALL DEFERRED issued once per transaction")


def test_checkpoint_written_atomically_at_boundary():
    a, log = _applier(checkpoint=True, link_name="L1")
    a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 1, 1), "emp")
    a.apply(_ev(CDCOperation.INSERT, "T1", 1000, 2, 2), "emp")
    a.apply(_ev(CDCOperation.INSERT, "T2", 2000, 3, 3), "emp")   # boundary flushes T1
    ck = [i for i, x in enumerate(log)
          if x[0] == "execute" and "_cdc_checkpoint" in x[2]]
    assert ck, f"no checkpoint write at boundary: {log}"
    i = ck[0]
    assert log[i][3][:2] == ["L1", 1000], f"checkpoint scn wrong: {log[i]}"
    assert log[i + 1] == ("commit", None), "checkpoint not committed atomically with data"
    print("[PASS] checkpoint upsert written + committed atomically at txn boundary")


def test_cap_flush_does_not_advance_checkpoint():
    a, log = _applier(checkpoint=True, link_name="L1", batch_size=3)
    for i in range(7):    # one 7-row txn, cap 3 → data flushes at 3 and 6, no ckpt
        a.apply(_ev(CDCOperation.INSERT, "BIG", 5000, 100 + i, i), "emp")
    a.commit()            # true end of txn → checkpoint advances once
    ckpts = [x for x in log if x[0] == "execute" and "_cdc_checkpoint" in x[2]]
    assert len(ckpts) == 1, f"cap flush must NOT advance checkpoint; got {len(ckpts)}: {log}"
    assert ckpts[0][3][:2] == ["L1", 5000]
    print("[PASS] oversized-txn cap flush commits data but does not advance checkpoint")


def test_handoff_start_point_precedence_wiring():
    # Layer 0: the builder must carry an explicit --start-scn as resume_pos
    # (highest precedence) and the migrate handoff as initial_scn (lowest, used
    # only when no resume_pos and no checkpoint).
    from cdc.chain import CDCChainBuilder
    tmap = {"HR.EMP": "public.emp"}

    ch = (CDCChainBuilder()
          .oracle_to_postgres({}, {}, tmap, start_scn=555, initial_scn=100)
          .build("t1"))
    link = ch._links[0]
    assert link.resume_pos == 555, link.resume_pos
    assert link.initial_scn == 100, link.initial_scn

    ch2 = (CDCChainBuilder()
           .oracle_to_postgres({}, {}, tmap, initial_scn=100)
           .build("t2"))
    link2 = ch2._links[0]
    assert link2.resume_pos is None, "no explicit start-scn should leave resume_pos None"
    assert link2.initial_scn == 100
    print("[PASS] builder wires --start-scn->resume_pos, handoff->initial_scn")


def test_build_insert_sql_upsert_and_fallback():
    f = PostgresApplier._build_insert_sql
    up = f("public.emp", ["ID", "NAME"], ["ID"])
    assert 'ON CONFLICT ("ID") DO UPDATE SET "NAME" = EXCLUDED."NAME"' in up, up
    nopk = f("public.emp", ["ID", "NAME"], [])
    assert nopk.endswith("ON CONFLICT DO NOTHING"), nopk
    allpk = f("public.link", ["A", "B"], ["A", "B"])
    assert allpk.endswith('ON CONFLICT ("A", "B") DO NOTHING'), allpk
    print("[PASS] idempotent INSERT: upsert w/ PK, DO NOTHING w/o PK or all-PK")


ALL = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]

if __name__ == "__main__":
    passed = 0
    for t in ALL:
        t()
        passed += 1
    print(f"\nRESULT: {passed}/{len(ALL)} passed, 0 failed")


def test_close_releases_the_target_session():
    a, log = _applier()
    closed = []
    a._conn.close = lambda: closed.append(True)
    a.close()
    assert closed == [True] and a._conn is None
