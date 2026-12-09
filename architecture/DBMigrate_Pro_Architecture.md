# DBMigrate Pro — Full Architecture Document
**Version:** 1.0
**Date:** March 26, 2026
**Project Path:** D:\Our_Projects\migret

---

## 1. Vision & Goal

Build a **commercial-grade cross-database migration tool** with:
- **Flash Migration Mode** — migrate 1 TB tables in **1–2 minutes** (vs 2+ hours with competitors)
- **Drag & Drop Visual Canvas** — no CLI, no config files, pure visual pipeline building
- **Passive Income SaaS/Desktop model** targeting DBAs and enterprises

### Core Differentiators vs Competitors (AWS DMS, ora2pg, Striim, Attunity)

| Feature | AWS DMS | ora2pg | **DBMigrate Pro** |
|---|---|---|---|
| Speed for 1 TB | ~2 hours | ~1 hour | **~1–2 minutes** |
| Drag & Drop Canvas | No | No | **Yes** |
| Visual column mapping | Basic | No | **Yes** |
| PL/SQL auto-transpile | No | Partial | **Yes** |
| Flash binary mode | No | No | **Yes** |
| Real-time CDC chain | Yes | No | **Yes** |
| Desktop + Cloud | Cloud only | CLI only | **Both** |

---

## 2. Why Competitors Are Slow

Traditional tools use this approach:
```
DB → SQL Query → Row-by-Row → Network → INSERT → DB
```
**DBMigrate Pro Flash Engine:**
```
DB → Native Binary Chunk → Apache Arrow (columnar) → Parallel Stream → Bulk Load → DB
```

The key insight: **bypass the SQL layer entirely** and use each database's native bulk I/O protocol.

---

## 3. Flash Migration Engine Architecture

### Speed Targets

| Approach | Speed | 1 TB Time |
|---|---|---|
| Traditional SQL row-by-row | ~50 MB/s | 5+ hours |
| JDBC batch insert | ~150 MB/s | 2 hours |
| Parallel workers + bulk load | ~500 MB/s | 35 min |
| **Flash Mode (native binary + Arrow)** | **8–10 GB/s** | **~1.5–2 min** |

### Hardware Requirements for Flash Mode
- 32–64 CPU cores (parallel workers)
- 64 GB+ RAM (Arrow in-memory buffer)
- NVMe SSD for staging (3–7 GB/s I/O)
- 10GbE+ network (or same-datacenter / same-cloud-region)

### Flash Engine Pipeline

```
┌─────────────────────────────────────────────────────────────────┐
│                     FLASH MIGRATION ENGINE                       │
│                                                                 │
│  SOURCE DB                                                       │
│  ┌──────────┐                                                    │
│  │ Table    │ → Partition Splitter (by ROWID / PK range)        │
│  │  1 TB    │   → 64 chunks × ~16 GB each                       │
│  └──────────┘                                                    │
│       ↓                                                          │
│  ┌──────────────────────────────────┐                            │
│  │   64 Parallel Native Extractors  │                            │
│  │   Oracle  : Direct Path Read     │                            │
│  │   Postgres: COPY TO STDOUT       │                            │
│  │   MySQL   : SELECT INTO OUTFILE  │                            │
│  │   MSSQL   : BCP OUT              │                            │
│  └──────────────────────────────────┘                            │
│       ↓                                                          │
│  ┌──────────────────────────────────┐                            │
│  │   Apache Arrow IPC Buffer        │  ← zero-copy columnar     │
│  │   LZ4 compressed in-memory       │                            │
│  │   Memory-mapped staging (mmap)   │                            │
│  └──────────────────────────────────┘                            │
│       ↓                                                          │
│  ┌──────────────────────────────────┐                            │
│  │   64 Parallel Bulk Loaders       │                            │
│  │   PostgreSQL : COPY FROM STDIN   │                            │
│  │   MySQL      : LOAD DATA INFILE  │                            │
│  │   SQL Server : BULK INSERT / BCP │                            │
│  │   Snowflake  : PUT + COPY INTO   │                            │
│  │   BigQuery   : Storage Write API │                            │
│  └──────────────────────────────────┘                            │
│       ↓                                                          │
│  TARGET DB — 1 TB loaded in ~1–2 minutes                        │
└─────────────────────────────────────────────────────────────────┘
```

---

## 4. Drag & Drop Visual Canvas Model

### Canvas Interactions

