"""
tests/test_merkle.py — Unit tests for core/merkle.py (v1.1 Week 1)

Coverage
────────
1.  canonical_bytes     — every supported type + edge cases
2.  hash_row            — determinism, order-sensitivity, NULL ≠ empty string
3.  MerkleHasher        — group rollup, partial tail, empty partition, reset/reuse
4.  compute_table_root  — sorting determinism, empty list
5.  compare_roots       — match, mismatch, partial partitions, empty
6.  PartitionRoot       — serialise / deserialise round-trip (save/load roots)
7.  save_compare_report — json + html written, parseable
8.  License gate        — Hobby blocked, Pro allowed
"""
from __future__ import annotations

import datetime
import decimal
import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest

from core.merkle import (
    MerkleHasher,
    PartitionRoot,
    compare_roots,
    compute_table_root,
    canonical_bytes,
    hash_row,
    load_roots,
    save_compare_report,
    save_divergence_csvs,
    save_roots,
    column_signature,
)


# ─────────────────────────────────────────────────────────────────────────────
# 1.  canonical_bytes
# ─────────────────────────────────────────────────────────────────────────────

class TestCanonicalBytes:

    # ── NULL ──────────────────────────────────────────────────────────────────

    def test_none_is_single_zero_byte(self):
        assert canonical_bytes(None) == b"\x00"

    def test_empty_string_is_not_null(self):
        """Critical: NULL and empty-string must produce DIFFERENT bytes."""
        assert canonical_bytes(None) != canonical_bytes("")
        assert canonical_bytes("") == b""

    # ── bool ──────────────────────────────────────────────────────────────────

    def test_bool_true(self):
        assert canonical_bytes(True) == b"t"

    def test_bool_false(self):
        assert canonical_bytes(False) == b"f"

    def test_bool_not_treated_as_int(self):
        """bool is a subclass of int — must be caught before int branch."""
        assert canonical_bytes(True)  != canonical_bytes(1)
        assert canonical_bytes(False) != canonical_bytes(0)

    # ── int ───────────────────────────────────────────────────────────────────

    def test_int_zero(self):
        assert canonical_bytes(0) == b"0"

    def test_int_positive(self):
        assert canonical_bytes(42) == b"42"

    def test_int_negative(self):
        assert canonical_bytes(-7) == b"-7"

    def test_int_large(self):
        assert canonical_bytes(10**18) == str(10**18).encode()

    # ── float / Decimal ───────────────────────────────────────────────────────

    def test_float_strips_trailing_zeros(self):
        assert canonical_bytes(1.50) == b"1.5"

    def test_float_integer_value(self):
        """1.0 → '1' (not '1.0')"""
        assert canonical_bytes(1.0) == b"1"

    def test_float_large_integer(self):
        """100.0 → '100' (no scientific notation)"""
        assert canonical_bytes(100.0) == b"100"

    def test_decimal_strips_trailing_zeros(self):
        assert canonical_bytes(decimal.Decimal("1.50")) == b"1.5"

    def test_decimal_no_trailing_zeros(self):
        assert canonical_bytes(decimal.Decimal("1.5")) == b"1.5"

    def test_decimal_whole_number(self):
        assert canonical_bytes(decimal.Decimal("100")) == b"100"

    def test_decimal_sci_notation_normalised(self):
        """Decimal('1E+2') should normalise to '100', not '1E+2'."""
        assert canonical_bytes(decimal.Decimal("1E+2")) == b"100"

    def test_decimal_negative(self):
        assert canonical_bytes(decimal.Decimal("-3.14")) == b"-3.14"

    def test_decimal_zero(self):
        assert canonical_bytes(decimal.Decimal("0")) == b"0"

    def test_decimal_high_precision(self):
        # 1.00000000000 → normalises to 1
        assert canonical_bytes(decimal.Decimal("1.00000000000")) == b"1"

    def test_float_and_decimal_same_canonical(self):
        """float(1.5) and Decimal('1.5') must produce the same bytes."""
        assert canonical_bytes(1.5) == canonical_bytes(decimal.Decimal("1.5"))

    # ── datetime ──────────────────────────────────────────────────────────────

    def test_datetime_naive_utc_format(self):
        dt = datetime.datetime(2024, 1, 15, 9, 30, 0)
        b = canonical_bytes(dt)
        assert b == b"2024-01-15T09:30:00.000000Z"

    def test_datetime_microseconds_preserved(self):
        dt = datetime.datetime(2024, 1, 15, 9, 30, 0, 123456)
        b = canonical_bytes(dt)
        assert b == b"2024-01-15T09:30:00.123456Z"

    def test_datetime_aware_normalised_to_utc(self):
        # +05:30 offset (IST)
        tz_ist = datetime.timezone(datetime.timedelta(hours=5, minutes=30))
        dt_ist = datetime.datetime(2024, 1, 15, 15, 0, 0, tzinfo=tz_ist)
        # 15:00 IST == 09:30 UTC
        b = canonical_bytes(dt_ist)
        assert b == b"2024-01-15T09:30:00.000000Z"

    def test_datetime_utc_aware_unchanged(self):
        dt = datetime.datetime(2024, 6, 1, 12, 0, 0, tzinfo=datetime.timezone.utc)
        b = canonical_bytes(dt)
        assert b == b"2024-06-01T12:00:00.000000Z"

    def test_datetime_distinct_from_date(self):
        """datetime and date with same calendar value must differ."""
        dt  = canonical_bytes(datetime.datetime(2024, 1, 15, 0, 0, 0))
        d   = canonical_bytes(datetime.date(2024, 1, 15))
        assert dt != d

    # ── date ──────────────────────────────────────────────────────────────────

    def test_date_format(self):
        assert canonical_bytes(datetime.date(2024, 1, 15)) == b"2024-01-15"

    # ── time ──────────────────────────────────────────────────────────────────

    def test_time_format(self):
        t = datetime.time(9, 30, 0)
        assert canonical_bytes(t) == b"09:30:00.000000"

    def test_time_microseconds(self):
        t = datetime.time(9, 30, 0, 123456)
        assert canonical_bytes(t) == b"09:30:00.123456"

    # ── bytes / bytearray ─────────────────────────────────────────────────────

    def test_bytes_passthrough(self):
        raw = b"\xde\xad\xbe\xef"
        assert canonical_bytes(raw) == raw

    def test_bytearray_to_bytes(self):
        ba = bytearray(b"\x01\x02\x03")
        assert canonical_bytes(ba) == b"\x01\x02\x03"

    def test_empty_bytes_not_null(self):
        assert canonical_bytes(b"") != canonical_bytes(None)

    # ── str ───────────────────────────────────────────────────────────────────

    def test_str_utf8_encoded(self):
        assert canonical_bytes("hello") == b"hello"

    def test_str_unicode(self):
        assert canonical_bytes("héllo") == "héllo".encode("utf-8")

    def test_str_empty_is_zero_bytes(self):
        assert canonical_bytes("") == b""

    # ── fallback ──────────────────────────────────────────────────────────────

    def test_unknown_type_stringified(self):
        class Weird:
            def __str__(self):
                return "weird"
        assert canonical_bytes(Weird()) == b"weird"


