# DBMigrate Pro — Architecture Guide

A step-by-step walkthrough of how the tool is built. Read top-to-bottom on
your first pass; the later sections assume you've seen the earlier ones.
Every claim links to the file and line in the codebase so you can cross-check.

---

## 0. The 30-second mental model

```
                 ┌──────────────────────────────────────────────┐
   user clicks   │             main.py  (Click CLI / GUI)       │
   "Start" or    │   launches PyQt6 MainWindow  OR  runs CLI    │
   types a CLI   └──────────────────────┬───────────────────────┘
   command                              │
                                        ▼
                   ┌─────────────────────────────────────────┐
   per-table       │       FlashMigrationEngine              │
   pipeline ───►   │   (core/engine.py — 6-step orchestrator)│
                   └────────┬───────────────────────┬────────┘
                            │                       │
                  introspect│                       │ load
                  + DDL gen │                       │ rows
                            ▼                       ▼
              ┌─────────────────────┐     ┌──────────────────────┐
              │ schema/metadata_*   │     │  connectors/*        │
              │ schema/transpiler   │◄───►│  Oracle / PG / MySQL │
              │ schema/migration_   │     │  MSSQL / Snowflake / │
              │ advisor             │     │  BigQuery / Mongo /  │
              │ (the 95%/5% report) │     │  ... (12 backends)   │
              └─────────────────────┘     └──────────────────────┘

   Layers above all sit on top of three primitive subsystems:
     • core.checkpoint       (resume-from-failure)
     • core.partition        (split a table into N chunks)
     • core.flash_pipe       (Oracle→PG fast lane: COPY straight from cursor)

   And four cross-cutting subsystems:
     • core.license          (compatibility layer; every feature enabled)
     • core.project_manager  (the 6-folder client-handoff workspace)
     • core.event_bus        (self-driving auto-RCA wiring)
     • cdc/*                 (Oracle LogMiner + MySQL binlog + PG logical)
```

Three things to internalize before reading further:

1. **There are two execution surfaces.** Same engine. Same connectors. Same
   schema generators. The CLI (`python main.py migrate ...`) and the GUI
   (`MainWindow` with worker threads) are *thin shells* — both end up calling
   `FlashMigrationEngine.run()`. Anything you fix in the engine fixes both.

2. **The migration is structured in 6 steps, not 1.** Introspect → Pre-data →
   Partition → Flash data → Post-data → Validate. Each step is restartable
   from a checkpoint. The "why" of every architectural choice in the engine
   comes down to one of those six.

3. **Connectors are the only DB-specific code.** Everything else is abstract.
   Adding a new database is a single-file exercise: implement
   [BaseConnector](../connectors/base.py:122) and register it in
   [connectors/\_\_init\_\_.py:18](../connectors/__init__.py:18).

---

## 1. Entry point — `main.py`

