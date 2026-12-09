"""
tests/test_merkle_engine.py — Merkle v1.1 engine-integration tests

Tests cover:
  • PipeResult.source_root + target_root populated when enable_merkle=True
  • PipeResult.source_root + target_root are None when enable_merkle=False
  • HashResult returned by _hash_partition_source (deprecated path)
  • SourceHashPipe.run() still works (deprecated — kept for backward compat)
  • FlashDirectPipe passes enable_merkle through to _pipe_partition
  • MigrationConfig / MigrationStats new fields exist and type-check
  • Step 5.5 license gate prevents execution on Hobby plan
  • end-to-end: pipe_result.source_root == pipe_result.target_root for same data
    (dual inline hashing — no second source read needed)

All tests use in-memory mock connectors — no real DB required.
ConnectionConfig is imported *inside* the functions, so we inject it via
patch.dict(sys.modules) rather than patching a module-level attribute.
"""
from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# ─────────────────────────────────────────────────────────────────────────────
# Minimal stubs — no real Oracle / PostgreSQL needed
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class _FakePartition:
    chunk_id: int = 0
    table_name: str = "EMPLOYEES"
    where_clause: str = ""


class _FakeConnectionConfig:
    """Drop-in for connectors.base.ConnectionConfig."""
    def __init__(self, **kwargs):
        self.__dict__.update(kwargs)


class _FakeCopyContext:
    """Simulates psycopg3 cursor.copy() context manager."""
    def __init__(self): self.written = b""
    def write(self, data: bytes): self.written += data
    def __enter__(self): return self
    def __exit__(self, *_): pass


class _FakePgCursor:
    def __init__(self):
        self._copy_ctx = _FakeCopyContext()
    def copy(self, sql): return self._copy_ctx
    def execute(self, sql): pass
    def __enter__(self): return self
    def __exit__(self, *_): pass


class _FakePgConn:
    def __init__(self):
        self._cursor = _FakePgCursor()
    def cursor(self): return self._cursor
    def commit(self): pass


class _FakeSrc:
    """Source connector that streams fixed rows."""
    def __init__(self, config=None, rows=None):
        self._rows = rows or []
    def connect(self): pass
    def disconnect(self): pass
    def stream_rows(self, table, where_clause, columns, batch_size, order_by=""):
        # order_by accepted and ignored in tests (same as real NoSQL connectors)
        rows = self._rows
        for i in range(0, max(1, len(rows)), batch_size):
            batch = rows[i: i + batch_size]
            if batch:
                yield batch


class _FakeTgt:
    """Target connector with a stub PostgreSQL COPY interface."""
    def __init__(self, config=None):
        self._conn = _FakePgConn()
    def connect(self): pass
    def disconnect(self): pass


# ─────────────────────────────────────────────────────────────────────────────
# sys.modules stub — inject connectors.base without a real package
# ─────────────────────────────────────────────────────────────────────────────

def _fake_modules() -> dict:
    """
    Return a dict suitable for patch.dict(sys.modules, ...) that satisfies
    the ``from connectors.base import ConnectionConfig`` inside flash_pipe.
    """
    fake_base = MagicMock()
    fake_base.ConnectionConfig = _FakeConnectionConfig
    fake_connectors = MagicMock()
    return {"connectors": fake_connectors, "connectors.base": fake_base}


# ─────────────────────────────────────────────────────────────────────────────
# Shared fixture rows / column names
# ─────────────────────────────────────────────────────────────────────────────

_ROWS = [
    (1, "Alice", 75_000),
    (2, "Bob",   82_000),
    (3, "Carol", 91_500),
]
_SRC_COLS = ["EMP_ID", "FULL_NAME", "SALARY"]
_TGT_COLS = ["emp_id", "full_name", "salary"]


def _src_cls(rows=_ROWS):
    class _S(_FakeSrc):
        def __init__(self, config=None):
            super().__init__(config, rows=rows)
    return _S


def _tgt_cls():
    return _FakeTgt