```
┌──────────────────────────────────────────────────────────────────┐
│  MIGRATION CANVAS                               [Run Flash ⚡]   │
├──────────────────────────────────────────────────────────────────┤
│                                                                  │
│  ┌──────────────┐     ┌───────────────┐     ┌───────────────┐   │
│  │ 🔶 Oracle    │────▶│ ⚡ TRANSFORM  │────▶│ 🐘 PostgreSQL │   │
│  │  PROD_HR     │     │  [optional]   │     │  hr_target    │   │
│  │              │     │               │     │               │   │
│  │ 📋 EMPLOYEES │     │ • filter rows │     │ 📋 employees  │   │
│  │ 📋 SALARY    │     │ • rename cols │     │ 📋 salary     │   │
│  │ 📦 PKG_PAY   │     │ • cast types  │     │ ⚙️ functions  │   │
│  └──────────────┘     └───────────────┘     └───────────────┘   │
│                                                                  │
│  [+ Add Source]  [+ Add Target]  [+ Add Transform]               │
└──────────────────────────────────────────────────────────────────┘
```

### Drag & Drop Interactions

| Action | Result |
|---|---|
| Drag DB connection → canvas | Adds a DB node |
| Drag table from source tree → target node | Maps table automatically |
| Drag column from source → column in target | Maps individual column |
| Draw arrow between nodes | Creates migration pipeline |
| Drag transform block onto arrow | Adds data transformation |
| Right-click table → "Flash Migrate" | Instant 1-click migration |
| Double-click arrow | Opens column mapping editor |

---

## 5. Python Technology Stack

### Core Engine
```
pyarrow          — Apache Arrow: columnar in-memory format, zero-copy
ray              — Distributed parallel workers (32–64 threads)
asyncio          — Async I/O for concurrent streaming
lz4              — Ultra-fast compression (optimized for speed over ratio)
mmap (stdlib)    — Memory-mapped staging buffer (OS-level zero-copy)
```

### Database Connectors
```
cx_Oracle            — Oracle (Direct Path Read API)
psycopg[binary]      — PostgreSQL (binary COPY protocol)
aiomysql             — MySQL (async streaming)
pyodbc               — SQL Server (BCP interface)
snowflake-connector-python
google-cloud-bigquery
pymongo
```

### UI — Drag & Drop Canvas
```
PyQt6            — Desktop app with QGraphicsScene for canvas nodes
PyQt6-WebEngine  — Embedded browser for rich rendering
```

### Schema Intelligence
```
sqlglot          — SQL dialect transpiler (Oracle → PG, MySQL → PG, etc.)
```

### Packaging & Distribution
```
PyInstaller      — Package as standalone .exe / .app (no Python needed)
FastAPI          — REST API for cloud/remote connections
```

---

## 6. Project Directory Structure

```
migret/
├── architecture/               ← This document lives here
│   └── DBMigrate_Pro_Architecture.md
│
├── core/                       ← Flash Engine
│   ├── __init__.py
│   ├── engine.py               ← Main FlashMigrationEngine class
│   ├── partition.py            ← Table partitioner (ROWID / PK splitter)
│   ├── extractor.py            ← Parallel native extractors
│   ├── loader.py               ← Parallel bulk loaders
│   ├── arrow_buffer.py         ← Apache Arrow IPC buffer manager
│   ├── checkpoint.py           ← Progress save & resume
│   └── type_mapper.py          ← Cross-DB data type mapping
│
├── connectors/                 ← DB Connectors
│   ├── __init__.py
│   ├── base.py                 ← Abstract BaseConnector
│   ├── oracle.py               ← Oracle connector
│   ├── postgres.py             ← PostgreSQL connector
│   ├── mysql.py                ← MySQL connector
│   ├── mssql.py                ← SQL Server connector
│   ├── snowflake_conn.py       ← Snowflake connector
│   ├── bigquery_conn.py        ← BigQuery connector
│   └── mongodb_conn.py         ← MongoDB connector
│
├── schema/                     ← Schema conversion
│   ├── __init__.py
│   ├── introspector.py         ← Read source schema metadata
│   ├── converter.py            ← Convert DDL across dialects (sqlglot)
│   └── transpiler.py           ← PL/SQL → PL/pgSQL transpiler
│
├── cdc/                        ← Change Data Capture
│   ├── __init__.py
│   ├── logminer.py             ← Oracle LogMiner reader
│   ├── binlog.py               ← MySQL binlog reader
│   └── chain.py                ← Multi-node CDC chain manager
│
├── ui/                         ← Drag & Drop Canvas UI
│   ├── __init__.py
│   ├── main_window.py          ← PyQt6 MainWindow
│   ├── canvas.py               ← QGraphicsScene drag-drop canvas
│   ├── nodes.py                ← DB node widgets
│   ├── edges.py                ← Connection arrows
│   ├── panels/
│   │   ├── dashboard.py
│   │   ├── live_monitor.py
│   │   ├── assessment.py
│   │   └── settings.py
│   └── assets/                 ← Icons, themes
│
├── tests/                      ← Unit & integration tests
│   ├── test_partition.py
│   ├── test_extractor.py
│   ├── test_loader.py
│   └── test_type_mapper.py
│
├── main.py                     ← Entry point
├── requirements.txt
└── README.md
```

