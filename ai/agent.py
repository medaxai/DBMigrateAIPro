"""
MigrationAgent — Interactive CLI chat agent for DBMigratePro.

Interprets natural-language user messages and dispatches to the
built-in AI modules (SmartPlanner, SchemaAdvisor, IssueDetector,
AutoMapper, AutoPilot).  100 % self-contained — no external API.
"""

from __future__ import annotations

import re
import traceback
from typing import Any, Dict, Iterator, List, Optional

from loguru import logger

from connectors import get_connector, CONNECTOR_REGISTRY, ConnectionConfig
from .session import get_session, Session
from .smart_planner import SmartPlanner
from .schema_advisor import SchemaAdvisor
from .auto_mapper import AutoMapper
from .intelligence import IntelligenceLevel, IntelligenceEngine


# ── Helpers ──────────────────────────────────────────────────────────────────

_DB_ALIASES: Dict[str, str] = {
    "postgresql": "postgres", "pg": "postgres",
    "sqlserver": "mssql", "sql server": "mssql",
    "mariadb": "mysql",
    "mongo": "mongodb",
}

_SUPPORTED_DBS = sorted(CONNECTOR_REGISTRY.keys())


def _resolve_db(name: str) -> str:
    key = name.strip().lower()
    return _DB_ALIASES.get(key, key)


def _parse_connect(text: str) -> Optional[Dict[str, str]]:
    """Try to extract connection parameters from a natural-language message.

    Supports patterns like:
      connect to oracle at 192.168.1.100 user hr pass oracle123 sid ORCL
      connect to postgres at localhost:5432 db mydb user admin password secret
    """
    m = re.search(
        r"connect\s+(?:to\s+)?(\w+)\s+"
        r"(?:at\s+)?([\w.\-]+)(?::(\d+))?\s*"
        r"(?:(?:db|database)\s+([\w.\-]+)\s*)?"
        r"(?:(?:user|username)\s+([\w.\-]+)\s*)?"
        r"(?:(?:pass|password)\s+(\S+)\s*)?"
        r"(?:(?:sid|service|schema)\s+(\S+))?",
        text,
        re.IGNORECASE,
    )
    if not m:
        return None
    db_type, host, port, database, user, password, schema_or_sid = m.groups()
    return {
        "db_type": _resolve_db(db_type),
        "host": host or "localhost",
        "port": port or "",
        "database": database or schema_or_sid or "",
        "username": user or "",
        "password": password or "",
        "schema": schema_or_sid or "",
    }


# ── Intent classification ────────────────────────────────────────────────────

class _Intent:
    CONNECT_SOURCE = "connect_source"
    CONNECT_TARGET = "connect_target"
    LIST_CONNECTORS = "list_connectors"
    LIST_TABLES = "list_tables"
    ASSESS = "assess"
    PLAN = "plan"
    ADVISE = "advise"
    MIGRATE = "migrate"
    STATUS = "status"
    SET_LEVEL = "set_level"
    DIAGNOSTICS = "diagnostics"
    HELP = "help"
    UNKNOWN = "unknown"


def _classify(text: str) -> str:
    t = text.lower().strip()
    if re.search(r"\b(help|what can you|commands|how do i)\b", t):
        return _Intent.HELP
    if re.search(r"\b(list|show)\b.*\b(connector|supported|database)", t):
        return _Intent.LIST_CONNECTORS
    if re.search(r"\bconnect\b.*\b(source|from)\b", t) or (
        re.search(r"\bconnect\b.*\boracle\b", t) and "target" not in t
    ):
        return _Intent.CONNECT_SOURCE
    if re.search(r"\bconnect\b.*\b(target|to\s+postgres|to\s+mysql|to\s+mssql|destination)\b", t):
        return _Intent.CONNECT_TARGET
    if re.search(r"\bconnect\b", t):
        return _Intent.CONNECT_SOURCE  # default first connection is source
    if re.search(r"\b(list|show)\b.*\btable", t):
        return _Intent.LIST_TABLES
    if re.search(r"\b(assess|analysis|analyze|pre.?check|risk)\b", t):
        return _Intent.ASSESS
    if re.search(r"\b(plan|order|depend|schedule)\b", t):
        return _Intent.PLAN
    if re.search(r"\b(advis|recommend|suggest|optimiz)\b", t):
        return _Intent.ADVISE
    if re.search(r"\b(migrate|start|run|go|execute)\b", t):
        return _Intent.MIGRATE
    if re.search(r"\b(status|progress|where|what.s happening)\b", t):
        return _Intent.STATUS
    if re.search(r"\b(set|change|switch)\b.*\b(level|intelligence|mode)\b", t):
        return _Intent.SET_LEVEL
    if re.search(r"\b(level)\b.*\b(basic|smart|expert)\b", t):
        return _Intent.SET_LEVEL
    if re.search(r"\b(diagnostic|diagnostics|root.?cause|issue.?detail|fix.?history)\b", t):
        return _Intent.DIAGNOSTICS
    return _Intent.UNKNOWN


