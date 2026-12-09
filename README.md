<div align="center">

# DBMigrate AI Pro

**The honest database migration tool.**

Oracle to PostgreSQL migration — schema, data and PL/SQL — converted,
compiled on your target, validated and explained. Free, every feature
unlocked, running on your own machine.

[Website](https://medaxai.com) ·
[Documentation](https://medaxai.com/docs) ·
[Changelog](./CHANGELOG.md) ·
[Architecture Guide](./docs/ARCHITECTURE_GUIDE.md)

</div>

---

## What is this

DBMigrate AI Pro is a desktop application and CLI that handles the hard
parts of moving a production database from one engine to another:

- **Schema conversion** with explicit gap reporting — you see exactly which
  Oracle constructs need a person to decide
- **PL/SQL → PL/pgSQL conversion** — packages, triggers, cursors,
  exceptions, collections and Oracle object types; converted code is
  **compiled on a real PostgreSQL target**, so results are measured, not
  claimed
- **Parallel data migration** — Oracle → PostgreSQL streams into PG's
  `COPY FROM STDIN` across partition-parallel workers, with checkpoints so
  an interrupted load resumes without duplicates
- **Merkle-tree validation** — per-partition cryptographic fingerprints on
  both sides pinpoint where source and target differ
- **CDC** via Oracle LogMiner, MySQL binlog and PostgreSQL logical
  decoding, with pre-flight checks, sequence reconciliation and a guided
  cutover
- **Same-engine copies** — native Oracle → Oracle and PostgreSQL →
  PostgreSQL, plus Oracle → MongoDB
- **AI layer** — Migration Copilot, a knowledge base over the PostgreSQL 18
  and Oracle docs with cited answers, and a repair agent that proves a fix
  in a rolled-back sandbox and returns it for review (it never applies
  anything itself)
- **Client-handoff workspace** — a numbered project folder with every DDL
  artifact, conversion report and rollback script written to disk

No cloud account, no Docker required, no data leaves your network.

### Measured result

On one large real Oracle schema (SCOTT: 567 code objects, including object
and collection types, packages and triggers), **562 objects (99.1%)
converted and compiled on PostgreSQL**; the other 5 are invalid in Oracle
itself. That is one schema, not a guarantee — run the assessment on yours.
The full list of 161 known Oracle → PostgreSQL conversion issues and how
each is handled is in
[docs/conversion/ISSUE_CATALOG.md](./docs/conversion/ISSUE_CATALOG.md).

## Who it's for

| You are… | What you get |
|---|---|
| An Oracle DBA or developer moving to PostgreSQL | PL/SQL converted and compiled on your target, with a clear list of what still needs you |
| A consultant migrating client databases | A repeatable assessment and a client-handoff folder of every artifact |
| A platform team moving to managed PostgreSQL | RDS / Aurora / Cloud SQL / Azure via the same engine, inside your network |
| A team that must prove the data is right | Merkle validation that localises any mismatch, plus an audit trail on disk |

## Install

> Requires **Python 3.12** (tested on Windows 11; macOS and Linux run the same code).

```bash
# Clone and enter
git clone https://github.com/rakeshmamidaladba/DBMigrateAIPro.git
cd DBMigrateAIPro

# Install dependencies
pip install -r requirements.txt

# Run
python main.py
```

> **Windows:** keep the folder path short (e.g. `C:\Users\you\Downloads\DBMigrateAIPro`).
> The Qt libraries nest files about 145 characters deep, and Windows' default
> 260-character path limit then stops `pip install` partway through. Use a path
> under about 100 characters, or [enable long paths](https://pip.pypa.io/warnings/enable-long-paths).

That's it — the desktop app launches with every feature available. No
license key, no sign-up.

**Optional — local AI model for the Copilot.** The Copilot works without it, on
the built-in rules engine. To run a local GGUF model in-process:

```bash
pip install -r requirements-ai.txt
```

`llama-cpp-python` has no prebuilt Windows package on PyPI, so pip compiles it:
that needs a C++ compiler and Windows long-path support. See the notes in
`requirements-ai.txt` for prebuilt CPU wheels.

### Headless / CI usage

```bash
python main.py migrate \
  --source oracle  --source-host db.corp \
  --source-user hr --source-pass $ORACLE_PW \
  --source-db ORCL --table HR.EMPLOYEES \
  --target postgres --target-host pg.corp \
  --target-user pg_user --target-pass $PG_PW \
  --target-db hr_pg

python main.py advise -i orcl_dump.sql --format markdown   # assessment / gap report
python main.py transpile ...          # PL/SQL → PL/pgSQL
python main.py verify-conversion ...  # compile converted code on PostgreSQL
python main.py validate ...           # row-count / checksum / sample / full
python main.py cdc-preflight ...      # check CDC prerequisites
python main.py cdc ...                # replicate changes
```

Run `python main.py --help` for the full surface.

## Quick links

- 🌐 **Website:** [medaxai.com](https://medaxai.com)
- 📘 **Docs:** [medaxai.com/docs](https://medaxai.com/docs)
- 📋 **Changelog:** [CHANGELOG.md](./CHANGELOG.md)
- 🏗️ **Architecture Guide:** [docs/ARCHITECTURE_GUIDE.md](./docs/ARCHITECTURE_GUIDE.md)
- 🐛 **Issues:** [GitHub Issues](https://github.com/rakeshmamidaladba/DBMigrateAIPro/issues)
- ✉️ **Contact:** hello@medaxai.com

## Shipped so far

- **v1.0** (2026-05-01) — initial release: connectors, schema and PL/SQL
  conversion with gap report, parallel load, CDC.
- **v1.1** — **Merkle-tree validation**: per-partition fingerprints that localise any mismatch.
- **v1.2** — **Migration Copilot.** Conversational AI driving the engine
  through tools; bring your own Anthropic or OpenAI key, or use the local
  provider.
- **v2.0** (2026-12) — AI migration agent: documentation knowledge base,
  repair agent, conversion agent (`ai-convert`: every object converted,
  compiled and checked on PostgreSQL, or explained), and an approved-execution
  gate for changes and loads (plan → human approval → execute → verify → undo).

## License

DBMigrate AI Pro is **free to use** — every feature is unlocked and no
license key is needed. Source code is publicly readable for transparency,
security review and contribution. See [LICENSE](./LICENSE) for the terms
on redistribution and rebranding.

---

<div align="center">

Built by [MedaxAI](https://medaxai.com).
Made for DBAs and platform teams who don't want to be afraid of migration day.

</div>