# ─────────────────────────────────────────────────────────────────────────────
# 2.  hash_row
# ─────────────────────────────────────────────────────────────────────────────

class TestHashRow:

    def test_returns_32_bytes(self):
        h = hash_row((1, "foo", None))
        assert isinstance(h, bytes)
        assert len(h) == 32

    def test_deterministic(self):
        row = (42, "Alice", decimal.Decimal("99.50"), None, True)
        assert hash_row(row) == hash_row(row)

    def test_two_separate_calls_identical(self):
        row = (1, "x", datetime.datetime(2024, 1, 1))
        assert hash_row(row) == hash_row(row)

    def test_order_sensitive(self):
        """Swapping columns must produce a different hash."""
        assert hash_row((1, 2)) != hash_row((2, 1))

    def test_null_vs_empty_string_differ(self):
        """NULL and empty-string rows must hash differently."""
        assert hash_row((None,)) != hash_row(("",))

    def test_different_rows_differ(self):
        assert hash_row((1, "a")) != hash_row((1, "b"))

    def test_single_column(self):
        h = hash_row(("only",))
        assert isinstance(h, bytes) and len(h) == 32

    def test_empty_row(self):
        # Edge case: zero columns
        h = hash_row(())
        assert len(h) == 32

    def test_list_same_as_tuple(self):
        assert hash_row([1, "a", None]) == hash_row((1, "a", None))


# ─────────────────────────────────────────────────────────────────────────────
# 3.  MerkleHasher
# ─────────────────────────────────────────────────────────────────────────────

