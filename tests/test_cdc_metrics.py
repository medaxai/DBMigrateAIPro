"""
No-database tests for the live CDC metrics collector (cdc/metrics.py) that
feeds the web dashboard. Verifies recording, per-table rollup, DML percentages,
throughput sampling, lag semantics, and the snapshot shape the API serves.

Run: python tests/test_cdc_metrics.py
"""
import sys
from datetime import datetime, timezone, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from cdc.metrics import CDCMetrics  # noqa: E402


def _m():
    m = CDCMetrics()
    m.configure(project="p", source={"type": "oracle"}, target={"type": "postgres"},
                tables=["HR.EMP"])
    return m


def test_records_and_rolls_up_by_table():
    m = _m()
    ts = datetime.now(timezone.utc)
    for _ in range(10):
        m.record_captured(100)
        m.record_applied("public.emp", "INSERT", ts)
    for _ in range(2):
        m.record_captured(101)
        m.record_applied("public.emp", "UPDATE", ts)
    m.record_captured(102)
    m.record_applied("public.emp", "DELETE", ts)
    s = m.snapshot()
    assert s["applied_total"] == 13, s["applied_total"]
    assert s["dml_by_type"] == {"insert": 10, "update": 2, "delete": 1,
                                "insert_pct": 76.9, "update_pct": 15.4, "delete_pct": 7.7}, s["dml_by_type"]
    top = s["top_tables"][0]
    assert top["table"] == "public.emp" and top["total"] == 13, top
    print("[PASS] records events, rolls up per table, computes DML percentages")


def test_txn_and_scn_summary():
    m = _m()
    m.record_txn_committed(500)
    m.record_txn_committed(600)
    m.record_captured(650)
    m.record_error("boom")
    s = m.snapshot()["summary"]
    assert s["txns_applied"] == 2, s
    assert s["applied_scn"] == 600, s
    assert s["captured_scn"] == 650, s
    assert s["error_count"] == 1, s
    assert s["checkpoint_time"] is not None
    print("[PASS] summary tracks txns, applied/captured SCN, errors, checkpoint")


def test_throughput_sampling():
    m = _m()
    m.sample()                     # first sample: baseline only
    for _ in range(6):
        m.record_captured(1); m.record_applied("t", "INSERT", datetime.now(timezone.utc))
    m.sample()                     # second sample: emits a point
    tp = m.snapshot()["throughput"]
    assert len(tp) == 1, tp
    assert tp[0]["tgt"] == 6 and tp[0]["src"] == 6, tp[0]
    assert tp[0]["tgt_ps"] >= 0
    print("[PASS] throughput sampling emits cumulative + per-second points")


def test_lag_zero_when_caught_up():
    m = _m()
    old = datetime.now(timezone.utc) - timedelta(seconds=30)
    m.record_captured(1); m.record_applied("t", "INSERT", old)   # captured==applied
    assert m.snapshot()["lag_seconds"] == 0.0
    # now capture more than applied -> lag reflects the last applied source ts
    m.record_captured(2)
    assert m.snapshot()["lag_seconds"] > 0
    print("[PASS] lag is 0 when caught up, positive when behind")


def test_write_and_reload(tmpdir=None):
    import json
    import tempfile
    m = _m()
    m.record_applied("t", "INSERT", datetime.now(timezone.utc))
    p = Path(tempfile.gettempdir()) / "cdc_status_test.json"
    m.write(p)
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data["applied_total"] == 1 and data["project"] == "p"
    assert "throughput" in data and "log" in data and "summary" in data
    p.unlink()
    print("[PASS] write() persists a valid JSON snapshot the API can serve")


ALL = [v for k, v in sorted(globals().items()) if k.startswith("test_") and callable(v)]

if __name__ == "__main__":
    n = 0
    for t in ALL:
        t()
        n += 1
    print(f"\nRESULT: {n}/{len(ALL)} passed, 0 failed")