---

## 7. Phased Build Plan

### Phase 1 — Flash Core MVP (8 weeks) ← CURRENT
**Goal:** Oracle → PostgreSQL, 1 TB in under 2 minutes, basic drag-drop canvas

- [ ] Project structure setup
- [ ] Oracle connector (cx_Oracle, Direct Path)
- [ ] PostgreSQL connector (psycopg binary COPY)
- [ ] Partition splitter (ROWID-based for Oracle, PK-range for others)
- [ ] Apache Arrow IPC buffer manager
- [ ] 64-worker parallel extractor pool (Ray)
- [ ] Parallel bulk loader (PostgreSQL COPY FROM STDIN)
- [ ] Checkpoint & resume system
- [ ] Basic type mapping (Oracle → PostgreSQL)
- [ ] PyQt6 drag-drop canvas (DB nodes + arrows)
- [ ] Flash migration trigger from UI

### Phase 2 — Multi-DB Expansion (6 weeks)
- [ ] MySQL connector & loader
- [ ] SQL Server connector (BCP)
- [ ] Cloud targets: Snowflake (PUT+COPY), BigQuery (Storage Write API)
- [ ] Schema auto-convert with sqlglot
- [ ] Column mapping editor in canvas
- [ ] Transform blocks (filter, rename, cast)

### Phase 3 — Intelligence Layer (4 weeks)
- [ ] PL/SQL → PL/pgSQL transpiler
- [ ] Oracle LogMiner CDC reader
- [ ] MySQL binlog CDC reader
- [ ] Multi-node CDC chain manager
- [ ] Data validation (row count + MD5 checksum)
- [ ] Assessment & risk scoring module

---

## 8. Passive Income / Pricing Model

```
Tier          Price          Target Customers
─────────────────────────────────────────────────────────
Community     Free           Developers / marketing / OSS users
Pro           $49/month      Freelance DBAs, small teams, 1–2 DBs
Team          $199/month     5 DBs, CDC enabled, cloud targets
Enterprise    $999/month     Unlimited DBs, on-prem, SLA, support
```

### Why This Sells
- Oracle licenses cost $50,000+/year per processor
- DBAs need to migrate off Oracle urgently (cost savings)
- $199/month to migrate a 1 TB Oracle DB to PostgreSQL in 2 minutes is an **instant sell**
- Existing tools (AWS DMS) charge per GB transferred — expensive at scale
- No competitor offers drag-and-drop + flash speed combined

---

## 9. Key Technical Challenges & Solutions

| Challenge | Solution |
|---|---|
| 1 TB in 2 min requires ~8 GB/s | Native binary protocols + 64 parallel workers + Arrow zero-copy |
| Oracle ROWID partitioning | Use `DBMS_ROWID` to split table into N equal chunks |
| Type mismatches (NUMBER → NUMERIC) | type_mapper.py with full Oracle→PG type table |
| LOB/CLOB columns are slow | Stream in 64 MB chunks, separate worker pool |
| PL/SQL is Oracle-specific | sqlglot + custom transpiler rules |
| Network is the bottleneck | LZ4 compression + same-datacenter recommendation |
| Failure mid-migration | Checkpoint every 100k rows, resume from last good chunk |

---

## 10. CDC (Change Data Capture) Architecture

After the initial Flash load, CDC keeps source and target in sync in real-time:

```
Oracle LogMiner  ──┐
MySQL Binlog     ──┤──▶ CDC Event Queue ──▶ Transformer ──▶ Target DB
PG Logical Repr  ──┘         (asyncio)          (sqlglot)
```

- Lag target: **< 100ms** end-to-end
- Multi-node chains: Oracle → PG → Snowflake → MongoDB (cascading)
- Auto-reconnect & heartbeat monitoring

---

*Document generated: March 26, 2026*
*Project: DBMigrate Pro — D:\Our_Projects\migret*