def _make_rows(n: int) -> list[tuple]:
    """Generate n deterministic rows."""
    return [(i, f"name_{i}", decimal.Decimal(str(i * 0.5))) for i in range(n)]


class TestMerkleHasher:

    def test_empty_partition(self):
        h = MerkleHasher()
        root = h.finalize(chunk_id=0, table="T", side="source")
        assert root.row_count == 0
        # Empty partition has a deterministic hash (SHA-256 of b"")
        assert root.merkle_root == hashlib.sha256(b"").hexdigest()

    def test_single_row(self):
        h = MerkleHasher()
        h.add_row((1, "Alice"))
        root = h.finalize(chunk_id=0, table="T", side="source")
        assert root.row_count == 1
        assert len(root.merkle_root) == 64   # SHA-256 hex

    def test_root_deterministic_across_runs(self):
        rows = _make_rows(100)
        def compute():
            h = MerkleHasher()
            h.add_rows(rows)
            return h.finalize(chunk_id=0, table="T", side="source").merkle_root
        assert compute() == compute()

    def test_different_data_different_root(self):
        h1 = MerkleHasher()
        h1.add_rows(_make_rows(50))
        r1 = h1.finalize(0, "T", "source")

        h2 = MerkleHasher()
        h2.add_rows(_make_rows(51))
        r2 = h2.finalize(0, "T", "source")

        assert r1.merkle_root != r2.merkle_root

    def test_group_boundary_exact(self):
        """Exactly 1024 rows — one full group, no partial tail."""
        h = MerkleHasher(leaves_per_group=1024)
        h.add_rows(_make_rows(1024))
        root = h.finalize(0, "T", "source")
        assert root.row_count == 1024

    def test_group_boundary_plus_one(self):
        """1025 rows — one full group + one partial group of 1."""
        h = MerkleHasher(leaves_per_group=1024)
        h.add_rows(_make_rows(1025))
        root = h.finalize(0, "T", "source")
        assert root.row_count == 1025

    def test_partial_tail_group(self):
        """Partial group (1023 rows) must still produce a valid root."""
        h = MerkleHasher(leaves_per_group=1024)
        h.add_rows(_make_rows(1023))
        root = h.finalize(0, "T", "source")
        assert root.row_count == 1023
        assert len(root.merkle_root) == 64

    def test_two_groups_different_from_one_group(self):
        """Root of 2048 rows ≠ root of 1024 rows even if first halves match."""
        rows = _make_rows(2048)
        h_full = MerkleHasher(leaves_per_group=1024)
        h_full.add_rows(rows)
        r_full = h_full.finalize(0, "T", "source")

        h_half = MerkleHasher(leaves_per_group=1024)
        h_half.add_rows(rows[:1024])
        r_half = h_half.finalize(0, "T", "source")

        assert r_full.merkle_root != r_half.merkle_root

    def test_reset_via_finalize(self):
        """finalize() resets the hasher for reuse."""
        h = MerkleHasher()
        h.add_rows(_make_rows(10))
        r1 = h.finalize(0, "T", "source")

        # Reuse — should behave as a fresh hasher
        h.add_rows(_make_rows(10))
        r2 = h.finalize(1, "T", "source")

        assert r1.merkle_root == r2.merkle_root  # same data → same root

    def test_explicit_reset(self):
        h = MerkleHasher()
        h.add_rows(_make_rows(5))
        h.reset()
        assert h.row_count == 0
        root = h.finalize(0, "T", "source")
        assert root.row_count == 0

    def test_pk_bounds_stored(self):
        h = MerkleHasher()
        h.add_row((1, "a"))
        root = h.finalize(chunk_id=3, table="HR.EMP", side="target",
                          pk_min=1000, pk_max=1999)
        assert root.rows_pk_min == 1000
        assert root.rows_pk_max == 1999

    def test_column_signature_stored(self):
        h = MerkleHasher()
        h.add_row((1,))
        cols = ["id", "name", "salary"]
        root = h.finalize(0, "T", "source", column_names=cols)
        expected_sig = hashlib.sha256(",".join(cols).encode("utf-8")).hexdigest()
        assert root.column_signature == expected_sig

    def test_no_column_signature_when_not_provided(self):
        h = MerkleHasher()
        h.add_row((1,))
        root = h.finalize(0, "T", "source")
        assert root.column_signature == ""

    def test_custom_leaves_per_group(self):
        h = MerkleHasher(leaves_per_group=4)
        h.add_rows(_make_rows(9))  # 2 full groups (4+4) + 1 partial (1)
        root = h.finalize(0, "T", "source")
        assert root.row_count == 9

    def test_invalid_leaves_per_group(self):
        with pytest.raises(ValueError):
            MerkleHasher(leaves_per_group=0)

    def test_add_rows_generator(self):
        """add_rows() must consume generators, not just lists."""
        rows = _make_rows(20)
        h1 = MerkleHasher()
        h1.add_rows(iter(rows))
        r1 = h1.finalize(0, "T", "source")

        h2 = MerkleHasher()
        h2.add_rows(rows)
        r2 = h2.finalize(0, "T", "source")

        assert r1.merkle_root == r2.merkle_root

    def test_metadata_fields(self):
        h = MerkleHasher()
        h.add_row((1,))
        root = h.finalize(chunk_id=7, table="SALES.ORDERS", side="target")
        assert root.chunk_id == "7"
        assert root.table == "SALES.ORDERS"
        assert root.side == "target"
        assert root.leaves_per_group == 1024
        assert root.computed_at != ""


