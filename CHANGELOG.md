# Changelog

All notable changes to DBMigrate Pro. Format: [Keep a Changelog](https://keepachangelog.com/),
versioning: [SemVer](https://semver.org/).

---

---

---

## [2.0.1] — 2026-12-10

Approved CDC start/stop and a cutover go / no-go check through the execution gate; cdc-cutover finds the stream checkpoint from --tables; clean install now includes psycopg2 and psutil.

## [2.0.0] — 2026-12-09

DBMigrateAIPro 2.0: free, every feature, source on GitHub. ai-convert converts, compiles and checks Oracle code on PostgreSQL (340 of 342 objects on a 251-table banking schema); approved execution for changes and full loads; Oracle behaviour kept for CHAR, division, NULL concatenation and error logging; clean pip install.

## [1.0.0] — 2026-05-01 (Launch)

The first public release. Database migration tool for Oracle / PostgreSQL /
MySQL / MSSQL / Snowflake / BigQuery / MongoDB / Sybase and 5+ cloud-managed
variants. Ships under the brand **DBMigrateAIPro** at
[medaxai.com](https://medaxai.com).

### Added

#### Engine
- **Flash Migration Engine** — 6-step pipeline (introspect → pre-data →
  partition → flash data → post-data → validate) with checkpoint / resume.
- **FlashDirectPipe** — bypasses Apache Arrow for any source → PostgreSQL
  target; streams rows directly into `COPY FROM STDIN`. 3–5× faster than the
  generic Arrow path on Oracle → PG.
- **Auto-tuning** — worker count and batch size tuned per table size, with
  in-flight `AutoScaler` adjusting based on live CPU / memory.
- **12 connectors**: Oracle, PostgreSQL, MySQL, MSSQL, Sybase, Snowflake,
  BigQuery, MongoDB, SQLite, Redis, Elasticsearch, DynamoDB. Plus 13 cloud
  aliases (RDS, Aurora, Azure SQL, Cloud SQL, OCI).

#### Schema generation
- **MetadataMigrator** — generates CREATE TABLE / sequences (pre-data) and
  PKs / indexes / FKs / triggers / comments (post-data) with deferred
  application to avoid FK violations during parallel load.
- **PartitionConverter** — Oracle `PARTITION BY RANGE/LIST/HASH` →
  PostgreSQL declarative partitioning; flags `INTERVAL` and `REFERENCE` as
  gaps.
- **IndexConverter** — Oracle BITMAP / REVERSE / IOT / function-based →
  closest PG analog with B-tree fallback.
- **PLSQLTranspiler** — `sqlglot` first pass + 50+ Oracle-specific regex
  transforms.
- **MigrationAdvisor** — emits the 95% / 5% gap report. Verified at 95.5%
  on a 4 000-object synthetic Oracle dump
  ([scripts/bench_realistic_dump.py](scripts/bench_realistic_dump.py)).

#### CLI
- `migrate`, `validate`, `transpile`, `advise`, `cdc`, `list-connectors`,
  `test-connection`, `ai-chat`.
- All commands respect a JSON config file via `--config`.

#### Desktop GUI (PyQt6)
- Drag-and-drop migration canvas with source / target / transform nodes.
- **Migration Panel** — per-table progress cards with rows / throughput /
  status.
- **Migration Advisor Panel** ("Gap Report" tab) — 95% / 5% report
  rendered with drill-down per construct.
- **Autopilot panel** — pre-flight, schema convert, row migrate, quarantine
  bad rows, validate, rollback on failure.
- **Scheduler panel** (Pro+) — cron-style scheduled migrations.
- **Diagnostics panel** — auto-RCA via the self-driving event bus.
- **Performance panel** — live KPI cards.
- **Monitoring panel / Digital HUD** — translucent live overlay.
- Global `sys.excepthook` + Qt message handler — app shows error dialog
  instead of crashing.

#### License system
- HMAC-signed offline license keys, format `DBMP-<base32>-<hmac8>`.
- Three plans: HOBBY (free, 5 tables, 2 workers, 3 connectors), PRO ($79/yr,
  16 workers, all connectors), ENTERPRISE (custom, 64 workers, lifetime).
- Feature gates: `cdc`, `ai_advisor`, `scheduler`, `ddl_export_bundle`,
  `checksum_validation`, `email_notify`, `full_plsql`.
- License dialog with case-insensitive key entry; persisted at
  `~/.dbmigratepro/license.json`.

#### Project workspace
- Standard 6-folder layout for every migration:
  `01_assessment/`, `02_schema_ddl/`, `03_code_objects/{original,converted}`,
  `04_data_migration/`, `05_validation/`, `06_final_summary/`.
- DDL artifacts including a `00_rollback_drop_all.sql` script.
- Project status lifecycle: CREATED → MIGRATING → DONE / FAILED / ABORTED.

#### Validation
- Levels: `count`, `checksum` (MD5 over rows), `sample` (random 1k rows
  field-by-field), `full` (every row).

#### CDC (Change Data Capture)
- Oracle LogMiner adapter, MySQL binlog adapter, PostgreSQL pgoutput
  adapter.
- `CDCChainBuilder` wires source → transform → target.
- Session state persisted via `core/cdc_store.py`.

#### Local AI assistant
- `MigrationAgent` (offline, no external API). Pattern-match REPL via
  `python main.py ai-chat`. *Will be replaced by the LLM-powered Migration
  Copilot in v1.2 — see `docs/specs/v1.2_migration_copilot.md`.*

#### Documentation
- Architecture guide ([docs/ARCHITECTURE_GUIDE.md](docs/ARCHITECTURE_GUIDE.md))
  — 862-line top-to-bottom walkthrough.
- 8 migration whitepapers (Oracle→PG, MySQL→PG, MSSQL→PG, MongoDB→PG,
  MSSQL→Snowflake, Oracle→Snowflake, Oracle→MySQL, PG→BigQuery).
- Methodology whitepaper + 14-prompt library.
- Pricing page, donate page, about/contact/legal pages on
  [medaxai.com](https://medaxai.com).

#### Security
- Database credentials stored via OS keychain
  (`core/credential_keyring.py`) — no plaintext passwords on disk.
- Audit log for credential access at `~/.dbmigratepro/audit/credentials.log`.

#### Updates
- **Update-available banner.** Background fetch from
  `https://medaxai.com/version.json` on app startup; non-blocking; fails
  silently if the network is down. Compares `latest` (and optional
  `min_supported`) against `APP_VERSION`; if newer, shows a slim banner
  above the topbar with "Release notes" + "Download" links and a per-version
  ✕ dismiss. Honors `DBMP_NO_UPDATE_CHECK=1` for air-gapped customers.
  Cached for 6 hours under `~/.dbmigratepro/update_state.json`.
  ([core/update_checker.py](core/update_checker.py))

### Fixed (during pre-launch hardening, 2026-04-26 → 2026-04-28)
- License key encoder produced keys that failed their own round-trip
  (uppercased base64 payload). Switched payload to base32 — case-insensitive
  by design.
- Classic Migration panel never wrote `02_tables.sql` (CREATE TABLE DDL).
  `target_ddl` now surfaced through `MigrationStats`; written between Phase
  1 and Phase 2.
- `terminate()` on a running migration left the project orphaned in
  CREATED status. Now marks `ABORTED`.
- `pg_incremental` crashed on tables without `updated_at`. Auto-detects
  via existing `detect_ts_column` helper (preference: `updated_at` >
  `modified_at` > `created_at` > any timestamptz). Clear error message if
  no timestamp column exists.
- `pg_incremental` called `Connection.executemany` (psycopg3 only exposes
  it on Cursor). Switched to `with conn.cursor() as cur: cur.executemany(...)`.
- Cleared 77 API-drift test failures from earlier engine refactor; full
  suite now 383/383 passing.

### Removed
- All external AI SDK integrations (commit `f8cc2be`). v1.0 is 100%
  built-in. *v1.2 reverses this with optional bring-your-own-key for
  premium models.*
- Website ETL feature claims — descoped from launch
  (commit `b1a6ab3`).
- 🔀 ETL toolbar button removed from desktop app — matches the website
  descope. The handler `_open_etl_panel` and `ui/etl_panel.py` are kept
  in the tree to revive post-launch.

### Known issues
- `SQL%ROWCOUNT` PL/SQL transpilation produces a syntactically broken
  output line (mid-line `--` comment). Manual fix needed; logged for
  v1.0.1.
- Online license verification is not yet implemented. v1.0 ships with
  trust-based offline activation; online verification arrives in v1.2.
- Per-panel theme palettes are duplicated. Centralized `ui/theme.py` is
  on the post-launch deferred list.

### Numbers
- **Test suite:** 383 / 383 passing, 0 failing.
- **95% conversion gate:** 95.5% on a 4 000-object synthetic Oracle dump.
- **Performance gate:** 1 000-construct workload in 0.39s — 76× under the
  30s plan target.

---

## Roadmap

- **v1.1** (~2026-06-05): **Merkle-tree validation + differential re-runs.**
  Per-partition cryptographic fingerprints; matching roots prove integrity
  in seconds instead of hours; re-runs ship only changed rows.
  Spec: [docs/specs/v1.1_merkle_validation.md](docs/specs/v1.1_merkle_validation.md).
  Implementation begins 2026-05-15.

- **v1.2** (~2026-08-01): **Migration Copilot.** LLM-powered conversational
  AI driving the engine via tool-use. Pluggable provider (OpenAI /
  Anthropic / Groq / Ollama / offline rules-based). RAG over the
  whitepapers + Oracle→PG quirk knowledge base. Approval flow for
  destructive actions.
  Spec: [docs/specs/v1.2_migration_copilot.md](docs/specs/v1.2_migration_copilot.md).
  Implementation begins 2026-06-08.

- **v2.0** (TBD): Snapshot-from-CDC-stream (true zero-downtime, no gap
  window).