# ─────────────────────────────────────────────────────────────────────────────
# 1. PipeResult dataclass
# ─────────────────────────────────────────────────────────────────────────────

class TestPipeResult:
    def test_source_root_default_none(self):
        from core.flash_pipe import PipeResult
        r = PipeResult(chunk_id=0, rows_copied=100, elapsed_sec=0.5)
        assert r.source_root is None

    def test_target_root_default_none(self):
        from core.flash_pipe import PipeResult
        r = PipeResult(chunk_id=0, rows_copied=100, elapsed_sec=0.5)
        assert r.target_root is None

    def test_source_root_accepts_partition_root(self):
        from core.flash_pipe import PipeResult
        from core.merkle import PartitionRoot
        pr = PartitionRoot(chunk_id="0", table="s.t", side="source",
                           row_count=3, merkle_root="abc")
        r = PipeResult(chunk_id=0, rows_copied=3, elapsed_sec=0.1, source_root=pr)
        assert r.source_root is pr
        assert r.source_root.side == "source"

    def test_target_root_accepts_partition_root(self):
        from core.flash_pipe import PipeResult
        from core.merkle import PartitionRoot
        pr = PartitionRoot(chunk_id="0", table="s.t", side="target",
                           row_count=3, merkle_root="abc")
        r = PipeResult(chunk_id=0, rows_copied=3, elapsed_sec=0.1, target_root=pr)
        assert r.target_root is pr
        assert r.target_root.merkle_root == "abc"


# ─────────────────────────────────────────────────────────────────────────────
# 2. HashResult dataclass
# ─────────────────────────────────────────────────────────────────────────────

class TestHashResult:
    def test_fields_present(self):
        from core.flash_pipe import HashResult
        from core.merkle import PartitionRoot
        root = PartitionRoot(chunk_id="1", table="s.t", side="source",
                             row_count=5, merkle_root="deadbeef")
        hr = HashResult(chunk_id=1, root=root, elapsed_sec=0.2)
        assert hr.chunk_id == 1
        assert hr.root is root
        assert hr.elapsed_sec == pytest.approx(0.2)
        assert hr.error == ""

    def test_error_field(self):
        from core.flash_pipe import HashResult
        from core.merkle import PartitionRoot
        root = PartitionRoot(chunk_id="2", table="s.t", side="source",
                             row_count=0, merkle_root="")
        hr = HashResult(chunk_id=2, root=root, elapsed_sec=0.0, error="timeout")
        assert hr.error == "timeout"


# ─────────────────────────────────────────────────────────────────────────────
# 3. _pipe_partition — target root populated when enable_merkle=True
# ─────────────────────────────────────────────────────────────────────────────