# ─────────────────────────────────────────────────────────────────────────────
# 4.  compute_table_root
# ─────────────────────────────────────────────────────────────────────────────

def _make_root(chunk_id: int, root_hex: str, row_count: int = 100) -> PartitionRoot:
    return PartitionRoot(
        chunk_id=str(chunk_id), table="T", side="source",
        row_count=row_count, merkle_root=root_hex,
    )


class TestComputeTableRoot:

    def test_empty_list_returns_empty_string(self):
        assert compute_table_root([]) == ""

    def test_single_partition(self):
        r = _make_root(0, "a" * 64)
        table_root = compute_table_root([r])
        assert len(table_root) == 64

    def test_deterministic(self):
        roots = [_make_root(i, hashlib.sha256(str(i).encode()).hexdigest()) for i in range(8)]
        assert compute_table_root(roots) == compute_table_root(roots)

    def test_order_independent(self):
        """Table root is stable regardless of partition processing order."""
        roots = [_make_root(i, hashlib.sha256(str(i).encode()).hexdigest()) for i in range(4)]
        r_fwd = compute_table_root(roots)
        r_rev = compute_table_root(list(reversed(roots)))
        assert r_fwd == r_rev

    def test_different_roots_different_table_root(self):
        roots_a = [_make_root(0, "a" * 64), _make_root(1, "b" * 64)]
        roots_b = [_make_root(0, "a" * 64), _make_root(1, "c" * 64)]  # chunk 1 differs
        assert compute_table_root(roots_a) != compute_table_root(roots_b)


# ─────────────────────────────────────────────────────────────────────────────
# 5.  compare_roots
# ─────────────────────────────────────────────────────────────────────────────

def _build_roots(n_rows: int, chunk_id: int = 0, side: str = "source") -> PartitionRoot:
    """Build a real PartitionRoot from synthetic rows."""
    h = MerkleHasher()
    h.add_rows(_make_rows(n_rows))
    return h.finalize(chunk_id=chunk_id, table="HR.EMPLOYEES", side=side)


