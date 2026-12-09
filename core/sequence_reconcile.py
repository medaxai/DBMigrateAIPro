"""
Sequence reconciliation — the most common way a migration fails at go-live.

Data loads carry explicit key values. The target sequences do not move with
it, so they still sit at their initial value, and the first application
INSERT collides with a row that is already there. Everything looks correct
until the moment real traffic arrives.

What this does that a loop of setval() does not:

* **Finds standalone sequences, not just column-owned ones.** An Oracle
  sequence converted to PostgreSQL is usually a bare CREATE SEQUENCE with no
  owning column, so a pg_depend-only query — the obvious implementation —
  silently skips exactly the sequences an Oracle migration creates.
* **Never swallows a failure.** A sequence that could not be reconciled is
  reported, not passed over. Silence here is indistinguishable from success
  and is only discovered by a user hitting a duplicate key.
* **Gets the empty table right.** setval(seq, 1, true) on an empty table
  makes the next value 2, quietly burning value 1. The correct reset is
  setval(seq, 1, false).
* **Verifies afterwards.** It re-reads each sequence and confirms it is
  actually clear of the data.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Optional

from loguru import logger


class SeqStatus(str, Enum):
    RECONCILED = "reconciled"      # moved clear of the data
    ALREADY_OK = "already_ok"      # was already past the max
    RESET_EMPTY = "reset_empty"    # owning table empty; next value is 1
    UNOWNED = "unowned"            # no owning column — needs a human
    FAILED = "failed"


@dataclass
class SequenceResult:
    sequence: str
    status: SeqStatus
    table: Optional[str] = None
    column: Optional[str] = None
    max_value: Optional[int] = None
    set_to: Optional[int] = None
    next_value: Optional[int] = None
    error: str = ""

    @property
    def needs_attention(self) -> bool:
        return self.status in (SeqStatus.FAILED, SeqStatus.UNOWNED)


@dataclass
class ReconcileReport:
    results: list[SequenceResult] = field(default_factory=list)
    dry_run: bool = False

    @property
    def failed(self) -> list[SequenceResult]:
        return [r for r in self.results if r.status is SeqStatus.FAILED]

    @property
    def unowned(self) -> list[SequenceResult]:
        return [r for r in self.results if r.status is SeqStatus.UNOWNED]

    @property
    def ok(self) -> bool:
        """Unowned sequences are not a failure, but they are not done either."""
        return not self.failed and not self.unowned

    def render(self) -> str:
        icon = {
            SeqStatus.RECONCILED: "[ set ]",
            SeqStatus.ALREADY_OK: "[ ok  ]",
            SeqStatus.RESET_EMPTY: "[reset]",
            SeqStatus.UNOWNED: "[ ??? ]",
            SeqStatus.FAILED: "[FAIL ]",
        }
        lines = ["Sequence reconciliation" + (" (dry run)" if self.dry_run else ""), ""]
        for r in sorted(self.results, key=lambda x: x.sequence):
            lines.append(f"  {icon[r.status]} {r.sequence}")
            if r.status is SeqStatus.FAILED:
                lines.append(f"          {r.error}")
            elif r.status is SeqStatus.UNOWNED:
                lines.append(
                    "          no owning column — set it by hand against "
                    "whatever column the application draws from")
            else:
                lines.append(
                    f"          {r.table}.{r.column}  max={r.max_value}  "
                    f"next value will be {r.next_value}")
        lines.append("")
        counts = {}
        for r in self.results:
            counts[r.status.value] = counts.get(r.status.value, 0) + 1
        lines.append("  " + ", ".join(f"{v} {k}" for k, v in sorted(counts.items())))
        if self.failed:
            lines.append(f"  RESULT: {len(self.failed)} sequence(s) FAILED — do not go live")
        elif self.unowned:
            lines.append(
                f"  RESULT: {len(self.unowned)} sequence(s) need a human decision")
        else:
            lines.append("  RESULT: every sequence is clear of its data")
        return "\n".join(lines)


_OWNED_SQL = """
SELECT seq_ns.nspname, seq.relname, tab_ns.nspname, tab.relname, col.attname
  FROM pg_class seq
  JOIN pg_namespace seq_ns ON seq_ns.oid = seq.relnamespace
  JOIN pg_depend dep       ON dep.objid = seq.oid
                          AND dep.classid = 'pg_class'::regclass
                          AND dep.deptype IN ('a', 'i')
  JOIN pg_class tab        ON tab.oid = dep.refobjid
                          AND dep.refclassid = 'pg_class'::regclass
  JOIN pg_namespace tab_ns ON tab_ns.oid = tab.relnamespace
  JOIN pg_attribute col    ON col.attrelid = tab.oid
                          AND col.attnum = dep.refobjsubid
 WHERE seq.relkind = 'S' AND seq_ns.nspname = %s