class TestPipePartitionMerkle:

    def _run(self, rows=_ROWS, enable_merkle=True):
        from core.flash_pipe import _pipe_partition
        partition = _FakePartition(chunk_id=7)
        with patch.dict(sys.modules, _fake_modules()):
            return _pipe_partition(
                partition=partition,
                src_cls=_src_cls(rows),
                src_config={},
                tgt_cls=_tgt_cls(),
                tgt_config={},
                tgt_schema="public",
                tgt_table="employees",
                src_columns=_SRC_COLS,
                tgt_columns=_TGT_COLS,
                batch_size=10,
                enable_merkle=enable_merkle,
            )

    # ── enable_merkle=False → both roots are None ─────────────────────────────

    def test_no_merkle_returns_none_source_root(self):
        result = self._run(enable_merkle=False)
        assert result.source_root is None

    def test_no_merkle_returns_none_target_root(self):
        result = self._run(enable_merkle=False)
        assert result.target_root is None

    # ── enable_merkle=True → both roots populated ─────────────────────────────

    def test_merkle_returns_source_partition_root(self):
        from core.merkle import PartitionRoot
        result = self._run(enable_merkle=True)
        assert isinstance(result.source_root, PartitionRoot)

    def test_merkle_returns_target_partition_root(self):
        from core.merkle import PartitionRoot
        result = self._run(enable_merkle=True)
        assert isinstance(result.target_root, PartitionRoot)

    def test_source_root_side_is_source(self):
        result = self._run(enable_merkle=True)
        assert result.source_root.side == "source"

    def test_merkle_root_side_is_target(self):
        result = self._run(enable_merkle=True)
        assert result.target_root.side == "target"

    def test_source_root_chunk_id_matches_partition(self):
        result = self._run(enable_merkle=True)
        assert result.source_root.chunk_id == "7"

    def test_merkle_root_chunk_id_matches_partition(self):
        result = self._run(enable_merkle=True)
        assert result.target_root.chunk_id == "7"

    def test_source_root_row_count(self):
        result = self._run(enable_merkle=True)
        assert result.source_root.row_count == len(_ROWS)

    def test_merkle_root_row_count(self):
        result = self._run(enable_merkle=True)
        assert result.target_root.row_count == len(_ROWS)

    def test_merkle_root_is_64_char_hex(self):
        result = self._run(enable_merkle=True)
        hex_str = result.target_root.merkle_root
        assert len(hex_str) == 64
        int(hex_str, 16)   # raises ValueError if not valid hex

    def test_merkle_root_is_deterministic(self):
        r1 = self._run(enable_merkle=True)
        r2 = self._run(enable_merkle=True)
        assert r1.target_root.merkle_root == r2.target_root.merkle_root

    # ── Dual inline: source == target for same data ────────────────────────────

    def test_inline_source_equals_target_root(self):
        """Core correctness: dual inline hashing must produce matching roots."""
        result = self._run(enable_merkle=True)
        assert result.source_root.merkle_root == result.target_root.merkle_root

    def test_rows_copied_still_correct(self):
        result = self._run(rows=_ROWS, enable_merkle=True)
        assert result.rows_copied == len(_ROWS)

    def test_no_error(self):
        result = self._run(enable_merkle=True)
        assert result.error == ""


# ─────────────────────────────────────────────────────────────────────────────
# 4. _hash_partition_source
# ─────────────────────────────────────────────────────────────────────────────

class TestHashPartitionSource:

    def _run(self, rows=_ROWS):
        from core.flash_pipe import _hash_partition_source
        partition = _FakePartition(chunk_id=3)
        with patch.dict(sys.modules, _fake_modules()):
            return _hash_partition_source(
                partition=partition,
                src_cls=_src_cls(rows),
                src_config={},
                src_columns=_SRC_COLS,
                table_full="HR.EMPLOYEES",
                batch_size=10,
            )

    def test_returns_hash_result(self):
        from core.flash_pipe import HashResult
        assert isinstance(self._run(), HashResult)

    def test_chunk_id_correct(self):
        assert self._run().chunk_id == 3

    def test_root_side_is_source(self):
        assert self._run().root.side == "source"

    def test_root_row_count(self):
        assert self._run().root.row_count == len(_ROWS)

    def test_no_error(self):
        assert self._run().error == ""

    def test_root_hex_is_64_chars(self):
        hex_str = self._run().root.merkle_root
        assert len(hex_str) == 64
        int(hex_str, 16)

    def test_root_deterministic(self):
        r1 = self._run()
        r2 = self._run()
        assert r1.root.merkle_root == r2.root.merkle_root


# ─────────────────────────────────────────────────────────────────────────────
# 5. Dual inline: source_root == target_root (key correctness property)
# ─────────────────────────────────────────────────────────────────────────────