class TestCompareRoots:

    def test_identical_data_matches(self):
        rows = _make_rows(50)
        h_src = MerkleHasher()
        h_src.add_rows(rows)
        src = h_src.finalize(0, "HR.EMPLOYEES", "source")

        h_tgt = MerkleHasher()
        h_tgt.add_rows(rows)
        tgt = h_tgt.finalize(0, "HR.EMPLOYEES", "target")

        report = compare_roots([src], [tgt], table="HR.EMPLOYEES")
        assert report.match is True
        assert report.table_root_source == report.table_root_target
        assert report.row_count_source == 50
        assert report.row_count_target == 50
        assert len(report.partitions) == 1
        assert report.partitions[0].match is True

    def test_different_data_mismatches(self):
        src = _build_roots(100, 0, "source")
        tgt = _build_roots(101, 0, "target")  # one extra row → different root

        report = compare_roots([src], [tgt], table="HR.EMPLOYEES")
        assert report.match is False
        assert report.partitions[0].match is False

    def test_multi_partition_all_match(self):
        src_roots = []
        tgt_roots = []
        for i in range(4):
            rows = _make_rows(100)
            h_s = MerkleHasher(); h_s.add_rows(rows); src_roots.append(h_s.finalize(i, "T", "source"))
            h_t = MerkleHasher(); h_t.add_rows(rows); tgt_roots.append(h_t.finalize(i, "T", "target"))

        report = compare_roots(src_roots, tgt_roots, table="T")
        assert report.match is True
        assert all(p.match for p in report.partitions)

    def test_multi_partition_one_mismatch(self):
        src_roots = []
        tgt_roots = []
        for i in range(4):
            rows = _make_rows(100)
            h_s = MerkleHasher(); h_s.add_rows(rows); src_roots.append(h_s.finalize(i, "T", "source"))
            # Chunk 2 target gets different rows
            tgt_rows = _make_rows(99) if i == 2 else rows
            h_t = MerkleHasher(); h_t.add_rows(tgt_rows); tgt_roots.append(h_t.finalize(i, "T", "target"))

        report = compare_roots(src_roots, tgt_roots, table="T")
        assert report.match is False
        mismatched = [p for p in report.partitions if not p.match]
        assert len(mismatched) == 1
        assert mismatched[0].chunk_id == "2"

    def test_missing_target_partition(self):
        """Source has a partition that target doesn't — should be mismatch."""
        src = _build_roots(50, 0, "source")
        report = compare_roots([src], [], table="T")
        assert report.match is False
        assert report.row_count_target == 0

    def test_missing_source_partition(self):
        tgt = _build_roots(50, 0, "target")
        report = compare_roots([], [tgt], table="T")
        assert report.match is False

    def test_empty_both_sides(self):
        report = compare_roots([], [], table="T")
        assert report.match is False   # no data = can't prove correctness
        assert report.table_root_source == ""
        assert report.table_root_target == ""

    def test_report_has_table_name(self):
        src = _build_roots(10, 0, "source")
        tgt = _build_roots(10, 0, "target")
        report = compare_roots([src], [tgt], table="SCHEMA.TABLE_X")
        assert report.table == "SCHEMA.TABLE_X"

    def test_elapsed_sec_populated(self):
        src = _build_roots(10, 0, "source")
        tgt = _build_roots(10, 0, "target")
        report = compare_roots([src], [tgt])
        assert report.elapsed_sec >= 0

    def test_row_counts_aggregated(self):
        src_roots = [_build_roots(30, i, "source") for i in range(3)]
        tgt_roots = [_build_roots(30, i, "target") for i in range(3)]
        report = compare_roots(src_roots, tgt_roots)
        assert report.row_count_source == 90
        assert report.row_count_target == 90


# ─────────────────────────────────────────────────────────────────────────────
# 6.  Persistence — save_roots / load_roots
# ─────────────────────────────────────────────────────────────────────────────

class TestPersistence:

    def test_save_and_load_roundtrip(self, tmp_path):
        roots = [_build_roots(20, i, "source") for i in range(3)]
        path = tmp_path / "source_roots.json"
        save_roots(roots, path)
        loaded = load_roots(path)
        assert len(loaded) == 3
        for orig, back in zip(roots, loaded):
            assert orig.chunk_id      == back.chunk_id
            assert orig.merkle_root   == back.merkle_root
            assert orig.row_count     == back.row_count
            assert orig.table         == back.table
            assert orig.side          == back.side

    def test_load_nonexistent_returns_empty_list(self, tmp_path):
        result = load_roots(tmp_path / "no_such_file.json")
        assert result == []

    def test_saved_json_is_valid(self, tmp_path):
        roots = [_build_roots(5, 0, "target")]
        path = tmp_path / "roots.json"
        save_roots(roots, path)
        data = json.loads(path.read_text("utf-8"))
        assert isinstance(data, list)
        assert "merkle_root" in data[0]

    def test_creates_parent_dirs(self, tmp_path):
        deep_path = tmp_path / "a" / "b" / "c" / "roots.json"
        save_roots([], deep_path)
        assert deep_path.exists()

    def test_pk_bounds_preserved(self, tmp_path):
        h = MerkleHasher()
        h.add_row((1,))
        root = h.finalize(0, "T", "source", pk_min=100, pk_max=200)
        path = tmp_path / "r.json"
        save_roots([root], path)
        back = load_roots(path)[0]
        assert back.rows_pk_min == 100
        assert back.rows_pk_max == 200

    def test_column_signature_preserved(self, tmp_path):
        h = MerkleHasher()
        h.add_row((1,))
        cols = ["id", "name"]
        root = h.finalize(0, "T", "source", column_names=cols)
        path = tmp_path / "r.json"
        save_roots([root], path)
        back = load_roots(path)[0]
        assert back.column_signature == root.column_signature


