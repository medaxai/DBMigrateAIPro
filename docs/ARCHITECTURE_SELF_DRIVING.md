# Self-Driving AI Database Migration Engine — Architecture

**Status:** Design (post-launch Phase 2). The minimum auto-RCA path lands at launch.

The product is a self-driving migration engine: when a job fails, the tool either fixes itself or returns a root-cause analysis with concrete suggested fixes — no human staring at a stack trace.

## Layered architecture

```
┌──────────────────────────────────────────────────────────────────┐
│                  UI Layer — Migration Studio                      │
│   Migration · Autopilot · Gap Report · Diagnostics · Performance  │
│   AI Advisor · History · Tasks · Scheduler · Type Map · PG→PG     │
└───────────────────────────────┬───────────────────────────────────┘
                                │ events / commands
                                ▼
┌──────────────────────────────────────────────────────────────────┐
│            AI Orchestrator (Brain) — core/orchestrator.py        │
│  • Subscribes to every engine's event bus                         │
│  • Decides what to do next when something fails                   │
│  • Owns the auto-RCA + fix-suggestion loop                        │
└───┬───────────┬───────────┬──────────┬──────────┬──────────┬─────┘
    │           │           │          │          │          │
    ▼           ▼           ▼          ▼          ▼          ▼
┌────────┐ ┌────────┐ ┌─────────┐ ┌─────┐ ┌──────────┐ ┌──────────┐
│Metadata│ │ Code   │ │  Data   │ │ CDC │ │Validation│ │Optimizer │
│  AI    │ │ AI     │ │Migration│ │     │ │          │ │          │
└────────┘ └────────┘ └─────────┘ └─────┘ └──────────┘ └──────────┘
                                │
                                ▼
┌──────────────────────────────────────────────────────────────────┐
│       Execution Layer — connectors/* (Oracle / PG / MySQL / …)    │
└──────────────────────────────────────────────────────────────────┘
```

## Engines and their public events

Each engine emits a small, stable set of events on the bus. The orchestrator
listens — engines never call each other directly.

| Engine | Module | Key events |
|---|---|---|
| Metadata AI | `schema/assessor.py`, `ai/auto_mapper.py`, `ai/schema_advisor.py` | `metadata.scanned`, `metadata.advisory`, `metadata.unmappable_column` |
| Code Conversion AI | `schema/transpiler.py`, `partition_converter.py`, `index_converter.py`, `migration_advisor.py` | `code.translated`, `code.confidence_low`, `code.gap` |
| Data Migration | `core/migration_engine.py`, connector `bulk_load` | `data.batch_loaded`, `data.row_rejected`, `data.failed` |
| CDC | `cdc/logminer.py`, `core/pg_incremental.py` | `cdc.lag_high`, `cdc.dml_applied`, `cdc.failed` |
| Validation | `core/validator.py`, `ui/row_hash_panel.py` | `validation.match`, `validation.mismatch`, `validation.checksum_failed` |
| Optimization | `ui/performance_panel.py`, performance recommender | `perf.recommendation`, `perf.regression_detected` |

## Event bus contract — `core/event_bus.py`

```python
@dataclass
class EngineEvent:
    kind:    str            # e.g. "data.failed", "validation.mismatch"
    engine:  str            # which engine emitted (one of the 6)
    severity: str           # "info" | "warning" | "error" | "critical"
    payload: dict           # free-form; standard keys: table, error, sql, ...
    ts:      datetime

class EventBus:
    def publish(self, event: EngineEvent) -> None: ...
    def subscribe(self, kind: str, handler: Callable[[EngineEvent], None]) -> None: ...
    def subscribe_all(self, handler: Callable[[EngineEvent], None]) -> None: ...
```

The bus is in-process (not a queue/broker). It's just a publish/subscribe registry — fast, synchronous by default, can move to async later if a handler is slow.

## Orchestrator responsibilities

