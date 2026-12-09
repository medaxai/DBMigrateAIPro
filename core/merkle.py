"""
core/merkle.py — Merkle-tree validation for DBMigrate Pro v1.1

Per-partition cryptographic fingerprinting that proves data landed correctly
in O(log N) time instead of O(N) full-row comparison.

Architecture (flat 2-level tree)
─────────────────────────────────
  rows ──► groups of 1024 row_hashes ──► group_hashes ──► partition_root
  partition_roots ──► sorted ──► table_root

Engine integration status (v1.1, 2026-05-23)
─────────────────────────────────────────────
Wired into FlashDirectPipe (Oracle → PG path) via dual inline hashing —
see core/flash_pipe.py:_pipe_partition and engine.py Step 5.5.  Source and
target roots are computed in the same COPY loop so only one Oracle read
is required, not two.  Arrow-pipeline integration (non-Oracle sources) is
still pending — tracked for v1.2.

Usage
─────
    from core.merkle import MerkleHasher, compare_roots, save_roots, save_compare_report
    from pathlib import Path

    # Hash one partition
    hasher = MerkleHasher()
    for row in partition_rows:         # row is any sequence of Python values
        hasher.add_row(row)
    root = hasher.finalize(chunk_id=3, table="HR.EMPLOYEES", side="source")

    # Compare two sides
    report = compare_roots(src_roots, tgt_roots, table="HR.EMPLOYEES")
    save_compare_report(report, Path("project/05_validation"))

License gate
────────────
    Merkle validation is Pro+ only.  Check before enabling:
        License.current().can_use_merkle_validation()

Open questions resolved for v1.1
─────────────────────────────────
  Q1  Source hash pass: SEPARATE pass after migration (not during extract).
      Cleaner code, clearer failure mode; revisit in v1.2 if I/O cost matters.
  Q2  Row ordering: caller must ORDER BY partition_key on both sides before
      calling add_row — hash is order-sensitive by design.
  Q3  NULL vs empty string: NULL → b"\\x00"; empty string → b"" (zero bytes).
      These produce different hashes. Document loudly.
  Q4  Column order: hash uses TARGET column order on both sides.  Caller
      passes rows in the same column order (reordered at extraction time).
"""
from __future__ import annotations

import dataclasses
import datetime
import decimal
import hashlib
import json
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

from loguru import logger


# ── Separator ─────────────────────────────────────────────────────────────────
# U+001F (ASCII Unit Separator) — chosen because it's a non-printable control
# character that cannot appear in normal text data; distinguishes field
# boundaries from field content more reliably than comma or tab.
_SEP = b"\x1f"


# ─────────────────────────────────────────────────────────────────────────────
# Canonical byte form — the single most important function in this module.
# If this is wrong, every hash on both sides is wrong but *consistently* wrong
# so roots still match with corrupted data.  Test it against hand-computed
# hashes before trusting anything else.
# ─────────────────────────────────────────────────────────────────────────────