class TestSourceTargetRootsMatch:
    """
    Verify the core property of dual inline hashing:
    pipe_result.source_root.merkle_root == pipe_result.target_root.merkle_root
    because BOTH hashers see the SAME Python batch in the SAME loop iteration.

    Note: the old tests used _hash_partition_source (a separate Oracle re-read).
    That path is now DEPRECATED — source roots are collected inline, so
    there is no need for a second DB read.
    """

    def _pipe(self, rows, src_cols=_SRC_COLS, tgt_cols=_SRC_COLS):
        from core.flash_pipe import _pipe_partition
        partition = _FakePartition(chunk_id=0)
        with patch.dict(sys.modules, _fake_modules()):
            return _pipe_partition(
                partition=partition,
                src_cls=_src_cls(rows),
                src_config={},
                tgt_cls=_tgt_cls(),
                tgt_config={},
                tgt_schema="public",
                tgt_table="t",
                src_columns=src_cols,
                tgt_columns=tgt_cols,
                batch_size=10,
                enable_merkle=True,
            )

    def test_roots_match_for_identical_data(self):
        """Dual inline: same data → source_root == target_root."""
        rows = [(i, f"name_{i}", i * 1_000) for i in range(50)]
        result = self._pipe(rows)
        assert result.source_root is not None
        assert result.target_root is not None
        assert result.source_root.merkle_root == result.target_root.merkle_root

    def test_roots_both_populated_in_single_pass(self):
        """Both roots come from a single Oracle read — no SourceHashPipe needed."""
        rows = [(1, "Alice", 75_000)]
        result = self._pipe(rows)
        # Both populated without any secondary read
        assert result.source_root is not None
        assert result.target_root is not None

    def test_source_root_row_count_equals_target(self):
        rows = [(i, f"x_{i}", i) for i in range(30)]
        result = self._pipe(rows)
        assert result.source_root.row_count == result.target_root.row_count == 30

    def test_roots_differ_when_data_differs(self):
        """
        Verify that injecting different data to the source yields different roots.
        This simulates a corruption scenario using two separate pipe calls with
        different data — since dual inline always produces matching roots for the
        same data, mismatch detection relies on comparing roots across two runs.
        """
        src_rows = [(1, "Alice", 100)]
        tgt_rows = [(1, "Alice", 999)]   # salary corrupted

        result_src = self._pipe(src_rows)
        result_tgt = self._pipe(tgt_rows)
        # Different data fed to two independent pipe runs → roots differ
        assert result_src.source_root.merkle_root != result_tgt.source_root.merkle_root


# ─────────────────────────────────────────────────────────────────────────────
# 6. SourceHashPipe
# ─────────────────────────────────────────────────────────────────────────────

class TestSourceHashPipe:

    def _make_pipe(self, rows=_ROWS):
        from core.flash_pipe import SourceHashPipe
        return SourceHashPipe(
            src_cls=_src_cls(rows),
            src_config={},
            src_columns=_SRC_COLS,
            src_schema="HR",
            src_table="EMPLOYEES",
            num_workers=2,
            batch_size=10,
        )

    def _run_pipe(self, pipe, partitions, progress_cb=None):
        with patch.dict(sys.modules, _fake_modules()):
            return list(pipe.run(partitions, progress_cb))

    def test_yields_one_result_per_partition(self):
        pipe = self._make_pipe()
        partitions = [_FakePartition(chunk_id=i) for i in range(4)]
        results = self._run_pipe(pipe, partitions)
        assert len(results) == 4

    def test_chunk_ids_match_partitions(self):
        pipe = self._make_pipe()
        partitions = [_FakePartition(chunk_id=i) for i in range(3)]
        results = self._run_pipe(pipe, partitions)
        assert sorted(r.chunk_id for r in results) == [0, 1, 2]

    def test_empty_partitions_yields_nothing(self):
        pipe = self._make_pipe()
        results = self._run_pipe(pipe, [])
        assert results == []

    def test_progress_callback_called_once_per_partition(self):
        pipe = self._make_pipe()
        partitions = [_FakePartition(chunk_id=i) for i in range(3)]
        calls = []
        self._run_pipe(pipe, partitions, progress_cb=lambda d, t: calls.append((d, t)))
        assert len(calls) == 3
        assert all(t == 3 for _, t in calls)

    def test_all_roots_are_partition_roots(self):
        from core.merkle import PartitionRoot
        pipe = self._make_pipe()
        partitions = [_FakePartition(chunk_id=i) for i in range(2)]
        results = self._run_pipe(pipe, partitions)
        for r in results:
            assert isinstance(r.root, PartitionRoot)

    def test_no_errors(self):
        pipe = self._make_pipe()
        partitions = [_FakePartition(chunk_id=i) for i in range(3)]
        results = self._run_pipe(pipe, partitions)
        assert all(r.error == "" for r in results)