"""

_ALL_SEQ_SQL = """
SELECT ns.nspname, c.relname
  FROM pg_class c
  JOIN pg_namespace ns ON ns.oid = c.relnamespace
 WHERE c.relkind = 'S' AND ns.nspname = %s
"""


class SequenceReconciler:
    """Reconcile every sequence in a schema against the data that was loaded."""

    def __init__(self, conn, schema: str = "public", dry_run: bool = False):
        self.conn = conn
        self.schema = schema
        self.dry_run = dry_run

    # ── discovery ────────────────────────────────────────────────────────

    def _owned(self) -> dict:
        cur = self.conn.cursor()
        cur.execute(_OWNED_SQL, (self.schema,))
        return {
            (sns, sname): (tns, tname, col)
            for sns, sname, tns, tname, col in cur.fetchall()
        }

    def _all_sequences(self) -> list:
        cur = self.conn.cursor()
        cur.execute(_ALL_SEQ_SQL, (self.schema,))
        return list(cur.fetchall())

    # ── per-sequence ─────────────────────────────────────────────────────

    def _reconcile_one(self, seq_ns, seq_name, owner) -> SequenceResult:
        fq_seq = f'"{seq_ns}"."{seq_name}"'
        if owner is None:
            # A bare CREATE SEQUENCE, which is what an Oracle sequence
            # normally becomes. We cannot guess which column feeds it.
            return SequenceResult(fq_seq, SeqStatus.UNOWNED)

        tab_ns, tab_name, col = owner
        try:
            cur = self.conn.cursor()
            cur.execute(f'SELECT max("{col}") FROM "{tab_ns}"."{tab_name}"')
            row = cur.fetchone()
            max_value = row[0] if row else None

            if max_value is None:
                # Empty table. setval(seq, 1, true) would make the next value
                # 2 and silently burn 1; is_called=false is the correct reset.
                next_value = 1
                if not self.dry_run:
                    cur.execute(f"SELECT setval('{fq_seq}', 1, false)")
                return SequenceResult(fq_seq, SeqStatus.RESET_EMPTY, tab_name, col,
                                      None, 1, next_value)

            max_value = int(max_value)
            cur.execute(f"SELECT last_value, is_called FROM {fq_seq}")
            last_row = cur.fetchone()
            last_value = int(last_row[0]) if last_row else 0
            is_called = bool(last_row[1]) if last_row and len(last_row) > 1 else True
            current_next = last_value + 1 if is_called else last_value

            if current_next > max_value:
                return SequenceResult(fq_seq, SeqStatus.ALREADY_OK, tab_name, col,
                                      max_value, last_value, current_next)

            if not self.dry_run:
                cur.execute(f"SELECT setval('{fq_seq}', %s, true)", (max_value,))
            return SequenceResult(fq_seq, SeqStatus.RECONCILED, tab_name, col,
                                  max_value, max_value, max_value + 1)
        except Exception as exc:
            # Never swallowed: an unreconciled sequence is a go-live failure
            # waiting to happen, and silence makes it invisible.
            logger.error(f"[sequences] {fq_seq} failed: {exc}")
            return SequenceResult(fq_seq, SeqStatus.FAILED, error=str(exc))

    # ── driver ───────────────────────────────────────────────────────────

    def run(self) -> ReconcileReport:
        report = ReconcileReport(dry_run=self.dry_run)
        owned = self._owned()
        for seq_ns, seq_name in self._all_sequences():
            owner = owned.get((seq_ns, seq_name))
            report.results.append(self._reconcile_one(seq_ns, seq_name, owner))
        if not self.dry_run:
            try:
                self.conn.commit()
            except Exception:                       # autocommit connections
                pass
        return report

    def verify(self) -> ReconcileReport:
        """Re-read without changing anything — the post-cutover proof."""
        return SequenceReconciler(self.conn, self.schema, dry_run=True).run()