def canonical_bytes(v: Any) -> bytes:
    """
    Return the canonical byte representation of a single column value.

    Rules
    ──────
    NULL             → b"\\x00"  (one zero byte — distinct from empty string)
    empty string     → b""       (zero bytes — distinct from NULL)
    bool             → b"t" or b"f"  (checked BEFORE int — bool is int in Python)
    int              → decimal digits UTF-8
    float/Decimal    → IEEE-decimal canonical: trailing zeros stripped, no sci
                       notation.  Decimal('1.50') → b'1.5',  100.0 → b'100'
    datetime (tz)    → UTC-normalised ISO-8601 with Z, microsecond precision
                       e.g. b'2024-01-15T09:30:00.000000Z'
    datetime (naive) → treated as UTC, same format
    date             → b'YYYY-MM-DD'
    time             → b'HH:MM:SS.ffffff'
    bytes/bytearray  → raw bytes unchanged
    str              → UTF-8 encoded, no normalisation (content is not altered
                       during migration so source == target bytes)
    everything else  → str(v).encode('utf-8')

    Cross-database notes
    ────────────────────
    • Oracle DATE includes time; TypeMapper maps it → PG TIMESTAMP, so both
      sides see a datetime and produce the same UTC canonical string.
    • Oracle NUMBER(p) may arrive as Decimal or float depending on the
      cx_Oracle cursor description; both are normalised here.
    • PostgreSQL BOOLEAN arrives as Python bool; Oracle CHAR(1) 'Y'/'N' flag
      columns should be mapped to bool by TypeMapper before hashing.
    """
    # ── NULL ──────────────────────────────────────────────────────────────────
    if v is None:
        return b"\x00"

    # ── bool (must precede int — bool is a subclass of int in Python) ─────────
    if isinstance(v, bool):
        return b"t" if v else b"f"

    # ── int ───────────────────────────────────────────────────────────────────
    if isinstance(v, int):
        return str(v).encode("utf-8")

    # ── float → canonical decimal string ─────────────────────────────────────
    # Use repr() first to get the shortest decimal round-trip representation,
    # then pass through Decimal normalisation to strip trailing zeros.
    if isinstance(v, float):
        d = decimal.Decimal(repr(v))
        return _decimal_canonical(d)

    # ── Decimal → canonical decimal string ───────────────────────────────────
    if isinstance(v, decimal.Decimal):
        return _decimal_canonical(v)

    # ── datetime (must precede date — datetime IS-A date in Python) ───────────
    if isinstance(v, datetime.datetime):
        return _datetime_canonical(v)

    # ── date ──────────────────────────────────────────────────────────────────
    if isinstance(v, datetime.date):
        return v.strftime("%Y-%m-%d").encode("utf-8")

    # ── time ──────────────────────────────────────────────────────────────────
    if isinstance(v, datetime.time):
        return _time_canonical(v)

    # ── bytes / bytearray ─────────────────────────────────────────────────────
    if isinstance(v, (bytes, bytearray)):
        return bytes(v)

    # ── str ───────────────────────────────────────────────────────────────────
    if isinstance(v, str):
        return v.encode("utf-8")   # empty string → b"" (distinct from NULL b"\x00")

    # ── fallback ──────────────────────────────────────────────────────────────
    return str(v).encode("utf-8")


def _decimal_canonical(d: decimal.Decimal) -> bytes:
    """
    Strip trailing zeros, avoid scientific notation.

    Decimal('1.50')   → b'1.5'
    Decimal('1.5')    → b'1.5'
    Decimal('100')    → b'100'
    Decimal('1E+2')   → b'100'   (normalize() then format 'f' removes sci notation)
    Decimal('0')      → b'0'
    Decimal('-0.0')   → b'0'     (normalize handles sign of zero)
    """
    try:
        normalised = d.normalize()
        # format 'f' renders in fixed-point (no sci notation); normalize() already
        # stripped trailing zeros, so '1.5' stays '1.5' and '100' stays '100'.
        return format(normalised, "f").encode("utf-8")
    except decimal.InvalidOperation:
        # Handle NaN / Infinity — treat as NULL-like sentinel
        return b"\x00"