# ─────────────────────────────────────────────────────────────────────────────
# 7.  save_compare_report
# ─────────────────────────────────────────────────────────────────────────────

class TestSaveCompareReport:

    def _build_report(self, match: bool):
        rows = _make_rows(20)
        h_s = MerkleHasher(); h_s.add_rows(rows); src = h_s.finalize(0, "HR.EMPLOYEES", "source")
        if match:
            h_t = MerkleHasher(); h_t.add_rows(rows); tgt = h_t.finalize(0, "HR.EMPLOYEES", "target")
        else:
            h_t = MerkleHasher(); h_t.add_rows(_make_rows(19)); tgt = h_t.finalize(0, "HR.EMPLOYEES", "target")
        return compare_roots([src], [tgt], table="HR.EMPLOYEES")

    def test_files_created(self, tmp_path):
        report = self._build_report(match=True)
        json_path, html_path = save_compare_report(report, tmp_path / "05_validation")
        assert json_path.exists()
        assert html_path.exists()

    def test_json_parseable(self, tmp_path):
        report = self._build_report(match=True)
        json_path, _ = save_compare_report(report, tmp_path)
        data = json.loads(json_path.read_text("utf-8"))
        assert "match" in data
        assert "partitions" in data

    def test_json_match_true(self, tmp_path):
        report = self._build_report(match=True)
        json_path, _ = save_compare_report(report, tmp_path)
        data = json.loads(json_path.read_text("utf-8"))
        assert data["match"] is True

    def test_json_match_false(self, tmp_path):
        report = self._build_report(match=False)
        json_path, _ = save_compare_report(report, tmp_path)
        data = json.loads(json_path.read_text("utf-8"))
        assert data["match"] is False

    def test_html_contains_match_label(self, tmp_path):
        report = self._build_report(match=True)
        _, html_path = save_compare_report(report, tmp_path)
        html = html_path.read_text("utf-8")
        assert "MATCH" in html

    def test_html_contains_mismatch_label(self, tmp_path):
        report = self._build_report(match=False)
        _, html_path = save_compare_report(report, tmp_path)
        html = html_path.read_text("utf-8")
        assert "MISMATCH" in html

    def test_html_contains_table_name(self, tmp_path):
        report = self._build_report(match=True)
        _, html_path = save_compare_report(report, tmp_path)
        html = html_path.read_text("utf-8")
        assert "HR.EMPLOYEES" in html

    def test_creates_validation_dir(self, tmp_path):
        report = self._build_report(match=True)
        vdir = tmp_path / "deep" / "05_validation"
        save_compare_report(report, vdir)
        assert vdir.is_dir()

    def test_json_row_counts(self, tmp_path):
        report = self._build_report(match=True)
        json_path, _ = save_compare_report(report, tmp_path)
        data = json.loads(json_path.read_text("utf-8"))
        assert data["row_count_source"] == 20
        assert data["row_count_target"] == 20


# ─────────────────────────────────────────────────────────────────────────────
# 7.5 save_divergence_csvs — per-partition drill-down on mismatch
# ─────────────────────────────────────────────────────────────────────────────