# ─────────────────────────────────────────────────────────────────────────────
# 7. FlashDirectPipe — enable_merkle stored and wired through
# ─────────────────────────────────────────────────────────────────────────────

class TestFlashDirectPipeEnableMerkle:

    def _make_pipe(self, enable_merkle=False, rows=_ROWS):
        from core.flash_pipe import FlashDirectPipe
        return FlashDirectPipe(
            src_cls=_src_cls(rows),
            src_config={},
            tgt_cls=_tgt_cls(),
            tgt_config={},
            tgt_schema="public",
            tgt_table="t",
            src_columns=_SRC_COLS,
            tgt_columns=_TGT_COLS,
            num_workers=1,
            batch_size=10,
            enable_merkle=enable_merkle,
        )

    def test_enable_merkle_stored_true(self):
        pipe = self._make_pipe(enable_merkle=True)
        assert pipe.enable_merkle is True

    def test_enable_merkle_default_false(self):
        from core.flash_pipe import FlashDirectPipe
        pipe = FlashDirectPipe(
            src_cls=_src_cls(),
            src_config={},
            tgt_cls=_tgt_cls(),
            tgt_config={},
            tgt_schema="public",
            tgt_table="t",
            src_columns=_SRC_COLS,
            tgt_columns=_TGT_COLS,
        )
        assert pipe.enable_merkle is False

    def test_run_with_merkle_true_sets_both_roots(self):
        """Dual inline: FlashDirectPipe.run() populates source_root AND target_root."""
        pipe = self._make_pipe(enable_merkle=True)
        partitions = [_FakePartition(chunk_id=0)]
        with patch.dict(sys.modules, _fake_modules()):
            results = list(pipe.run(partitions))
        assert len(results) == 1
        assert results[0].source_root is not None
        assert results[0].target_root is not None

    def test_run_with_merkle_true_roots_match(self):
        """Dual inline correctness: same data → source_root == target_root."""
        pipe = self._make_pipe(enable_merkle=True)
        partitions = [_FakePartition(chunk_id=0)]
        with patch.dict(sys.modules, _fake_modules()):
            results = list(pipe.run(partitions))
        r = results[0]
        assert r.source_root.merkle_root == r.target_root.merkle_root

    def test_run_with_merkle_false_leaves_both_roots_none(self):
        pipe = self._make_pipe(enable_merkle=False)
        partitions = [_FakePartition(chunk_id=0)]
        with patch.dict(sys.modules, _fake_modules()):
            results = list(pipe.run(partitions))
        assert len(results) == 1
        assert results[0].source_root is None
        assert results[0].target_root is None


# ─────────────────────────────────────────────────────────────────────────────
# 8. MigrationConfig / MigrationStats new fields
# ─────────────────────────────────────────────────────────────────────────────

class TestMigrationConfigStats:

    def _make_cfg(self, **kwargs):
        from core.engine import MigrationConfig
        return MigrationConfig(
            source_connector_cls=object,
            source_config={},
            source_schema="HR",
            source_table="EMP",
            target_connector_cls=object,
            target_config={},
            target_schema="public",
            target_table="emp",
            **kwargs,
        )

    def test_enable_merkle_default_false(self):
        assert self._make_cfg().enable_merkle is False

    def test_enable_merkle_can_be_set_true(self):
        assert self._make_cfg(enable_merkle=True).enable_merkle is True

    def test_merkle_validation_dir_default_none(self):
        assert self._make_cfg().merkle_validation_dir is None

    def test_merkle_validation_dir_accepts_path(self):
        p = Path("/tmp/merkle")
        assert self._make_cfg(merkle_validation_dir=p).merkle_validation_dir == p

    def test_migration_stats_merkle_match_default_none(self):
        from core.engine import MigrationStats
        stats = MigrationStats(job_id="j1", source_table="s", target_table="t")
        assert stats.merkle_match is None

    def test_migration_stats_merkle_match_settable(self):
        from core.engine import MigrationStats
        stats = MigrationStats(job_id="j2", source_table="s", target_table="t")
        stats.merkle_match = True
        assert stats.merkle_match is True

        stats.merkle_match = False
        assert stats.merkle_match is False