# ── Agent ────────────────────────────────────────────────────────────────────

class MigrationAgent:
    """Interactive, rule-based chat agent for the CLI.

    Parameters
    ----------
    api_key : str, optional
        Accepted for CLI backward-compatibility but **not used**.
        All intelligence is built-in.
    """

    def __init__(self, api_key: str = ""):
        self._session: Session = get_session()
        self._src_conn = None  # live connector instance
        self._tgt_conn = None
        self._intelligence_level = IntelligenceLevel.BASIC
        self._last_analysis = None  # IntelligenceResult from last analyze

    # ── public API (yields text chunks) ──────────────────────────────────

    def chat(self, message: str) -> Iterator[str]:
        """Process *message* and yield response text chunks."""
        intent = _classify(message)
        try:
            handler = {
                _Intent.HELP: self._handle_help,
                _Intent.LIST_CONNECTORS: self._handle_list_connectors,
                _Intent.CONNECT_SOURCE: self._handle_connect_source,
                _Intent.CONNECT_TARGET: self._handle_connect_target,
                _Intent.LIST_TABLES: self._handle_list_tables,
                _Intent.ASSESS: self._handle_assess,
                _Intent.PLAN: self._handle_plan,
                _Intent.ADVISE: self._handle_advise,
                _Intent.MIGRATE: self._handle_migrate,
                _Intent.STATUS: self._handle_status,
                _Intent.SET_LEVEL: self._handle_set_level,
                _Intent.DIAGNOSTICS: self._handle_diagnostics,
            }.get(intent, self._handle_unknown)
            yield from handler(message)
        except Exception as exc:
            logger.error(f"Agent error: {exc}\n{traceback.format_exc()}")
            yield f"\n[Error] {exc}\n"

    # ── handlers ─────────────────────────────────────────────────────────

    def _handle_help(self, _msg: str) -> Iterator[str]:
        yield (
            "DBMigratePro AI Assistant — built-in commands:\n\n"
            "  connect to <db> at <host> user <u> pass <p>  — connect source or target\n"
            "  list connectors                               — supported databases\n"
            "  list tables                                   — tables in source schema\n"
            "  assess / analyze                              — pre-migration risk assessment\n"
            "  plan                                          — dependency-aware migration plan\n"
            "  advise                                        — schema optimization advice\n"
            "  migrate                                       — start the migration\n"
            "  status                                        — current migration progress\n"
            f"  set level <basic|smart|expert>                — AI intelligence level (current: {self._intelligence_level.name})\n"
            "  diagnostics                                   — root cause analysis & fix history\n"
            "  help                                          — this message\n\n"
            "Intelligence Levels:\n"
            "  BASIC  — Pattern-match + auto-fix (offline, fastest)\n"
            "  SMART  — Root cause analysis + prioritised fixes (offline)\n"
            "  EXPERT — Internet search + user approval (online)\n"
        )

    def _handle_list_connectors(self, _msg: str) -> Iterator[str]:
        yield "Supported databases:\n\n"
        for db in _SUPPORTED_DBS:
            yield f"  - {db}\n"
        yield (
            "\nAliases: postgresql→postgres, sqlserver→mssql, "
            "mariadb→mysql, mongo→mongodb\n"
        )

    # ── connect ──────────────────────────────────────────────────────────

    def _do_connect(self, msg: str, role: str) -> Iterator[str]:
        params = _parse_connect(msg)
        if not params:
            yield (
                f"Could not parse connection details for {role}.\n"
                "Example: connect to oracle at 192.168.1.100 user hr pass secret sid ORCL\n"
            )
            return

        db_type = params["db_type"]
        if db_type not in CONNECTOR_REGISTRY:
            yield f"Unknown database type: {db_type}\n"
            yield f"Supported: {', '.join(_SUPPORTED_DBS)}\n"
            return

        # Build config
        cls = get_connector(db_type)
        default_ports = {
            "oracle": 1521, "postgres": 5432, "mysql": 3306,
            "mssql": 1433, "snowflake": 443, "mongodb": 27017,
            "redis": 6379, "elasticsearch": 9200,
        }
        port = int(params["port"]) if params["port"] else default_ports.get(db_type, 0)
        config = ConnectionConfig(
            host=params["host"],
            port=port,
            database=params["database"],
            username=params["username"],
            password=params["password"],
            schema=params["schema"],
        )

        yield f"Connecting to {db_type} at {params['host']}:{port} ...\n"

        try:
            conn = cls(config)
            conn.connect()
            conn.test_connection()
        except Exception as exc:
            yield f"Connection failed: {exc}\n"
            return

        if role == "source":
            self._src_conn = conn
            self._session.source_config = config
            self._session.source_type = db_type
            self._session.source_schema = params["schema"]
        else:
            self._tgt_conn = conn
            self._session.target_config = config
            self._session.target_type = db_type
            self._session.target_schema = params["schema"]

        yield f"Connected to {db_type} as {role}.\n"

    def _handle_connect_source(self, msg: str) -> Iterator[str]:
        yield from self._do_connect(msg, "source")

    def _handle_connect_target(self, msg: str) -> Iterator[str]:
        yield from self._do_connect(msg, "target")

    # ── list tables ──────────────────────────────────────────────────────

    def _handle_list_tables(self, _msg: str) -> Iterator[str]:
        if not self._src_conn:
            yield "No source database connected. Use: connect to <db> at <host> ...\n"
            return
        try:
            tables = self._src_conn.list_tables(self._session.source_schema)
        except Exception as exc:
            yield f"Error listing tables: {exc}\n"
            return
        if not tables:
            yield "No tables found in the source schema.\n"
            return
        yield f"Tables in source ({self._session.source_type}):\n\n"
        for i, t in enumerate(tables, 1):
            yield f"  {i:>3}. {t}\n"
        yield f"\nTotal: {len(tables)} tables\n"

    # ── assess ───────────────────────────────────────────────────────────

    def _handle_assess(self, _msg: str) -> Iterator[str]:
        if not self._src_conn:
            yield "Connect to a source database first.\n"
            return
        yield "Running pre-migration assessment ...\n\n"
        try:
            schema = self._session.source_schema
            tables = self._src_conn.list_tables(schema)
            yield f"  Tables discovered: {len(tables)}\n"

            total_rows = 0
            large_tables: list = []
            for t in tables:
                try:
                    meta = self._src_conn.get_full_table_meta(schema, t)
                    rc = meta.row_count
                    total_rows += rc
                    if rc > 1_000_000:
                        large_tables.append((t, rc))
                except Exception:
                    pass

            yield f"  Total rows (approx): {total_rows:,}\n"
            if large_tables:
                yield "  Large tables (>1 M rows):\n"
                for name, rc in sorted(large_tables, key=lambda x: -x[1]):
                    yield f"    - {name}: {rc:,} rows\n"
            yield "\n  Assessment complete. Use 'plan' to generate a migration plan.\n"
        except Exception as exc:
            yield f"\nAssessment error: {exc}\n"

    # ── plan ─────────────────────────────────────────────────────────────

    def _handle_plan(self, _msg: str) -> Iterator[str]:
        if not self._src_conn:
            yield "Connect to a source database first.\n"
            return
        yield "Generating migration plan ...\n\n"
        try:
            s = self._session
            planner = SmartPlanner(
                source_connector=self._src_conn,
                source_db_type=s.source_type,
                target_db_type=s.target_type or "postgres",
                source_schema=s.source_schema,
                target_schema=s.target_schema or s.source_schema,
            )
            plan = planner.build_plan()
            yield f"  Source: {plan.source_db_type} ({plan.source_schema})\n"
            yield f"  Target: {plan.target_db_type}\n"
            yield f"  Tables: {len(plan.tables)}\n"
            yield f"  Total rows: {plan.total_rows:,}\n"
            yield f"  Risk level: {plan.risk_level}\n"
            yield f"  Estimated time: {plan.estimated_minutes:.1f} min\n"
            yield f"  Workers: {plan.total_workers}\n\n"

            yield "  Migration phases (dependency order):\n"
            for i, phase in enumerate(plan.phases, 1):
                yield f"    Phase {i}: {', '.join(phase)}\n"

            if plan.pre_checks:
                yield "\n  Pre-checks:\n"
                for c in plan.pre_checks:
                    yield f"    - {c}\n"
        except Exception as exc:
            yield f"\nPlanning error: {exc}\n"

    # ── advise ───────────────────────────────────────────────────────────

    def _handle_advise(self, _msg: str) -> Iterator[str]:
        if not self._src_conn:
            yield "Connect to a source database first.\n"
            return
        yield "Analyzing schema for recommendations ...\n\n"
        try:
            s = self._session
            advisor = SchemaAdvisor(
                source_db_type=s.source_type,
                target_db_type=s.target_type or "postgres",
            )
            schema = s.source_schema
            tables = self._src_conn.list_tables(schema)
            tables_meta = []
            for t in tables:
                try:
                    tables_meta.append(
                        self._src_conn.get_full_table_meta(schema, t)
                    )
                except Exception:
                    pass

            report = advisor.analyze(tables_meta)
            advisories = report.advisories if hasattr(report, "advisories") else []
            if not advisories:
                yield "  No advisories — schema looks good!\n"
                return
            for adv in advisories[:15]:
                yield (
                    f"  [{adv.level.value.upper()}] {adv.title}\n"
                    f"    Table: {adv.table_name}"
                )
                if adv.column_name:
                    yield f".{adv.column_name}"
                yield "\n"
                yield f"    Recommendation: {adv.recommendation}\n"
                if adv.example_sql:
                    yield f"    SQL: {adv.example_sql}\n"
                yield "\n"
            if len(advisories) > 15:
                yield f"  ... and {len(advisories) - 15} more advisories\n"
        except Exception as exc:
            yield f"\nAdvisor error: {exc}\n"

    # ── migrate ──────────────────────────────────────────────────────────

    def _handle_migrate(self, _msg: str) -> Iterator[str]:
        if not self._src_conn:
            yield "Connect to a source database first.\n"
            return
        if not self._tgt_conn:
            yield "Connect to a target database first.\n"
            return
        yield (
            "Migration via CLI chat is not yet supported.\n"
            "Use the GUI AutoPilot or the CLI command:\n\n"
            "  python main.py migrate "
            "--source-type oracle --source-host ... "
            "--target-type postgres --target-host ...\n"
        )

    # ── status ───────────────────────────────────────────────────────────

    def _handle_status(self, _msg: str) -> Iterator[str]:
        s = self._session
        yield "Current session:\n\n"
        if s.source_type:
            yield f"  Source: {s.source_type} @ {s.source_config.host}:{s.source_config.port}\n"
        else:
            yield "  Source: (not connected)\n"
        if s.target_type:
            yield f"  Target: {s.target_type} @ {s.target_config.host}:{s.target_config.port}\n"
        else:
            yield "  Target: (not connected)\n"

    # ── set level ─────────────────────────────────────────────────────────

    def _handle_set_level(self, msg: str) -> Iterator[str]:
        t = msg.lower()
        if "expert" in t:
            self._intelligence_level = IntelligenceLevel.EXPERT
        elif "smart" in t:
            self._intelligence_level = IntelligenceLevel.SMART
        else:
            self._intelligence_level = IntelligenceLevel.BASIC

        yield f"Intelligence level set to: {self._intelligence_level.name}\n\n"
        descriptions = {
            IntelligenceLevel.BASIC:  "Pattern-match + auto-fix. Fully offline, fastest.",
            IntelligenceLevel.SMART:  "Root cause analysis + prioritised fix chains. Offline.",
            IntelligenceLevel.EXPERT: "Internet search + user approval workflow. Requires connectivity.",
        }
        yield f"  {descriptions[self._intelligence_level]}\n"

    # ── diagnostics ──────────────────────────────────────────────────────

    def _handle_diagnostics(self, _msg: str) -> Iterator[str]:
        if not self._last_analysis:
            yield "No diagnostics available yet. Run 'assess' first.\n"
            return
        analysis = self._last_analysis
        yield f"Intelligence Level: {analysis.level_used.name}\n"
        yield f"Issues analysed: {len(analysis.issues)}\n"
        yield f"Analysis time: {analysis.analysis_time_ms:.1f}ms\n\n"

        if analysis.root_causes:
            yield "Root Causes:\n"
            for i, rc in enumerate(analysis.root_causes, 1):
                yield f"  {i}. [{rc.confidence:.0%}] {rc.root_cause}\n"
                yield f"     Category: {rc.category} | Issues: {rc.total_issues}\n"
        else:
            yield "  No root causes identified (need SMART+ level with 2+ issues).\n"

        if analysis.online_solutions:
            yield "\nOnline Solutions:\n"
            for sol in analysis.online_solutions[:5]:
                yield f"  - {sol.title}\n"
                yield f"    {sol.source_name}: {sol.source_url}\n"
                yield f"    Relevance: {sol.relevance_score:.0%}\n"

        if analysis.recommended_fix_order:
            yield "\nRecommended Fix Order:\n"
            for i, (issue, fix) in enumerate(analysis.recommended_fix_order[:10], 1):
                status = "OK" if fix.success else "FAIL"
                yield f"  {i}. [{status}] {issue.issue_type.name}: {fix.description}\n"

    # ── unknown ──────────────────────────────────────────────────────────

    def _handle_unknown(self, msg: str) -> Iterator[str]:
        yield (
            "I'm not sure how to handle that.\n"
            "Type 'help' to see available commands.\n"
        )
