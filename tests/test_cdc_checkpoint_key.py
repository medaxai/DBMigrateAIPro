"""The CDC start point after a fresh load, and the checkpoint key.

Found live on 2026-11-30: every Oracle->PG CLI run shared the checkpoint key
'oracle_to_pg' (UI runs shared 'link_0'). A fresh load + CDC of a new table
resumed from a six-week-old checkpoint of another run, whose redo was gone
(ORA-01291, retried forever). Had the stale checkpoint been *newer* than the
load, the new table's changes in between would have been skipped silently.
"""

from cdc.chain import CDCChain, CDCChainBuilder, checkpoint_name

ORA = {"host": "db1", "port": 1521, "service": "orcl"}


def test_key_differs_by_table_set_and_source():
    a = checkpoint_name("oracle_to_pg", ORA, ["ERAS.T1"])
    assert a == checkpoint_name("oracle_to_pg", dict(ORA), ["eras.t1"])     # stable, case-blind
    assert a != checkpoint_name("oracle_to_pg", ORA, ["ERAS.T2"])
    assert a != checkpoint_name("oracle_to_pg", ORA, ["ERAS.T1", "ERAS.T2"])
    assert a != checkpoint_name("oracle_to_pg", {**ORA, "host": "db2"}, ["ERAS.T1"])
    assert checkpoint_name("x", ORA, ["A", "B"]) == checkpoint_name("x", ORA, ["B", "A"])


def test_builder_and_ui_links_get_distinct_keys():
    b1 = CDCChainBuilder().oracle_to_postgres(ORA, {}, {"ERAS.T1": "eras.t1"}).build()
    b2 = CDCChainBuilder().oracle_to_postgres(ORA, {}, {"ERAS.T2": "eras.t2"}).build()
    assert b1._links[0].name != b2._links[0].name
    assert b1._links[0].name.startswith("oracle_to_pg_")

    class Src:
        config = ORA
    ui1 = CDCChain("ui").add_link(Src(), object(), {"ERAS.T1": "eras.t1"})._links[0].name
    ui2 = CDCChain("ui").add_link(Src(), object(), {"ERAS.T2": "eras.t2"})._links[0].name
    assert ui1 != ui2 and ui1 != "link_0"


class _Source:
    def __init__(self):
        self.kw = None

    def stream(self, resume_pos=None, restart_scn=None):
        self.kw = {"resume_pos": resume_pos, "restart_scn": restart_scn}
        return iter(())

    def stop(self):
        pass


class _Target:
    link_name = ""

    def __init__(self, ckpt, restart=None):
        self._ckpt, self._restart = ckpt, restart

    def read_checkpoint(self):
        return self._ckpt

    def read_restart_scn(self):
        return self._restart

    def apply(self, *a, **k):
        pass

    def commit(self):
        pass

    def close(self):
        pass


def _start(ckpt, handoff, explicit=None, restart=None, handoff_restart=None):
    src, tgt = _Source(), _Target(ckpt, restart)
    ch = CDCChain("t").add_link(src, tgt, {"ERAS.T1": "eras.t1"}, name="L",
                                resume_pos=explicit, initial_scn=handoff,
                                initial_restart_scn=handoff_restart)
    ch._run_link(ch._links[0])
    return src.kw


def test_newer_snapshot_beats_older_checkpoint():
    assert _start(ckpt=100, handoff=500, restart=90) == {"resume_pos": 500, "restart_scn": None}


def test_newer_checkpoint_beats_older_snapshot():
    # the ordinary restart: CDC ran past the snapshot
    assert _start(ckpt=900, handoff=500, restart=880) == {"resume_pos": 900, "restart_scn": 880}


def test_explicit_start_scn_always_wins():
    assert _start(ckpt=100, handoff=500, explicit=42)["resume_pos"] == 42


def test_first_run_uses_snapshot():
    assert _start(ckpt=None, handoff=500, handoff_restart=480) == {"resume_pos": 500, "restart_scn": 480}