# ─────────────────────────────────────────────────────────────────────────────
# 9. License gate
# ─────────────────────────────────────────────────────────────────────────────

class TestLicenseGate:
    def test_merkle_free_for_everyone(self):
        # Licensing removed — Merkle validation is available on every install.
        from core.license import License, Plan
        assert License(Plan.HOBBY).can_use_merkle_validation() is True

    def test_merkle_allowed_on_pro(self):
        from core.license import License, Plan
        assert License(Plan.PRO).can_use_merkle_validation() is True

    def test_merkle_allowed_on_enterprise(self):
        from core.license import License, Plan
        assert License(Plan.ENTERPRISE).can_use_merkle_validation() is True


# ─────────────────────────────────────────────────────────────────────────────
# 10. compare_roots integration with engine-produced roots
# ─────────────────────────────────────────────────────────────────────────────

class TestCompareRootsIntegration:
    """Use real MerkleHasher + compare_roots to verify end-to-end logic."""

    def _root(self, rows, chunk_id, side, table="public.t"):
        from core.merkle import MerkleHasher
        h = MerkleHasher()
        h.add_rows(rows)
        return h.finalize(chunk_id=chunk_id, table=table, side=side)

    def test_match_report(self):
        from core.merkle import compare_roots
        rows = [(1, "x"), (2, "y"), (3, "z")]
        report = compare_roots(
            [self._root(rows, 0, "source")],
            [self._root(rows, 0, "target")],
            table="public.t",
        )
        assert report.match is True

    def test_mismatch_report(self):
        from core.merkle import compare_roots
        report = compare_roots(
            [self._root([(1, "x"), (2, "y")], 0, "source")],
            [self._root([(1, "x"), (2, "CHANGED")], 0, "target")],
            table="public.t",
        )
        assert report.match is False
        assert not report.partitions[0].match

    def test_multi_partition_all_match(self):
        from core.merkle import compare_roots
        sets = [[(1, "a"), (2, "b")], [(3, "c"), (4, "d")], [(5, "e")]]
        src = [self._root(r, i, "source") for i, r in enumerate(sets)]
        tgt = [self._root(r, i, "target") for i, r in enumerate(sets)]
        report = compare_roots(src, tgt, table="t")
        assert report.match is True
        assert all(p.match for p in report.partitions)

    def test_multi_partition_one_mismatch(self):
        from core.merkle import compare_roots
        src_rows = [[(i,)] for i in range(3)]
        tgt_rows = [[(0,)], [(999,)], [(2,)]]   # partition 1 corrupted
        src = [self._root(r, i, "source") for i, r in enumerate(src_rows)]
        tgt = [self._root(r, i, "target") for i, r in enumerate(tgt_rows)]
        report = compare_roots(src, tgt)
        assert report.match is False
        mismatched = [p for p in report.partitions if not p.match]
        assert len(mismatched) == 1
        assert mismatched[0].chunk_id == "1"

    def test_save_compare_report_creates_json_and_html(self, tmp_path):
        from core.merkle import compare_roots, save_compare_report
        rows = [(1, "a")]
        report = compare_roots(
            [self._root(rows, 0, "source")],
            [self._root(rows, 0, "target")],
            table="public.t",
        )
        save_compare_report(report, tmp_path)
        assert len(list(tmp_path.glob("*.json"))) == 1
        assert len(list(tmp_path.glob("*.html"))) == 1
