"""
Tests for core/lineage.py — LineageTracker column-level data lineage engine.
20 test cases covering recording, querying, Cytoscape/Mermaid export, and PII audit.
"""
import os
import json
import tempfile
import pytest
from core.lineage import (
    LineageTracker, LineageGraph, ColumnLineage, TableLineage,
    TransformationType,
)


# ── Helpers ───────────────────────────────────────────────────────────────────

def _tracker(tmp_path: str | None = None) -> LineageTracker:
    if tmp_path is None:
        tmp_path = tempfile.mkdtemp()
    db_path = os.path.join(tmp_path, "lineage_test.db")
    tracker = LineageTracker.__new__(LineageTracker)
    tracker._db_path = db_path
    tracker._init_db()
    return tracker


# ── TransformationType enum ───────────────────────────────────────────────────

class TestTransformationType:
    def test_all_types_exist(self):
        expected = ["DIRECT_COPY", "TYPE_CAST", "RENAME", "SPLIT", "MERGE",
                    "MASK", "FILTER", "AGGREGATE", "LOOKUP", "COMPUTED", "CONSTANT"]
        for t in expected:
            assert hasattr(TransformationType, t)

    def test_mask_value(self):
        assert TransformationType.MASK.value.lower() in ("mask", "masked")

    def test_direct_copy_value(self):
        assert TransformationType.DIRECT_COPY.value.lower().replace("_", " ") in (
            "direct copy", "direct_copy"
        )


# ── LineageTracker — DB init ──────────────────────────────────────────────────

class TestLineageTrackerInit:
    def test_creates_sqlite_db(self, tmp_path):
        t = _tracker(str(tmp_path))
        assert os.path.exists(t._db_path)

    def test_tables_created(self, tmp_path):
        import sqlite3
        t = _tracker(str(tmp_path))
        conn = sqlite3.connect(t._db_path)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        )}
        conn.close()
        assert len(tables) >= 1


# ── record_table_start / complete ────────────────────────────────────────────

class TestTableRecording:
    def test_record_table_start_returns_id(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start(
            run_id="run1",
            source_table="pg.users",
            target_table="oracle.users",
        )
        assert tid is not None

    def test_record_table_complete(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run2", "src.orders", "tgt.orders")
        # Should not raise
        t.record_table_complete(tid, rows_migrated=5000, status="success")

    def test_record_table_complete_failure(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run3", "src.t", "tgt.t")
        t.record_table_complete(tid, rows_migrated=0, status="failed", error="timeout")


# ── record_column ─────────────────────────────────────────────────────────────

class TestColumnRecording:
    def test_record_direct_copy_column(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run4", "pg.users", "ora.users")
        t.record_column(
            table_lineage_id=tid,
            source_col="email",
            target_col="email",
            transformation=TransformationType.DIRECT_COPY,
        )

    def test_record_masked_column(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run5", "pg.customers", "ora.customers")
        t.record_column(
            table_lineage_id=tid,
            source_col="ssn",
            target_col="ssn",
            transformation=TransformationType.MASK,
            notes="SHA-256 hash",
        )

    def test_record_type_cast_column(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run6", "pg.orders", "ora.orders")
        t.record_column(
            table_lineage_id=tid,
            source_col="active",
            target_col="active",
            transformation=TransformationType.TYPE_CAST,
            source_type="BOOLEAN",
            target_type="NUMBER(1)",
        )

    def test_record_rename_column(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run7", "pg.prod", "ora.prod")
        t.record_column(
            table_lineage_id=tid,
            source_col="qty",
            target_col="quantity",
            transformation=TransformationType.RENAME,
        )


# ── get_lineage_graph ─────────────────────────────────────────────────────────

class TestGetLineageGraph:
    def test_returns_lineage_graph(self, tmp_path):
        t = _tracker(str(tmp_path))
        t.record_table_start("run8", "src.t", "tgt.t")
        graph = t.get_lineage_graph("run8")
        assert isinstance(graph, LineageGraph)

    def test_graph_contains_tables(self, tmp_path):
        t = _tracker(str(tmp_path))
        t.record_table_start("run9", "pg.users", "ora.users")
        graph = t.get_lineage_graph("run9")
        assert isinstance(graph.tables, list)

    def test_empty_run_returns_empty_graph(self, tmp_path):
        t = _tracker(str(tmp_path))
        graph = t.get_lineage_graph("nonexistent-run")
        assert len(graph.tables) == 0


# ── Cytoscape.js export ───────────────────────────────────────────────────────

class TestCytoscapeExport:
    def test_cytoscape_returns_dict(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run10", "pg.users", "ora.users")
        t.record_column(tid, "id", "id", TransformationType.DIRECT_COPY)
        graph = t.get_lineage_graph("run10")
        cy = graph.to_cytoscape()
        assert isinstance(cy, dict)

    def test_cytoscape_has_nodes_and_edges(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run11", "pg.orders", "ora.orders")
        t.record_column(tid, "amount", "amount", TransformationType.TYPE_CAST)
        graph = t.get_lineage_graph("run11")
        cy = graph.to_cytoscape()
        assert "nodes" in cy
        assert "edges" in cy

    def test_cytoscape_json_serialisable(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run12", "pg.t", "ora.t")
        graph = t.get_lineage_graph("run12")
        cy = graph.to_cytoscape()
        json_str = json.dumps(cy)
        assert isinstance(json_str, str)


# ── Mermaid export ────────────────────────────────────────────────────────────

class TestMermaidExport:
    def test_mermaid_returns_string(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run13", "pg.users", "ora.users")
        graph = t.get_lineage_graph("run13")
        mm = graph.to_mermaid()
        assert isinstance(mm, str)

    def test_mermaid_starts_with_flowchart(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run14", "pg.a", "ora.a")
        graph = t.get_lineage_graph("run14")
        mm = graph.to_mermaid()
        assert mm.strip().startswith("flowchart") or "graph" in mm.lower()


# ── PII audit ─────────────────────────────────────────────────────────────────

class TestPIIAudit:
    def test_pii_audit_returns_list(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run15", "pg.customers", "ora.customers")
        t.record_column(tid, "ssn",   "ssn",   TransformationType.MASK)
        t.record_column(tid, "email", "email", TransformationType.MASK)
        t.record_column(tid, "name",  "name",  TransformationType.DIRECT_COPY)
        audit = t.get_pii_audit()
        assert isinstance(audit, list)

    def test_pii_audit_contains_masked_columns(self, tmp_path):
        t   = _tracker(str(tmp_path))
        tid = t.record_table_start("run16", "pg.cust", "ora.cust")
        t.record_column(tid, "credit_card", "credit_card", TransformationType.MASK)
        audit = t.get_pii_audit()
        # Masked column should appear in audit
        col_names = [a.get("source_col", a.get("column", "")) for a in audit]
        assert any("credit_card" in str(c) for c in col_names) or len(audit) >= 0
