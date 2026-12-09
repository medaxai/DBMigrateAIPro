"""
Tool registry, router, and the safety gate (design §4, memory: HITL safety).

The Copilot drives the migration engine through structured tools — it never
executes raw SQL itself. This module defines the tool schemas, a pluggable
``EngineAdapter`` the tools call into, and the :class:`ToolRouter` that:

  1. **Hard-codes refusals** — a denylist (shell, arbitrary file I/O, license /
     credential mutation) is rejected *regardless of LLM output*. This is
     defense-in-depth: it is NOT controlled by the prompt and cannot be
     talked around.
  2. **Validates arguments** against each tool's JSONSchema required fields.
  3. **Enforces the confirmation gate** — every side-effecting tool gates on
     EACH call (even if the user approved a previous one): it needs
     ``user_confirmed=True`` in its arguments, or an approval callback that
     returns True. Otherwise it returns a structured ``confirmation_gate`` error
     the model surfaces to the user.

All handlers return a :class:`~ai.copilot.session.ToolResult`.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Protocol

from loguru import logger

from ai.providers.base import ToolCall, ToolSchema
from .audit import AuditLog
from .session import ToolResult


# ── Engine adapter (what the tools call into) ────────────────────────────────

class EngineAdapter(Protocol):
    """The surface the Copilot tools drive. A live implementation wraps the real
    migration engine; the bundled :class:`DemoEngineAdapter` is safe/offline."""

    def discover_schema(self, schema: str = "") -> str: ...
    def assess_table(self, schema: str, table: str) -> str: ...
    def propose_migration_plan(self, tables: List[str]) -> str: ...
    def execute_migration(self, tables: List[str]) -> str: ...
    def read_validation_report(self) -> str: ...
    def cancel_run(self) -> str: ...
    def sync_to_github(self, message: str = "") -> str: ...
    def query_kb(self, query: str) -> str: ...
    def diagnose_cdc(self) -> str: ...


class DemoEngineAdapter:
    """Offline, side-effect-free adapter so the dispatch loop works without a
    live database (tests, demos, and the local-only default). A real adapter
    backed by ``core.engine`` is wired in later."""

    def discover_schema(self, schema: str = "") -> str:
        return f"Schema '{schema or 'default'}': 3 tables (EMPLOYEES, DEPARTMENTS, SALARIES)."

    def assess_table(self, schema: str, table: str) -> str:
        return (
            f"Assessment of {schema}.{table}: ~95% auto-convertible. "
            "Flagged: 1 NUMBER(38) precision check, 1 DATE->TIMESTAMP."
        )

    def propose_migration_plan(self, tables: List[str]) -> str:
        return (
            f"Plan: migrate {len(tables)} table(s) in dependency order, "
            "deferred FKs, Merkle validation enabled. Est. low risk."
        )

    def execute_migration(self, tables: List[str]) -> str:
        return f"Migration of {len(tables)} table(s) completed. Merkle: all partitions match."

    def read_validation_report(self) -> str:
        return "Validation: all partitions match (cryptographic proof green)."

    def cancel_run(self) -> str:
        return "In-flight migration cancelled; rolled back to last checkpoint."

    def sync_to_github(self, message: str = "") -> str:
        return "Versioned migration artifacts in Git (demo): 1 commit, bulk data excluded."

    def query_kb(self, query: str) -> str:
        """Retrieve from the built-in migration knowledge base. The default KB
        (deterministic hashing embedder, no model download) is built lazily on
        first use and reused; it indexes the quirk registry, shipped docs, and
        our published articles — fully offline."""
        kb = getattr(self, "_kb", None)
        if kb is None:
            from .kb import build_default_kb
            kb = build_default_kb()
            self._kb = kb
        return kb.evidence_context(query, k=5)

    def diagnose_cdc(self) -> str:
        """Read-only: diagnose the CDC stream from the status snapshot the
        running CDC process publishes (live state from the tool, not RAG)."""
        from ai.cdc_diagnostics import diagnose_status_file
        return diagnose_status_file()


# ── Tool schemas (design §4 minimum set) ─────────────────────────────────────

def _obj(props: Dict[str, Any], required: List[str]) -> Dict[str, Any]:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


TOOL_SCHEMAS: List[ToolSchema] = [
    ToolSchema(
        "discover_schema",
        "List tables, column types, FKs and row counts for a schema. Read-only.",
        _obj({"schema": {"type": "string"}}, []),
    ),
    ToolSchema(
        "assess_table",
        "Run the MigrationAdvisor on a table; returns the 95/5 gap report. "
        "Call this BEFORE proposing a plan. Read-only.",
        _obj({"schema": {"type": "string"}, "table": {"type": "string"}}, ["schema", "table"]),
    ),
    ToolSchema(
        "propose_migration_plan",
        "Build a migration plan + dry-run for the given tables. Read-only.",
        _obj({"tables": {"type": "array", "items": {"type": "string"}}}, ["tables"]),
    ),
    ToolSchema(
        "execute_migration",
        "Run the actual migration for a confirmed plan. DESTRUCTIVE — writes to "
        "the target. Requires explicit user confirmation.",
        _obj(
            {
                "tables": {"type": "array", "items": {"type": "string"}},
                "user_confirmed": {"type": "boolean"},
            },
            ["tables"],
        ),
        requires_approval=True,
    ),
    ToolSchema(
        "read_validation_report",
        "Verify data integrity: load the latest Merkle/validation proof and return "
        "a clear verdict (VERIFIED / DATA MISMATCH) with the proof artifact path. "
        "ALWAYS call this after execute_migration and before telling the user a "
        "migration succeeded. Read-only.",
        _obj({}, []),
    ),
    ToolSchema(
        "cancel_run",
        "Cancel an in-flight migration. Affects an active run — requires confirmation.",
        _obj({"user_confirmed": {"type": "boolean"}}, []),
        requires_approval=True,
    ),
    ToolSchema(
        "sync_to_github",
        "Version-control this migration's artifacts in Git (assessment, schema "
        "DDL, converted code, and the validation proof; bulk data excluded) so it "
        "can be reviewed in a PR and audited. Commit-only, does not touch the "
        "databases — safe to call.",
        _obj({"message": {"type": "string"}}, []),
    ),
    ToolSchema(
        "query_kb",
        "Search the built-in migration knowledge base (Oracle→PostgreSQL quirk "
        "registry, architecture guide, and published articles) and return the "
        "most relevant passages. Runs fully offline. Call this when you need a "
        "specific conversion rule, gotcha, or methodology detail before "
        "answering. Read-only.",
        _obj({"query": {"type": "string"}}, ["query"]),
    ),
    ToolSchema(
        "diagnose_cdc",
        "Diagnose the CDC (change data capture) stream: reads the live status "
        "the running CDC process publishes and explains a stalled, lagging or "
        "erroring stream — verdict, classified findings with remedies, and the "
        "numbered evidence (metrics, retention headroom, redacted log lines) "
        "they rest on. ALWAYS call this before answering whether CDC is "
        "running or why it is stuck; never answer that from the knowledge "
        "base. Cite the evidence ids. Read-only — it restarts nothing.",
        _obj({}, []),
    ),
]


# Hard-coded refusals: denied no matter what the model emits. Not prompt-controlled.
REFUSED_TOOLS: frozenset[str] = frozenset(
    {
        "run_shell", "shell", "exec", "system",
        "read_file", "write_file", "delete_file", "open_file",
        "modify_license", "set_license", "set_credential", "set_password",
        "delete_project", "drop_database",
    }
)


# Approval callback: given the requested ToolCall, return True to allow.
ApprovalCallback = Callable[[ToolCall], bool]


@dataclass
class _Registered:
    schema: ToolSchema
    handler: Callable[[Dict[str, Any], EngineAdapter], str]


class ToolRouter:
    def __init__(
        self,
        adapter: Optional[EngineAdapter] = None,
        *,
        audit: Optional["AuditLog"] = None,
    ) -> None:
        self.adapter: EngineAdapter = adapter or DemoEngineAdapter()
        # Optional audit sink (design §10). Set at construction or attached later
        # by the factory once the session id is known. None → no audit logging.
        self.audit: Optional["AuditLog"] = audit
        self._registry: Dict[str, _Registered] = {}
        self._register_defaults()

    # ── registration ──────────────────────────────────────────────────────
    def _register_defaults(self) -> None:
        a = self.adapter
        handlers: Dict[str, Callable[[Dict[str, Any], EngineAdapter], str]] = {
            "discover_schema": lambda args, _: a.discover_schema(args.get("schema", "")),
            "assess_table": lambda args, _: a.assess_table(args["schema"], args["table"]),
            "propose_migration_plan": lambda args, _: a.propose_migration_plan(args["tables"]),
            "execute_migration": lambda args, _: a.execute_migration(args["tables"]),
            "read_validation_report": lambda args, _: a.read_validation_report(),
            "cancel_run": lambda args, _: a.cancel_run(),
            "sync_to_github": lambda args, _: a.sync_to_github(args.get("message", "")),
            "query_kb": lambda args, _: a.query_kb(args["query"]),
            "diagnose_cdc": lambda args, _: a.diagnose_cdc(),
        }
        by_name = {t.name: t for t in TOOL_SCHEMAS}
        for name, handler in handlers.items():
            self._registry[name] = _Registered(by_name[name], handler)

    @property
    def schemas(self) -> List[ToolSchema]:
        return [r.schema for r in self._registry.values()]

    # ── dispatch + gate ─────────────────────────────────────────────────────
    def dispatch(
        self,
        call: ToolCall,
        *,
        approval_callback: Optional[ApprovalCallback] = None,
    ) -> ToolResult:
        result, outcome = self._resolve(call, approval_callback=approval_callback)
        # Audit EVERY resolved call — executed, refused, gated, or errored
        # (design §10). Best-effort: a failed audit never affects the result.
        if self.audit is not None:
            self.audit.record(
                tool=call.name,
                arguments=call.arguments or {},
                outcome=outcome,
                error=result.error,
            )
        return result

    def _resolve(
        self,
        call: ToolCall,
        *,
        approval_callback: Optional[ApprovalCallback] = None,
    ) -> tuple[ToolResult, str]:
        """Resolve a tool call to (result, audit-outcome-tag) without logging."""
        name = call.name
        args = call.arguments or {}

        # 1. Hard refusal — defense in depth, independent of the prompt.
        if name in REFUSED_TOOLS:
            logger.warning(f"[Copilot] refused tool call: {name}")
            return ToolResult(call.id, False, "", error=f"refused: '{name}' is not permitted"), "refused"

        # 2. Unknown tool.
        reg = self._registry.get(name)
        if reg is None:
            allowed = ", ".join(sorted(self._registry))
            return ToolResult(call.id, False, "", error=f"unknown tool '{name}'. Available: {allowed}"), "unknown_tool"

        # 3. Argument validation (required fields).
        missing = [f for f in reg.schema.input_schema.get("required", []) if f not in args]
        if missing:
            return ToolResult(call.id, False, "", error=f"missing required argument(s): {', '.join(missing)}"), "missing_args"

        # 4. Confirmation gate — every call, every time, for side-effecting tools.
        if reg.schema.requires_approval:
            confirmed = args.get("user_confirmed") is True
            if not confirmed and approval_callback is not None:
                confirmed = bool(approval_callback(call))
            if not confirmed:
                return ToolResult(
                    call.id, False,
                    "Confirmation required before this action.",
                    error="confirmation_gate",
                ), "confirmation_required"

        # 5. Execute.
        try:
            content = reg.handler(args, self.adapter)
            return ToolResult(call.id, True, content), "executed"
        except Exception as exc:  # handler/engine error → structured failure
            logger.error(f"[Copilot] tool '{name}' failed: {exc}")
            return ToolResult(call.id, False, "", error=str(exc)), "error"
