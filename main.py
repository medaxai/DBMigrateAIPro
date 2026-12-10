"""
DBMigrate Pro — Entry Point
Supports both GUI mode (default) and CLI headless mode.

GUI mode:    python main.py
CLI mode:    python main.py migrate --source oracle --target postgres ...
             python main.py validate --source oracle --target postgres ...
             python main.py transpile --input proc.sql --output proc_pg.sql
             python main.py cdc --source oracle --target postgres ...
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import click
from loguru import logger


# Force UTF-8 on stdout/stderr so the unicode characters we use in CLI output
# (arrows →, bullets •, emoji in ai-chat) don't crash on Windows, whose
# default cp1252 console codepage can't encode them. Without this, any
# `click.echo("Transpiled foo → bar")` raises UnicodeEncodeError on Windows
# after the actual work has completed — which during a demo looks like the
# tool crashed when in fact it succeeded.
if sys.platform == "win32":
    try:
        sys.stdout.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
        sys.stderr.reconfigure(encoding="utf-8")  # type: ignore[attr-defined]
    except (AttributeError, OSError):
        # Older Python or non-TTY stream — fall back silently. The arrow chars
        # may still error in that case, but production CLI use will have a TTY.
        pass


APP_NAME = "DBMigrate Pro"
APP_VERSION = "2.0.1"

#: Default listener ports, used when --port is omitted.
DEFAULT_PORTS = {"oracle": 1521, "postgres": 5432, "mysql": 3306,
                 "mssql": 1433, "snowflake": 443, "mongodb": 27017}

# ── CLI group ──────────────────────────────────────────────────────────────────

@click.group(invoke_without_command=True)
@click.option("--no-ui", is_flag=True, default=False, help="Run in headless CLI mode")
@click.option("--version", is_flag=True, default=False, help="Show version and exit")
@click.option("--native-division", is_flag=True, default=False,
              help="Convert / to PostgreSQL's native division (faster; quotients keep about 16-20 digits) "
                   "instead of Oracle's exact 38-40 digit quotient (ora_div, the default).")
@click.pass_context
def cli(ctx: click.Context, no_ui: bool, version: bool, native_division: bool):
    """DBMigrate Pro — Flash database migration tool."""
    from core.app_logging import setup_file_logging
    setup_file_logging(APP_VERSION)
    if native_division:
        from schema.transpiler import set_division_mode
        set_division_mode("native")
    if version:
        click.echo(f"{APP_NAME} v{APP_VERSION}")
        sys.exit(0)

    # No subcommand + no --no-ui → launch GUI
    if ctx.invoked_subcommand is None and not no_ui:
        _launch_gui()


# ── migrate command ────────────────────────────────────────────────────────────

@cli.command()
@click.option("--source",       required=True,  help="Source DB type (oracle/postgres/mysql/mssql/snowflake/bigquery)")
@click.option("--source-host",  required=True,  help="Source host")
@click.option("--source-port",  default=None,   type=int)
@click.option("--source-db",    required=True,  help="Source database / service name")
@click.option("--source-user",  required=True)
@click.option("--source-pass",  required=True,  envvar="SOURCE_PASSWORD")
@click.option("--target",       required=True,  help="Target DB type")
@click.option("--target-host",  required=True)
@click.option("--target-port",  default=None,   type=int)
@click.option("--target-db",    required=True)
@click.option("--target-user",  required=True)
@click.option("--target-pass",  required=True,  envvar="TARGET_PASSWORD")
@click.option("--table",        required=True,  help="Source table (schema.table)")
@click.option("--target-table", default=None,   help="Target table (defaults to source table)")
@click.option("--workers",      default=8,      show_default=True, help="Parallel worker count")
@click.option("--batch-size",   default=50000,  show_default=True)
@click.option("--resume",       is_flag=True,   default=False, help="Resume from checkpoint")
@click.option("--drop-target",  is_flag=True,   default=False,
              help="Drop and recreate the target table before loading. A load "
                   "appends, so without this a re-run into a table that already "
                   "holds rows is refused rather than duplicating them.")
@click.option("--validate",     is_flag=True,   default=False, help="Run count validation after migration")
@click.option(
    "--merkle",
    is_flag=True,
    default=False,
    help="Enable per-partition Merkle root verification. "
         "Computes cryptographic fingerprints on both sides during the COPY "
         "loop; emits a compare report in 05_validation/ proving the data "
         "landed correctly. Exit code 0 if all partitions match, 3 if any "
         "diverge.",
)
@click.option(
    "--merkle-dir",
    default=None,
    type=click.Path(file_okay=False, dir_okay=True, path_type=Path),
    help="Directory to write source_roots.json / target_roots.json / "
         "compare_report.{json,html} into. Defaults to projects/<JOB_ID>/05_validation/.",
)
@click.option("--config",       default=None,   help="JSON config file (overrides flags)")
@click.option("--consistent-snapshot", is_flag=True, default=False,
              help="Oracle source: read the initial load AS OF a captured SCN "
                   "(Flashback Query) so it is point-in-time consistent with a "
                   "later CDC start. Needs sufficient UNDO retention. Off by "
                   "default (preserves the proven load path).")
def migrate(
    source, source_host, source_port, source_db, source_user, source_pass,
    target, target_host, target_port, target_db, target_user, target_pass,
    table, target_table, workers, batch_size, resume, drop_target, validate,
    merkle, merkle_dir, config, consistent_snapshot,
):
    """Flash-migrate a table from source to target database."""
    from connectors import get_connector, is_document_target
    from core.engine import FlashMigrationEngine, MigrationConfig
    from connectors.base import ConnectionConfig

    # Config file overrides flags
    cfg = {}
    if config:
        cfg = json.loads(Path(config).read_text())

    logger.info(f"DBMigrate Pro v{APP_VERSION} — CLI migrate")
    logger.info(f"  {source}://{source_host}/{source_db}.{table}  →  {target}://{target_host}/{target_db}.{target_table or table}")

    source_type = cfg.get("source_type", source)
    target_type = cfg.get("target_type", target)

    def _split(qualified, default_schema=""):
        """Split 'schema.table' → (schema, table); bare 'table' → (default, table)."""
        if qualified and "." in qualified:
            sch, tbl = qualified.split(".", 1)
            return sch, tbl
        return default_schema, qualified

    src_table_q = cfg.get("table", table)
    src_schema, src_table = _split(src_table_q)
    _explicit_tgt = cfg.get("target_table", target_table)
    tgt_table_q = _explicit_tgt or src_table_q
    tgt_schema, tgt_table = _split(tgt_table_q, default_schema=src_schema)
    # Document targets lower-case field names; keep the collection name
    # consistent (students, not STUDENTS) unless the user named it explicitly.
    if is_document_target(target_type) and not _explicit_tgt:
        tgt_table = tgt_table.lower()

    # ConnectionConfig carries NO db_type — the engine tracks the engine family
    # via source_db_type/target_db_type and the connector classes below. Configs
    # are passed as plain dicts (MigrationConfig re-instantiates ConnectionConfig).
    source_config = dict(
        host=cfg.get("source_host", source_host),
        port=cfg.get("source_port", source_port),
        database=cfg.get("source_db", source_db),
        username=cfg.get("source_user", source_user),
        password=cfg.get("source_pass", source_pass),
        schema=src_schema,
    )
    target_config = dict(
        host=cfg.get("target_host", target_host),
        port=cfg.get("target_port", target_port),
        database=cfg.get("target_db", target_db),
        username=cfg.get("target_user", target_user),
        password=cfg.get("target_pass", target_pass),
        schema=tgt_schema,
    )

    if resume:
        logger.info("--resume: existing table checkpoint will be reused if present")

    # CDC snapshot handoff (Oracle sources): capture CURRENT_SCN BEFORE the load
    # so a later `cdc` run can resume from exactly here — any change made during
    # the load has SCN > this and is replayed once (idempotent apply makes that
    # safe). Writing the handoff is harmless to the load; the AS-OF-SCN read is
    # opt-in via --consistent-snapshot.
    snapshot_scn = None
    if source_type == "oracle" and target_type == "postgres":
        _warn_collation(source_config, target_config)
    if source_type == "oracle":
        snapshot_scn = _capture_and_store_scn(source_config, src_table_q)
        if snapshot_scn and consistent_snapshot:
            source_config.setdefault("extra_params", {})["as_of_scn"] = snapshot_scn
            logger.info(f"Consistent-snapshot load: reading AS OF SCN {snapshot_scn}")

    migration_cfg = MigrationConfig(
        source_connector_cls=get_connector(source_type),
        source_config=source_config,
        source_schema=src_schema,
        source_table=src_table,
        target_connector_cls=get_connector(target_type),
        target_config=target_config,
        target_schema=tgt_schema,
        target_table=tgt_table,
        source_db_type=source_type,
        target_db_type=target_type,
        num_workers=workers,
        batch_size=batch_size,
        # --validate routes through the engine's Step 6 count check, which is
        # now document-target aware (counts collections, not SQL COUNT(*)).
        enable_validation=validate,
        # A load appends. Without this the engine refuses a fresh run into
        # a target that already holds rows, rather than duplicating them.
        drop_target_if_exists=drop_target,
        # v1.1 Merkle verification — Pro+ feature, runs Step 5.5 after data load
        enable_merkle=merkle,
        merkle_validation_dir=merkle_dir,
    )

    engine = FlashMigrationEngine(migration_cfg)
    engine.on_progress(_cli_progress_callback)

    try:
        stats = engine.run()
        _print_stats(stats)
        _write_load_summary(src_table_q, tgt_table_q, stats, snapshot_scn)

        # --validate is handled inside engine.run() (Step 6, document-aware).

        # v1.1 — surface Merkle verification result. stats.merkle_match is:
        #   True  → all partitions match (mathematical proof of integrity)
        #   False → at least one partition diverged; see 05_validation/divergence/
        #   None  → not run (the load failed first, or not an Oracle → PG direct load)
        if merkle:
            _proof = f"{migration_cfg.merkle_validation_dir or 'projects/<job>/05_validation'}/compare_report.json"
            if stats.merkle_match is True:
                click.echo("")
                click.echo(f"✓ Content verification: every row identical")
                click.echo(f"  Proof JSON: {_proof}")
            elif stats.merkle_match is False:
                click.echo("")
                click.echo(f"✗ Content verification: rows differ or the check could not run "
                           f"— see the log and {_proof}", err=True)
                sys.exit(3)
            else:
                click.echo("")
                click.echo("⚠ Content verification did not run: "
                           + ("the load failed first (see the errors above)."
                              if getattr(stats, "error", None) else
                              "it covers Oracle → PostgreSQL direct loads only."),
                           err=True)

        # engine.run() handles its own exceptions and returns stats, so a
        # failed or short load reached here as a zero exit status — anything
        # scripting this command saw success. The error is on the stats.
        if getattr(stats, "error", None):
            sys.exit(4)

    except KeyboardInterrupt:
        logger.warning("Migration interrupted by user. Checkpoint saved — use --resume to continue.")
        sys.exit(1)
    except Exception as e:
        logger.error(f"Migration failed: {e}")
        sys.exit(2)


# ── mongo-embed command ──────────────────────────────────────────────────────────

@cli.command("mongo-embed")
@click.option("--source",       required=True,  help="Source DB type (oracle/postgres/mysql/mssql)")
@click.option("--source-host",  required=True)
@click.option("--source-port",  default=None,   type=int)
@click.option("--source-db",    required=True,  help="Source database / service name")
@click.option("--source-user",  required=True)
@click.option("--source-pass",  required=True,  envvar="SOURCE_PASSWORD")
@click.option("--source-schema", default="",    help="Source schema owning the tables")
@click.option("--target-host",  default="localhost", show_default=True, help="MongoDB host")
@click.option("--target-port",  default=27017,  show_default=True, type=int)
@click.option("--target-db",    required=True,  help="MongoDB database holding the migrated collections")
@click.option("--target-user",  default="",     help="MongoDB user (blank for no-auth)")
@click.option("--target-pass",  default="",     envvar="TARGET_PASSWORD")
@click.option("--tables",       required=True,
              help="Comma-separated source tables that were migrated (the set to plan embeddings over).")
def mongo_embed(
    source, source_host, source_port, source_db, source_user, source_pass,
    source_schema, target_host, target_port, target_db, target_user, target_pass,
    tables,
):
    """Fold already-migrated child collections into their parents as nested arrays.

    Run this AFTER a flat table→collection migration into MongoDB. It reads the
    source's foreign keys, auto-detects 1:N relationships, and nests each leaf
    child collection inside its parent document (dropping the child collection
    once every row is placed). Junction/M:N tables, tables referenced by others,
    and self-referential tables are left as standalone collections.
    """
    from connectors import get_connector
    from connectors.base import ConnectionConfig
    from core.mongo_embed import embed_migrated_collections

    table_list = [t.strip() for t in tables.split(",") if t.strip()]
    if not table_list:
        logger.error("--tables is empty after parsing")
        sys.exit(2)

    logger.info(
        f"mongo-embed: planning embeddings over {len(table_list)} table(s) "
        f"from {source}://{source_host}/{source_db} into "
        f"mongodb://{target_host}:{target_port}/{target_db}"
    )

    src_conn = get_connector(source)(ConnectionConfig(
        host=source_host, port=source_port, database=source_db,
        username=source_user, password=source_pass, schema=source_schema,
    ))
    tgt_conn = get_connector("mongodb")(ConnectionConfig(
        host=target_host, port=target_port, database=target_db,
        username=target_user, password=target_pass,
    ))

    try:
        src_conn.connect()
        tgt_conn.connect()
        result = embed_migrated_collections(
            src_conn, tgt_conn, table_list, schema=source_schema, logger=logger,
        )
    except Exception as e:
        logger.error(f"mongo-embed failed: {e}")
        sys.exit(2)
    finally:
        try:
            src_conn.disconnect()
        except Exception:
            pass
        try:
            tgt_conn.disconnect()
        except Exception:
            pass

    plan = result["plan"]
    report = result["report"]
    click.echo("")
    click.echo(f"Embeddings applied: {len(plan.embeddings)}")
    for emb in plan.embeddings:
        r = report.get(emb.child, {})
        detail = (
            f"  ✓ {emb.child} → {emb.parent}.{emb.array_field}: "
            f"{r.get('embedded', 0)} doc(s)"
        )
        if r.get("orphaned"):
            detail += f", {r['orphaned']} orphan(s) kept in '{emb.child}'"
        elif r.get("child_dropped"):
            detail += f" (collection '{emb.child}' dropped)"
        click.echo(detail)
    if plan.standalone:
        click.echo(f"Standalone collections: {', '.join(plan.standalone)}")
    for tbl, reason in plan.skipped:
        click.echo(f"  · {tbl}: {reason}")


# ── validate command ───────────────────────────────────────────────────────────

@cli.command()
@click.option("--source",       required=True)
@click.option("--source-host",  required=True)
@click.option("--source-port",  default=None, type=int)
@click.option("--source-db",    required=True)
@click.option("--source-user",  required=True)
@click.option("--source-pass",  required=True, envvar="SOURCE_PASSWORD")
@click.option("--target",       required=True)
@click.option("--target-host",  required=True)
@click.option("--target-port",  default=None, type=int)
@click.option("--target-db",    required=True)
@click.option("--target-user",  required=True)
@click.option("--target-pass",  required=True, envvar="TARGET_PASSWORD")
@click.option("--source-table", required=True)
@click.option("--target-table", default=None)
@click.option("--level",        default="count", type=click.Choice(["count", "checksum", "sample", "full"]))
@click.option("--sample-size",  default=1000)
def validate(
    source, source_host, source_port, source_db, source_user, source_pass,
    target, target_host, target_port, target_db, target_user, target_pass,
    source_table, target_table, level, sample_size,
):
    """Validate row counts and checksums after migration."""
    from connectors.base import ConnectionConfig
    logger.info(f"Validation level={level}: {source_table} -> {target_table or source_table}")

    src_cfg = ConnectionConfig(
        host=source_host, port=source_port,
        database=source_db, username=source_user, password=source_pass,
    )
    tgt_cfg = ConnectionConfig(
        host=target_host, port=target_port,
        database=target_db, username=target_user, password=target_pass,
    )

    _run_validation(src_cfg, tgt_cfg, source_table, target_table or source_table, level,
                    sample_size, source_db_type=source, target_db_type=target)


# ── transpile command ──────────────────────────────────────────────────────────

@cli.command()
@click.option("--input",  "-i", required=True, help="Input PL/SQL file")
@click.option("--output", "-o", default=None,  help="Output file (default: stdout)")
@click.option("--warnings/--no-warnings", default=True)
def transpile(input, output, warnings):
    """Convert Oracle PL/SQL to PostgreSQL PL/pgSQL."""
    from schema.transpiler import BatchTranspiler

    src = Path(input).read_text(encoding="utf-8", errors="replace")
    bt = BatchTranspiler()
    results = bt.transpile_file(src)

    out_lines = []
    for r in results:
        out_lines.append(f"-- === {r.object_type.upper()} {r.object_name} ===")
        out_lines.append(r.converted)
        if warnings:
            for w in r.warnings:
                out_lines.append(f"-- WARNING: {w}")
        out_lines.append("")

    converted = "\n".join(out_lines)

    if output:
        Path(output).write_text(converted, encoding="utf-8")
        total_warnings = sum(len(r.warnings) for r in results)
        click.echo(f"Transpiled {len(results)} object(s) → {output}  ({total_warnings} warnings)")
    else:
        click.echo(converted)


# ── ai-convert command ─────────────────────────────────────────────────────────

@cli.command("ai-convert")
@click.option("--input", "-i", "inputs", multiple=True, required=True,
              help="Oracle SQL file(s): scripts or dictionary (ALL_SOURCE) form.")
@click.option("--output", "-o", default=None,
              help="Write the full JSON report (converted SQL + guidance) here.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
@click.option("--sandbox", "use_sandbox", is_flag=True, default=False,
              help="Compile every object in PostgreSQL ($DBMIGRATE_PG_TEST_DSN); "
                   "nothing is committed.")
@click.option("--schema", default="dbm_agent_sandbox",
              help="Schema to compile against; use one holding the migrated tables.")
@click.option("--ai", "use_ai", is_flag=True, default=False,
              help="AI-repair what still fails (needs --sandbox and a configured provider).")
@click.option("--no-docs", is_flag=True, default=False,
              help="Skip PostgreSQL manual excerpts in the guidance.")
def ai_convert(inputs, output, fmt, use_sandbox, schema, use_ai, no_docs):
    """Convert Oracle code so every object is converted, fixed, or explained.

    Runs the deterministic converter, the conversion verifier and its
    auto-fixes, an optional compile check in a rolled-back PostgreSQL
    sandbox, and optional AI repair proven in that sandbox. Whatever is left
    gets developer guidance citing the Oracle and PostgreSQL documentation.

    Exits 0 when no object needs a developer, 1 otherwise.
    """
    import json as _json
    import os

    from ai.conversion_agent import ConversionAgent, ConversionReport, PgSandbox

    sandbox = None
    if use_sandbox or use_ai:
        dsn = os.environ.get("DBMIGRATE_PG_TEST_DSN", "").strip()
        if not dsn:
            raise click.UsageError("--sandbox needs $DBMIGRATE_PG_TEST_DSN (a PostgreSQL "
                                   "you are happy to compile in; nothing is committed)")
        sandbox = PgSandbox(dsn, schema)
    provider = None
    if use_ai:
        from ai.copilot.config import load_copilot_config
        from ai.providers.registry import build_provider
        cfg = load_copilot_config()
        if cfg is None or cfg.provider in ("local", "dbmigrateai", "mock"):
            click.echo("AI repair needs a provider with an API key (Copilot /model); "
                       "continuing without it.", err=True)
        else:
            provider = build_provider(cfg)
    agent = ConversionAgent(sandbox=sandbox, provider=provider,
                            manual_excerpts=not no_docs, target_schema=schema)
    report = ConversionReport(sandbox=sandbox is not None,
                              ai=provider is not None and sandbox is not None)
    try:
        # All files form one schema, as a migration sees it: a package spec in
        # one file declares the exceptions and types the code in another uses.
        script = "\n/\n".join(Path(p).read_text(encoding="utf-8", errors="replace") for p in inputs)
        report.outcomes += agent.convert(script).outcomes
    finally:
        if sandbox is not None:
            sandbox.close()
    if output:
        Path(output).write_text(_json.dumps(report.to_dict(), indent=2), encoding="utf-8")
    click.echo(_json.dumps(report.to_dict(), indent=2) if fmt == "json" else report.render())
    raise SystemExit(1 if report.counts()["needs_developer"] else 0)


# ── verify-conversion command ──────────────────────────────────────────────────

@cli.command("verify-conversion")
@click.option("--input", "-i", "inputs", multiple=True, required=True,
              help="Oracle SQL file(s) to convert and verify (repeat the flag).")
@click.option("--output", "-o", default=None,
              help="Write the full JSON report to this path.")
@click.option("--format", "fmt",
              type=click.Choice(["text", "json"]), default="text",
              help="Output format (default: text).")
@click.option("--fix", is_flag=True, default=False,
              help="Apply deterministic remediations and re-verify.")
@click.option("--fix-output", default=None,
              help="Directory to write remediated SQL into (implies --fix).")
@click.option("--advisory", is_flag=True, default=False,
              help="Include advisory findings that are suppressed by default.")
@click.option("--fail-on",
              type=click.Choice(["never", "critical", "high", "any"]),
              default="never",
              help="Exit non-zero when findings at or above this level remain.")
def verify_conversion(inputs, output, fmt, fix, fix_output, advisory, fail_on):
    """Convert Oracle code and verify the result against the original.

    Every object is classified as converted-clean, converted-with-changes,
    partially-converted, requires-review, unsupported, or failed, with a source
    line and a concrete remediation for each finding.

    Use --fail-on in CI to gate a migration on conversion quality.
    """
    import json as _json

    from schema.conversion_verifier import (
        BatchConversionVerifier, ConversionVerifier, Remediator, Severity,
    )
    from schema.transpiler import BatchTranspiler

    if fix_output:
        fix = True

    verifier = ConversionVerifier(advisory=advisory)
    transpiler = BatchTranspiler()

    results = []
    for path in inputs:
        src = Path(path).read_text(encoding="utf-8", errors="replace")
        for r in transpiler.transpile_file(src):
            results.append((Path(path), r))

    if fix:
        remediator = Remediator()
        fixed = []
        for path, r in results:
            first = verifier.verify(r.original, r.converted,
                                    r.object_name, r.object_type)
            outcome = remediator.apply(r.converted, first.findings)
            r.converted = outcome.remediated
            if outcome.applied:
                click.echo(f"  fixed {r.object_name or path.name}: "
                           f"{len(outcome.applied)} remediation(s)")
            fixed.append((path, r))
        results = fixed

        if fix_output:
            out_dir = Path(fix_output)
            out_dir.mkdir(parents=True, exist_ok=True)
            for path, r in results:
                name = (r.object_name or path.stem).lower()
                (out_dir / f"{name}.pg.sql").write_text(
                    r.converted, encoding="utf-8")
            click.echo(f"Remediated SQL written to {out_dir}")

    batch = BatchConversionVerifier(verifier).verify_transpile_results(
        [r for _, r in results])

    if fmt == "json":
        click.echo(batch.to_json())
    else:
        click.echo(batch.summary())
        for report in batch.reports:
            if report.findings:
                click.echo("")
                click.echo(report.summary())

    if output:
        Path(output).write_text(batch.to_json(), encoding="utf-8")
        click.echo(f"\nReport written to {output}")

    thresholds = {
        "critical": Severity.CRITICAL,
        "high": Severity.HIGH,
        "any": Severity.INFO,
    }
    if fail_on != "never":
        limit = thresholds[fail_on]
        blocking = [f for f in batch.all_findings
                    if f.severity.rank <= limit.rank]
        if blocking:
            click.echo(f"\n{len(blocking)} finding(s) at or above "
                       f"'{fail_on}' — failing.", err=True)
            sys.exit(1)


# ── bench-throughput command ───────────────────────────────────────────────────

@cli.command("bench-throughput")
@click.option("--baseline", default=None,
              help="Baseline file (default: tests/fixtures/throughput_baseline.json).")
@click.option("--update-baseline", is_flag=True, default=False,
              help="Record current throughput as the accepted baseline.")
@click.option("--rows", default=None, type=int,
              help="Rows per measurement (default: 20000).")
@click.option("--iterations", default=None, type=int,
              help="Measured repetitions; the fastest is reported (default: 5).")
@click.option("--tolerance", default=None, type=float,
              help="Fractional drop allowed before it counts as a regression "
                   "(default: 0.20).")
@click.option("--scenario", "scenario_names", multiple=True,
              help="Limit to named scenario(s); repeat the flag.")
@click.option("--fail-on-regression", is_flag=True, default=False,
              help="Exit non-zero on a confirmed regression. Off by default: "
                   "absolute timings drift enough on a busy machine that "
                   "enforcing would fail on unchanged code. Turn it on for a "
                   "quiet, dedicated runner.")
@click.option("--baseline-repeats", default=2, show_default=True, type=int,
              help="Suite passes when recording a baseline; the fastest time "
                   "per measurement is kept.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text")
def bench_throughput(baseline, update_baseline, rows, iterations, tolerance,
                     scenario_names, fail_on_regression, baseline_repeats, fmt):
    """Measure data-path throughput against a recorded baseline.

    Benchmarks the CPU-bound stages of the row pipeline — COPY formatting and
    Merkle hashing — over deterministic row shapes, with no database needed.

    Reports by default. Pass --fail-on-regression to enforce, and see the
    core.throughput_bench docstring for why enforcement is opt-in.
    """
    from pathlib import Path as _Path

    from core.throughput_bench import (
        DEFAULT_ITERATIONS, DEFAULT_ROWS, DEFAULT_TOLERANCE,
        SCENARIOS_BY_NAME, SuiteResult, ThroughputBench, compare,
        confirm_regressions,
    )

    rows = rows or DEFAULT_ROWS
    iterations = iterations or DEFAULT_ITERATIONS
    tolerance = DEFAULT_TOLERANCE if tolerance is None else tolerance

    scenarios = None
    if scenario_names:
        unknown = [n for n in scenario_names if n not in SCENARIOS_BY_NAME]
        if unknown:
            raise click.BadParameter(
                f"unknown scenario(s): {', '.join(unknown)}. "
                f"Available: {', '.join(sorted(SCENARIOS_BY_NAME))}")
        scenarios = [SCENARIOS_BY_NAME[n] for n in scenario_names]

    path = _Path(baseline) if baseline else None
    bench = ThroughputBench(rows=rows, iterations=iterations, scenarios=scenarios)

    if update_baseline:
        if scenarios:
            raise click.BadParameter(
                "--update-baseline writes the whole baseline, so it cannot be "
                "combined with --scenario")
        from core.throughput_bench import DEFAULT_BASELINE
        written = bench.run_best_of(baseline_repeats).save(
            path or DEFAULT_BASELINE)
        click.echo(f"Throughput baseline updated: {written} "
                   f"(best of {baseline_repeats} passes)")
        return

    current = bench.run()
    if fmt == "json":
        click.echo(current.to_json())
    else:
        click.echo(current.summary())

    from core.throughput_bench import DEFAULT_BASELINE
    base_path = path or DEFAULT_BASELINE
    if not base_path.exists():
        click.echo(f"\nNo baseline at {base_path} — "
                   f"record one with --update-baseline.")
        return

    baseline = SuiteResult.load(base_path)
    report = compare(baseline, current, tolerance)
    # A regression has to reproduce before it fails the build — see
    # confirm_regressions for why a single-shot gate over 20 measurements
    # fails on unchanged code.
    report = confirm_regressions(bench, baseline, report, tolerance)
    click.echo("")
    click.echo(report.to_json() if fmt == "json" else report.summary())

    if not report.ok:
        if fail_on_regression:
            sys.exit(1)
        click.echo("\nNot failing the run: enforcement is off by default "
                   "because absolute timings drift on a busy machine. "
                   "Re-run with --fail-on-regression to enforce.")


# ── conversion-regression command ──────────────────────────────────────────────

@cli.command("conversion-regression")
@click.option("--baseline", default=None,
              help="Baseline file (default: tests/fixtures/conversion_baseline.json).")
@click.option("--corpus", default=None, help="Corpus directory to run.")
@click.option("--update-baseline", is_flag=True, default=False,
              help="Record current behaviour as the accepted baseline.")
@click.option("--tool-version", default="", help="Version stamp for the baseline.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text")
def conversion_regression(baseline, corpus, update_baseline, tool_version, fmt):
    """Validate conversion behaviour against previously supported scenarios.

    Runs the corpus through the real transpiler and verifier and compares the
    result with the recorded baseline. Exits non-zero on a regression or on a
    loss of detection, so it can gate a release.
    """
    from pathlib import Path as _Path

    from schema.regression_harness import RegressionHarness

    harness = RegressionHarness(corpus_dir=_Path(corpus) if corpus else None)

    if update_baseline:
        path = harness.update_baseline(
            _Path(baseline) if baseline else None, tool_version=tool_version)
        click.echo(f"Baseline updated: {path}")
        return

    report = harness.check(_Path(baseline) if baseline else None)
    click.echo(report.to_json() if fmt == "json" else report.summary())
    if not report.ok:
        sys.exit(1)


# ── kb-eval command ────────────────────────────────────────────────────────────

@cli.command("kb-eval")
@click.option("--golden", default=None,
              help="Labelled queries (default: tests/fixtures/kb_eval/golden.json).")
@click.option("--baseline", default=None,
              help="Baseline file (default: tests/fixtures/kb_eval/baseline.json for the "
                   "hashing embedder, baseline.<embedder>.json otherwise).")
@click.option("--update-baseline", is_flag=True, default=False,
              help="Record current retrieval quality as the accepted baseline.")
@click.option("--minilm", is_flag=True, default=False,
              help="Evaluate with the MiniLM embedder (downloads the model if needed). "
                   "Default: the hashing embedder, which every machine has.")
@click.option("--kb-dsn", default=None, envvar="DBMIGRATE_KB_EVAL_DSN",
              help="Evaluate the PostgreSQL + pgvector store at this DSN (schema "
                   "dbm_kb_eval) instead of SQLite. Also read from "
                   "DBMIGRATE_KB_EVAL_DSN.")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text")
def kb_eval(golden, baseline, update_baseline, minilm, kb_dsn, fmt):
    """Measure Copilot knowledge-base retrieval against a labelled question set.

    Scores ranking (hit@1, recall@5, MRR) and the evidence gate (does it admit
    answerable questions and decline the rest), broken down by question kind.
    Exits non-zero on a regression against the baseline, so a change to the
    embedder, chunking or store is measured rather than felt.
    """
    from pathlib import Path as _Path

    from loguru import logger as _logger

    from ai.copilot.kb_eval import check_baseline, run_default, write_baseline

    _logger.disable("ai.copilot.kb")
    _logger.disable("ai.copilot.kb_pg")
    # Explicit either way: an eval must not silently switch embedder because
    # a model happens to be cached on this machine.
    report = run_default(_Path(golden) if golden else None, prefer_minilm=bool(minilm),
                         kb_dsn=kb_dsn)

    if update_baseline:
        if report.unknown_labels:
            click.echo(report.summary())
            click.echo("\nRefusing to baseline with stale labels.", err=True)
            sys.exit(1)
        path = write_baseline(report, _Path(baseline) if baseline else None)
        click.echo(report.summary())
        click.echo(f"\nBaseline updated: {path}")
        return

    check = check_baseline(report, _Path(baseline) if baseline else None)
    click.echo(report.to_json() if fmt == "json" else check.summary())
    if not check.ok:
        sys.exit(1)


@cli.command("kb-model")
@click.option("--download", is_flag=True, default=False,
              help="Fetch the MiniLM embedding model (~90 MB) into the local cache.")
def kb_model(download):
    """Show, or fetch, the Copilot's local embedding model.

    The knowledge base uses MiniLM only when the model is already on disk and
    never downloads it on its own; without it, it uses the dependency-free
    hashing embedder. Set DBMIGRATE_KB_EMBEDDER=hashing to force the latter.
    """
    from loguru import logger as _logger

    from ai.copilot.kb import MiniLMEmbedder

    _logger.disable("ai.copilot.kb")
    try:
        emb = MiniLMEmbedder(allow_download=download)
        click.echo(f"✓ {emb.name} ({emb.dim}-d) is available locally — the Copilot uses it.")
    except ImportError as exc:
        click.echo(f"✗ semantic embedder not available: {exc}")
        click.echo("  The Copilot uses the hashing embedder. "
                   + ("" if download else "Run: python main.py kb-model --download"))
        sys.exit(1)


# ── advise command ─────────────────────────────────────────────────────────────

@cli.command()
@click.option("--input", "-i", "inputs", multiple=True, required=True,
              help="One or more Oracle SQL files (use --input flag per file).")
@click.option("--output", "-o", default=None,
              help="Write JSON report to this path (default: print summary to stdout).")
@click.option("--format", "fmt",
              type=click.Choice(["text", "json", "markdown"]),
              default="text",
              help="Output format (default: text).")
def advise(inputs, output, fmt):
    """Run MigrationAdvisor on Oracle SQL files; print the 95% / 5% report.

    The advisor classifies each construct (materialized view, partition,
    index, PL/SQL routine) as either auto-converted or a gap. Gaps include
    the reason and a concrete workaround suggestion.
    """
    import json as _json
    from schema.migration_advisor import MigrationAdvisor

    partitions: list[str] = []
    indexes:    list[str] = []
    plsql:      list[str] = []

    # Crude triage by leading keyword — works for split fixture files. For a
    # mixed file we'd need a SQL splitter; for now we treat each input file
    # as a single object and classify by what it starts with.
    for path in inputs:
        text = Path(path).read_text(encoding="utf-8", errors="replace").strip()
        head = "\n".join(
            ln for ln in text.splitlines() if not ln.lstrip().startswith("--")
        ).lstrip().upper()

        if head.startswith("CREATE BITMAP INDEX") or head.startswith("CREATE INDEX") \
           or head.startswith("CREATE UNIQUE INDEX"):
            indexes.append(text)
        elif "ORGANIZATION INDEX" in head:
            indexes.append(text)
        elif "PARTITION BY" in head:
            partitions.append(text)
        elif head.startswith(("CREATE OR REPLACE PROCEDURE", "CREATE PROCEDURE",
                              "CREATE OR REPLACE FUNCTION", "CREATE FUNCTION",
                              "CREATE OR REPLACE PACKAGE", "CREATE PACKAGE",
                              "CREATE OR REPLACE TRIGGER", "CREATE TRIGGER",
                              "DECLARE", "BEGIN")):
            plsql.append(text)
        else:
            # Fallback: treat as PL/SQL — the transpiler will at least try.
            plsql.append(text)

    rep = MigrationAdvisor().report(
        partitions=partitions, indexes=indexes, plsql=plsql,
    )

    if fmt == "json":
        payload = {
            "summary": {
                "total":           rep.total,
                "auto_converted":  len(rep.auto_converted),
                "gaps":            len(rep.gaps),
                "auto_pct":        rep.auto_pct,
            },
            "auto_converted": [
                {"construct": c.construct, "name": c.name,
                 "warnings": c.warnings, "pg_sql": c.pg_sql}
                for c in rep.auto_converted
            ],
            "gaps": [
                {"construct": g.construct, "name": g.name,
                 "reason": g.reason, "suggestion": g.suggestion,
                 "original": g.original}
                for g in rep.gaps
            ],
        }
        body = _json.dumps(payload, indent=2)
        if output:
            Path(output).write_text(body, encoding="utf-8")
            click.echo(f"Wrote JSON report → {output}")
        else:
            click.echo(body)
        return

    if fmt == "markdown":
        lines = [
            "# Migration Advisor Report",
            "",
            f"**{rep.summary()}**",
            "",
        ]
        if rep.gaps:
            lines += ["## Gaps requiring review", ""]
            for g in rep.gaps:
                lines += [
                    f"### `{g.construct}` — {g.name}",
                    f"- **Reason:** {g.reason}",
                    f"- **Suggestion:** {g.suggestion}",
                    "",
                ]
        body = "\n".join(lines)
        if output:
            Path(output).write_text(body, encoding="utf-8")
            click.echo(f"Wrote Markdown report → {output}")
        else:
            click.echo(body)
        return

    # text (default)
    click.echo(rep.summary())
    if rep.gaps:
        click.echo("")
        click.echo("Gaps requiring review:")
        for g in rep.gaps:
            click.echo(f"  • [{g.construct}] {g.name}")
            click.echo(f"      reason    : {g.reason}")
            click.echo(f"      suggestion: {g.suggestion}")
    if output:
        Path(output).write_text(rep.summary() + "\n", encoding="utf-8")
        click.echo(f"\nWrote text report → {output}")


# ── cdc command ────────────────────────────────────────────────────────────────

@cli.command()
@click.option("--source",       required=True, type=click.Choice(["oracle", "mysql"]))
@click.option("--source-host",  required=True)
@click.option("--source-port",  default=None, type=int)
@click.option("--source-db",    required=True)
@click.option("--source-user",  required=True)
@click.option("--source-pass",  required=True, envvar="SOURCE_PASSWORD")
@click.option("--target",       required=True, type=click.Choice(["postgres", "snowflake"]))
@click.option("--target-host",  required=True)
@click.option("--target-port",  default=None, type=int)
@click.option("--target-db",    required=True)
@click.option("--target-user",  required=True)
@click.option("--target-pass",  required=True, envvar="TARGET_PASSWORD")
@click.option("--tables",       required=True, help="Comma-separated: SRC_SCHEMA.TABLE=tgt_schema.table")
@click.option("--start-scn",    default=None, type=int, help="Oracle: start SCN")
@click.option("--skip-preflight", is_flag=True, default=False,
              help="Start without the source readiness check. Every condition "
                   "it checks fails silently at stream time — only use this if "
                   "you have verified the source another way.")
@click.option("--run-dir", default=None, type=click.Path(file_okay=False),
              help="Keep this run's status, control and pid files in this folder "
                   "(default: the shared ~/.dbmigrate_pro files). Used by the "
                   "approved-execution gate so each CDC stream is controlled on its own.")
def cdc(
    source, source_host, source_port, source_db, source_user, source_pass,
    target, target_host, target_port, target_db, target_user, target_pass,
    tables, start_scn, skip_preflight, run_dir,
):
    """Start real-time CDC replication (Change Data Capture)."""
    from cdc.chain import CDCChainBuilder

    table_map = {}
    for pair in tables.split(","):
        pair = pair.strip()
        if "=" in pair:
            src_t, tgt_t = pair.split("=", 1)
            table_map[src_t.strip().upper()] = tgt_t.strip()
        else:
            table_map[pair.upper()] = pair.lower()

    src_cfg = dict(
        host=source_host, port=source_port or (1521 if source == "oracle" else 3306),
        user=source_user, password=source_pass,
        service=source_db if source == "oracle" else None,
        database=source_db if source == "mysql" else None,
    )
    tgt_cfg = dict(
        host=target_host, port=target_port or 5432,
        user=target_user, password=target_pass, database=target_db,
    )

    # Preflight gates the run. Every condition it checks fails silently at
    # stream time — CDC reports healthy and loses changes — so starting
    # without it is how a migration discovers the problem during
    # reconciliation, after the data has moved.
    if source == "oracle" and not skip_preflight:
        from cdc.preflight import CDCPreflight
        import oracledb

        conn = oracledb.connect(
            user=source_user, password=source_pass,
            host=source_host, port=source_port or 1521,
            service_name=source_db,
        )
        try:
            report = CDCPreflight(conn, list(table_map)).run()
        finally:
            conn.close()
        click.echo(report.render())
        if not report.ok:
            click.echo(
                "\nCDC not started. Fix the blockers above, or re-run with "
                "--skip-preflight to start anyway (changes may be lost)."
            )
            raise SystemExit(2)
        if start_scn is None and report.start_scn:
            logger.info(f"Preflight captured start SCN {report.start_scn}")

    builder = CDCChainBuilder()
    if source == "oracle":
        # Start-point precedence: explicit --start-scn > durable checkpoint (read
        # by the applier from _cdc_checkpoint) > migrate snapshot handoff (first
        # run only). Only look up the handoff when no explicit SCN was given.
        handoff_scn = handoff_restart = None
        if start_scn is None:
            first_tbl = next(iter(table_map), None)
            handoff_scn = _read_scn_handoff(first_tbl)
            handoff_restart = _read_restart_handoff(first_tbl)
            if handoff_scn is not None:
                logger.info(f"Found migrate snapshot handoff SCN {handoff_scn} "
                            f"(used unless a newer checkpoint exists)")
        builder.oracle_to_postgres(src_cfg, tgt_cfg, table_map,
                                   start_scn=start_scn, initial_scn=handoff_scn,
                                   initial_restart_scn=handoff_restart)
    else:
        builder.mysql_to_postgres(src_cfg, tgt_cfg, table_map)

    chain = builder.build("cli_cdc")

    # Live dashboard metrics: the chain records real events into this collector;
    # a background thread samples throughput and writes ~/.dbmigrate_pro/
    # cdc_status.json, which the API server serves to the web dashboard.
    from cdc.metrics import CDCMetrics
    import threading as _threading, time as _time
    metrics = CDCMetrics()
    metrics.configure(
        project=f"{source_db}_{source}_to_{target}",
        source={"type": source, "host": f"{source_host}:{source_port or (1521 if source=='oracle' else 3306)}", "detail": source_db},
        target={"type": target, "host": f"{target_host}:{target_port or 5432}", "detail": target_db},
        tables=list(table_map.keys()),
    )
    load = _read_load_summary()
    if load:
        metrics.set_initial_load(load)
    chain.metrics = metrics
    metrics.set_status("RUNNING")
    metrics.log("INFO", f"CDC chain starting: {source} -> {target}, tables={list(table_map.keys())}")
    logger.info(f"CDC chain starting: {source} -> {target}, tables={list(table_map.keys())}")

    # Redo retention guard. Only meaningful for an Oracle source, and only
    # when the CDC user can read V$ARCHIVED_LOG — an unreadable view yields
    # None, which the guard reports as "unknown" rather than as safe.
    _guard = None
    if source == "oracle":
        try:
            import oracledb as _oracledb

            from cdc.retention_guard import RetentionGuard, read_retention_seconds

            _rc = _oracledb.connect(
                user=source_user, password=source_pass, host=source_host,
                port=source_port or 1521, service_name=source_db,
            )
            try:
                _guard = RetentionGuard(read_retention_seconds(_rc))
            finally:
                _rc.close()
        except Exception as exc:
            logger.warning(f"[retention] guard unavailable: {exc}")

    _writer_stop = _threading.Event()
    _status_path = None
    _control_path = Path.home() / ".dbmigrate_pro" / "cdc_control.json"
    if run_dir:
        _rd = Path(run_dir)
        _rd.mkdir(parents=True, exist_ok=True)
        _status_path = _rd / "status.json"
        _control_path = _rd / "control.json"
        (_rd / "pid").write_text(str(os.getpid()), encoding="utf-8")
    # Clear any stale control signal so a leftover 'stop' can't kill this run.
    try:
        _control_path.unlink()
    except OSError:
        pass

    def _read_control():
        if not _control_path.exists():
            return None
        try:
            act = json.loads(_control_path.read_text(encoding="utf-8")).get("action")
        except Exception:
            act = None
        try:
            _control_path.unlink()
        except OSError:
            pass
        return act

    def _metrics_writer():
        while not _writer_stop.is_set():
            act = _read_control()
            if act == "stop":
                metrics.log("INFO", "Stop requested from dashboard")
                metrics.set_status("STOPPED")
                chain.stop()
            elif act == "pause":
                metrics.log("INFO", "Paused from dashboard")
                metrics.set_status("PAUSED")
                chain.pause()
            elif act == "resume":
                metrics.log("INFO", "Resumed from dashboard")
                metrics.set_status("RUNNING")
                chain.resume()
            try:
                metrics.sample()
                # Lag on its own is a performance number. Lag measured
                # against how long the source still holds its archived redo
                # decides whether this stream can be resumed at all, so it is
                # checked on every sample and re-read periodically, because
                # archives age out while we run.
                if _guard is not None:
                    snap = metrics.snapshot()
                    status = _guard.check(float(snap.get("lag_seconds") or 0.0))
                    metrics.retention = status.to_dict()
                    if status.actionable:
                        metrics.log("ERROR", status.message)
                metrics.write(_status_path)
            except Exception as e:
                logger.debug(f"metrics write failed: {e}")
            _writer_stop.wait(2.0)

    _wt = _threading.Thread(target=_metrics_writer, name="cdc-metrics", daemon=True)
    _wt.start()

    try:
        chain.start()
        # Stream indefinitely. chain.join(timeout) is a BOUNDED wait, so loop to
        # keep the main thread alive while the daemon workers stream; exit only
        # on Ctrl+C or if every worker has stopped.
        while any(t.is_alive() for t in chain._threads):
            _time.sleep(1)
        metrics.set_status("STOPPED")
        metrics.log("WARN", "CDC workers have stopped")
        logger.warning("CDC workers have stopped — exiting")
    except KeyboardInterrupt:
        metrics.set_status("STOPPED")
        metrics.log("INFO", "CDC stopped by user")
        logger.info("CDC stopped by user")
        chain.stop()
        chain.join(timeout=5)
    finally:
        _writer_stop.set()
        try:
            metrics.sample()
            metrics.write(_status_path)   # final snapshot so the dashboard shows the end state
        except Exception:
            pass
        # Per-table breakdown on the way out. A run that reports only a grand
        # total cannot answer which table came up short, which is the first
        # thing asked when reconciliation disagrees.
        try:
            breakdown = metrics.render_breakdown()
            click.echo("")
            click.echo(breakdown)
            for line in breakdown.splitlines():
                metrics.log("INFO", line)
        except Exception as exc:
            logger.debug(f"breakdown unavailable: {exc}")


# ── CDC snapshot → stream handoff ─────────────────────────────────────────────

def _cdc_link_name(source_host, source_port, source_db, tables: str) -> str:
    """The checkpoint key `cdc` uses for this source and table set
    (cdc.chain.checkpoint_name over the same config the cdc command builds)."""
    from cdc.chain import checkpoint_name
    keys = []
    for pair in tables.split(","):
        pair = pair.strip()
        if pair:
            keys.append(pair.split("=", 1)[0].strip().upper())
    cfg = {"host": source_host, "port": source_port or 1521, "service": source_db}
    return checkpoint_name("oracle_to_pg", cfg, keys)


def _handoff_path() -> Path:
    """Where `migrate` writes, and `cdc` reads, the snapshot start SCN — under
    ~/.dbmigrate_pro/handoff/, the same tool-managed area as saved connections
    and the audit log."""
    return Path.home() / ".dbmigrate_pro" / "handoff" / "cdc_start_scn.json"


def _warn_collation(source_config: dict, target_config: dict) -> None:
    """Warn when the target database sorts text differently from Oracle
    (core/collation_check.py). Never blocks the load."""
    from connectors import get_connector
    from connectors.base import ConnectionConfig
    from core.collation_check import check
    src = tgt = None
    try:
        src = get_connector("oracle")(ConnectionConfig(**source_config)); src.connect()
        tgt = get_connector("postgres")(ConnectionConfig(**target_config)); tgt.connect()
        msg = check(src, tgt)
        if msg:
            logger.warning(f"Collation: {msg}")
    except Exception:
        pass
    finally:
        for c in (src, tgt):
            try:
                if c is not None:
                    c.disconnect()
            except Exception:
                pass


def _capture_and_store_scn(source_config: dict, table: str):
    """Query Oracle CURRENT_SCN before the load and persist it (per table) so a
    later `cdc` run can resume from exactly this point. Best-effort: returns None
    and leaves the proven load path untouched if it cannot be read."""
    try:
        from connectors import get_connector
        from connectors.base import ConnectionConfig
        conn = get_connector("oracle")(ConnectionConfig(**source_config))
        conn.connect()
        restart = None
        try:
            row = conn.fetchone("SELECT CURRENT_SCN FROM V$DATABASE")
            # Oldest transaction open at the snapshot: its changes are not in
            # the AS OF snapshot, so CDC must mine from its start or it would
            # drop that transaction whole.
            try:
                r = conn.fetchone("SELECT MIN(START_SCN) FROM V$TRANSACTION")
                restart = int(r[0]) if r and r[0] is not None else None
            except Exception as exc:
                logger.warning(f"V$TRANSACTION not readable ({exc}) — a transaction open "
                               f"during the snapshot may not reach the target via CDC")
        finally:
            conn.disconnect()
        scn = int(row[0]) if row else None
        if scn is None:
            logger.warning("Oracle returned no CURRENT_SCN for the snapshot handoff")
            return None

        path = _handoff_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        # Per-table map: migrating several tables must not have each run
        # overwrite the previous table's resume point.
        data = {}
        if path.exists():
            try:
                data = json.loads(path.read_text(encoding="utf-8")) or {}
            except (OSError, json.JSONDecodeError):
                data = {}
        tables = data.get("tables") or {}
        tables[str(table).upper()] = scn
        restarts = data.get("restart") or {}
        restarts[str(table).upper()] = min(restart, scn) if restart else scn
        path.write_text(
            json.dumps({"scn": scn, "table": table, "tables": tables,
                        "restart": restarts}, indent=2),
            encoding="utf-8",
        )
        logger.info(f"Snapshot SCN {scn} captured before load → CDC handoff {path} "
                    f"(or pass --start-scn {scn})")
        return scn
    except Exception as e:
        logger.warning(f"Could not capture snapshot SCN for CDC handoff: {e}")
        return None


def _read_restart_handoff(table=None):
    """Mining start recorded with the snapshot handoff (oldest transaction open
    at the snapshot), or None for handoffs written before it was recorded."""
    try:
        path = _handoff_path()
        if not path.exists() or not table:
            return None
        restarts = {k.upper(): v for k, v in
                    (json.loads(path.read_text(encoding="utf-8")).get("restart") or {}).items()}
        val = restarts.get(table.upper())
        if val is None:
            bare = table.split(".")[-1].upper()
            val = next((v for k, v in restarts.items() if k.split(".")[-1] == bare), None)
        return int(val) if val is not None else None
    except Exception as e:
        logger.debug(f"no usable CDC restart handoff: {e}")
        return None


def _read_scn_handoff(table=None):
    """Read the SCN captured by the last `migrate` — for this table if known,
    tolerating a schema-qualification mismatch between load and CDC naming."""
    try:
        path = _handoff_path()
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        if table:
            tables = {k.upper(): v for k, v in (data.get("tables") or {}).items()}
            scn = tables.get(table.upper())
            if scn is None:
                bare = table.split(".")[-1].upper()
                for key, value in tables.items():
                    if key.split(".")[-1] == bare:
                        scn = value
                        break
            if scn is not None:
                return int(scn)
        scn = data.get("scn")
        return int(scn) if scn is not None else None
    except Exception as e:
        logger.debug(f"no usable CDC handoff: {e}")
    return None


# ── CDC initial-load summary (feeds the live dashboard) ───────────────────────

def _load_summary_path() -> Path:
    return Path.home() / ".dbmigrate_pro" / "cdc_load_summary.json"


def _write_load_summary(src_table: str, tgt_table: str, stats, snapshot_scn):
    """Persist what the initial load achieved so the CDC dashboard's
    Initial-Load panel shows real numbers (rows, timing, throughput)."""
    try:
        import datetime as _dt
        rows = getattr(stats, "rows_loaded", 0) or getattr(stats, "total_rows", 0) or 0
        elapsed = float(getattr(stats, "elapsed_sec", 0) or 0)
        tput = float(getattr(stats, "throughput_rows_per_sec", 0) or 0)
        ended = _dt.datetime.now(_dt.timezone.utc)
        started = ended - _dt.timedelta(seconds=elapsed)
        summary = {
            "status": "COMPLETED",
            "source_table": src_table,
            "target_table": tgt_table,
            "rows": int(rows),
            "tables_total": 1,
            "tables_completed": 1,
            "elapsed_seconds": round(elapsed, 2),
            "throughput_rows_per_sec": round(tput, 2),
            "bytes": int(getattr(stats, "bytes_transferred", 0) or 0),
            "started_at": started.isoformat(),
            "ended_at": ended.isoformat(),
            "snapshot_scn": snapshot_scn,
        }
        path = _load_summary_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
        logger.info(f"Initial-load summary → {path}")
    except Exception as e:
        logger.debug(f"could not write load summary: {e}")


def _read_load_summary() -> dict:
    try:
        p = _load_summary_path()
        if p.exists():
            return json.loads(p.read_text(encoding="utf-8"))
    except Exception as e:
        logger.debug(f"no load summary: {e}")
    return {}


# ── list-connectors command ────────────────────────────────────────────────────

@cli.command("list-connectors")
def list_connectors():
    """Show all supported database connectors."""
    from connectors import CONNECTOR_REGISTRY
    click.echo(f"\n  Supported DB types ({len(CONNECTOR_REGISTRY)}):")
    for key, cls in CONNECTOR_REGISTRY.items():
        click.echo(f"    {key:<12}  {cls.__name__}")
    click.echo()


# ── test-connection command ────────────────────────────────────────────────────

@cli.command("test-connection")
@click.option("--type",     required=True, help="DB type")
@click.option("--host",     required=True)
@click.option("--port",     default=None, type=int)
@click.option("--database", required=True)
@click.option("--user",     required=True)
@click.option("--password", required=True, envvar="DB_PASSWORD")
def test_connection(type, host, port, database, user, password):
    """Test a database connection."""
    from connectors import get_connector
    from connectors.base import ConnectionConfig

    # ConnectionConfig has no db_type field — the connector class carries the
    # type. Passing it raised a TypeError before any connection was attempted,
    # so this command could not succeed for any database.
    cfg = ConnectionConfig(
        host=host, port=int(port) if port else DEFAULT_PORTS.get(type, 0),
        database=database, username=user, password=password,
    )
    ConnClass = get_connector(type)
    conn = ConnClass(cfg)
    ok, msg = conn.test_connection()
    icon = "[OK]" if ok else "[FAIL]"
    click.echo(f"  {icon} {msg}")
    sys.exit(0 if ok else 1)


# ── Helpers ────────────────────────────────────────────────────────────────────

def _launch_gui():
    """Launch the PyQt6 GUI with global exception handling — app NEVER crashes."""
    try:
        import os
        from PyQt6.QtWidgets import QApplication, QMessageBox
        # Light theme (white / blue / green) unless DBMIGRATE_THEME=dark.
        # Must run before any ui module is imported: it reroutes stylesheets
        # and QColor through the light-palette transform.
        if os.environ.get("DBMIGRATE_THEME", "light").lower() != "dark":
            from ui.theme_light import install as _install_light_theme
            _install_light_theme()
        from ui.main_window import MainWindow, apply_dark_theme

        if sys.platform == "win32":
            # Own taskbar identity; otherwise Windows groups the window under
            # pythonw.exe and shows the Python icon.
            try:
                import ctypes
                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                    "MedaXAI.DBMigratePro")
            except Exception:
                pass

        app = QApplication(sys.argv)
        app.setApplicationName(APP_NAME)
        app.setApplicationVersion(APP_VERSION)
        icon_path = Path(__file__).resolve().parent / "assets" / "dbmigratepro.ico"
        if icon_path.exists():
            from PyQt6.QtGui import QIcon
            app.setWindowIcon(QIcon(str(icon_path)))
        apply_dark_theme(app)

        # ── Global exception handler — show dialog instead of crashing ────
        _original_excepthook = sys.excepthook

        def _global_exception_handler(exc_type, exc_value, exc_tb):
            """Catch ALL unhandled exceptions and show a dialog instead of crashing."""
            import traceback
            tb_str = "".join(traceback.format_exception(exc_type, exc_value, exc_tb))
            logger.error(f"Unhandled exception:\n{tb_str}")
            try:
                QMessageBox.critical(
                    None,
                    "DBMigrate Pro — Error",
                    f"An error occurred but the application will continue.\n\n"
                    f"{exc_type.__name__}: {exc_value}\n\n"
                    f"Details have been logged.",
                )
            except Exception:
                pass  # If even the dialog fails, just log and continue

        sys.excepthook = _global_exception_handler

        # ── Also catch Qt-internal exceptions ─────────────────────────────
        def _qt_message_handler(msg_type, context, message):
            if msg_type.name == b"QtCriticalMsg" or msg_type.name == b"QtFatalMsg":
                logger.error(f"Qt: {message}")
            else:
                logger.debug(f"Qt: {message}")

        try:
            from PyQt6.QtCore import qInstallMessageHandler, QtMsgType
            qInstallMessageHandler(_qt_message_handler)
        except Exception:
            pass

        window = MainWindow()
        window.show()
        sys.exit(app.exec())
    except ImportError as e:
        logger.error(f"GUI unavailable: {e}")
        logger.info("Run with a subcommand for CLI mode, e.g.: python main.py --help")
        if sys.stderr is None and sys.platform == "win32":
            # Started by double-click (pythonw): no console to read, so say it.
            import ctypes
            from core.app_logging import log_dir
            ctypes.windll.user32.MessageBoxW(
                None, f"The desktop app could not start:\n{e}\n\nLog: {log_dir()}",
                f"{APP_NAME} — Error", 0x10)
        sys.exit(1)
    except Exception as e:
        # A failure building the main window happens before the global
        # excepthook can show a dialog; get it into the log file at least.
        logger.exception(f"Desktop app failed to start: {e}")
        if sys.stderr is None and sys.platform == "win32":
            import ctypes
            from core.app_logging import log_dir
            ctypes.windll.user32.MessageBoxW(
                None, f"The desktop app could not start:\n{e}\n\nLog: {log_dir()}",
                f"{APP_NAME} — Error", 0x10)
        raise


def _cli_progress_callback(stats):
    pct = getattr(stats, "progress_pct", 0)
    rows = getattr(stats, "total_rows", 0)
    tput = getattr(stats, "throughput_rows_per_sec", 0)
    bar_len = 30
    filled = int(bar_len * pct / 100)
    bar = "#" * filled + "-" * (bar_len - filled)
    sys.stdout.write(f"\r  [{bar}] {pct:.1f}%  {rows:,} rows  {tput:,.0f} rows/s")
    sys.stdout.flush()
    if pct >= 100:
        print()


def _print_stats(stats):
    elapsed = getattr(stats, "elapsed_sec", 0)
    tput = getattr(stats, "throughput_rows_per_sec", 0)
    err = getattr(stats, "error", None)
    # Fall back to the estimate only on a clean run. On a failure the
    # estimate is not what landed — a run refused before writing anything
    # reported its source row count as though those rows had been loaded.
    rows = getattr(stats, "rows_loaded", 0)
    if not rows and not err:
        rows = getattr(stats, "total_rows", 0)
    click.echo(f"\n  Migration {'INCOMPLETE' if err else 'complete'}:")
    click.echo(f"    Rows    : {rows:,}")
    click.echo(f"    Elapsed : {elapsed:.1f}s")
    click.echo(f"    Speed   : {tput:,.0f} rows/s")

    # Row count verification (every run). count_verified is True only when
    # both sides were counted and agreed; False covers both a real mismatch
    # and a check that could not run, which is why the counts are printed.
    verified = getattr(stats, "count_verified", None)
    if verified is not None:
        src_n = getattr(stats, "source_row_count", None)
        tgt_n = getattr(stats, "target_row_count", None)
        if verified:
            click.echo(f"    Verified: {tgt_n:,} rows on both sides  [OK]")
        elif src_n is not None and tgt_n is not None:
            click.echo(
                f"    Verified: source {src_n:,} vs target {tgt_n:,} "
                f"({tgt_n - src_n:+,})  [MISMATCH]"
            )
        else:
            click.echo("    Verified: could not be checked  [UNVERIFIED]")

    # Document-target extras (MongoDB). Gated on count_match, which only a
    # document target sets — target_row_count is now filled on every run, so
    # gating on that printed a MISMATCH for correct relational loads.
    if getattr(stats, "count_match", None) is not None:
        mark = "OK" if stats.count_match else "MISMATCH"
        click.echo(f"    Docs    : {stats.target_row_count:,} in target  [{mark}]")
        click.echo(f"    Indexes : {getattr(stats, 'indexes_created', 0)} built from source keys")

    if err:
        click.echo(f"    Error   : {err}")


def _run_validation(src_cfg, tgt_cfg, src_table, tgt_table, level, sample_size=1000,
                    *, source_db_type, target_db_type):
    from connectors import get_connector
    from core.validator import MigrationValidator

    # ConnectionConfig no longer carries db_type — the engine family is passed in.
    src_cls = get_connector(source_db_type)
    tgt_cls = get_connector(target_db_type)

    src_conn = src_cls(src_cfg)
    tgt_conn = tgt_cls(tgt_cfg)

    try:
        src_conn.connect()
        tgt_conn.connect()
        v = MigrationValidator(src_conn, tgt_conn)
        report = v.validate(src_table, tgt_table, level=level, sample_size=sample_size)
        click.echo(report.summary())
        sys.exit(0 if report.passed else 1)
    finally:
        src_conn.disconnect()
        tgt_conn.disconnect()


# ── ai-chat command ────────────────────────────────────────────────────────────

@cli.command("ai-chat")
@click.option("--message", "-m", default=None,
              help="Single message to send (non-interactive mode)")
def ai_chat(message: str):
    """
    Start the built-in AI migration assistant in the terminal.

    No external API required — all intelligence runs locally.

    Examples:

        # Interactive REPL
        python main.py ai-chat

        # Single-shot command
        python main.py ai-chat -m "List all supported connectors"

        # Connect and assess
        python main.py ai-chat -m "connect to oracle at 192.168.1.100 user hr pass secret sid ORCL"
    """
    from ai.agent import MigrationAgent

    agent = MigrationAgent()

    if message:
        # Single-shot non-interactive mode
        click.echo(f"\n🔵 You: {message}\n")
        click.echo("🤖 DBMigratePro AI:\n")
        for chunk in agent.chat(message):
            click.echo(chunk, nl=False)
        click.echo("\n")
        return

    # Interactive REPL
    click.echo("\n" + "═" * 60)
    click.echo("  🤖  DBMigratePro AI  —  Intelligent Migration Assistant")
    click.echo("  Powered by Claude · Type 'exit' or Ctrl-C to quit")
    click.echo("═" * 60 + "\n")
    click.echo(
        "  Examples:\n"
        "  • Connect to Oracle at 192.168.1.100, user hr, pass oracle123, SID ORCL\n"
        "  • Migrate the HR schema to PostgreSQL at localhost\n"
        "  • Assess my database before migration\n"
        "  • Set up CDC replication for the ORDERS table\n"
    )

    while True:
        try:
            user_input = click.prompt("\n🔵 You", prompt_suffix=": ")
        except (EOFError, KeyboardInterrupt):
            click.echo("\n\nGoodbye! 👋")
            break

        if user_input.strip().lower() in ("exit", "quit", "bye"):
            click.echo("\nGoodbye! 👋")
            break

        if not user_input.strip():
            continue

        click.echo("\n🤖 DBMigratePro AI:\n")
        try:
            for chunk in agent.chat(user_input):
                click.echo(chunk, nl=False)
            click.echo("\n")
        except Exception as exc:
            click.echo(f"\n❌ Error: {exc}\n", err=True)


# ── copilot command (LLM-powered Migration Copilot, v1.2) ───────────────────────

def _connect_for_copilot(db_type, host, port, database, user, password, schema):
    """Build + open a connector for the copilot. Returns (conn, cls, config_dict)."""
    from connectors import get_connector, ConnectionConfig

    cfg = ConnectionConfig(
        host=host, port=int(port) if port else DEFAULT_PORTS.get(db_type, 0),
        database=database or "", username=user or "", password=password or "",
        schema=schema or "",
    )
    cls = get_connector(db_type)
    conn = cls(cfg)
    conn.connect()
    conn.test_connection()
    return conn, cls, cfg.__dict__ if hasattr(cfg, "__dict__") else {}


@cli.command("copilot")
@click.option("--message", "-m", default=None, help="Single message (non-interactive)")
@click.option("--source-type", default=None, help="Source DB type (e.g. oracle) — enables live tools")
@click.option("--source-host", default="localhost")
@click.option("--source-port", default=None)
@click.option("--source-db", default="")
@click.option("--source-user", default="")
@click.option("--source-pass", default="")
@click.option("--source-schema", default="")
@click.option("--target-type", default="postgres")
@click.option("--target-host", default="localhost")
@click.option("--target-port", default=None)
@click.option("--target-db", default="")
@click.option("--target-user", default="")
@click.option("--target-pass", default="")
@click.option("--target-schema", default="")
@click.option("--yes", is_flag=True, default=False,
              help="Auto-approve destructive actions (skip the confirmation prompt)")
def copilot(message, source_type, source_host, source_port, source_db, source_user,
            source_pass, source_schema, target_type, target_host, target_port,
            target_db, target_user, target_pass, target_schema, yes):
    """
    Migration Copilot — DBMigrateAIPro's own AI, running locally.

    Conversational, tool-driving assistant. With no connection flags it answers
    from the built-in knowledge engine; pass --source-type (and optionally a
    target) to let it discover, assess, plan, and execute against live databases.
    Destructive actions require confirmation unless --yes is given.

    Examples:

        python main.py copilot
        python main.py copilot -m "how do I migrate an Oracle package?"
        python main.py copilot --source-type oracle --source-host db --source-user hr \\
            --source-pass secret --source-schema HR
    """
    from ai.copilot import (
        allowance_exceeded,
        allowance_message,
        build_live_copilot,
        conversation_limit_exceeded,
        conversation_limit_message,
        handle_slash,
        is_slash,
        record_usage,
    )
    from ai.providers import StreamEventKind

    src_conn = src_cls = None
    src_cfg_dict = {}
    if source_type:
        try:
            src_conn, src_cls, src_cfg_dict = _connect_for_copilot(
                source_type, source_host, source_port, source_db,
                source_user, source_pass, source_schema)
            click.echo(f"  ✓ connected to source {source_type} ({source_schema or 'default'})")
        except Exception as exc:
            click.echo(f"  ✗ source connection failed: {exc}", err=True)
            return

    tgt_cls = None
    tgt_cfg_dict = {}
    if source_type and target_user:  # only wire a target when one was supplied
        try:
            from connectors import get_connector, ConnectionConfig
            tgt_cls = get_connector(target_type)
            tgt_cfg_dict = ConnectionConfig(
                host=target_host, port=int(target_port) if target_port else 5432,
                database=target_db, username=target_user, password=target_pass,
                schema=target_schema).__dict__
        except Exception as exc:
            click.echo(f"  ! target not wired (execution disabled): {exc}", err=True)

    engine = build_live_copilot(
        source_connector=src_conn,
        source_db_type=source_type or "oracle",
        target_db_type=target_type,
        source_schema=source_schema,
        target_schema=target_schema,
        source_connector_cls=src_cls,
        target_connector_cls=tgt_cls,
        source_config=src_cfg_dict,
        target_config=tgt_cfg_dict,
    )

    def _approval(call):
        if yes:
            return True
        ans = click.prompt(
            f"\n  ⚠  Copilot wants to run '{call.name}' (destructive). Proceed? [y/N]",
            default="n", show_default=False)
        return ans.strip().lower() in ("y", "yes")

    def _on_tool_result(res):
        if getattr(res, "success", False):
            summary = (res.content or "").strip().replace("\n", "\n    ")
            click.echo(f"  ↳ {summary}\n", nl=False)
        else:
            click.echo(f"  ↳ {getattr(res, 'error', '') or 'failed'}\n", nl=False)

    def _run(text):
        # Conversation-size cap (design §12): Hobby tier caps a single chat. Check
        # before sending so a turn never half-commits; Pro+ is unlimited (no-op).
        if conversation_limit_exceeded(engine.session):
            click.echo(f"\n  ⚠  {conversation_limit_message()}")
            return
        # Enterprise monthly token allowance (design §12): block once the org's
        # bundled allowance is spent. Unmetered plans (Hobby/Pro) are a no-op.
        if allowance_exceeded():
            click.echo(f"\n  ⚠  {allowance_message()}")
            return
        meta = engine.session.metadata
        before = meta.total_input_tokens + meta.total_output_tokens
        click.echo("\n🤖 Copilot:\n")
        for ev in engine.converse(text, approval_callback=_approval,
                                  on_tool_result=_on_tool_result):
            if ev.kind == StreamEventKind.TEXT_DELTA and ev.text:
                click.echo(ev.text, nl=False)
            elif ev.kind == StreamEventKind.TOOL_CALL_START:
                click.echo(f"\n  [tool: {ev.tool_call_name}]\n", nl=False)
        # Meter the tokens this turn consumed against the monthly allowance.
        record_usage((meta.total_input_tokens + meta.total_output_tokens) - before)
        click.echo("\n")

    if message:
        _run(message)
        click.echo(f"  (session cost est: ${engine.session.metadata.total_estimated_cost_usd})")
        return

    click.echo("\n" + "═" * 60)
    click.echo("  🤖  Migration Copilot — DBMigrateAIPro's own AI (local)")
    click.echo("  Type a message · /help for commands · /exit to quit")
    click.echo("═" * 60)
    while True:
        try:
            user_input = click.prompt("\n🔵 You", prompt_suffix=": ")
        except (EOFError, KeyboardInterrupt):
            click.echo("\n\nGoodbye! 👋")
            break
        if user_input.strip().lower() in ("exit", "quit", "bye"):
            click.echo("\nGoodbye! 👋")
            break
        if not user_input.strip():
            continue
        # Slash commands (/help, /clear, /retry, /cost, /save, /load, /sessions)
        if is_slash(user_input):
            res = handle_slash(engine, user_input)
            if res.action == "exit":
                click.echo("\nGoodbye! 👋")
                break
            if res.message:
                click.echo(f"\n{res.message}")
            if res.action == "retry" and res.retry_text:
                _run(res.retry_text)
            continue
        try:
            _run(user_input)
        except Exception as exc:
            click.echo(f"\n❌ Error: {exc}\n", err=True)


# ── git-sync command (v1.3 — version a migration in Git / open a PR) ─────────────

@cli.command("cdc-preflight")
@click.option("--source-host", required=True)
@click.option("--source-port", default=1521, type=int)
@click.option("--source-db",   required=True, help="Oracle service name")
@click.option("--source-user", required=True)
@click.option("--source-pass", required=True, envvar="SOURCE_PASSWORD")
@click.option("--tables", required=True,
              help="Comma-separated SCHEMA.TABLE list to be captured")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]),
              default="text")
@click.option("--fix-sql", default=None,
              help="Write the remediation SQL to this file for a DBA to review")
def cdc_preflight_cmd(source_host, source_port, source_db, source_user,
                      source_pass, tables, fmt, fix_sql):
    """Check an Oracle source is ready for CDC — before you need it to be.

    Read-only: nothing here changes the source. Verifies ARCHIVELOG mode,
    database and per-table supplemental logging, the CDC user's privileges,
    row-key coverage, column types LogMiner cannot represent, and archive
    retention — then captures the start SCN.

    Every one of these fails silently once streaming has begun, so run it
    before the migration window, not during it.

    Exits non-zero when a blocker is found.
    """
    import json as _json

    import oracledb

    from cdc.preflight import CDCPreflight

    table_list = [t.strip() for t in tables.split(",") if t.strip()]
    conn = oracledb.connect(
        user=source_user, password=source_pass,
        host=source_host, port=source_port, service_name=source_db,
    )
    try:
        report = CDCPreflight(conn, table_list).run()
    finally:
        conn.close()

    if fmt == "json":
        click.echo(_json.dumps(report.to_dict(), indent=2))
    else:
        click.echo(report.render())

    if fix_sql:
        remedies = [c.remedy for c in report.checks if c.remedy]
        Path(fix_sql).write_text(
            "-- Remediation for Oracle CDC preflight. Review before running.\n\n"
            + "\n\n".join(remedies) + "\n",
            encoding="utf-8",
        )
        click.echo(f"\nRemediation SQL written to {fix_sql}")

    raise SystemExit(0 if report.ok else 2)


@cli.command("validate-all")
@click.option("--source", required=True)
@click.option("--source-host", required=True)
@click.option("--source-port", default=None, type=int)
@click.option("--source-db",   required=True)
@click.option("--source-user", required=True)
@click.option("--source-pass", required=True, envvar="SOURCE_PASSWORD")
@click.option("--target", required=True)
@click.option("--target-host", required=True)
@click.option("--target-port", default=None, type=int)
@click.option("--target-db",   required=True)
@click.option("--target-user", required=True)
@click.option("--target-pass", required=True, envvar="TARGET_PASSWORD")
@click.option("--tables", required=True,
              help="Comma-separated SRC.TABLE=tgt.table (mapping optional)")
@click.option("--level", type=click.Choice(["count", "checksum", "sample", "full"]),
              default="checksum")
@click.option("--sample-size", default=1000, type=int)
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
@click.option("--output", default=None, help="Write the full report to this path")
def validate_all_cmd(source, source_host, source_port, source_db, source_user,
                     source_pass, target, target_host, target_port, target_db,
                     target_user, target_pass, tables, level, sample_size,
                     fmt, output):
    """Validate every table in one run, with one verdict.

    Single-table validation makes you the aggregator: twenty tables means
    twenty invocations, twenty exit codes, and a judgement call at the end of
    a cutover window — which is when judgement is worst.

    This runs the whole set and keeps going after a failure, so every problem
    surfaces in one pass rather than one per re-run. A table that could not be
    validated counts against the result: unvalidated is indistinguishable from
    failed.

    Defaults to checksum depth, because row counts match even when a numeric
    was truncated or an empty string became NULL.

    Exits non-zero unless every table validated.
    """
    import json as _json

    from connectors import get_connector
    from connectors.base import ConnectionConfig
    from core.validation_sweep import ValidationSweep, parse_table_map
    from core.validator import MigrationValidator

    table_map = parse_table_map(tables)
    src_cfg = ConnectionConfig(host=source_host, port=source_port,
                              database=source_db, username=source_user,
                              password=source_pass)
    tgt_cfg = ConnectionConfig(host=target_host, port=target_port,
                              database=target_db, username=target_user,
                              password=target_pass)
    src_conn = get_connector(source)(src_cfg)
    tgt_conn = get_connector(target)(tgt_cfg)

    try:
        src_conn.connect()
        tgt_conn.connect()
        validator = MigrationValidator(src_conn, tgt_conn)

        def _one(src_table, tgt_table):
            return validator.validate(src_table, tgt_table, level=level,
                                      sample_size=sample_size)

        def _progress(result):
            click.echo(f"  {result.outcome.value:9} {result.source_table}")

        report = ValidationSweep(_one, level=level, on_progress=_progress).run(table_map)
    finally:
        src_conn.disconnect()
        tgt_conn.disconnect()

    click.echo("")
    rendered = _json.dumps(report.to_dict(), indent=2) if fmt == "json" else report.render()
    click.echo(rendered)
    if output:
        Path(output).write_text(rendered, encoding="utf-8")
        click.echo(f"\nReport written to {output}")

    raise SystemExit(0 if report.ok else 2)


@cli.command("reconcile-sequences")
@click.option("--target-host", required=True)
@click.option("--target-port", default=5432, type=int)
@click.option("--target-db",   required=True)
@click.option("--target-user", required=True)
@click.option("--target-pass", required=True, envvar="TARGET_PASSWORD")
@click.option("--schema", default="public", help="Target schema to reconcile")
@click.option("--dry-run", is_flag=True, default=False,
              help="Report what would change without changing it")
@click.option("--verify", is_flag=True, default=False,
              help="Check only — the post-cutover proof")
def reconcile_sequences_cmd(target_host, target_port, target_db, target_user,
                            target_pass, schema, dry_run, verify):
    """Move every sequence clear of the data that was loaded.

    Run this at cutover, after the data has landed and before the application
    writes. A load carries explicit key values; the sequences do not move with
    it, so the first application INSERT collides with a row that is already
    there. This is the most common way a migration fails at go-live, and it
    fails only once real traffic arrives.

    Unlike a loop of setval(), this also finds sequences with no owning column
    — which is what an Oracle sequence normally becomes — resets an empty
    table's sequence so the next value is 1 rather than 2, and reports every
    sequence it could not reconcile instead of passing over it.

    Exits non-zero if any sequence failed or needs a human.
    """
    import psycopg2

    from core.sequence_reconcile import SequenceReconciler

    conn = psycopg2.connect(host=target_host, port=target_port, dbname=target_db,
                            user=target_user, password=target_pass)
    try:
        rec = SequenceReconciler(conn, schema, dry_run=dry_run or verify)
        report = rec.run()
    finally:
        conn.close()

    click.echo(report.render())
    raise SystemExit(0 if report.ok else 2)


# ── v2.0 Stage 4: approved execution ─────────────────────────────────────────

def _target_options(f):
    for opt in reversed([
        click.option("--target-host", required=True),
        click.option("--target-port", default=5432, type=int),
        click.option("--target-db", required=True),
        click.option("--target-user", required=True),
        click.option("--target-pass", required=True, envvar="TARGET_PASSWORD"),
    ]):
        f = opt(f)
    return f


def _source_options(f):
    """Oracle source for actions that read it (load_tables). Optional: only
    those actions need it, and it is never written to a plan or proposal."""
    for opt in reversed([
        click.option("--source-host", default=None, help="Oracle host (data actions only)"),
        click.option("--source-port", default=1521, type=int),
        click.option("--source-db", default=None, help="Oracle service name"),
        click.option("--source-user", default=None),
        click.option("--source-pass", default=None, envvar="SOURCE_PASSWORD"),
    ]):
        f = opt(f)
    return f


def _endpoints(source_host, source_port, source_db, source_user, source_pass,
               target_host, target_port, target_db, target_user, target_pass):
    from ai.execution_gate import Endpoints
    if not source_host:
        return None
    return Endpoints(
        source=dict(host=source_host, port=source_port, database=source_db,
                    username=source_user, password=source_pass),
        target=dict(host=target_host, port=target_port, database=target_db,
                    username=target_user, password=target_pass))


def _gate(plans_dir):
    from pathlib import Path as _P

    from ai.copilot.audit import AuditLog
    from ai.execution_gate import ExecutionGate, PlanStore
    audit = AuditLog(_P.home() / ".dbmigratepro" / "audit" / "execution.log", session_id="cli")
    return ExecutionGate(PlanStore(_P(plans_dir) if plans_dir else None), audit=audit)


def _pg(target_host, target_port, target_db, target_user, target_pass):
    import psycopg2
    return psycopg2.connect(host=target_host, port=target_port, dbname=target_db,
                            user=target_user, password=target_pass)


@cli.group("change")
def change_group():
    """Approved execution: plan -> approve -> execute -> rollback.

    An agent may draft a change proposal (JSON); only these commands, run by
    a person, carry it out. Production plans need a DBA who is not the
    requester. Every step is audited to ~/.dbmigratepro/audit/execution.log.
    """


@change_group.command("plan")
@click.argument("proposal_json", type=click.Path(exists=True, dir_okay=False))
@_target_options
@_source_options
@click.option("--plans-dir", default=None, help="Where plans are stored")
def change_plan_cmd(proposal_json, target_host, target_port, target_db, target_user,
                    target_pass, source_host, source_port, source_db, source_user,
                    source_pass, plans_dir):
    """Lint, sandbox and preview a proposal. Read-only; prints the plan id."""
    import json as _json

    from ai.execution_gate import ChangeProposal
    proposal = ChangeProposal.from_dict(_json.loads(Path(proposal_json).read_text(encoding="utf-8")))
    conn = _pg(target_host, target_port, target_db, target_user, target_pass)
    try:
        plan = _gate(plans_dir).plan(proposal, conn, _endpoints(
            source_host, source_port, source_db, source_user, source_pass,
            target_host, target_port, target_db, target_user, target_pass))
    finally:
        conn.rollback()
        conn.close()
    click.echo(plan.render())
    raise SystemExit(2 if plan.status == "denied" else 0)


@change_group.command("approve")
@click.argument("plan_id")
@click.option("--approver", required=True, help="Your name (agents are refused)")
@click.option("--role", required=True, help="dba | engineer")
@click.option("--reject", is_flag=True, default=False)
@click.option("--note", default="")
@click.option("--plans-dir", default=None)
def change_approve_cmd(plan_id, approver, role, reject, note, plans_dir):
    """Approve (or reject) exactly this plan."""
    r = _gate(plans_dir).approve(plan_id, approver, role,
                                 decision="reject" if reject else "approve", note=note)
    click.echo(f"{r.status}: {r.detail}" if r.detail else r.status)
    raise SystemExit(0 if r.status in ("approved", "rejected") else 2)


@change_group.command("execute")
@click.argument("plan_id")
@click.option("--executor", required=True, help="Your name")
@_target_options
@_source_options
@click.option("--plans-dir", default=None)
def change_execute_cmd(plan_id, executor, target_host, target_port, target_db, target_user,
                       target_pass, source_host, source_port, source_db, source_user,
                       source_pass, plans_dir):
    """Re-preview, execute, check postconditions; commit or undo."""
    conn = _pg(target_host, target_port, target_db, target_user, target_pass)
    try:
        r = _gate(plans_dir).execute(plan_id, conn, executor, _endpoints(
            source_host, source_port, source_db, source_user, source_pass,
            target_host, target_port, target_db, target_user, target_pass))
    finally:
        conn.close()
    click.echo(f"{r.status}: {r.detail}")
    for c in r.checks:
        click.echo(f"  [{'ok' if c.ok else 'FAIL'}] {c.name} {c.detail}")
    if r.rollback:
        click.echo(f"  undo: {r.rollback}")
    raise SystemExit(0 if r.ok else 2)


@change_group.command("rollback")
@click.argument("plan_id")
@click.option("--approver", required=True)
@click.option("--role", default="")
@_target_options
@_source_options
@click.option("--plans-dir", default=None)
def change_rollback_cmd(plan_id, approver, role, target_host, target_port, target_db,
                        target_user, target_pass, source_host, source_port, source_db,
                        source_user, source_pass, plans_dir):
    """Undo a committed change and verify the original state is back."""
    conn = _pg(target_host, target_port, target_db, target_user, target_pass)
    try:
        r = _gate(plans_dir).rollback(plan_id, conn, approver, role, _endpoints(
            source_host, source_port, source_db, source_user, source_pass,
            target_host, target_port, target_db, target_user, target_pass))
    finally:
        conn.close()
    click.echo(f"{r.status}: {r.detail}")
    raise SystemExit(0 if r.ok else 2)


@change_group.command("show")
@click.argument("plan_id")
@click.option("--plans-dir", default=None)
def change_show_cmd(plan_id, plans_dir):
    """Print a plan and its full decision trail."""
    click.echo(_gate(plans_dir).store.load(plan_id).render())


@cli.command("cdc-diagnose")
@click.option("--status-path", default=None, type=click.Path(dir_okay=False),
              help="CDC status snapshot (default ~/.dbmigrate_pro/cdc_status.json)")
@click.option("--preflight-json", default=None, type=click.Path(exists=True, dir_okay=False),
              help="Output of `cdc-preflight --format json`, to include in the evidence")
@click.option("--checkpoint-scn", default=None, type=int,
              help="Durable checkpoint SCN read from the target, if known")
@click.option("--ai", "use_ai", is_flag=True, default=False,
              help="Ask the configured AI provider to explain the findings (cites evidence ids)")
@click.option("--format", "fmt", type=click.Choice(["text", "json"]), default="text")
def cdc_diagnose_cmd(status_path, preflight_json, checkpoint_scn, use_ai, fmt):
    """Explain a stalled or erroring CDC stream.

    Read-only. Reads the status the running CDC process publishes (the same
    snapshot the dashboard shows), plus the preflight report and target
    checkpoint if given, and reports a verdict with classified findings,
    remedies and the evidence each rests on. Log lines are redacted, so no
    row values or credentials appear. With --ai the configured model explains
    the findings; an answer that cites evidence it was not given is rejected.

    Exits 0 healthy, 1 degraded, 2 stalled/failed, 3 no status to diagnose.
    """
    import json as _json

    from ai.cdc_diagnostics import CDCDiagnosticsAgent, load_status

    snapshot = load_status(Path(status_path) if status_path else None)
    preflight = None
    if preflight_json:
        preflight = _json.loads(Path(preflight_json).read_text(encoding="utf-8"))
    provider = kb = None
    if use_ai:
        try:
            from ai.copilot.config import load_copilot_config
            from ai.providers.registry import build_provider
            cfg = load_copilot_config()
            if cfg is None or cfg.provider in ("local", "dbmigrateai", "mock"):
                click.echo("AI explanation needs an AI provider with an API key "
                           "(set one in the Copilot, /model) — showing the rules diagnosis.",
                           err=True)
            else:
                provider = build_provider(cfg)
                from ai.copilot.kb import build_default_kb
                kb = build_default_kb()
        except Exception as exc:
            click.echo(f"AI provider not available ({exc}) — showing the rules diagnosis.",
                       err=True)
    diag = CDCDiagnosticsAgent(provider, kb).diagnose(
        snapshot, preflight=preflight, checkpoint_scn=checkpoint_scn,
        checkpoint_read=checkpoint_scn is not None)
    click.echo(_json.dumps(diag.to_dict(), indent=2) if fmt == "json" else diag.render())
    raise SystemExit({"healthy": 0, "degraded": 1, "stalled": 2, "failed": 2}.get(diag.verdict, 3))


@cli.command("security-ddl")
@click.option("--source-host", required=True)
@click.option("--source-port", default=1521, type=int)
@click.option("--source-db",   required=True, help="Oracle service name")
@click.option("--source-user", required=True, help="needs SELECT_CATALOG_ROLE (reads the DBA_* views)")
@click.option("--source-pass", required=True, envvar="SOURCE_PASSWORD")
@click.option("--schemas", required=True, help="Comma-separated Oracle schemas that were migrated")
@click.option("--schema-map", default="",
              help="OWNER=target_schema pairs, comma-separated (default: the owner in lower case)")
@click.option("--pg-major", default=17, type=int, help="Target PostgreSQL major version")
@click.option("--own-objects", is_flag=True, default=False,
              help="Make each schema's role the owner of its schema and objects, as in Oracle")
@click.option("--out", "out_file", default="security.sql", help="Script to write")
@click.option("--apply", is_flag=True, default=False, help="Also run the script on the target")
@click.option("--target-host", default=None)
@click.option("--target-port", default=5432, type=int)
@click.option("--target-db",   default=None)
@click.option("--target-user", default=None)
@click.option("--target-pass", default=None, envvar="TARGET_PASSWORD")
def security_ddl_cmd(source_host, source_port, source_db, source_user, source_pass, schemas,
                     schema_map, pg_major, own_objects, out_file, apply, target_host, target_port,
                     target_db, target_user, target_pass):
    """Convert Oracle users, roles and grants into a PostgreSQL script.

    Covers every user and role that holds a privilege on the migrated
    schemas (followed through role chains): login and group roles, role
    memberships, schema USAGE, table / column / sequence / routine / type
    grants (WITH GRANT OPTION kept), and the system privileges that have a
    safe equivalent. Passwords are never migrated, DBA and "ANY" DDL
    privileges are never granted: both are listed at the end of the script
    for a person to decide. Read-only on Oracle; writes the script, and runs
    it on the target only with --apply.
    """
    import oracledb

    from schema.security_converter import convert_security

    smap = {}
    for pair in filter(None, (p.strip() for p in schema_map.split(","))):
        k, _, v = pair.partition("=")
        smap[k.strip().upper()] = v.strip()
    conn = oracledb.connect(user=source_user, password=source_pass,
                            host=source_host, port=source_port, service_name=source_db)
    try:
        script = convert_security(conn, [s.strip() for s in schemas.split(",") if s.strip()],
                                  smap, pg_major, own_objects)
    finally:
        conn.close()
    Path(out_file).write_text(script.render(), encoding="utf-8")
    click.echo(f"{script.summary()}\nScript written to {out_file}")
    for item in script.manual:
        click.echo(f"  needs a decision: {item}")
    if apply:
        if not (target_host and target_db and target_user):
            raise click.UsageError("--apply needs --target-host, --target-db and --target-user")
        import psycopg2
        pg = psycopg2.connect(host=target_host, port=target_port, dbname=target_db,
                              user=target_user, password=target_pass)
        try:
            with pg, pg.cursor() as cur:
                cur.execute(script.render())
        finally:
            pg.close()
        click.echo("Applied on the target.")


@cli.command("queue-ddl")
@click.option("--source-host", required=True)
@click.option("--source-port", default=1521, type=int)
@click.option("--source-db",   required=True, help="Oracle service name")
@click.option("--source-user", required=True, help="needs SELECT_CATALOG_ROLE (reads DBA_QUEUES)")
@click.option("--source-pass", required=True, envvar="SOURCE_PASSWORD")
@click.option("--schemas", required=True, help="Comma-separated Oracle schemas that were migrated")
@click.option("--schema-map", default="",
              help="OWNER=target_schema pairs, comma-separated (default: the owner in lower case)")
@click.option("--out", "out_file", default="queues.sql", help="Script to write")
def queue_ddl_cmd(source_host, source_port, source_db, source_user, source_pass, schemas, schema_map, out_file):
    """Recreate Oracle Advanced Queuing queues for converted DBMS_AQ code.

    Reads the queue tables, queues and subscribers of the migrated schemas
    and writes the dbms_aqadm calls that create them in the compatibility
    pack on PostgreSQL (started or stopped as in Oracle). Counts messages
    still waiting in Oracle: drain those before cutover, they are not copied.
    """
    import oracledb

    from schema.aq_converter import extract_queue_ddl

    conn = oracledb.connect(user=source_user, password=source_pass,
                            host=source_host, port=source_port, service_name=source_db)
    try:
        smap = dict(p.split("=", 1) for p in (x.strip() for x in schema_map.split(",")) if "=" in p)
        script = extract_queue_ddl(conn, [s.strip() for s in schemas.split(",") if s.strip()], smap)
    finally:
        conn.close()
    Path(out_file).write_text(script.render(), encoding="utf-8")
    click.echo(f"{script.queues} queue(s); script written to {out_file}")
    for m in script.manual:
        click.echo(f"  needs attention: {m}")


@cli.command("cdc-cutover")
@click.option("--source-host", required=True)
@click.option("--source-port", default=1521, type=int)
@click.option("--source-db",   required=True, help="Oracle service name")
@click.option("--source-user", required=True)
@click.option("--source-pass", required=True, envvar="SOURCE_PASSWORD")
@click.option("--target-host", required=True)
@click.option("--target-port", default=5432, type=int)
@click.option("--target-db",   required=True)
@click.option("--target-user", required=True)
@click.option("--target-pass", required=True, envvar="TARGET_PASSWORD")
@click.option("--tables", default=None,
              help="The CDC stream's tables, as given to `cdc --tables` "
                   "(SRC_SCHEMA.TABLE=tgt_schema.table,...): identifies the stream's "
                   "checkpoint. Include the heartbeat table.")
@click.option("--link-name", default=None,
              help="The checkpoint's link name in _cdc_checkpoint, instead of --tables")
@click.option("--boundary-scn", default=None, type=int,
              help="Drain through this SCN instead of reading it now")
@click.option("--heartbeat-table", default=None,
              help="A captured table to write the drain marker into. Strongly "
                   "recommended: without it the boundary is the instance-wide "
                   "CURRENT_SCN, which the checkpoint is not obliged to reach.")
@click.option("--timeout", default=900, type=int, help="Seconds to wait")
def cdc_cutover_cmd(source_host, source_port, source_db, source_user,
                    source_pass, target_host, target_port, target_db,
                    target_user, target_pass, tables, link_name, boundary_scn,
                    heartbeat_table, timeout):
    """Prove CDC has drained before you switch the application over.

    Run this AFTER stopping Oracle application writes and jobs. It records
    the final committed boundary, then waits until the target's durable CDC
    checkpoint has reached it.

    The checkpoint advances in the same transaction that applies the data, so
    reaching the boundary is a fact, not an estimate — unlike a lag figure on
    a dashboard, which cannot tell you about the transactions in flight while
    you are reading it.

    Exits non-zero if the drain does not complete. Do not switch the
    application on a non-zero exit.
    """
    if not link_name and not tables:
        raise click.UsageError(
            "give --tables (the stream's tables, as given to `cdc`) or --link-name: "
            "the checkpoint is keyed by the source and the table set")
    import oracledb
    import psycopg2

    from cdc.cutover import (
        capture_boundary_scn,
        drain_to,
        render,
        write_heartbeat_marker,
    )

    if not link_name:
        link_name = _cdc_link_name(source_host, source_port, source_db, tables)
    click.echo(f"CDC stream checkpoint: {link_name}")

    # A wrong name used to wait the whole timeout and then say "is CDC
    # running?". Say so at once, and list the streams this target has.
    _pg = psycopg2.connect(host=target_host, port=target_port, dbname=target_db,
                           user=target_user, password=target_pass)
    try:
        _c = _pg.cursor()
        try:
            _c.execute("SELECT link_name, commit_scn FROM _cdc_checkpoint ORDER BY updated_at DESC")
            _known = _c.fetchall()
        except Exception:
            _known = []
    finally:
        _pg.close()
    if link_name not in {k for k, _ in _known}:
        click.echo(f"No checkpoint for {link_name} on the target: CDC for these tables has "
                   f"not applied a change yet, or the tables / source differ from the `cdc` run.")
        if _known:
            click.echo("Checkpoints on this target:")
            for k, v in _known[:20]:
                click.echo(f"  {k}  applied through SCN {v}")
        raise SystemExit(2)

    marker_backed = True
    ora = oracledb.connect(
        user=source_user, password=source_pass,
        host=source_host, port=source_port, service_name=source_db,
    )
    try:
        if boundary_scn is None:
            if heartbeat_table:
                boundary_scn = write_heartbeat_marker(ora, heartbeat_table)
                click.echo(f"Wrote drain marker to {heartbeat_table} at SCN "
                           f"{boundary_scn} (ensure Oracle writes are stopped)")
            else:
                boundary_scn = capture_boundary_scn(ora)
                marker_backed = False
                click.echo(
                    f"Recorded boundary SCN {boundary_scn} from CURRENT_SCN.\n"
                    f"  NOTE: this is instance-wide and advances with any "
                    f"activity, while the checkpoint only moves for captured\n"
                    f"  tables — so it may never be reached even when every "
                    f"change has landed. Pass --heartbeat-table for a\n"
                    f"  decidable answer."
                )
    finally:
        ora.close()

    pg = psycopg2.connect(
        host=target_host, port=target_port, dbname=target_db,
        user=target_user, password=target_pass,
    )
    try:
        def _progress(applied, boundary):
            behind = (boundary - applied) if applied is not None else None
            click.echo(
                f"  applied={applied if applied is not None else '(none)'} "
                f"boundary={boundary}"
                + (f" behind={behind}" if behind is not None else "")
            )

        result = drain_to(pg, link_name, boundary_scn,
                          timeout_seconds=timeout, marker_backed=marker_backed,
                          on_progress=_progress)
    finally:
        pg.close()

    click.echo("")
    click.echo(render(result))
    if result.drained:
        click.echo(
            "\nNext: reconcile sequences, verify constraints and triggers, "
            "switch the application endpoint, then run smoke tests."
        )
    raise SystemExit(0 if result.drained else 2)


@cli.command("git-sync")
@click.argument("project_dir")
@click.option("--message", "-m", default=None, help="Commit message")
@click.option("--push", is_flag=True, default=False, help="Push to the remote after committing")
@click.option("--remote", default=None, help="Git remote URL (GitHub repo)")
@click.option("--branch", default="main", help="Branch name")
@click.option("--pr", is_flag=True, default=False,
              help="Open a GitHub PR (implies push; needs --remote + the gh CLI)")
@click.option("--base", default="main", help="Base branch for the PR")
def git_sync_cmd(project_dir, message, push, remote, branch, pr, base):
    """Version-control a migration project's artifacts in Git.

    Commits the assessment, schema DDL, converted code, and the validation proof
    (bulk data excluded). Optionally pushes and opens a GitHub PR with the
    validation verdict in the description.

    Examples:

        python main.py git-sync projects/HR_to_PG
        python main.py git-sync projects/HR_to_PG --push --remote https://github.com/me/hr-migration.git
        python main.py git-sync projects/HR_to_PG --pr --remote <repo-url>
    """
    from integrations.git_sync import export_project, publish_to_github

    if pr:
        if not remote:
            click.echo("❌ --pr requires --remote <github repo url>", err=True)
            return
        head = branch if branch != "main" else "migration"
        result = publish_to_github(project_dir, remote=remote, branch=head, base=base, message=message)
        exp, prr = result["export"], result["pr"]
        if exp.committed:
            click.echo(f"✓ committed {exp.files_committed} file(s) ({exp.commit_hash}); pushed: {exp.pushed}")
        else:
            click.echo(f"• {exp.error or exp.message}")
        if prr.ok:
            click.echo(f"✓ PR opened: {prr.url}")
        else:
            click.echo(f"✗ PR: {prr.error}", err=True)
        return

    res = export_project(project_dir, message=message, push=push, remote=remote, branch=branch)
    if res.error:
        click.echo(f"❌ {res.error}", err=True)
        return
    if res.committed:
        click.echo(f"✓ committed {res.files_committed} artifact file(s) — {res.commit_hash} ({branch})")
        if push:
            click.echo("  pushed ✓" if res.pushed else "  push: failed (see notes)")
    else:
        click.echo(f"• {res.message}")
    for n in res.notes:
        click.echo(f"  · {n}")


# ── Entry point ────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    cli()