class TestSaveDivergenceCSVs:
    """
    These tests guard against the v1.1 bug where the engine's divergence-export
    code referenced fields that PartitionCompare doesn't have (chunk_index,
    source_root, target_root, pk_min, etc.).  The result was that every Merkle
    mismatch silently failed to produce per-partition drill-down CSVs — the
    exact moment when engineers most needed them.

    Each test below exercises a different shape of mismatch so future
    refactors of PartitionCompare / PartitionRoot fields immediately surface
    here instead of in a customer's first failed migration.
    """

    def _root(self, rows, chunk_id, side, *, table="public.t",
              pk_min=None, pk_max=None, columns=None):
        h = MerkleHasher()
        h.add_rows(rows)
        return h.finalize(
            chunk_id=chunk_id,
            table=table,
            side=side,
            pk_min=pk_min,
            pk_max=pk_max,
            column_names=columns or [],
        )

    def _make_pair(self, src_rows, tgt_rows, chunk_id=0, **root_kw):
        src = self._root(src_rows, chunk_id, "source", **root_kw)
        tgt = self._root(tgt_rows, chunk_id, "target", **root_kw)
        return src, tgt

    # ── No-op when the report matches ───────────────────────────────────────

    def test_returns_empty_list_when_report_matches(self, tmp_path):
        rows = [(1, "a"), (2, "b")]
        src, tgt = self._make_pair(rows, rows)
        report = compare_roots([src], [tgt], table="public.t")
        assert save_divergence_csvs([src], [tgt], report, tmp_path) == []

    def test_no_divergence_dir_when_report_matches(self, tmp_path):
        rows = [(1, "a")]
        src, tgt = self._make_pair(rows, rows)
        report = compare_roots([src], [tgt], table="public.t")
        save_divergence_csvs([src], [tgt], report, tmp_path)
        assert not (tmp_path / "divergence").exists()

    # ── One CSV per mismatched partition ────────────────────────────────────

    def test_one_csv_per_mismatched_partition(self, tmp_path):
        src1, tgt1 = self._make_pair([(1, "a")], [(1, "DIFFERENT")], chunk_id=0)
        src2, tgt2 = self._make_pair([(2, "b")], [(2, "b")],         chunk_id=1)
        src3, tgt3 = self._make_pair([(3, "c")], [(3, "X")],         chunk_id=2)
        report = compare_roots([src1, src2, src3], [tgt1, tgt2, tgt3])
        written = save_divergence_csvs(
            [src1, src2, src3], [tgt1, tgt2, tgt3], report, tmp_path,
        )
        # Chunks 0 and 2 diverged; chunk 1 matched
        assert len(written) == 2
        names = sorted(p.name for p in written)
        assert names == ["chunk_00000.csv", "chunk_00002.csv"]

    def test_csv_filename_is_zero_padded_for_numeric_chunk_id(self, tmp_path):
        src, tgt = self._make_pair([(1,)], [(2,)], chunk_id=7)
        report = compare_roots([src], [tgt])
        written = save_divergence_csvs([src], [tgt], report, tmp_path)
        assert written[0].name == "chunk_00007.csv"

    def test_csv_filename_falls_back_for_non_numeric_chunk_id(self, tmp_path):
        # Some connectors emit string chunk_ids like "p_2024_q1"
        src, tgt = self._make_pair([(1,)], [(2,)], chunk_id="p_2024_q1")
        report = compare_roots([src], [tgt])
        written = save_divergence_csvs([src], [tgt], report, tmp_path)
        assert written[0].name == "chunk_p_2024_q1.csv"

    # ── CSV contents — headers + values from PartitionRoot lookup ───────────

    def test_csv_has_eleven_column_header(self, tmp_path):
        src, tgt = self._make_pair([(1, "a")], [(1, "X")])
        report = compare_roots([src], [tgt])
        written = save_divergence_csvs([src], [tgt], report, tmp_path)
        import csv as _csv
        with open(written[0], encoding="utf-8") as fh:
            header = next(_csv.reader(fh))
        assert header == [
            "chunk_id",
            "source_root",
            "target_root",
            "source_row_count",
            "target_row_count",
            "source_pk_min",
            "source_pk_max",
            "target_pk_min",
            "target_pk_max",
            "source_column_signature",
            "target_column_signature",
        ]

    def test_csv_row_uses_partition_root_hashes(self, tmp_path):
        src, tgt = self._make_pair(
            [(1, "a")], [(1, "X")],
            pk_min=1, pk_max=1, columns=["id", "name"],
        )
        report = compare_roots([src], [tgt])
        written = save_divergence_csvs([src], [tgt], report, tmp_path)
        import csv as _csv
        with open(written[0], encoding="utf-8") as fh:
            rows = list(_csv.DictReader(fh))
        row = rows[0]
        assert row["source_root"] == src.merkle_root
        assert row["target_root"] == tgt.merkle_root
        # Mismatching roots — same data was NOT fed to both hashers
        assert row["source_root"] != row["target_root"]
        # Row counts come from PartitionCompare, not PartitionRoot
        assert row["source_row_count"] == "1"
        assert row["target_row_count"] == "1"
        # PK bounds come through the lookup
        assert row["source_pk_min"] == "1"
        assert row["source_pk_max"] == "1"
        # Column signatures travel through too
        assert row["source_column_signature"] == src.column_signature
        assert row["source_column_signature"] != ""

    # ── Row-count mismatch — handle missing-on-one-side correctly ───────────

    def test_handles_partition_only_on_source(self, tmp_path):
        src_only = self._root([(1, "a"), (2, "b")], chunk_id=0, side="source")
        # No target root for chunk 0 — simulates a partition that never
        # finished loading
        report = compare_roots([src_only], [], table="public.t")
        written = save_divergence_csvs([src_only], [], report, tmp_path)
        assert len(written) == 1
        import csv as _csv
        with open(written[0], encoding="utf-8") as fh:
            row = next(_csv.DictReader(fh))
        assert row["source_root"] == src_only.merkle_root
        assert row["target_root"] == ""             # blank — no target root
        assert row["source_row_count"] == "2"
        assert row["target_row_count"] == "0"

    def test_handles_partition_only_on_target(self, tmp_path):
        tgt_only = self._root([(1, "a")], chunk_id=0, side="target")
        report = compare_roots([], [tgt_only], table="public.t")
        written = save_divergence_csvs([], [tgt_only], report, tmp_path)
        assert len(written) == 1
        import csv as _csv
        with open(written[0], encoding="utf-8") as fh:
            row = next(_csv.DictReader(fh))
        assert row["source_root"] == ""
        assert row["target_root"] == tgt_only.merkle_root

    # ── Idempotency / output location ───────────────────────────────────────

    def test_files_land_in_divergence_subdir(self, tmp_path):
        src, tgt = self._make_pair([(1,)], [(2,)])
        report = compare_roots([src], [tgt])
        written = save_divergence_csvs([src], [tgt], report, tmp_path)
        assert (tmp_path / "divergence").is_dir()
        assert written[0].parent == tmp_path / "divergence"