```python
class AIOrchestrator:
    """
    The Brain. Subscribes to all engines via the EventBus.
    On a failure event:
      1. Run the RCA chain (see 'Auto-RCA' below)
      2. If a confident fix exists → apply it (autopilot mode) or
         surface to DiagnosticsPanel (advisor mode)
      3. Record the failure + outcome in the audit log
    """

    def __init__(self, bus: EventBus, mode: Literal["advise", "autopilot"]):
        self._bus = bus
        self._mode = mode
        self._rca_chain = RCAChain.default()
        bus.subscribe_all(self._on_event)

    def _on_event(self, ev: EngineEvent) -> None:
        if ev.severity in ("error", "critical"):
            self._handle_failure(ev)
        elif ev.kind == "code.gap":
            self._record_gap_for_report(ev)

    def _handle_failure(self, ev: EngineEvent) -> None:
        rca = self._rca_chain.diagnose(ev)
        if rca.fix and rca.confidence > 0.85 and self._mode == "autopilot":
            rca.fix.apply()
        else:
            self._bus.publish(EngineEvent(
                kind="diagnostics.report",
                engine="orchestrator",
                severity=ev.severity,
                payload={"original": ev, "rca": rca.to_dict()},
                ts=datetime.utcnow(),
            ))
```

## Auto-RCA — root cause chain

A list of small, specialised diagnosers. Each looks at an `EngineEvent` and either:
- returns `RCAResult(reason, suggestion, fix=None)` — explained but not auto-fixable
- returns `RCAResult(reason, suggestion, fix=Fix(...))` — comes with an auto-applicable fix
- returns `None` — pass to the next diagnoser

Example diagnosers:

| Diagnoser | Triggers on | What it checks | Auto-fix? |
|---|---|---|---|
| `OutOfMemoryDiagnoser` | `data.failed` with "out of memory" in error | Worker count × batch size | Cut batch size in half |
| `LockTimeoutDiagnoser` | `data.failed` with "ORA-00060" / "deadlock" | Concurrent updates on PK ranges | Re-order tables, retry |
| `TypeMismatchDiagnoser` | `validation.checksum_failed` | Source vs target type widths | Re-cast column on next load |
| `BitmapIndexDiagnoser` | `metadata.unmappable_column` for BITMAP | Cardinality of column | BRIN suggestion (no auto-fix) |
| `OraToPgDateDiagnoser` | `data.failed` with "ORA-01839" | Source DATE width | Switch to TIMESTAMP — auto |

## The 95% / 5% honesty contract — already shipping

`schema/migration_advisor.py` is the engine-side surface. Every gap carries `reason` + `suggestion`. UI surfaces:
- `python main.py advise -i …` — CLI
- "Gap Report" topbar tab — desktop

When the orchestrator lands, gap entries become first-class events on the bus instead of a one-shot report.

## Failure modes handled today vs. post-launch

| Failure | Today | After orchestrator |
|---|---|---|
| Worker OOM | Logged; user sees red | Auto-cut batch size, retry once |
| Schema column drift mid-migration | Migration aborts | Pause migration, propose `ALTER TABLE`, resume |
| Checksum mismatch on a single table | Flagged in row hash panel | Re-extract that table, retry validation |
| Oracle bitmap index | Listed in Gap Report | Same — flagged, no auto-fix (intentional) |
| Network partition during CDC | CDC pauses | Resume from last LSN, replay missed DML |

## Phasing

**Launch (T-0):**
- Event bus skeleton (`core/event_bus.py`).
- One live wire: `MigrationPanel` failures → `DiagnosticsPanel` (delivered alongside this doc as part of B).
- Doc lives in repo so the architecture is visible to enterprise prospects.

**Phase 2 (post-launch, T+1 to T+30):**
- `AIOrchestrator` class + 5–8 RCA diagnosers covering the most common failures.
- Wire every engine to the bus (replace direct calls today).
- Autopilot mode (apply confident fixes automatically). Advise mode (surface to Diagnostics) is the default.

**Phase 3:**
- Learn from past runs — recommendations weighted by what worked last time.
- Cross-job learning ("your last 3 Oracle→PG migrations all hit the same ORA-12899; expanding VARCHAR2 widths preemptively").