[`main.py`](../main.py) is a [Click](https://click.palletsprojects.com/) group
with seven subcommands plus an implicit GUI mode:

| Command | Role |
|---|---|
| (no args) | Launches PyQt6 GUI via `_launch_gui()` ([main.py:423](../main.py:423)) |
| `migrate` | One-shot table migration — calls `FlashMigrationEngine.run()` |
| `validate` | Row-count / checksum / sample / full row-by-row comparison |
| `transpile` | Convert a PL/SQL file to PL/pgSQL via `BatchTranspiler` |
| `advise` | Run `MigrationAdvisor` and emit the 95% / 5% gap report |
| `cdc` | Start real-time replication via `CDCChainBuilder` |
| `list-connectors` | Dump the connector registry |
| `test-connection` | Attempt to connect; return success / error |
| `ai-chat` | Local-only AI assistant REPL (no external API) |

### Why this shape?

- **CLI-first means scriptable.** Anything the GUI does can be automated via
  the corresponding Click command. Useful for CI, scheduled jobs, and the
  Scheduler panel (which shells out to these commands).
- **Lazy imports.** Each subcommand only imports what it needs (see
  [main.py:69](../main.py:69) — the connectors module isn't loaded unless you
  actually run `migrate`). Keeps the help text snappy and the GUI launch fast.
- **GUI never crashes the process.** [`_launch_gui`](../main.py:423) installs
  a global `sys.excepthook` and a Qt message handler that show a dialog
  instead of letting the app die. This was a hard-won lesson from earlier
  versions where one bad PyQt signal would tear down the whole window.

---

## 2. The migration pipeline — `core/engine.py`

This is the heart of the tool. Every migration — from CLI, GUI, Autopilot, or
Scheduler — flows through `FlashMigrationEngine.run()`
([core/engine.py:145](../core/engine.py:145)).

The engine is a **6-step pipeline** structured as a single `try / except /
finally` so any failure produces a `MigrationStats` with `error` populated and
a checkpoint that can be resumed.

### The six steps

```
Step 1/6 — Schema introspection      get_full_table_meta()  → FullTableMeta
Step 2/6 — Pre-data                  apply_pre_data()       → CREATE TABLE + sequences
Step 3/6 — Partition                 PartitionSplitter      → list[Partition]
Step 4/6 — Flash data migration      FlashDirectPipe OR     → rows copied
                                     ParallelExtractor +
                                     ParallelLoader
Step 5/6 — Post-data                 apply_post_data()      → indexes/FKs/triggers
Step 6/6 — Validation (optional)     COUNT(*) src vs tgt    → log success / mismatch
```

### Step 1 — Introspection

```python
src_conn = cfg.source_connector_cls(ConnectionConfig(**cfg.source_config))
src_conn.connect()
full_meta = src_conn.get_full_table_meta(cfg.source_schema, cfg.source_table)
self.stats.total_rows = full_meta.row_count
```

Each connector implements
[`get_full_table_meta()`](../connectors/base.py:176) and returns a
[`FullTableMeta`](../connectors/base.py:101): columns, PK, indexes, FKs,
check constraints, unique constraints, sequences, triggers, comments, defaults.

This is the *only* DB-specific code that runs in this step. Everything
downstream consumes `FullTableMeta`, never raw DB metadata. That's the seam
that lets us migrate Oracle → Postgres, Postgres → Oracle, MySQL → Snowflake,
etc., without N² implementations.

### Step 2 — Pre-data: build the table

```python
target_ddl = meta_migrator.apply_pre_data(
    full_meta=full_meta,
    target_schema=cfg.target_schema,
    target_table=cfg.target_table,
    type_mapper=type_mapper,
    drop_if_exists=cfg.drop_target_if_exists,
)
self.stats.target_ddl = target_ddl or ""
```

[`MetadataMigrator.apply_pre_data`](../schema/metadata_migrator.py:45) does
three things in order:

1. Optionally `DROP TABLE IF EXISTS ... CASCADE` (when `drop_if_exists=True`)
2. Create any sequences the columns reference (PG needs them before defaults)
3. Build `CREATE TABLE` via `_build_create_table()` — types come from
   `TypeMapper` ([core/type_mapper.py](../core/type_mapper.py)), executes the
   DDL, attaches sequence defaults

The DDL string is *returned* — surfaced through `MigrationStats.target_ddl` so
the GUI worker can write it to `02_schema_ddl/02_tables.sql` for the
client-handoff bundle.

### Step 3 — Partition

[`PartitionSplitter`](../core/partition.py) divides one logical table into N
chunks (`cfg.num_workers`, defaults to 64 with auto-tuning). Strategy depends
on source DB:

- Oracle: `ORA_HASH(rowid)` modulo N — deterministic, even, no PK required
- Postgres: `ctid` ranges or PK-range
- MySQL: PK-range or `OFFSET`
- MSSQL/Sybase: same as Postgres

If the user provided a `where_clause` from a Transform node on the canvas,
it's AND-ed onto every partition's predicate
([engine.py:316](../core/engine.py:316)) so filtering is pushed down to the
source DB rather than done in Python.

### Step 4 — Flash data migration: the fast lane vs the generic path

This is where the "Flash" name comes from. There are *two* execution modes:

#### 4a. FlashDirectPipe (Oracle/MySQL/etc. → PostgreSQL only)

[`core/flash_pipe.py`](../core/flash_pipe.py) bypasses Apache Arrow entirely.
It opens an Oracle cursor, formats each row as a PostgreSQL `COPY FROM STDIN`
binary line, and pipes it directly into psycopg's `copy_from`. No
serialization, no LZ4 round-trip, no intermediate Python objects beyond the
row tuple.

In benchmarks this is **3–5× faster** than the Arrow path for Oracle → PG —
which is the most common migration we see, so the engine picks this path
automatically when `cfg.target_db_type.lower() == "postgres"`
([engine.py:338](../core/engine.py:338)).

#### 4b. Arrow pipeline (everything else)

For any non-Postgres target, [`ParallelExtractor`](../core/extractor.py)
streams rows into [`ArrowBufferManager`](../core/arrow_buffer.py), which holds
them as Arrow record batches. [`ParallelLoader`](../core/loader.py) consumes
the buffer and writes to the target via the connector's `bulk_load`.

Why Arrow? Because it's columnar, zero-copy, and lets us share record batches
across thread boundaries without serialization cost. Snowflake, BigQuery,
MongoDB, etc. all have native Arrow ingestion paths we can hit directly.

#### Auto-scaling and checkpointing

Both paths run inside an auto-scaling loop. Every 10 chunks, the engine
queries [`ResourceMonitor`](../core/resource_monitor.py) (CPU / memory) and
asks [`AutoScaler`](../core/auto_scaler.py) whether to bump or trim the
worker count and batch size. Decisions are logged so they show up in the
desktop log view ([engine.py:410](../core/engine.py:410)).

[`CheckpointManager`](../core/checkpoint.py) persists `done_chunks` /
`pending_chunks` to disk per `job_id`. A migration that's interrupted and
re-run with `--resume` (CLI) or "Resume" (GUI) loads the checkpoint, filters
out already-done partitions, and continues. This is what lets a 1B-row table
survive a network blip without restarting from zero.

### Step 5 — Post-data

[`MetadataMigrator.apply_post_data`](../schema/metadata_migrator.py) applies
**after** rows are loaded:

- Primary keys
- Indexes (translated through [`IndexConverter`](../schema/index_converter.py))
- Unique / check constraints
- Foreign keys
- Triggers (translated through [`PLSQLTranspiler`](../schema/transpiler.py))
- Comments

**The "post-data" ordering is intentional and load-bearing.** If you create
indexes / FKs *before* loading rows, every batch insert pays a B-tree update
cost and every FK row triggers a lookup. Deferring them to a single post-load
step is 5–20× faster on large tables and avoids FK-violation errors during
parallel loads (table A's row references table B, but B is loaded by another
worker that hasn't finished yet).

The GUI worker takes this further — it sets `cfg.skip_post_data=True` for
each table-level engine call, then runs **one** post-data pass for *all*
tables together after every `extract+load` finishes
([ui/main_window.py:584](../ui/main_window.py:584)). That's why FK violations
never happen even with high parallelism.

### Step 6 — Validation (optional)

A simple `COUNT(*)` on both sides. The richer
[`MigrationValidator`](../core/validator.py) ships levels: `count`,
`checksum` (MD5 over rows), `sample` (1k random rows compared field-by-field),
`full` (every row). The CLI's `validate` subcommand exposes the full menu;
the engine's inline check is just the `count` level for speed.

### Why this shape?

- **One pipeline, six restart points.** A failure in step 4 (network blip)
  doesn't lose step 1's metadata or step 2's table — those are already
  applied. The checkpoint tells the next run "rows still pending: chunks
  17, 23, 41".
- **The post-data deferral is a load-time optimization, not a feature.** If
  you ever wonder why "Phase 2" exists in the GUI worker, this is why.
- **`MigrationStats` is observable.** Every step updates `stats.current_step`
  and emits via `_progress_cb`. The CLI uses it for a tqdm-style bar; the
  GUI uses it for the per-table cards in `MigrationPanel`; the AI chat reads
  it for status answers.

---

## 3. The connector layer — `connectors/`

12 backends behind a single abstract interface.

### The interface

[`BaseConnector`](../connectors/base.py:122) defines the contract every
backend must implement:

```python
def connect(self) -> None
def disconnect(self) -> None
def fetchone(self, sql, params=None) -> tuple | None
def fetchall(self, sql, params=None) -> list[tuple]
def stream_rows(self, table, where, columns, batch_size) -> Iterator[list[tuple]]
def list_tables(self, schema) -> list[str]
def get_table_meta(self, schema, table) -> TableMeta
def get_full_table_meta(self, schema, table) -> FullTableMeta   # default impl wraps get_table_meta
def bulk_load(self, table, schema, data_iter, columns) -> int
def test_connection(self) -> tuple[bool, str]                   # default impl provided
```

### The registry

[`CONNECTOR_REGISTRY`](../connectors/__init__.py:18) is a flat dict mapping
DB-type strings to connector classes:

```python
CONNECTOR_REGISTRY = {
    "oracle":       OracleConnector,
    "postgres":     PostgresConnector,
    "mysql":        MySQLConnector,
    ...
    # Cloud aliases — same connector, different hostname
    "aws_rds_pg":   PostgresConnector,
    "azure_sql":    MSSQLConnector,
    "oci_oracle":   OracleConnector,
    ...
}
```

Cloud-managed databases (RDS Postgres, Aurora MySQL, Azure SQL, Cloud SQL,
OCI Oracle) all use the same connector as their underlying engine — only
the hostname differs. That's why the registry has 30+ entries but only
12 implementations.

### How a migration picks a connector

1. CLI: `--source oracle` → `get_connector("oracle")` →
   [`OracleConnector`](../connectors/oracle.py)
2. GUI: drag the "Oracle" node from the palette onto the canvas → the node's
   `db_type` field is `"oracle"` → same `get_connector` lookup
3. The class (not an instance) is stored in `MigrationConfig.source_connector_cls`,
   then instantiated *inside the worker thread* with `cfg.source_config` so
   each parallel worker has its own connection.

### What goes inside a connector?

Take [`oracle.py`](../connectors/oracle.py) — the most complex one — as an
example. It's ~570 lines split into:

- `connect / disconnect` — using `oracledb` thin mode (no Oracle Instant
  Client required, makes packaging trivial)
- DML helpers (`fetchone`, `fetchall`, `stream_rows` with server-side cursors
  for large result sets)
- Schema introspection — heavy SQL queries against `ALL_TAB_COLUMNS`,
  `ALL_INDEXES`, `ALL_CONSTRAINTS`, `ALL_TRIGGERS`, `ALL_SEQUENCES`,
  `USER_TAB_COMMENTS`, etc.
- `bulk_load` — falls back to `executemany` since Oracle doesn't have a
  COPY equivalent, but the engine doesn't typically migrate *into* Oracle
  bulk; the FlashDirectPipe is the hot path

Postgres ([`postgres.py`](../connectors/postgres.py)) is much shorter because
it uses psycopg's native `COPY FROM STDIN` for `bulk_load` — single
fastest path of any backend.

### Adding a new connector

Three steps:

1. Subclass `BaseConnector` in `connectors/your_db.py`
2. Add it to `CONNECTOR_REGISTRY` in `connectors/__init__.py`
3. Add a node icon to `ui/canvas.py` if you want the GUI palette entry

Tests under [`tests/test_connector_registry.py`](../tests/test_connector_registry.py)
will pick it up automatically.

---

## 4. Schema, types, and DDL — `schema/`

Everything that converts source-flavored SQL → target-flavored SQL lives here.

### `metadata_migrator.py` — the orchestrator

[`MetadataMigrator`](../schema/metadata_migrator.py) is the only thing in
`schema/` the engine talks to. Two methods:

- `apply_pre_data` — sequences + CREATE TABLE
- `apply_post_data` — PKs, indexes, unique/check constraints, FKs, triggers,
  comments

Underneath, it delegates to specialized converters (next section).

### Type mapping — `core/type_mapper.py`

[`TypeMapper`](../core/type_mapper.py) translates source column types to
target column types. The mapping table is driven by tuples of
`(source_db, target_db)` so each pair has its own ruleset.

Examples:
- Oracle `NUMBER(10,0)` → PostgreSQL `INTEGER` if precision ≤ 9, else `BIGINT`
- Oracle `VARCHAR2(4000 BYTE)` → PostgreSQL `VARCHAR(4000)` (PG counts chars,
  not bytes — but PG VARCHAR is byte-permissive in practice)
- Oracle `CLOB` → PostgreSQL `TEXT`
- Oracle `BLOB` → PostgreSQL `BYTEA`
- Oracle `DATE` → PostgreSQL `TIMESTAMP` (Oracle DATE includes time)

There's also `map_with_context(src_type, table_name, column_name)` for
overrides the user set in the type-mapping dialog. That's how a column-level
type override propagates from UI → DDL.

### Specialized converters

- [`partition_converter.py`](../schema/partition_converter.py) — Oracle
  `PARTITION BY RANGE/LIST/HASH` → PostgreSQL declarative partitioning;
  flags `INTERVAL` and `REFERENCE` as gaps (no PG equivalent)
- [`index_converter.py`](../schema/index_converter.py) — Oracle BITMAP /
  REVERSE / IOT / function-based indexes → closest PG analog; falls back to
  B-tree with a warning when no equivalent exists
- [`package_converter.py`](../schema/package_converter.py) — Oracle PACKAGE +
  PACKAGE BODY → PG schema with namespaced functions
- [`job_converter.py`](../schema/job_converter.py) — `DBMS_SCHEDULER` →
  pg_cron when available, otherwise emits a stub
- [`synonym_converter.py`](../schema/synonym_converter.py) — Oracle synonyms
  → PG views or search_path tweaks

Each one has its own test file under `tests/`. They're independent so you can
exercise them in isolation.

### `transpiler.py` — PL/SQL → PL/pgSQL

[`PLSQLTranspiler`](../schema/transpiler.py:43) is a hybrid:

1. **`sqlglot` first** — a high-quality SQL transpiler. Handles DML inside
   anonymous blocks well. *Skipped* for procedure / function / package /
   trigger bodies because sqlglot mangles PL/SQL declarations and exception
   blocks ([transpiler.py:103](../schema/transpiler.py:103)).
2. **50+ regex / structural transforms** — fix the things sqlglot misses:
   `EXCEPTION` blocks → PL/pgSQL `EXCEPTION`, `CURSOR ... IS` → `OPEN ...
   FOR`, `DBMS_OUTPUT.PUT_LINE` → `RAISE NOTICE`, Oracle outer-join `(+)`
   → `LEFT JOIN`, `NVL` → `COALESCE`, `SYSDATE` → `CURRENT_TIMESTAMP`,
   `DECODE` → `CASE WHEN`, etc.

The result is `TranspileResult(original, converted, warnings, object_type,
object_name)`. Warnings are non-fatal — they're surfaced into the project's
gap report so a human knows what to review by hand.

### `migration_advisor.py` — the 95% / 5% honesty contract

This is the credibility play.
[`MigrationAdvisor`](../schema/migration_advisor.py) takes a list of Oracle
constructs (partitions, indexes, PL/SQL routines) and emits a
`MigrationReport`:

- **`auto_converted`** — list of constructs the tool fully translated, with
  the resulting PG SQL
- **`gaps`** — list of constructs that *can't* be auto-converted, with a
  reason ("PostgreSQL has no BITMAP index — falling back to B-tree", "FAST
  refresh requires Oracle MV log", etc.) and a concrete workaround
  suggestion
- **`auto_pct`** — calculated automatically

The benchmark script [`scripts/bench_realistic_dump.py`](../scripts/bench_realistic_dump.py)
runs the advisor against a synthetic 4 000-object Oracle dump that mirrors
realistic distribution (most partitions are RANGE-by-date, most indexes are
B-tree, most PL/SQL is straight-line); it currently gates at **95.5%**.

The CLI surface is `python main.py advise -i file.sql --format markdown`;
the GUI surface is the **Gap Report** tab. Same engine on both.

---

## 5. The desktop GUI — `ui/`

PyQt6, not Qt for Python — the project standardized on PyQt6 once it became
clear we needed Qt 6.5+ features (text-rendering performance on Windows). The
GUI is structured as one giant `MainWindow` with a stacked panel layout.

### Boot sequence

[`main.py:_launch_gui`](../main.py:423) →
[`MainWindow`](../ui/main_window.py) constructor → builds:

1. The **canvas** ([`ui/canvas.py`](../ui/canvas.py)) — drag-drop nodes,
   draw edges. The `MigrationCanvas` is the central widget when no panel is
   active.
2. The **toolbar** ([`main_window.py:2620+`](../ui/main_window.py:2620)) —
   horizontal action buttons: Assess, Migrate, Validate, Report, CDC,
   Migration Engine, Monitoring, etc.
3. The **left nav** — toggle buttons for History, Performance, AI Advisor 🔒,
   Diagnostics, Tasks, Scheduler 🔒, Type Mapping, Gap Report.
4. Each nav target lives in a `QStackedWidget` page, lazily instantiated
   the first time it's shown.

### The migration worker pattern

The migration *cannot* run on the Qt main thread — it would block the UI for
minutes / hours. So [`MigrationWorker`](../ui/main_window.py:401) extends
`QThread` and runs the migration in a background thread:

```
MainWindow.click(Start)
   └─► MigrationWorker(base_config, src_tables, tgt_tables).start()
         └─► Worker.run() → _run_impl()
               └─► Phase 1: ThreadPoolExecutor(parallel=4)
                     └─► engine = FlashMigrationEngine(table_cfg)
                          └─► engine.run()  ← the 6-step pipeline above
               └─► Phase 2: _apply_post_data_all()  (all tables together)
               └─► Phase 3: _sync_sequences()
               └─► Phase 4: _migrate_code_objects()  (PL/SQL transpile)
               └─► _generate_comparison_report()
               └─► _save_final_summary()
```

The worker emits Qt signals (`progress`, `finished`, `log_line`,
`state_changed`, `table_progress`); the main window's slots update widgets.
This is the standard Qt threading pattern — UI on main thread, work on worker
thread, communicate via signals.

### Panel architecture

Each panel is a `QWidget` subclass in its own file (e.g.
[`migration_panel.py`](../ui/migration_panel.py),
[`monitoring_panel.py`](../ui/monitoring_panel.py),
[`scheduler_panel.py`](../ui/scheduler_panel.py)). They expose a small
public API the main window calls; they handle their own layout, styling,
and inner state.

The unfortunate convention is that styles are **per-panel** — every panel
duplicates a dark palette in its own constructor. This is on the post-launch
deferred list; eventually a single `ui/theme.py` will own the palette. For
now it's tech debt, not a bug.

### Feature gates (none)

The tool is free with every feature enabled. `MainWindow._GATED_PANELS` and the
`License.can_*()` checks remain as a compatibility layer and always allow.

---

## 6. Licensing — `core/license.py` (no-op)

DBMigrateAIPro is free: no license key, no paid tiers, every feature enabled.
`core/license.py` is kept as a permissive compatibility layer: every plan value,
and no license file at all, resolves to unlimited limits, so the call sites in
the engine, UI and Copilot keep working unchanged.

## 7. Project workspace — `core/project_manager.py`

Every migration creates a folder with a strict layout:

```
projects/eras-to-migtest_2026-04-27_170818/
├── project.json                      ← machine-readable status
├── README.txt                        ← human-readable explainer
├── 01_assessment/                    ← pre-migration analysis
├── 02_schema_ddl/                    ← all DDL artifacts
│   ├── 00_rollback_drop_all.sql      ← undo script
│   ├── 01_sequences.sql
│   ├── 02_tables.sql                 ← CREATE TABLEs
│   ├── 05_indexes.sql
│   ├── 06_constraints.sql
│   ├── 07_triggers.sql
│   ├── 08_comments.sql
│   ├── disable_fks.sql / enable_fks.sql
│   └── disable_triggers.sql / enable_triggers.sql
├── 03_code_objects/
│   ├── original/                     ← verbatim PL/SQL from source
│   │   ├── procedures/  functions/  packages/  triggers/  jobs/
│   └── converted/                    ← transpiled PL/pgSQL
│       └── procedures/  functions/  packages/  triggers/  jobs/
├── 04_data_migration/                ← logs + comparison report
├── 05_validation/                    ← post-migration row-count / checksum reports
└── 06_final_summary/                 ← executive summary for client handover
```

### Why this matters

- **Client-handoff in one zip.** A consultant runs the migration once;
  hands the folder to the customer. The customer can rerun every DDL file
  by hand if they need to redo the migration in a sealed environment.
- **The numbering is the apply order.** Sequences before tables before
  indexes before constraints. If a customer's DBA wants to script the
  migration into their CI/CD, they execute in numeric order.
- **`00_rollback_drop_all.sql` is intentional.** Customers fear migrations
  because rollback is hard. Shipping the explicit undo script removes the
  fear.

[`ProjectManager.create()`](../core/project_manager.py:121) scaffolds the
folder; [`save_text()`](../core/project_manager.py) writes a relative path
inside it; [`update_status()`](../core/project_manager.py) updates
`project.json` (CREATED → MIGRATING → DONE / FAILED / ABORTED).

Every project gets the full bundle: `project.json`, `README.txt`, the
data-migration logs and the DDL artifacts.

---

## 8. Self-driving / Autopilot — `ai/`

Important: this is a **local** intelligence subsystem. There is no external
API call, no LLM hosting requirement, no API key. Everything runs on the
user's machine.

### Components

- [`ai/agent.py`](../ai/agent.py) — `MigrationAgent`, the conversational REPL
  surfaced via `python main.py ai-chat`. Pattern-matches user input against
  a tool registry and generates step-by-step responses.
- [`ai/autopilot.py`](../ai/autopilot.py) — full pipeline: pre-flight check
  → schema convert → row migrate → quarantine bad rows → validate → roll back
  on failure. Used by the GUI's "🤖 DBMigratePro AI" panel.
- [`ai/schema_advisor.py`](../ai/schema_advisor.py) — schema-level analysis
  (which tables are large, which have FK cycles, which have BLOBs, etc.).
- [`ai/anomaly_detector.py`](../ai/anomaly_detector.py) — flags rows whose
  values fall outside expected distributions during migration.
- [`ai/auto_mapper.py`](../ai/auto_mapper.py) — column-name fuzzy matching
  for source / target schema renames.
- [`ai/performance_predictor.py`](../ai/performance_predictor.py) —
  predicts time-to-completion based on row count, average row size, and
  observed throughput on the first N partitions.
- [`ai/issue_registry.py`](../ai/issue_registry.py) — catalog of known
  Oracle→PG quirks, with detection rules and workarounds. The advisor
  consults this when classifying gaps.
- [`ai/due_diligence.py`](../ai/due_diligence.py) — DB sizing, encryption
  status, PII detection, target sizing recommendation.

### The self-driving event bus

[`core/event_bus.py`](../core/event_bus.py) (added 2026-04-26) is a
process-internal pub/sub. Engine emits `MigrationFailed`, `RowQuarantined`,
etc.; subscribers in the AI / Diagnostics layer react and produce auto-RCA
output without the user pressing a button.

This is what makes the tool "self-driving" — the user doesn't have to know
what the AI subsystem can do; it speaks up when something goes wrong.

---

## 9. CDC subsystem — `cdc/`

For tables in production where you can't afford downtime, you do an initial
bulk load and then stream changes. CDC = Change Data Capture.

### Adapters

- [`cdc/logminer.py`](../cdc/logminer.py) — Oracle: queries
  `V$LOGMNR_CONTENTS` from a privileged session, parses redo entries
- [`cdc/binlog.py`](../cdc/binlog.py) — MySQL: streams the binary log via
  `mysql-replication`
- [`cdc/pg_logical.py`](../cdc/pg_logical.py) — Postgres: subscribes to a
  logical replication slot via `pgoutput`
- [`cdc/chain.py`](../cdc/chain.py) — `CDCChainBuilder` wires source
  adapter → transform → target writer into a runnable chain

### Two ways to consume

1. **CLI**: `python main.py cdc --source oracle --target postgres --tables ...`
2. **GUI**: drag a CDC node onto the canvas, configure source/target, hit
   Start in the CDC panel

State (`session_id`, last SCN / GTID / LSN) is persisted in
[`core/cdc_store.py`](../core/cdc_store.py) so a CDC session can be paused
and resumed.

---

## 10. Performance / scale design

### Why parallel?

A single-threaded `SELECT * FROM huge_table; INSERT INTO ...` is bound by
the slowest of source-fetch, network, target-insert. Parallelizing each
stage lets all three saturate independently.

The architecture has three nested levels of parallelism:

1. **Multiple tables in parallel.** GUI worker uses
   `ThreadPoolExecutor(max_workers=4)` to migrate up to 4 tables at once
   ([main_window.py:519](../ui/main_window.py:519)).
2. **Within one table, multiple partitions in parallel.** Engine spawns
   `cfg.num_workers` (default 64, auto-tuned) extract+load workers.
3. **Within one partition, batched I/O.** Each worker batches rows
   (`cfg.batch_size`, default 10 000) before COPY/INSERT to amortize
   round-trip cost.

### Auto-tuning

[`FlashMigrationEngine._auto_tune`](../core/engine.py) reads `full_meta.size_bytes`
and `full_meta.row_count`, then picks worker count and batch size based on:

- Tables < 1 GB: 4 workers, 10 000 batch
- Tables 1–10 GB: 16 workers, 50 000 batch
- Tables > 10 GB: 64 workers, 100 000 batch

Plus an in-flight `AutoScaler` that nudges these every 10 chunks based on
live CPU / memory ([engine.py:410](../core/engine.py:410)).

### Memory bounds

`ArrowBufferManager` has a configurable max-buffer ceiling
([core/arrow_buffer.py](../core/arrow_buffer.py)). Extractors block when
the buffer is full, providing back-pressure so a slow target doesn't blow
out RAM.

For Oracle → PG, `FlashDirectPipe` doesn't buffer at all — it streams row
tuples directly from cursor into `COPY FROM STDIN`, so memory is bounded by
Oracle's prefetch size (typically 10 000 rows).

---

## 11. Testing — `tests/`

383 tests on `claude/kind-payne`, 373 on `claude/brand-logo`, all green.

### Layout

- `test_engine.py` — `FlashMigrationEngine` end-to-end with mock connectors
- `test_connector_*.py` — one file per connector (Oracle, Postgres, MySQL...)
- `test_transpiler.py` — PL/SQL transforms, round-trip on fixture files
- `test_metadata_migrator.py` — DDL generation
- `test_partition_converter.py` / `test_index_converter.py` — schema
  converters
- `test_migration_advisor.py` — the 95% / 5% report logic
- `test_validator.py` — count / checksum / sample validation
- `test_lineage.py` — migration history records
- `test_rollback_engine.py` — rollback flow
- `test_cdc_*.py` — CDC store, status transitions

### Style

Pytest, plain functions, no class hierarchies beyond grouping. Mocks via
`unittest.mock`. No external DB needed for the suite — connectors are
mocked with in-memory shims that satisfy the `BaseConnector` interface.

### Benchmarks (separate from tests)

- [`scripts/bench_advisor.py`](../scripts/bench_advisor.py) — perf gate
  (1 000-construct workload in 0.21s; under the 30s plan target by 142×)
- [`scripts/bench_realistic_dump.py`](../scripts/bench_realistic_dump.py) —
  the 95% conversion gate against a 4 000-object synthetic Oracle dump

These run separately from `pytest` because they're slow and gate quality
rather than correctness.

---

## 12. Reading roadmap

If you have **2 hours** to understand the whole tool, read in this order:

1. [`main.py`](../main.py) — 600 lines, all the entry points
2. [`core/engine.py`](../core/engine.py) — 765 lines, the 6-step pipeline
3. [`connectors/base.py`](../connectors/base.py) — 213 lines, the contract
4. [`schema/metadata_migrator.py`](../schema/metadata_migrator.py) — 467
   lines, DDL generation
5. [`schema/transpiler.py`](../schema/transpiler.py) — 595 lines, PL/SQL →
   PL/pgSQL
6. [`schema/migration_advisor.py`](../schema/migration_advisor.py) — the
   95% / 5% report
7. [`core/license.py`](../core/license.py) — 380 lines, feature gates
8. [`ui/main_window.py`](../ui/main_window.py:401) — read just the
   `MigrationWorker._run_impl` method (lines 444–620). That's the GUI's
   migration loop.
9. [`tests/test_engine.py`](../tests/test_engine.py) — see how the engine
   gets tested with mocks; it's the cleanest way to internalize the
   contract

If you have **20 minutes**, read just sections 0–4 of this guide and then
[`core/engine.py:145–598`](../core/engine.py:145).

If you're **adding a feature**, the relevant patterns:

| Adding... | Pattern |
|---|---|
| A connector | Subclass `BaseConnector`, register, write 1 test file |
| A type mapping | Edit `core/type_mapper.py` map table |
| A PL/SQL transform | Add a regex to `_transform_*` in `schema/transpiler.py` |
| A license-gated feature | Add to `_LIMITS`, add `can_use_X()`, gate call site |
| A UI panel | New file in `ui/`, add stack index in `MainWindow` |
| A CLI command | Add a `@cli.command()` in `main.py` |
| A CDC source | New adapter in `cdc/`, register in `CDCChainBuilder` |

---

## 13. Things you should know that aren't in the code

- **Pre-data deferral is intentional, not a workaround.** If you ever
  refactor the engine, do not move post-data into the per-table loop —
  it'll break parallel migrations on FK-heavy schemas.
- **The Arrow path is the fallback, the FlashDirectPipe is the hot path.**
  Most of our customers are migrating *to* Postgres, so optimizing the
  Postgres-target path was high-leverage.
- **The 95% number is real and reproducible.** It comes from
  `bench_realistic_dump.py` and is checked into CI. Don't round it up in
  marketing copy.
- **The license system has no online check yet.** A motivated user could
  generate their own keys. That's by design for v1.0 — we ship with
  trust-based activation, add online verification post-launch when we have
  customers worth defending against.
- **ETL was descoped from v1.0 on 2026-04-28.** The toolbar button is
  removed but `ui/etl_panel.py` and `_open_etl_panel` are preserved in the
  tree to revive post-launch.
- **The classic Migration panel and the Autopilot panel are *both*
  supported.** Classic gives the user explicit control; Autopilot drives
  the same engine with sensible defaults. Don't deprecate either.

---

*Generated 2026-04-28 for the v1.0 launch (T-3). When the architecture
changes, update this guide alongside the code — its value is in being
correct, not exhaustive.*