# ─────────────────────────────────────────────────────────────────────────────
# 8.  License gate
# ─────────────────────────────────────────────────────────────────────────────

class TestLicenseGate:

    def test_merkle_free_for_everyone(self):
        # Licensing removed — Merkle validation is available on every install.
        from core.license import License, Plan
        lic = License(plan=Plan.HOBBY)
        assert lic.can_use_merkle_validation() is True

    def test_pro_can_use_merkle(self):
        from core.license import License, Plan
        lic = License(plan=Plan.PRO, valid=True)
        assert lic.can_use_merkle_validation() is True

    def test_enterprise_can_use_merkle(self):
        from core.license import License, Plan
        lic = License(plan=Plan.ENTERPRISE, valid=True)
        assert lic.can_use_merkle_validation() is True

    def test_checksum_validation_free_for_everyone(self):
        """Licensing removed — checksum validation is available to all."""
        from core.license import License, Plan
        lic = License(plan=Plan.HOBBY)
        assert lic.can_use_checksum_validation() is True

    def test_pro_has_merkle_and_checksum(self):
        from core.license import License, Plan
        lic = License(plan=Plan.PRO, valid=True)
        assert lic.can_use_merkle_validation() is True
        assert lic.can_use_checksum_validation() is True


# ─────────────────────────────────────────────────────────────────────────────
# 9.  column_signature helper
# ─────────────────────────────────────────────────────────────────────────────

class TestColumnSignature:

    def test_deterministic(self):
        cols = ["id", "name", "salary"]
        assert column_signature(cols) == column_signature(cols)

    def test_order_sensitive(self):
        """Column order change must produce different signature."""
        assert column_signature(["a", "b"]) != column_signature(["b", "a"])

    def test_different_columns_differ(self):
        assert column_signature(["id", "name"]) != column_signature(["id", "email"])

    def test_returns_64_char_hex(self):
        sig = column_signature(["id"])
        assert len(sig) == 64
        assert all(c in "0123456789abcdef" for c in sig)


# ─────────────────────────────────────────────────────────────────────────────
# 10.  Performance smoke test
# ─────────────────────────────────────────────────────────────────────────────

class TestPerformance:

    def test_100k_rows_under_10_seconds(self):
        """
        100k rows should hash comfortably under 10 seconds on any developer machine.
        The spec target for full verification of 100M rows is < 60s; 100k in < 10s
        leaves a 100× headroom buffer.
        """
        import time
        n = 100_000
        rows = [(i, f"name_{i}", i * 1.5, None, True) for i in range(n)]

        t0 = time.perf_counter()
        h = MerkleHasher()
        h.add_rows(rows)
        root = h.finalize(chunk_id=0, table="PERF_TEST", side="source")
        elapsed = time.perf_counter() - t0

        assert root.row_count == n
        assert elapsed < 10.0, f"Hashing {n} rows took {elapsed:.2f}s (expected < 10s)"