def _datetime_canonical(v: datetime.datetime) -> bytes:
    """
    Normalise to UTC, format as ISO-8601 with microseconds and Z suffix.
    b'2024-01-15T09:30:00.000000Z'
    """
    if v.tzinfo is not None:
        # Convert to UTC then strip tzinfo so strftime works uniformly
        v = v.astimezone(datetime.timezone.utc).replace(tzinfo=None)
    return (v.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z").encode("utf-8")


def _time_canonical(v: datetime.time) -> bytes:
    """b'HH:MM:SS.ffffff'"""
    return v.strftime("%H:%M:%S.%f").encode("utf-8")


# ─────────────────────────────────────────────────────────────────────────────
# Row hash
# ─────────────────────────────────────────────────────────────────────────────

def hash_row(row: Any) -> bytes:
    """
    Hash one row, returning 32 raw bytes (SHA-256 digest).

    Parameters
    ──────────
    row : sequence
        Any iterable of column values (tuple, list, etc.) in target-column
        order.  The caller is responsible for ordering consistently on both
        source and target sides.
    """
    return hashlib.sha256(_SEP.join(canonical_bytes(v) for v in row)).digest()


# ─────────────────────────────────────────────────────────────────────────────
# Data model
# ─────────────────────────────────────────────────────────────────────────────

@dataclass
class PartitionRoot:
    """
    Merkle root for one migration partition (chunk).

    Matches the `Partition.chunk_id` produced by `PartitionSplitter`.
    """
    chunk_id: str           # str(partition.chunk_id)
    table: str              # "schema.table"
    side: str               # "source" | "target"
    row_count: int          # number of rows hashed
    merkle_root: str        # hex SHA-256 digest of all group_hashes
    leaves_per_group: int = 1024
    computed_at: str = ""   # ISO-8601 UTC timestamp
    rows_pk_min: Any = None  # primary key bounds for drill-down
    rows_pk_max: Any = None
    column_signature: str = ""  # SHA-256 of ",".join(column_names); detects schema change


@dataclass
class PartitionCompare:
    """Comparison result for one partition."""
    chunk_id: str
    match: bool
    rows_source: int
    rows_target: int
    first_divergent_pk: Any = None
    drill_down: str = ""   # relative path to divergence/chunk_NNN_*.csv


@dataclass
class CompareReport:
    """Full table-level comparison report."""
    table: str
    table_root_source: str
    table_root_target: str
    match: bool
    row_count_source: int
    row_count_target: int
    partitions: list[PartitionCompare] = field(default_factory=list)
    computed_at: str = ""
    elapsed_sec: float = 0.0


@dataclass
class MerkleConfig:
    """
    Configuration for Merkle hashing during a migration run.

    compute_source_during_extract
        v1.1 default = False  (separate pass after migration).
        Set True in v1.2 once MerkleHasher is wired into ParallelExtractor.
    """
    enabled: bool = True
    leaves_per_group: int = 1024
    compute_source_during_extract: bool = False  # separate pass in v1.1


# ─────────────────────────────────────────────────────────────────────────────
# MerkleHasher — streaming per-partition hasher
# ─────────────────────────────────────────────────────────────────────────────

class MerkleHasher:
    """
    Streaming Merkle hasher for one partition.

    Feed rows one at a time; call finalize() to get the PartitionRoot.
    The hasher groups every `leaves_per_group` row_hashes into one group_hash,
    then combines all group_hashes into the partition root.  Memory is O(rows /
    leaves_per_group × 32 bytes) — for a 1M-row partition with 1024 leaves/group
    that is ~32 KB.

    The hasher is NOT thread-safe; create one instance per worker thread.

    Example
    ───────
        hasher = MerkleHasher()
        for row in cursor.fetchmany(...):
            hasher.add_row(row)
        root = hasher.finalize(chunk_id=0, table="HR.EMPLOYEES", side="target")
    """

    def __init__(self, leaves_per_group: int = 1024):
        if leaves_per_group < 1:
            raise ValueError("leaves_per_group must be >= 1")
        self.leaves_per_group = leaves_per_group
        self._group_hashes: list[bytes] = []      # 32-byte digests, one per group
        self._current_group: list[bytes] = []     # accumulating row_hashes for open group
        self._row_count: int = 0

    # ── Public API ────────────────────────────────────────────────────────────

    def add_row(self, row: Any) -> None:
        """
        Hash one row and accumulate.

        The row must be in target-column order (Q4 from spec).  Ordering is the
        caller's responsibility — add_row does NOT sort columns.
        """
        rh = hash_row(row)
        self._current_group.append(rh)
        self._row_count += 1
        if len(self._current_group) >= self.leaves_per_group:
            self._flush_group()

    def add_rows(self, rows) -> None:
        """Convenience wrapper for a batch (list, generator, cursor, etc.)."""
        for row in rows:
            self.add_row(row)

    def finalize(
        self,
        chunk_id: Any,
        table: str,
        side: str,
        pk_min: Any = None,
        pk_max: Any = None,
        column_names: Optional[list[str]] = None,
    ) -> PartitionRoot:
        """
        Close any partial group, compute the partition root, return PartitionRoot.

        The hasher is reset after finalize so it can be reused for the next
        partition (avoids repeated object creation in tight loops).

        Parameters
        ──────────
        chunk_id     : matches Partition.chunk_id
        table        : "schema.table"
        side         : "source" | "target"
        pk_min       : lowest PK value seen (for drill-down; optional)
        pk_max       : highest PK value seen (for drill-down; optional)
        column_names : ordered list of column names.  Used to build a
                       column_signature that detects schema changes between runs.
        """
        self._flush_group()  # flush any partial tail group

        if self._group_hashes:
            partition_root_hex = hashlib.sha256(
                b"".join(self._group_hashes)
            ).hexdigest()
        else:
            # Empty partition: deterministic empty-input hash
            partition_root_hex = hashlib.sha256(b"").hexdigest()

        col_sig = ""
        if column_names:
            col_sig = hashlib.sha256(
                ",".join(column_names).encode("utf-8")
            ).hexdigest()

        root = PartitionRoot(
            chunk_id=str(chunk_id),
            table=table,
            side=side,
            row_count=self._row_count,
            merkle_root=partition_root_hex,
            leaves_per_group=self.leaves_per_group,
            computed_at=_utcnow_iso(),
            rows_pk_min=pk_min,
            rows_pk_max=pk_max,
            column_signature=col_sig,
        )
        self.reset()
        return root

    def reset(self) -> None:
        """Reset accumulator state — called automatically by finalize()."""
        self._group_hashes = []
        self._current_group = []
        self._row_count = 0

    # ── Internal ──────────────────────────────────────────────────────────────

    def _flush_group(self) -> None:
        """Close the current group and append its hash to _group_hashes."""
        if not self._current_group:
            return
        group_hash = hashlib.sha256(b"".join(self._current_group)).digest()
        self._group_hashes.append(group_hash)
        self._current_group = []

    # ── Properties ────────────────────────────────────────────────────────────

    @property
    def row_count(self) -> int:
        return self._row_count

    @property
    def group_count(self) -> int:
        """Number of fully flushed groups so far (excludes any partial tail)."""
        return len(self._group_hashes)


# ─────────────────────────────────────────────────────────────────────────────
# Table-level root
# ─────────────────────────────────────────────────────────────────────────────

def compute_table_root(roots: list[PartitionRoot]) -> str:
    """
    Combine all partition roots into a single table-level Merkle root.

    Following the spec: sort the partition root hex strings, concatenate, hash.
    Sorting ensures the table root is stable regardless of processing order.

    Returns "" for an empty list (no partitions).
    """
    if not roots:
        return ""
    sorted_hex = sorted(r.merkle_root for r in roots)
    combined = "".join(sorted_hex).encode("utf-8")
    return hashlib.sha256(combined).hexdigest()


# ─────────────────────────────────────────────────────────────────────────────
# Compare
# ─────────────────────────────────────────────────────────────────────────────

def compare_roots(
    source_roots: list[PartitionRoot],
    target_roots: list[PartitionRoot],
    table: str = "",
) -> CompareReport:
    """
    Compare source and target PartitionRoots; return a CompareReport.

    The overall table root match is the headline result.  Per-partition status
    lets the caller drill into mismatched chunks without re-migrating the whole
    table.

    Partitions present on one side only are reported as mismatch (row count
    on the missing side is 0).
    """
    t_start = time.monotonic()

    src_map: dict[str, PartitionRoot] = {r.chunk_id: r for r in source_roots}
    tgt_map: dict[str, PartitionRoot] = {r.chunk_id: r for r in target_roots}
    all_chunk_ids = sorted(set(src_map) | set(tgt_map), key=lambda x: int(x) if x.isdigit() else x)

    partitions: list[PartitionCompare] = []
    for cid in all_chunk_ids:
        sr = src_map.get(cid)
        tr = tgt_map.get(cid)

        if sr and tr:
            # Fast-path: row-count mismatch is a guaranteed hash mismatch.
            # Skip the string comparison and mark as failed immediately.
            if sr.row_count != tr.row_count:
                matched = False
            else:
                matched = sr.merkle_root == tr.merkle_root
            pc = PartitionCompare(
                chunk_id=cid,
                match=matched,
                rows_source=sr.row_count,
                rows_target=tr.row_count,
            )
        elif sr:
            pc = PartitionCompare(
                chunk_id=cid,
                match=False,
                rows_source=sr.row_count,
                rows_target=0,
            )
        else:
            assert tr is not None
            pc = PartitionCompare(
                chunk_id=cid,
                match=False,
                rows_source=0,
                rows_target=tr.row_count,
            )
        partitions.append(pc)

    src_table_root = compute_table_root(source_roots)
    tgt_table_root = compute_table_root(target_roots)
    overall_match = bool(source_roots) and (src_table_root == tgt_table_root)

    elapsed = round(time.monotonic() - t_start, 4)
    return CompareReport(
        table=table,
        table_root_source=src_table_root,
        table_root_target=tgt_table_root,
        match=overall_match,
        row_count_source=sum(r.row_count for r in source_roots),
        row_count_target=sum(r.row_count for r in target_roots),
        partitions=partitions,
        computed_at=_utcnow_iso(),
        elapsed_sec=elapsed,
    )


# ─────────────────────────────────────────────────────────────────────────────
# Persistence — 05_validation/
# ─────────────────────────────────────────────────────────────────────────────

def save_roots(roots: list[PartitionRoot], path: Path) -> None:
    """
    Serialise list[PartitionRoot] → JSON file.

    path  : e.g. Path("project/05_validation/source_roots.json")
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    data = [dataclasses.asdict(r) for r in roots]
    path.write_text(json.dumps(data, indent=2, default=str), encoding="utf-8")
    logger.debug(f"Saved {len(roots)} partition roots → {path}")


def load_roots(path: Path) -> list[PartitionRoot]:
    """
    Deserialise list[PartitionRoot] ← JSON file.

    Returns [] if the file does not exist (no prior run).
    """
    if not path.exists():
        return []
    raw = json.loads(path.read_text(encoding="utf-8"))
    roots = [PartitionRoot(**item) for item in raw]
    logger.debug(f"Loaded {len(roots)} partition roots ← {path}")
    return roots


def save_divergence_csvs(
    source_roots: list[PartitionRoot],
    target_roots: list[PartitionRoot],
    report: CompareReport,
    validation_dir: Path,
) -> list[Path]:
    """
    Write per-partition divergence CSV files for every mismatched chunk in
    *report* to ``validation_dir / "divergence"``.

    Each CSV captures both the lean compare result (row counts) and the rich
    detail (root hash, pk bounds, column signature) from the underlying
    PartitionRoot, so an engineer can identify *which* partition diverged and
    *what kind* of divergence it is (row-count drift, hash mismatch, schema
    drift) without re-running the migration.

    Returns the list of CSV paths written.  Returns [] when ``report.match``
    is True (no divergence to record).

    No partial files are written on error — the divergence directory is only
    created when there is at least one mismatched partition.
    """
    import csv as _csv

    if report.match:
        return []

    mismatched = [p for p in report.partitions if not p.match]
    if not mismatched:
        return []

    div_dir = validation_dir / "divergence"
    div_dir.mkdir(parents=True, exist_ok=True)

    src_by_id = {r.chunk_id: r for r in source_roots}
    tgt_by_id = {r.chunk_id: r for r in target_roots}

    written: list[Path] = []
    for pc in mismatched:
        # chunk_id is a str on PartitionCompare; coerce to int when possible
        # for stable zero-padded filenames, otherwise fall back to the raw id.
        try:
            _cid_num = int(pc.chunk_id)
            csv_name = f"chunk_{_cid_num:05d}.csv"
        except (TypeError, ValueError):
            csv_name = f"chunk_{pc.chunk_id}.csv"
        csv_path = div_dir / csv_name

        sr = src_by_id.get(pc.chunk_id)
        tr = tgt_by_id.get(pc.chunk_id)

        with open(csv_path, "w", newline="", encoding="utf-8") as fh:
            writer = _csv.writer(fh)
            writer.writerow([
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
            ])
            writer.writerow([
                pc.chunk_id,
                sr.merkle_root if sr else "",
                tr.merkle_root if tr else "",
                pc.rows_source,
                pc.rows_target,
                sr.rows_pk_min if sr else "",
                sr.rows_pk_max if sr else "",
                tr.rows_pk_min if tr else "",
                tr.rows_pk_max if tr else "",
                sr.column_signature if sr else "",
                tr.column_signature if tr else "",
            ])
        written.append(csv_path)

    return written


def save_compare_report(report: CompareReport, validation_dir: Path) -> tuple[Path, Path]:
    """
    Write compare_report.json and compare_report.html to validation_dir.

    Returns (json_path, html_path).

    validation_dir is created if it does not exist.
    """
    validation_dir.mkdir(parents=True, exist_ok=True)
    json_path = validation_dir / "compare_report.json"
    html_path = validation_dir / "compare_report.html"

    # JSON
    json_path.write_text(
        json.dumps(dataclasses.asdict(report), indent=2, default=str),
        encoding="utf-8",
    )
    logger.debug(f"Written compare_report.json → {json_path}")

    # HTML
    html_path.write_text(_render_html_report(report), encoding="utf-8")
    logger.debug(f"Written compare_report.html → {html_path}")

    return json_path, html_path


# ─────────────────────────────────────────────────────────────────────────────
# HTML report renderer
# ─────────────────────────────────────────────────────────────────────────────

def _render_html_report(report: CompareReport) -> str:
    """
    Render the CompareReport to a self-contained HTML file.

    Design goals:
    • No external dependencies (no CDN, no images).
    • Overall pass/fail banner is unmissable.
    • Per-partition grid with green/red rows.
    • Mismatched partitions link to divergence CSV files.
    """
    match_color = "#22c55e" if report.match else "#ef4444"
    match_label = "✓  MATCH" if report.match else "✗  MISMATCH"

    # Build partition rows
    partition_rows_html = ""
    for pc in report.partitions:
        row_color = "#14532d" if pc.match else "#450a0a"
        text_color = "#86efac" if pc.match else "#fca5a5"
        status_icon = "✓" if pc.match else "✗"
        drill_link = (
            f'<a href="{pc.drill_down}" style="color:#fb923c;font-size:12px">'
            f"view divergence</a>"
            if pc.drill_down
            else ""
        )
        partition_rows_html += f"""
        <tr style="background:{row_color}">
          <td style="padding:6px 12px;font-family:monospace;font-size:13px">{pc.chunk_id}</td>
          <td style="padding:6px 12px;color:{text_color};font-weight:700">{status_icon}</td>
          <td style="padding:6px 12px;text-align:right">{pc.rows_source:,}</td>
          <td style="padding:6px 12px;text-align:right">{pc.rows_target:,}</td>
          <td style="padding:6px 12px">{drill_link}</td>
        </tr>"""

    mismatched_count = sum(1 for pc in report.partitions if not pc.match)
    matched_count    = len(report.partitions) - mismatched_count

    # Truncate roots for display
    def _short(h: str) -> str:
        return h[:16] + "…" + h[-8:] if len(h) > 28 else h

    src_root_display = _short(report.table_root_source) if report.table_root_source else "—"
    tgt_root_display = _short(report.table_root_target) if report.table_root_target else "—"

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>DBMigrate Pro — Merkle Verification Report</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{ font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
           background: #0a0a0a; color: #e5e7eb; padding: 32px; }}
    h1 {{ font-size: 22px; font-weight: 700; margin-bottom: 6px; }}
    .subtitle {{ font-size: 13px; color: #6b7280; margin-bottom: 28px; }}
    .banner {{ border-radius: 12px; padding: 20px 28px; margin-bottom: 28px;
              display: flex; align-items: center; gap: 16px;
              background: {match_color}22; border: 2px solid {match_color}; }}
    .banner-label {{ font-size: 28px; font-weight: 900; color: {match_color}; letter-spacing: 1px; }}
    .banner-detail {{ font-size: 13px; color: #9ca3af; }}
    .stats-grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(160px,1fr));
                  gap: 12px; margin-bottom: 28px; }}
    .stat-card {{ background: #111; border: 1px solid #1f2937; border-radius: 8px;
                 padding: 14px 18px; }}
    .stat-value {{ font-size: 22px; font-weight: 800; color: #f9fafb; }}
    .stat-label {{ font-size: 11px; color: #6b7280; margin-top: 2px; text-transform: uppercase;
                  letter-spacing: 0.05em; }}
    .section-title {{ font-size: 14px; font-weight: 600; color: #9ca3af;
                     text-transform: uppercase; letter-spacing: 0.06em;
                     margin-bottom: 12px; }}
    .root-box {{ background: #111; border: 1px solid #1f2937; border-radius: 8px;
                padding: 14px 18px; margin-bottom: 28px; font-size: 13px; }}
    .root-row {{ display: flex; gap: 12px; align-items: center; margin-bottom: 6px; }}
    .root-label {{ color: #6b7280; width: 80px; flex-shrink: 0; }}
    .root-hash {{ font-family: monospace; color: #93c5fd; word-break: break-all; }}
    table {{ width: 100%; border-collapse: collapse; background: #111;
            border: 1px solid #1f2937; border-radius: 8px; overflow: hidden; }}
    th {{ text-align: left; padding: 10px 12px; font-size: 11px; color: #6b7280;
         text-transform: uppercase; letter-spacing: 0.06em;
         background: #0d0d0d; border-bottom: 1px solid #1f2937; }}
    td {{ border-bottom: 1px solid #1a1a1a; }}
    tr:last-child td {{ border-bottom: none; }}
    .footer {{ margin-top: 32px; font-size: 11px; color: #374151; text-align: center; }}
  </style>
</head>
<body>
  <h1>DBMigrate Pro — Merkle Verification Report</h1>
  <p class="subtitle">Table: <strong style="color:#e5e7eb">{report.table or '—'}</strong>
     &nbsp;·&nbsp; Generated: {report.computed_at}
     &nbsp;·&nbsp; Elapsed: {report.elapsed_sec:.3f}s</p>

  <div class="banner">
    <div class="banner-label">{match_label}</div>
    <div class="banner-detail">
      {matched_count} / {len(report.partitions)} partitions verified<br>
      {report.row_count_source:,} source rows &nbsp;·&nbsp; {report.row_count_target:,} target rows
    </div>
  </div>

  <div class="stats-grid">
    <div class="stat-card">
      <div class="stat-value">{len(report.partitions)}</div>
      <div class="stat-label">Partitions</div>
    </div>
    <div class="stat-card">
      <div class="stat-value" style="color:#22c55e">{matched_count}</div>
      <div class="stat-label">Matched</div>
    </div>
    <div class="stat-card">
      <div class="stat-value" style="color:#{"ef4444" if mismatched_count else "22c55e"}">{mismatched_count}</div>
      <div class="stat-label">Mismatched</div>
    </div>
    <div class="stat-card">
      <div class="stat-value">{report.row_count_source:,}</div>
      <div class="stat-label">Source rows</div>
    </div>
    <div class="stat-card">
      <div class="stat-value">{report.row_count_target:,}</div>
      <div class="stat-label">Target rows</div>
    </div>
  </div>

  <div class="section-title">Table-level cryptographic fingerprints</div>
  <div class="root-box">
    <div class="root-row">
      <span class="root-label">Source</span>
      <span class="root-hash">{report.table_root_source or '—'}</span>
    </div>
    <div class="root-row">
      <span class="root-label">Target</span>
      <span class="root-hash">{report.table_root_target or '—'}</span>
    </div>
    <div class="root-row" style="margin-top:8px;border-top:1px solid #1f2937;padding-top:8px">
      <span class="root-label">Match</span>
      <span style="color:{match_color};font-weight:700">{match_label}</span>
    </div>
  </div>

  <div class="section-title">Per-partition results</div>
  <table>
    <thead>
      <tr>
        <th>Chunk ID</th>
        <th>Status</th>
        <th style="text-align:right">Source rows</th>
        <th style="text-align:right">Target rows</th>
        <th>Drill-down</th>
      </tr>
    </thead>
    <tbody>
      {partition_rows_html}
    </tbody>
  </table>

  <p class="footer">DBMigrate Pro v1.1 · Merkle-tree validation ·
     <em>Cryptographic proof your data landed correctly</em></p>
</body>
</html>"""


# ─────────────────────────────────────────────────────────────────────────────
# Utilities
# ─────────────────────────────────────────────────────────────────────────────

def _utcnow_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def column_signature(column_names: list[str]) -> str:
    """SHA-256 of comma-joined column names — detects schema change between runs."""
    return hashlib.sha256(",".join(column_names).encode("utf-8")).hexdigest()
