"""
A checkpoint belongs to one table, not to a whole job.

This is the root cause of the ~2,000,000 missing rows. The manager keyed its
file on job_id alone, so every table in a job shared one record. The leftover
files from the real run say it plainly:

    2cc8f297.json   table_name=INVENTORY    total_chunks=4   rows_loaded=1683000
    51086b72.json   table_name=CATEGORIES   total_chunks=1   rows_loaded=420641

1,683,000 is AUDIT_LOG's row count sitting in INVENTORY's record, and 420,641
is the number of AUDIT_LOG rows that actually arrived. AUDIT_LOG loaded a
one-chunk checkpoint under the shared job id, and core.engine filters the
partition list by the loaded record's chunk ids:

    partitions = [p for p in partitions if p.chunk_id in checkpoint.pending_chunks]

so three of its four partitions were dropped before any work started. No chunk
failed, nothing errored, and the run reported Done.

    AUDIT_LOG    1,683,000 -> 420,641   (24.994%)
    USER_ROLES     980,000 -> 244,886   (24.988%)
    SUPPLIERS           96 ->       0
"""

from __future__ import annotations

import pytest

from core import checkpoint as cp_mod
from core.checkpoint import CheckpointManager


@pytest.fixture(autouse=True)
def _tmp_checkpoint_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(cp_mod, "CHECKPOINT_DIR", tmp_path / "checkpoints")
    return tmp_path


def _mgr(job, table):
    return CheckpointManager(job, table)


def _create(mgr, chunks, rows=0):
    return mgr.create(
        source_db="oracle", target_db="postgresql",
        total_chunks=chunks, total_rows_estimated=rows,
    )


class TestTablesInOneJobDoNotShareARecord:
    def test_two_tables_get_two_files(self):
        a = _mgr("job1", "eras.AUDIT_LOG")
        b = _mgr("job1", "eras.CATEGORIES")
        assert a._path != b._path

    def test_a_one_chunk_table_cannot_shrink_a_four_chunk_table(self):
        """The exact incident: CATEGORIES (1 chunk) then AUDIT_LOG (4)."""
        _create(_mgr("job1", "eras.CATEGORIES"), chunks=1, rows=420_641)

        audit = _mgr("job1", "eras.AUDIT_LOG")
        assert audit.load() is None, (
            "AUDIT_LOG must not see CATEGORIES' checkpoint — that is what "
            "filtered its partition list down to a single chunk"
        )

        cp = _create(audit, chunks=4, rows=1_683_000)
        assert cp.total_chunks == 4
        assert sorted(cp.pending_chunks) == [0, 1, 2, 3]

    def test_writes_do_not_overwrite_each_other(self):
        a, b = _mgr("job1", "eras.AUDIT_LOG"), _mgr("job1", "eras.INVENTORY")
        ca = _create(a, chunks=4, rows=1_683_000)
        cb = _create(b, chunks=4, rows=198_000)
        a.mark_chunk_done(ca, 0, 420_641)

        # INVENTORY's record is untouched by AUDIT_LOG's progress.
        again = b.load()
        assert again is not None
        assert again.table_name == "eras.INVENTORY"
        assert again.rows_loaded == 0
        assert _mgr("job1", "eras.AUDIT_LOG").load().rows_loaded == 420_641

    def test_the_same_table_still_resumes(self):
        """Per-table keying must not cost us resume."""
        m = _mgr("job1", "eras.AUDIT_LOG")
        cp = _create(m, chunks=4, rows=1_683_000)
        m.mark_chunk_done(cp, 0, 420_641)
        m.mark_chunk_done(cp, 1, 420_000)

        resumed = _mgr("job1", "eras.AUDIT_LOG").load()
        assert resumed is not None
        assert sorted(resumed.done_chunks) == [0, 1]
        assert sorted(resumed.pending_chunks) == [2, 3]


class TestAMismatchedRecordIsNeverHonoured:
    """Defence in depth: the per-table filename should make this unreachable,
    but job-only checkpoints from before the change are still on disk."""

    def test_a_record_naming_another_table_is_ignored(self, _tmp_checkpoint_dir):
        m = _mgr("job1", "eras.AUDIT_LOG")
        cp = _create(m, chunks=1)
        cp.table_name = "eras.CATEGORIES"
        m._save(cp)
        assert m.load() is None

    def test_a_record_naming_the_same_table_is_kept(self):
        m = _mgr("job1", "eras.AUDIT_LOG")
        _create(m, chunks=4)
        loaded = m.load()
        assert loaded is not None and loaded.table_name == "eras.AUDIT_LOG"

    def test_create_records_the_table_it_is_keyed_on(self):
        """If the stored name drifted from the filename, load() would throw
        the record away and every run would start from scratch."""
        cp = _create(_mgr("job1", "eras.AUDIT_LOG"), chunks=4)
        assert cp.table_name == "eras.AUDIT_LOG"


class TestFilenameSafety:
    def test_a_qualified_name_is_filesystem_safe(self):
        p = _mgr("job1", 'eras."Weird/Name*"')._path
        assert "/" not in p.name and "*" not in p.name and '"' not in p.name

    def test_distinct_tables_do_not_collide_after_sanitising(self):
        a = _mgr("job1", "eras.A/B")._path
        b = _mgr("job1", "eras.A.B")._path
        assert a != b

    def test_no_table_falls_back_to_the_job_filename(self):
        assert CheckpointManager("job1")._path.name == "job1.json"


class TestChunkIdsAreOnlyMeaningfulAtOneWidth:
    """core.engine refuses to resume a checkpoint planned at a different
    chunk count. Oracle partitions are ORA_HASH(ROWID, N-1) = i, so chunk 0
    of 4 and chunk 0 of 8 select different rows: carrying done/pending ids
    across a change in worker count would skip some rows and copy others
    twice. The engine's guard is driven by total_chunks, so that field has to
    survive a save/load round trip."""

    def test_total_chunks_round_trips(self):
        m = _mgr("job1", "eras.AUDIT_LOG")
        _create(m, chunks=4)
        assert m.load().total_chunks == 4

    def test_a_narrower_plan_is_detectable(self):
        """A one-chunk record loaded by a run planning four must be
        distinguishable as such — that comparison is the engine's guard."""
        m = _mgr("job1", "eras.AUDIT_LOG")
        _create(m, chunks=1)
        loaded = m.load()
        current_plan_width = 4
        assert loaded.total_chunks != current_plan_width
        assert sorted(loaded.pending_chunks) == [0], (
            "and these are the only ids it would have contributed — the three "
            "partitions AUDIT_LOG lost"
        )
