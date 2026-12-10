"""Approved execution — v2.0 spec Stage 4: "the policy gate, DBA approval,
preview -> execute -> postcondition, rollback".

The agent (Copilot, repair agent, conversion agent) may *propose* a change.
Only this gate can carry one out, and only like this::

    propose ─► plan:   allowlist · lint · impact · sandbox · preview  (read-only)
            ─► approve: a named human, bound to the exact plan hash
            ─► execute: re-preview (stale? refuse) · timeout · run the
                        deterministic tool · postconditions · commit or undo
            ─► rollback (post-commit, approved again) · audit at every step

Why it is built this way — the spec's invariant, "the model never produces
data-plane effects":

* **The model has no path to ``execute``.** A proposal is data. Nothing in
  the Copilot tool set calls :meth:`ExecutionGate.execute`; the CLI does, for a
  person. An approval cannot come from a tool argument the model could set
  (the weakness of the Copilot ``user_confirmed`` flag); it is a separate
  record naming a human, and agent-shaped identities are refused outright.
* **Approve exactly what runs.** The plan id is a hash of the action, target,
  payload, environment, requester *and* a fingerprint of the live state the
  preview saw. Editing the stored plan breaks the hash; the database drifting
  between approval and execution changes the fingerprint. Either way the gate
  refuses and asks for a new plan rather than running something nobody saw.
* **Actions are allowlisted adapters over existing deterministic tools.** A
  routine is deployed only after :func:`ai.repair_agent.validate_sql` lint and
  the :func:`ai.repair_agent.pg_sandbox` compile; sequences are moved only by
  :class:`core.sequence_reconcile.SequenceReconciler`; post-load indexes and
  constraints go in only as named ``CREATE INDEX`` / ``ADD CONSTRAINT``
  statements, all-or-nothing; ``NOT VALID`` keys are validated from a list of
  (table, name) pairs, with no SQL text in the payload at all; planner
  statistics are refreshed from a list of table names; materialized views
  are populated, in dependency order, from a list of view names; tables are
  loaded only by the tool's own loader, from a list of table names, into
  tables preview proved empty; CDC streams are started (from the load's SCN,
  then from their own checkpoint, after the CDC preflight passes) and stopped
  only as the CDC engine's own process; the cutover go / no-go writes one
  heartbeat row on the source and otherwise only reads (``ai/gate_data_actions.py``). No row of business
  data is read into, or written from, model output. Source credentials for
  such actions come from the operator (:class:`Endpoints`) and are never
  stored in a plan.
* **Undo is honest about transactions.** A transactional action runs with its
  postconditions inside one transaction and is committed only if they pass.
  ``setval`` is not transactional, so the sequence action captures the prior
  values and compensates explicitly — and says which kind of undo happened.
* **Idempotent.** A plan executes at most once: a second call returns the
  recorded result, and a lock file stops two operators racing.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol, Tuple

from loguru import logger

from ai.copilot.audit import AuditLog


# ── policy vocabulary ────────────────────────────────────────────────────────

class Environment(str, Enum):
    DEV = "dev"
    STAGING = "staging"
    PROD = "prod"


# Identities that are never accepted as an approver: an approval is a human
# decision by definition, and these are the names agents run under.
_AGENT_IDENTITY = re.compile(r"(?i)^\s*(agent|ai|copilot|model|llm|assistant|bot|claude)\b")


def is_agent_identity(name: str) -> bool:
    return bool(_AGENT_IDENTITY.match(name or ""))


@dataclass
class Policy:
    """Who must approve what. Defaults follow the spec: production mutations
    need a DBA who is not the requester; staging needs a named human; dev
    runs on the requester's own say-so (still planned, linted, sandboxed,
    previewed and audited)."""

    approval_required: Tuple[Environment, ...] = (Environment.STAGING, Environment.PROD)
    staging_roles: Tuple[str, ...] = ("dba", "engineer")
    prod_roles: Tuple[str, ...] = ("dba",)
    approval_ttl: timedelta = timedelta(hours=24)
    statement_timeout_ms: int = 60_000

    def needs_approval(self, env: Environment) -> bool:
        return env in self.approval_required

    def approver_problem(self, env: Environment, approver: str, role: str,
                         requested_by: str) -> Optional[str]:
        """Why this person may not approve this plan, or None."""
        if not (approver or "").strip():
            return "an approval must name the approver"
        if is_agent_identity(approver):
            return f"'{approver}' is an agent identity; only a person can approve"
        role = (role or "").lower()
        if env is Environment.PROD:
            if role not in self.prod_roles:
                return f"production changes need role {'/'.join(self.prod_roles)}, not '{role}'"
            if approver.strip().lower() == (requested_by or "").strip().lower():
                return "production changes need a second person: the requester cannot approve"
        elif env is Environment.STAGING and role not in self.staging_roles:
            return f"staging changes need role {'/'.join(self.staging_roles)}, not '{role}'"
        return None


# ── records ─────────────────────────────────────────────────────────────────

@dataclass
class ChangeProposal:
    """What an agent (or person) asks for. Pure data; it does nothing."""

    action: str
    target: Dict[str, Any]
    payload: Dict[str, Any]
    environment: str
    requested_by: str
    rationale: str = ""
    evidence_ids: List[str] = field(default_factory=list)
    model_id: str = ""          # audit: which model drafted it, if any
    prompt_version: str = ""

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "ChangeProposal":
        known = {f for f in cls.__dataclass_fields__}
        return cls(**{k: v for k, v in d.items() if k in known})


@dataclass
class Check:
    name: str
    ok: bool
    detail: str = ""


@dataclass
class Approval:
    approver: str
    role: str
    decision: str               # approve | reject
    at: str
    note: str = ""


@dataclass
class Plan:
    plan_id: str
    content_hash: str
    proposal: Dict[str, Any]
    status: str                 # denied | awaiting_approval | ready | rejected |
                                # executed | failed | rolled_back
    created_at: str
    lint: List[str] = field(default_factory=list)
    impact: Dict[str, Any] = field(default_factory=dict)
    sandbox: str = ""           # "passed" | "not applicable" | error text
    preview: Dict[str, Any] = field(default_factory=dict)
    denied_reason: str = ""
    approvals: List[Dict[str, Any]] = field(default_factory=list)
    executions: List[Dict[str, Any]] = field(default_factory=list)

    @property
    def env(self) -> Environment:
        return Environment(self.proposal["environment"])

    def render(self) -> str:
        p = self.proposal
        lines = [f"Plan {self.plan_id}  [{self.status}]",
                 f"  action      {p['action']}  ({p['environment']})",
                 f"  target      {json.dumps(p['target'], sort_keys=True)}",
                 f"  requested   {p['requested_by']}"]
        if p.get("rationale"):
            lines.append(f"  rationale   {p['rationale']}")
        if p.get("evidence_ids"):
            lines.append(f"  evidence    {', '.join(p['evidence_ids'])}")
        if self.denied_reason:
            lines.append(f"  DENIED      {self.denied_reason}")
        for w in self.lint:
            lines.append(f"  lint        {w}")
        if self.sandbox:
            lines.append(f"  sandbox     {self.sandbox}")
        for k, v in self.impact.items():
            lines.append(f"  impact      {k}: {v}")
        summary = self.preview.get("summary")
        if summary:
            lines.append("  preview")
            lines.extend("    " + s for s in summary)
        for a in self.approvals:
            lines.append(f"  {a['decision']:<11} {a['approver']} ({a['role']}) at {a['at']}")
        for e in self.executions:
            lines.append(f"  {e['kind']:<11} {e['status']} at {e['at']}"
                         + (f" — rollback: {e['rollback']}" if e.get("rollback") else ""))
        return "\n".join(lines)


@dataclass
class GateResult:
    plan_id: str
    status: str
    detail: str = ""
    checks: List[Check] = field(default_factory=list)
    rollback: str = ""

    @property
    def ok(self) -> bool:
        return self.status in ("executed", "already_executed", "rolled_back",
                               "already_rolled_back")


@dataclass
class Endpoints:
    """Connection settings an operator supplies at plan / execute / rollback
    time, for actions that reach beyond the target connection (a load reads
    the Oracle source). Never stored in a plan, a proposal or the audit log:
    a proposal is something a model may draft, and a model never sees a
    password. Only :meth:`identity` (host, port, database, user) enters the
    preview fingerprint, so a plan approved against one source cannot run
    against another."""

    source: Optional[Dict[str, Any]] = None      # host, port, database, username, password
    target: Optional[Dict[str, Any]] = None

    @staticmethod
    def identity(cfg: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        cfg = cfg or {}
        return {k: cfg.get(k) for k in ("host", "port", "database", "username")}


# ── action adapters ─────────────────────────────────────────────────────────

class ActionAdapter(Protocol):
    """One allowlisted action over an existing deterministic tool.

    Every method except ``execute`` and ``rollback`` is read-only.
    ``preview`` returns ``{"fingerprint": str, "summary": [str], "snapshot":
    {...}}``: the fingerprint describes the live state the plan was made
    against; the snapshot is what ``rollback`` needs to restore it."""

    name: str
    transactional: bool

    def lint(self, p: ChangeProposal) -> List[str]: ...
    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]: ...
    def sandbox(self, p: ChangeProposal, conn) -> Optional[str]: ...
    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]: ...
    def execute(self, p: ChangeProposal, conn) -> str: ...
    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]: ...
    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str: ...


def _fingerprint(obj: Any) -> str:
    return hashlib.sha256(json.dumps(obj, sort_keys=True, default=str).encode()).hexdigest()


_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")


def _split_routine(name: str, default_schema: str) -> Tuple[str, str]:
    parts = (name or "").replace('"', "").split(".")
    return ((parts[-2] if len(parts) > 1 else default_schema).lower(), parts[-1].lower())


_DEFS_SQL = """
SELECT p.oid::regprocedure::text, pg_get_functiondef(p.oid)
  FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = %s AND p.proname = %s
 ORDER BY 1
"""

_DEPENDENTS_SQL = """
SELECT count(*)
  FROM pg_depend d
  JOIN pg_proc p      ON d.refobjid = p.oid AND d.refclassid = 'pg_proc'::regclass
  JOIN pg_namespace n ON n.oid = p.pronamespace
 WHERE n.nspname = %s AND p.proname = %s AND d.deptype = 'n'
"""


class DeployRoutineAction:
    """Deploy one sandbox-proven ``CREATE OR REPLACE FUNCTION/PROCEDURE``.

    This is where Stage 2 hands off: the repair and conversion agents return
    SQL that compiled in a rolled-back sandbox; this action is how it
    reaches a real target. payload: ``{"routine": "schema.name", "sql": ...}``,
    target: ``{"schema": ...}``."""

    name = "deploy_routine"
    transactional = True

    def __init__(self, sandbox_factory: Optional[Callable[[Any, str], Callable[[str], Optional[str]]]] = None):
        self._sandbox_factory = sandbox_factory

    def _names(self, p: ChangeProposal) -> Tuple[str, str]:
        return _split_routine(p.payload.get("routine", ""), p.target.get("schema", "public"))

    def lint(self, p: ChangeProposal) -> List[str]:
        from ai.repair_agent import validate_sql
        problems = []
        schema, name = self._names(p)
        if not _IDENT.match(schema) or not _IDENT.match(name):
            problems.append(f"'{schema}.{name}' is not a plain identifier")
        why = validate_sql(p.payload.get("sql", ""), name)
        if why:
            problems.append(why)
        head = re.match(r"(?is)\s*CREATE\s+OR\s+REPLACE\s+(?:FUNCTION|PROCEDURE)\s+([\w.\"]+)",
                        p.payload.get("sql", ""))
        if head and "." in head.group(1):
            in_sql = head.group(1).replace('"', "").split(".")[-2].lower()
            if in_sql != schema:
                problems.append(f"creates it in schema {in_sql}, not {schema}")
        return problems

    def _defs(self, p: ChangeProposal, conn) -> List[Tuple[str, str]]:
        cur = conn.cursor()
        cur.execute(_DEFS_SQL, self._names(p))
        return [(str(a), str(b)) for a, b in cur.fetchall()]

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        defs = self._defs(p, conn)
        cur = conn.cursor()
        cur.execute(_DEPENDENTS_SQL, self._names(p))
        row = cur.fetchone()
        out: Dict[str, Any] = {
            "existing_overloads": len(defs),
            "catalog_dependents": int(row[0]) if row else 0,
            "note": "callers inside other PL/pgSQL bodies are not tracked by pg_depend",
        }
        if len(defs) > 1:
            out["warning"] = "several overloads exist; only the matching signature is replaced"
        return out

    def sandbox(self, p: ChangeProposal, conn) -> Optional[str]:
        if self._sandbox_factory is not None:
            check = self._sandbox_factory(conn, p.target.get("schema", "public"))
        else:
            from ai.repair_agent import pg_sandbox
            check = pg_sandbox(conn.cursor(), self._names(p)[0])
        try:
            return check(p.payload["sql"])
        finally:
            try:
                conn.rollback()     # the sandbox leaves nothing behind, even its savepoint
            except Exception:
                pass

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        defs = self._defs(p, conn)
        schema, name = self._names(p)
        verb = "replace" if defs else "create"
        summary = [f"{verb} {schema}.{name}"] + [f"currently: {sig}" for sig, _ in defs]
        return {"fingerprint": _fingerprint(defs), "summary": summary,
                "snapshot": {"defs": defs}}

    def execute(self, p: ChangeProposal, conn) -> str:
        cur = conn.cursor()
        cur.execute(f"SET LOCAL search_path TO {self._names(p)[0]}")
        cur.execute(p.payload["sql"])
        return "routine statement executed"

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        before = preview["snapshot"]["defs"]
        after = self._defs(p, conn)
        checks = [Check("routine exists", bool(after), f"{len(after)} definition(s)")]
        grew = len(after) > max(len(before), 1)
        checks.append(Check(
            "no unintended overload", not grew,
            "signature changed: a new overload was created next to the old one"
            if grew else "signature set as expected"))
        changed = before != after
        checks.append(Check("definition changed", changed or not before,
                            "" if changed else "the deployed body is identical to the old one"))
        return checks

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        before = [tuple(x) for x in preview["snapshot"]["defs"]]
        before_sigs = {sig for sig, _ in before}
        cur = conn.cursor()
        dropped = 0
        for sig, _ in self._defs(p, conn):
            if sig not in before_sigs:
                kind = "PROCEDURE" if re.search(r"(?i)CREATE\s+OR\s+REPLACE\s+PROCEDURE",
                                                p.payload.get("sql", "")) else "FUNCTION"
                cur.execute(f"DROP {kind} {sig}")
                dropped += 1
        for _sig, definition in before:
            cur.execute(definition)
        return f"restored {len(before)} previous definition(s), dropped {dropped} new"


class ReconcileSequencesAction:
    """Move a schema's sequences clear of loaded data via the existing
    :class:`~core.sequence_reconcile.SequenceReconciler`. target:
    ``{"schema": ...}``; no payload — there is nothing for a model to write.

    ``setval`` ignores ROLLBACK, so this action is not transactional: the
    preview snapshots each sequence it will move and rollback restores them."""

    name = "reconcile_sequences"
    transactional = False
    sandboxed = False

    def __init__(self, reconciler_factory=None):
        if reconciler_factory is None:
            from core.sequence_reconcile import SequenceReconciler
            reconciler_factory = SequenceReconciler
        self._factory = reconciler_factory

    def lint(self, p: ChangeProposal) -> List[str]:
        schema = p.target.get("schema", "")
        return [] if _IDENT.match(schema or "") else [f"'{schema}' is not a plain schema name"]

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        return {"note": "moves sequence positions only; no table rows are read into the plan "
                        "beyond each owning column's max()"}

    def sandbox(self, p: ChangeProposal, conn) -> Optional[str]:
        return None             # no generated code; the dry run below is the rehearsal

    def _dry(self, p: ChangeProposal, conn):
        return self._factory(conn, p.target["schema"], dry_run=True).run()

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        report = self._dry(p, conn)
        state = [(r.sequence, getattr(r.status, "value", r.status), r.max_value, r.next_value)
                 for r in sorted(report.results, key=lambda r: r.sequence)]
        snapshot = []
        cur = conn.cursor()
        for r in report.results:
            if getattr(r.status, "value", r.status) in ("reconciled", "reset_empty"):
                cur.execute(f"SELECT last_value, is_called FROM {r.sequence}")
                last, called = cur.fetchone()
                snapshot.append([r.sequence, int(last), bool(called)])
        try:
            conn.rollback()     # end the read-only transaction the dry run opened
        except Exception:
            pass
        summary = [f"{seq}: {status}" + (f" -> next {nxt}" if nxt is not None else "")
                   for seq, status, _mx, nxt in state]
        return {"fingerprint": _fingerprint(state), "summary": summary,
                "snapshot": {"sequences": snapshot}}

    def execute(self, p: ChangeProposal, conn) -> str:
        report = self._factory(conn, p.target["schema"], dry_run=False).run()
        if report.failed:
            raise RuntimeError(f"{len(report.failed)} sequence(s) failed: "
                               + "; ".join(f"{r.sequence}: {r.error}" for r in report.failed))
        return f"{len(report.results)} sequence(s) processed"

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        report = self._dry(p, conn)
        behind = [r.sequence for r in report.results
                  if getattr(r.status, "value", r.status) in ("reconciled", "failed")]
        return [Check("every owned sequence clear of its data", not behind,
                      ", ".join(behind) or "verified by re-reading")]

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        cur = conn.cursor()
        seqs = preview["snapshot"]["sequences"]
        for seq, last, called in seqs:
            cur.execute("SELECT setval(%s, %s, %s)", (seq, last, called))
        return f"restored {len(seqs)} sequence position(s)"


_INDEX_RE = re.compile(
    r"(?is)^CREATE\s+(UNIQUE\s+)?INDEX\s+(\S+)\s+ON\s+(?:ONLY\s+)?([^\s(]+)\s*(?:USING\s+\w+\s*)?\(")
_CONSTRAINT_RE = re.compile(
    r"(?is)^ALTER\s+TABLE\s+(?:ONLY\s+)?(\S+)\s+ADD\s+CONSTRAINT\s+(\S+)\s+"
    r"(PRIMARY\s+KEY|UNIQUE|FOREIGN\s+KEY|CHECK)\b")
_REFERENCES_RE = re.compile(r"(?is)\bREFERENCES\s+([^\s(]+)")
_LITERAL_RE = re.compile(r"'(?:[^']|'')*'")

# Catalog only: names of tables, indexes and constraints — never a row.
_AC_RELS_SQL = """
SELECT c.relname, c.relkind
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relname = ANY(%s)
"""

_AC_STATE_SQL = """
SELECT t.relname, 'index', i.relname, x.indisvalid
  FROM pg_index x
  JOIN pg_class i ON i.oid = x.indexrelid
  JOIN pg_class t ON t.oid = x.indrelid
  JOIN pg_namespace n ON n.oid = t.relnamespace
 WHERE n.nspname = %s AND t.relname = ANY(%s)
UNION ALL
SELECT t.relname, 'constraint', con.conname, con.convalidated
  FROM pg_constraint con
  JOIN pg_class t ON t.oid = con.conrelid
  JOIN pg_namespace n ON n.oid = t.relnamespace
 WHERE n.nspname = %s AND t.relname = ANY(%s)
"""

_AC_SIZE_SQL = """
SELECT c.relname, c.reltuples::bigint, pg_total_relation_size(c.oid)
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relname = ANY(%s) AND c.relkind IN ('r', 'p')
"""

# What each statement locks while it runs (PostgreSQL 18 docs, "Explicit
# Locking"). Shown in the impact so the approver knows what will block.
_AC_LOCKS = {
    "index": "SHARE on the table (blocks writes, not reads)",
    "primary key": "ACCESS EXCLUSIVE on the table (blocks reads and writes)",
    "unique": "ACCESS EXCLUSIVE on the table (blocks reads and writes)",
    "check": "ACCESS EXCLUSIVE on the table (blocks reads and writes)",
    "foreign key": "SHARE ROW EXCLUSIVE on the table and the referenced table (blocks writes)",
}


@dataclass
class _DDLItem:
    kind: str                   # index | primary key | unique | foreign key | check
    name: str
    table: str
    sql: str
    references: str = ""
    not_valid: bool = False


class ApplyConstraintsAction:
    """Create indexes and constraints after a bulk load — the step where a
    migration finds out whether the loaded data actually satisfies its keys.

    payload: ``{"statements": ["CREATE INDEX ...", "ALTER TABLE ... ADD
    CONSTRAINT ...", ...]}``, target: ``{"schema": ...}``. Only those two
    statement shapes are accepted, each naming its object, in the target
    schema, one statement per entry.

    All statements run in one transaction. A key violation, a timeout or a
    failed postcondition rolls back every one of them — the target is never
    left with half its constraints. ``CONCURRENTLY`` is refused because it
    cannot run inside a transaction, which is what makes that guarantee hold.

    There is no sandbox: the statements are not generated code to compile,
    and the only real test of a constraint is the real data. Validation
    happens at execute time, inside the transaction."""

    name = "apply_constraints"
    transactional = True
    sandboxed = False
    sandbox_note = "not applicable (validated against the real data inside the transaction)"
    max_statements = 500

    def __init__(self, statement_timeout_ms: int = 3_600_000):
        # Index builds and FK validation on loaded tables legitimately run
        # far longer than the gate's 60-second default.
        self.statement_timeout_ms = statement_timeout_ms

    # parsing ----------------------------------------------------------------
    @staticmethod
    def _qualify(ident: str, schema: str) -> Tuple[Optional[str], str]:
        parts = ident.split(".")
        if len(parts) > 2:
            return None, ident
        return (parts[0].lower() if len(parts) == 2 else schema), parts[-1].lower()

    def _parse(self, p: ChangeProposal) -> Tuple[List[_DDLItem], List[str]]:
        schema = (p.target.get("schema") or "").lower()
        problems: List[str] = []
        items: List[_DDLItem] = []
        if not _IDENT.match(schema):
            return [], [f"'{schema}' is not a plain schema name"]
        stmts = p.payload.get("statements")
        if not isinstance(stmts, list) or not stmts:
            return [], ["payload.statements must be a non-empty list"]
        if len(stmts) > self.max_statements:
            return [], [f"{len(stmts)} statements; split into plans of at most {self.max_statements}"]
        for n, raw in enumerate(stmts, 1):
            where = f"statement {n}"
            if not isinstance(raw, str):
                problems.append(f"{where} is not a string")
                continue
            sql = raw.strip().rstrip(";").strip()
            bare = _LITERAL_RE.sub("''", sql)
            if any(tok in bare for tok in (";", "$", "--", "/*", '"')):
                problems.append(f"{where}: one plain statement only — no ';', dollar quotes, "
                                "comments or quoted identifiers")
                continue
            if re.match(r"(?is)^CREATE\s+(UNIQUE\s+)?INDEX\s+CONCURRENTLY\b", sql):
                problems.append(f"{where}: CONCURRENTLY cannot run inside the transaction "
                                "that makes this all-or-nothing")
                continue
            if re.search(r"(?i)\bIF\s+NOT\s+EXISTS\b", bare):
                problems.append(f"{where}: IF NOT EXISTS would hide an existing, different object")
                continue
            if m := _INDEX_RE.match(sql):
                kind, name, table_ident, refs = "index", m.group(2).lower(), m.group(3), ""
            elif m := _CONSTRAINT_RE.match(sql):
                kind = re.sub(r"\s+", " ", m.group(3).lower())
                name, table_ident = m.group(2).lower(), m.group(1)
                if re.search(r"(?i)\bUSING\s+INDEX\b", bare):
                    problems.append(f"{where}: USING INDEX renames an existing index; "
                                    "create the constraint directly")
                    continue
                r = _REFERENCES_RE.search(bare)
                refs = r.group(1) if r else ""
                if kind == "foreign key" and not refs:
                    problems.append(f"{where}: foreign key without REFERENCES")
                    continue
            else:
                problems.append(f"{where}: only CREATE [UNIQUE] INDEX and "
                                "ALTER TABLE ... ADD CONSTRAINT are allowed")
                continue
            t_schema, table = self._qualify(table_ident, schema)
            if t_schema != schema:
                problems.append(f"{where}: table {table_ident} is not in schema {schema}")
                continue
            if not (_IDENT.match(name) and _IDENT.match(table)):
                problems.append(f"{where}: '{name}' on '{table}' is not a plain identifier")
                continue
            ref_full = ""
            if refs:
                r_schema, r_table = self._qualify(refs, schema)
                if r_schema is None or not (_IDENT.match(r_schema) and _IDENT.match(r_table)):
                    problems.append(f"{where}: referenced table {refs} is not a plain identifier")
                    continue
                ref_full = f"{r_schema}.{r_table}"
            not_valid = bool(re.search(r"(?i)\bNOT\s+VALID\s*$", bare))
            if not_valid and kind not in ("foreign key", "check"):
                problems.append(f"{where}: NOT VALID applies only to foreign key and check")
                continue
            items.append(_DDLItem(kind, name, table, sql, ref_full, not_valid))
        names = [i.name for i in items]
        dupes = sorted({x for x in names if names.count(x) > 1})
        if dupes:
            problems.append(f"object name(s) used twice: {', '.join(dupes)}")
        return items, problems

    def _items(self, p: ChangeProposal) -> List[_DDLItem]:
        items, problems = self._parse(p)
        if problems:
            raise ValueError("; ".join(problems))
        return items

    @staticmethod
    def _schema(p: ChangeProposal) -> str:
        return p.target["schema"].lower()

    # adapter ----------------------------------------------------------------
    def lint(self, p: ChangeProposal) -> List[str]:
        return self._parse(p)[1]

    def _state(self, p: ChangeProposal, conn, tables: List[str]) -> List[List[Any]]:
        schema = self._schema(p)
        cur = conn.cursor()
        cur.execute(_AC_STATE_SQL, (schema, tables, schema, tables))
        return sorted([str(t), str(k), str(n), bool(v)] for t, k, n, v in cur.fetchall())

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        items = self._items(p)
        tables = sorted({i.table for i in items})
        cur = conn.cursor()
        cur.execute(_AC_SIZE_SQL, (self._schema(p), tables))
        sizes = {str(t): (int(rows), int(size)) for t, rows, size in cur.fetchall()}
        out: Dict[str, Any] = {
            "statements": len(items),
            "tables": ", ".join(f"{t} (~{sizes[t][0]:,} rows, {sizes[t][1] // (1 << 20):,} MB)"
                                if t in sizes else t for t in tables),
            "locks": "; ".join(sorted({f"{i.kind}: {_AC_LOCKS[i.kind]}" for i in items})),
            "timeout": f"{self.statement_timeout_ms // 60_000} min per statement",
            "on failure": "the whole transaction rolls back; no constraint is left half-applied",
        }
        fks = sorted({i.references for i in items if i.references})
        if fks:
            out["foreign keys reference"] = ", ".join(fks)
        return out

    def sandbox(self, p: ChangeProposal, conn) -> Optional[str]:
        return None

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        items = self._items(p)
        schema = self._schema(p)
        tables = sorted({i.table for i in items})
        names = [i.name for i in items]
        cur = conn.cursor()
        cur.execute(_AC_RELS_SQL, (schema, tables + names))
        rels = {str(n): str(k) for n, k in cur.fetchall()}
        missing = [t for t in tables if rels.get(t) not in ("r", "p")]
        if missing:
            raise ValueError(f"table(s) not found in {schema}: {', '.join(missing)}")
        state = self._state(p, conn, tables)
        taken = sorted({n for n in names if n in rels} |
                       {n for _t, _k, n, _v in state if n in names})
        if taken:
            raise ValueError(f"name(s) already in use in {schema}: {', '.join(taken)}")
        summary = [f"add {i.kind} {i.name} on {schema}.{i.table}"
                   + (f" -> {i.references}" if i.references else "")
                   + (" (NOT VALID)" if i.not_valid else "") for i in items]
        return {"fingerprint": _fingerprint(state), "summary": summary,
                "snapshot": {"state": state, "tables": tables}}

    def execute(self, p: ChangeProposal, conn) -> str:
        cur = conn.cursor()
        items = self._items(p)
        # Lint resolved unqualified names against the target schema; make the
        # server resolve them the same way (found by the live test).
        cur.execute(f"SET LOCAL search_path TO {self._schema(p)}")
        for i in items:
            cur.execute(i.sql)
        return f"{len(items)} statement(s) executed"

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        items = self._items(p)
        tables = preview["snapshot"]["tables"]
        after = self._state(p, conn, tables)
        found = {(t, n): (k, v) for t, k, n, v in after}
        checks: List[Check] = []
        for i in items:
            got = found.get((i.table, i.name))
            if got is None:
                checks.append(Check(f"{i.name} exists", False, f"not found on {i.table}"))
                continue
            _k, valid = got
            want = not i.not_valid
            checks.append(Check(
                f"{i.name} {'valid' if want else 'present (NOT VALID)'}", valid or not want,
                "validated against the loaded data" if valid
                else ("created NOT VALID as asked" if not want else "exists but is not valid")))
        before = {tuple(x) for x in preview["snapshot"]["state"]}
        new = {(i.table, i.name) for i in items}
        stray = sorted(f"{t}.{n}" for t, _k, n, _v in after
                       if (t, n) not in new and not any(b[0] == t and b[2] == n for b in before))
        gone = sorted(f"{b[0]}.{b[2]}" for b in before if (b[0], b[2]) not in found)
        checks.append(Check("nothing else changed", not stray and not gone,
                            "; ".join(filter(None, [
                                f"unexpected: {', '.join(stray)}" if stray else "",
                                f"disappeared: {', '.join(gone)}" if gone else ""]))
                            or "only the planned objects were added"))
        return checks

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        schema = self._schema(p)
        cur = conn.cursor()
        items = self._items(p)
        for i in reversed(items):
            if i.kind == "index":
                cur.execute(f"DROP INDEX IF EXISTS {schema}.{i.name}")
            else:
                cur.execute(f"ALTER TABLE {schema}.{i.table} DROP CONSTRAINT IF EXISTS {i.name}")
        return f"dropped {len(items)} object(s) this plan created"


_VC_STATE_SQL = """
SELECT t.relname, con.conname, con.contype::text, con.convalidated,
       pg_get_constraintdef(con.oid), coalesce(rn.nspname || '.' || r.relname, '')
  FROM pg_constraint con
  JOIN pg_class t      ON t.oid = con.conrelid
  JOIN pg_namespace n  ON n.oid = t.relnamespace
  LEFT JOIN pg_class r      ON r.oid = con.confrelid
  LEFT JOIN pg_namespace rn ON rn.oid = r.relnamespace
 WHERE n.nspname = %s AND t.relname = ANY(%s)
"""


class ValidateConstraintsAction:
    """Validate foreign keys and checks that were added ``NOT VALID``.

    This is the second half of the big-table pattern ``apply_constraints``
    allows: add the key ``NOT VALID`` (instant, ACCESS EXCLUSIVE only for a
    moment), then validate it here, which scans the data under a SHARE UPDATE
    EXCLUSIVE lock that does not block reads or writes (PostgreSQL 18 docs,
    ALTER TABLE, "VALIDATE CONSTRAINT").

    payload: ``{"constraints": [{"table": ..., "name": ...}, ...]}``, target:
    ``{"schema": ...}``. There is no SQL in the payload at all: the adapter
    writes the one statement shape itself from two identifiers, so nothing a
    model drafts is ever executed as text.

    All validations run in one transaction: one violation rolls them all back,
    and the plan reports which constraint the data broke. A committed
    validation is undone by dropping the constraint and re-adding it from the
    definition captured at preview time, which carries ``NOT VALID``."""

    name = "validate_constraints"
    transactional = True
    sandboxed = False
    sandbox_note = "not applicable (validated against the real data inside the transaction)"
    max_constraints = 500

    def __init__(self, statement_timeout_ms: int = 3_600_000):
        self.statement_timeout_ms = statement_timeout_ms

    @staticmethod
    def _schema(p: ChangeProposal) -> str:
        return (p.target.get("schema") or "").lower()

    def _parse(self, p: ChangeProposal) -> Tuple[List[Tuple[str, str]], List[str]]:
        schema = self._schema(p)
        if not _IDENT.match(schema):
            return [], [f"'{schema}' is not a plain schema name"]
        raw = p.payload.get("constraints")
        if not isinstance(raw, list) or not raw:
            return [], ["payload.constraints must be a non-empty list of {table, name}"]
        if len(raw) > self.max_constraints:
            return [], [f"{len(raw)} constraints; split into plans of at most {self.max_constraints}"]
        items: List[Tuple[str, str]] = []
        problems: List[str] = []
        for n, c in enumerate(raw, 1):
            if not isinstance(c, dict) or set(c) - {"table", "name"}:
                problems.append(f"entry {n} must be exactly {{table, name}}")
                continue
            table, name = str(c.get("table", "")).lower(), str(c.get("name", "")).lower()
            if not (_IDENT.match(table) and _IDENT.match(name)):
                problems.append(f"entry {n}: '{name}' on '{table}' is not a plain identifier")
                continue
            items.append((table, name))
        dupes = sorted({f"{t}.{n}" for t, n in items if items.count((t, n)) > 1})
        if dupes:
            problems.append(f"listed twice: {', '.join(dupes)}")
        return items, problems

    def _items(self, p: ChangeProposal) -> List[Tuple[str, str]]:
        items, problems = self._parse(p)
        if problems:
            raise ValueError("; ".join(problems))
        return items

    def _state(self, p: ChangeProposal, conn, tables: List[str]) -> List[List[Any]]:
        cur = conn.cursor()
        cur.execute(_VC_STATE_SQL, (self._schema(p), tables))
        return sorted([str(t), str(n), str(k), bool(v), str(d), str(r)]
                      for t, n, k, v, d, r in cur.fetchall())

    def lint(self, p: ChangeProposal) -> List[str]:
        return self._parse(p)[1]

    def sandbox(self, p: ChangeProposal, conn) -> Optional[str]:
        return None

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        items = self._items(p)
        tables = sorted({t for t, _ in items})
        cur = conn.cursor()
        cur.execute(_AC_SIZE_SQL, (self._schema(p), tables))
        sizes = {str(t): (int(rows), int(size)) for t, rows, size in cur.fetchall()}
        return {
            "constraints": len(items),
            "tables": ", ".join(f"{t} (~{sizes[t][0]:,} rows, {sizes[t][1] // (1 << 20):,} MB)"
                                if t in sizes else t for t in tables),
            "locks": "SHARE UPDATE EXCLUSIVE on each table (reads and writes continue); "
                     "foreign keys also take ROW SHARE on the referenced table",
            "timeout": f"{self.statement_timeout_ms // 60_000} min per statement",
            "on failure": "the whole transaction rolls back; every constraint stays NOT VALID",
        }

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        items = self._items(p)
        schema = self._schema(p)
        tables = sorted({t for t, _ in items})
        state = self._state(p, conn, tables)
        found = {(t, n): (k, v, d, r) for t, n, k, v, d, r in state}
        problems = []
        for t, n in items:
            got = found.get((t, n))
            if got is None:
                problems.append(f"{schema}.{t} has no constraint {n}")
            elif got[0] not in ("f", "c"):
                problems.append(f"{n} is not a foreign key or check; only those can be NOT VALID")
            elif got[1]:
                problems.append(f"{n} is already valid; nothing to do")
        if problems:
            raise ValueError("; ".join(problems))
        kinds = {"f": "foreign key", "c": "check"}
        summary = [f"validate {kinds[found[(t, n)][0]]} {n} on {schema}.{t}"
                   + (f" -> {found[(t, n)][3]}" if found[(t, n)][3] else "") for t, n in items]
        return {"fingerprint": _fingerprint(state), "summary": summary,
                "snapshot": {"state": state, "tables": tables}}

    def execute(self, p: ChangeProposal, conn) -> str:
        schema = self._schema(p)
        cur = conn.cursor()
        items = self._items(p)
        for t, n in items:
            cur.execute(f"ALTER TABLE {schema}.{t} VALIDATE CONSTRAINT {n}")
        return f"{len(items)} constraint(s) validated"

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        items = self._items(p)
        after = self._state(p, conn, preview["snapshot"]["tables"])
        now = {(t, n): v for t, n, _k, v, _d, _r in after}
        checks = [Check(f"{n} valid", bool(now.get((t, n))),
                        "validated against the loaded data" if now.get((t, n))
                        else ("disappeared" if (t, n) not in now else "still NOT VALID"))
                  for t, n in items]
        planned = set(items)
        # Validation flips convalidated and drops " NOT VALID" from the
        # definition; anything else differing on these tables is not ours.
        def _norm(rows, flip):
            return sorted((t, n, k, True if (t, n) in flip else v,
                           re.sub(r"\s+NOT VALID$", "", d) if (t, n) in flip else d, r)
                          for t, n, k, v, d, r in rows)
        same = _norm(preview["snapshot"]["state"], planned) == _norm(after, planned)
        checks.append(Check("nothing else changed", same,
                            "only the planned constraints changed" if same
                            else "other constraints on these tables changed during execution"))
        return checks

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        schema = self._schema(p)
        before = {(t, n): d for t, n, _k, _v, d, _r in preview["snapshot"]["state"]}
        cur = conn.cursor()
        items = self._items(p)
        for t, n in reversed(items):
            definition = before[(t, n)]
            if not re.search(r"\bNOT VALID$", definition):
                definition += " NOT VALID"
            cur.execute(f"ALTER TABLE {schema}.{t} DROP CONSTRAINT {n}")
            cur.execute(f"ALTER TABLE {schema}.{t} ADD CONSTRAINT {n} {definition}")
        return f"re-created {len(items)} constraint(s) as NOT VALID"


# Catalog shape only — names, kinds and column names. Deliberately not the
# last-analyze time or row estimate: autovacuum moves those on its own, and
# a failed attempt leaves them moved (they are updated in place, outside the
# transaction), so either would make an approved plan go stale for no reason.
_AN_SHAPE_SQL = """
SELECT c.relname, c.relkind::text,
       coalesce(string_agg(a.attname, ',' ORDER BY a.attnum), '')
  FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
 WHERE n.nspname = %s AND c.relname = ANY(%s)
 GROUP BY c.relname, c.relkind
"""

_AN_IMPACT_SQL = """
SELECT c.relname, c.reltuples::bigint, pg_total_relation_size(c.oid),
       greatest(pg_stat_get_last_analyze_time(c.oid), pg_stat_get_last_autoanalyze_time(c.oid)),
       current_setting('default_statistics_target')::int
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relname = ANY(%s)
"""

# now() is the transaction start, so ">= now()" means "analyzed in this
# transaction" (or by autovacuum since it began — equally fresh).
_AN_FRESH_SQL = """
SELECT c.relname, coalesce(pg_stat_get_last_analyze_time(c.oid) >= now(), false)
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relname = ANY(%s)
"""

_AN_LABEL = re.compile(r"^[A-Za-z0-9 _.:-]{1,64}$")


class AnalyzeTablesAction:
    """Refresh planner statistics after a bulk load — the step between "the
    rows are in" and "the application can use them". A freshly loaded table
    has no column statistics (``reltuples = -1``), so the planner guesses, and
    the first queries after cutover pick nested loops over millions of rows.
    The assessor lists it as a manual checklist item; this makes it a planned,
    approved, verified step.

    payload: ``{"tables": ["orders", ...], "label": "post-load"}``, target:
    ``{"schema": ...}``. Identifiers only; the adapter writes
    ``ANALYZE schema.table`` itself. ``label`` is optional and never executed:
    plans are idempotent on content, so re-analysing the same tables later
    (after CDC catch-up, before cutover) takes a different label.

    One ``ANALYZE`` per table, all in the gate's transaction, each under the
    long statement timeout. Postcondition: every listed table's last-analyze
    time is at or after the transaction start.

    Undo is honest about what PostgreSQL keeps. On failure the column
    statistics roll back with the transaction, but the row/page estimates in
    ``pg_class`` and the last-analyze time are written in place and stay
    (observed on PostgreSQL 17.3). After a commit there is no restore: the
    previous statistics include most-common values and histograms — sampled
    business data — which this gate will not copy into a plan file. Running
    ANALYZE again is the remedy, and is always safe."""

    name = "analyze_tables"
    transactional = True
    sandboxed = False
    sandbox_note = "not applicable (no generated code; ANALYZE only reads a sample)"
    max_tables = 2000
    relkinds = {"r": "table", "p": "partitioned table", "m": "materialized view"}

    def __init__(self, statement_timeout_ms: int = 3_600_000):
        self.statement_timeout_ms = statement_timeout_ms

    @staticmethod
    def _schema(p: ChangeProposal) -> str:
        return (p.target.get("schema") or "").lower()

    def _parse(self, p: ChangeProposal) -> Tuple[List[str], List[str]]:
        schema = self._schema(p)
        if not _IDENT.match(schema):
            return [], [f"'{schema}' is not a plain schema name"]
        extra = set(p.payload) - {"tables", "label"}
        if extra:
            return [], [f"unknown payload field(s): {', '.join(sorted(extra))}"]
        label = p.payload.get("label", "post-load")
        problems: List[str] = []
        if not isinstance(label, str) or not _AN_LABEL.match(label):
            problems.append("label must be 1-64 letters, digits, spaces or _ . : -")
        raw = p.payload.get("tables")
        if not isinstance(raw, list) or not raw:
            return [], problems + ["payload.tables must be a non-empty list of table names"]
        if len(raw) > self.max_tables:
            return [], [f"{len(raw)} tables; split into plans of at most {self.max_tables}"]
        tables: List[str] = []
        for n, t in enumerate(raw, 1):
            name = t.lower() if isinstance(t, str) else ""
            if not _IDENT.match(name):
                problems.append(f"entry {n}: {t!r} is not a plain table name")
                continue
            tables.append(name)
        dupes = sorted({t for t in tables if tables.count(t) > 1})
        if dupes:
            problems.append(f"listed twice: {', '.join(dupes)}")
        return tables, problems

    def _tables(self, p: ChangeProposal) -> List[str]:
        tables, problems = self._parse(p)
        if problems:
            raise ValueError("; ".join(problems))
        return tables

    def _shape(self, p: ChangeProposal, conn, tables: List[str]) -> List[List[str]]:
        cur = conn.cursor()
        cur.execute(_AN_SHAPE_SQL, (self._schema(p), tables))
        return sorted([str(t), str(k), str(c)] for t, k, c in cur.fetchall())

    def lint(self, p: ChangeProposal) -> List[str]:
        return self._parse(p)[1]

    def sandbox(self, p: ChangeProposal, conn) -> Optional[str]:
        return None

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        tables = self._tables(p)
        cur = conn.cursor()
        cur.execute(_AN_IMPACT_SQL, (self._schema(p), tables))
        rows = {str(t): (int(n), int(size), last, int(target))
                for t, n, size, last, target in cur.fetchall()}
        target = next(iter(rows.values()))[3] if rows else 100

        def describe(t: str) -> str:
            if t not in rows:
                return t
            n, size, last, _ = rows[t]
            est = "never analyzed" if n < 0 else f"~{n:,} rows"
            when = f"last analyzed {last:%Y-%m-%d %H:%M}" if last else "no statistics yet"
            return f"{t} ({est}, {size // (1 << 20):,} MB, {when})"

        return {
            "tables": len(tables),
            "detail": "; ".join(describe(t) for t in tables),
            "reads": f"a sample of up to {300 * target:,} rows per table "
                     f"(300 x default_statistics_target {target}); no rows are changed",
            "locks": "SHARE UPDATE EXCLUSIVE on each table, held until the plan commits "
                     "(reads and writes continue; VACUUM, other ANALYZE and DDL wait)",
            "timeout": f"{self.statement_timeout_ms // 60_000} min per table",
            "on failure": "column statistics roll back; row estimates and last-analyze "
                          "times already updated stay (PostgreSQL writes them in place)",
        }

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        tables = self._tables(p)
        schema = self._schema(p)
        shape = self._shape(p, conn, tables)
        kinds = {t: k for t, k, _c in shape}
        missing = [t for t in tables if t not in kinds]
        wrong = [f"{t} ({kinds[t]})" for t in tables if t in kinds and kinds[t] not in self.relkinds]
        problems = []
        if missing:
            problems.append(f"not found in {schema}: {', '.join(missing)}")
        if wrong:
            problems.append(f"not a table, partitioned table or materialized view: {', '.join(wrong)}")
        if problems:
            raise ValueError("; ".join(problems))
        summary = [f"analyze {self.relkinds[kinds[t]]} {schema}.{t}"
                   + (" and its partitions" if kinds[t] == "p" else "") for t in tables]
        return {"fingerprint": _fingerprint(shape), "summary": summary,
                "snapshot": {"shape": shape, "tables": tables}}

    def execute(self, p: ChangeProposal, conn) -> str:
        schema = self._schema(p)
        cur = conn.cursor()
        tables = self._tables(p)
        for t in tables:
            cur.execute(f"ANALYZE {schema}.{t}")
        return f"{len(tables)} table(s) analyzed"

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        tables = self._tables(p)
        cur = conn.cursor()
        # Statistics reads are cached per transaction (stats_fetch_consistency);
        # without this the re-preview's cached "never" is what we would see.
        cur.execute("SELECT pg_stat_clear_snapshot()")
        cur.execute(_AN_FRESH_SQL, (self._schema(p), tables))
        fresh = {str(t): bool(ok) for t, ok in cur.fetchall()}
        checks = [Check(f"{t} analyzed", fresh.get(t, False),
                        "statistics refreshed in this transaction" if fresh.get(t)
                        else ("disappeared" if t not in fresh else "last-analyze time did not move"))
                  for t in tables]
        same = self._shape(p, conn, tables) == preview["snapshot"]["shape"]
        checks.append(Check("table definitions unchanged", same,
                            "same tables and columns as the preview" if same
                            else "a listed table changed during execution"))
        return checks

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        raise ValueError(
            "planner statistics cannot be restored: the previous ones hold sampled column "
            "values, which the gate never copies into a plan. ANALYZE changed no rows; "
            "plan analyze_tables again with a new label to refresh them")


# ── refresh_matviews ────────────────────────────────────────────────────────
#
# The fingerprint covers what the approver judged: which relations, their
# kind, whether each view holds rows, its columns, a hash of its query and
# whether it has a unique index CONCURRENTLY can use. Not reltuples or the
# relfilenode — VACUUM and an out-of-band refresh move those without changing
# what this plan would do.
_MV_SHAPE_SQL = """
SELECT c.relname, c.relkind::text, coalesce(c.relkind = 'm' AND c.relispopulated, false),
       coalesce((SELECT string_agg(a.attname, ',' ORDER BY a.attnum) FROM pg_attribute a
                  WHERE a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped), ''),
       CASE WHEN c.relkind = 'm' THEN md5(pg_get_viewdef(c.oid)) ELSE '' END,
       EXISTS (SELECT 1 FROM pg_index i
                WHERE i.indrelid = c.oid AND i.indisunique AND i.indisvalid
                  AND i.indpred IS NULL AND i.indexprs IS NULL)
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relname = ANY(%s)
"""

# Materialized views each listed view reads from directly (through its rewrite
# rule). One level only: a view reached through a plain view is not followed;
# if it is empty the REFRESH fails and the transaction rolls back.
_MV_DEPS_SQL = """
SELECT DISTINCT v.relname, rn.nspname, ref.relname, ref.relispopulated
  FROM pg_class v
  JOIN pg_namespace n ON n.oid = v.relnamespace
  JOIN pg_rewrite r ON r.ev_class = v.oid
  JOIN pg_depend d ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid
                  AND d.refclassid = 'pg_class'::regclass
  JOIN pg_class ref ON ref.oid = d.refobjid AND ref.relkind = 'm' AND ref.oid <> v.oid
  JOIN pg_namespace rn ON rn.oid = ref.relnamespace
 WHERE n.nspname = %s AND v.relname = ANY(%s)
"""

_MV_IMPACT_SQL = """
SELECT c.relname, c.reltuples::bigint, pg_total_relation_size(c.oid)
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relname = ANY(%s)
"""

# Both REFRESH forms rewrite the view's pg_class row (a new relfilenode, or the
# populated flag and estimates), so age(xmin) = 0 means "refreshed by this
# transaction" (observed on PostgreSQL 17.3, plain and CONCURRENTLY).
_MV_DONE_SQL = """
SELECT c.relname, c.relispopulated, age(c.xmin) = 0
  FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
 WHERE n.nspname = %s AND c.relname = ANY(%s)
"""


class RefreshMatviewsAction:
    """Populate or refresh materialized views after a load. Oracle MVs are
    created on PostgreSQL ``WITH NO DATA`` (the rows they summarise are not
    there yet), so after the load each one is empty and any query against it
    fails with "has not been populated" — and MVs built on other MVs must be
    refreshed in order. This makes that a planned, approved, verified step.

    payload: ``{"views": ["mv_sales", ...], "concurrently": false,
    "label": "post-load"}``, target: ``{"schema": ...}``. View names only; the
    adapter writes ``REFRESH MATERIALIZED VIEW schema.view`` itself, in
    dependency order (a listed view that reads another listed view goes
    after it). ``label`` is never executed; re-refreshing the same views later
    (after CDC catch-up) takes a new one.

    Preview refuses what would only fail at execution: a name that is not a
    materialized view, a view reading an *unlisted* empty materialized view,
    and ``concurrently`` on a view that is empty or has no plain unique index.

    One transaction, each REFRESH under the long statement timeout.
    Postcondition: every view is populated and its catalog row was rewritten
    by this transaction. REFRESH is fully transactional, so a failure leaves
    every view as it was.

    Undo after a commit is possible only for views that were empty before:
    ``REFRESH ... WITH NO DATA`` returns them to exactly that state, proved by
    re-preview. A view that held rows is refused — its previous contents are
    business data, which this gate never copies into a plan file."""

    name = "refresh_matviews"
    transactional = True
    sandboxed = False
    sandbox_note = "not applicable (no generated code; each view's own stored query re-runs)"
    max_views = 500

    def __init__(self, statement_timeout_ms: int = 3_600_000):
        self.statement_timeout_ms = statement_timeout_ms

    @staticmethod
    def _schema(p: ChangeProposal) -> str:
        return (p.target.get("schema") or "").lower()

    @staticmethod
    def _concurrently(p: ChangeProposal) -> bool:
        return p.payload.get("concurrently", False) is True

    def _parse(self, p: ChangeProposal) -> Tuple[List[str], List[str]]:
        schema = self._schema(p)
        if not _IDENT.match(schema):
            return [], [f"'{schema}' is not a plain schema name"]
        extra = set(p.payload) - {"views", "label", "concurrently"}
        if extra:
            return [], [f"unknown payload field(s): {', '.join(sorted(extra))}"]
        problems: List[str] = []
        label = p.payload.get("label", "post-load")
        if not isinstance(label, str) or not _AN_LABEL.match(label):
            problems.append("label must be 1-64 letters, digits, spaces or _ . : -")
        if not isinstance(p.payload.get("concurrently", False), bool):
            problems.append("concurrently must be true or false")
        raw = p.payload.get("views")
        if not isinstance(raw, list) or not raw:
            return [], problems + ["payload.views must be a non-empty list of materialized view names"]
        if len(raw) > self.max_views:
            return [], [f"{len(raw)} views; split into plans of at most {self.max_views}"]
        views: List[str] = []
        for n, v in enumerate(raw, 1):
            name = v.lower() if isinstance(v, str) else ""
            if not _IDENT.match(name):
                problems.append(f"entry {n}: {v!r} is not a plain view name")
                continue
            views.append(name)
        dupes = sorted({v for v in views if views.count(v) > 1})
        if dupes:
            problems.append(f"listed twice: {', '.join(dupes)}")
        return views, problems

    def _views(self, p: ChangeProposal) -> List[str]:
        views, problems = self._parse(p)
        if problems:
            raise ValueError("; ".join(problems))
        return views

    def lint(self, p: ChangeProposal) -> List[str]:
        return self._parse(p)[1]

    def sandbox(self, p: ChangeProposal, conn) -> Optional[str]:
        return None

    def _shape(self, p: ChangeProposal, conn, views: List[str]) -> List[List[Any]]:
        cur = conn.cursor()
        cur.execute(_MV_SHAPE_SQL, (self._schema(p), views))
        return sorted([str(v), str(k), bool(pop), str(cols), str(h), bool(uniq)]
                      for v, k, pop, cols, h, uniq in cur.fetchall())

    def _deps(self, p: ChangeProposal, conn, views: List[str]) -> Dict[str, List[Tuple[str, str, bool]]]:
        cur = conn.cursor()
        cur.execute(_MV_DEPS_SQL, (self._schema(p), views))
        out: Dict[str, List[Tuple[str, str, bool]]] = {}
        for v, ns, ref, pop in cur.fetchall():
            out.setdefault(str(v), []).append((str(ns), str(ref), bool(pop)))
        return out

    def _order(self, p: ChangeProposal, views: List[str], deps) -> List[str]:
        """Listed views in dependency order, stable otherwise (Kahn)."""
        schema = self._schema(p)
        listed = set(views)
        needs = {v: {ref for ns, ref, _ in deps.get(v, []) if ns == schema and ref in listed}
                 for v in views}
        order: List[str] = []
        while len(order) < len(views):
            ready = [v for v in views if v not in order and needs[v] <= set(order)]
            if not ready:       # PostgreSQL forbids cycles; never trust that blindly
                raise ValueError("materialized views depend on each other in a cycle: "
                                 + ", ".join(v for v in views if v not in order))
            order.append(ready[0])
        return order

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        views = self._views(p)
        cur = conn.cursor()
        cur.execute(_MV_IMPACT_SQL, (self._schema(p), views))
        rows = {str(v): (int(n), int(size)) for v, n, size in cur.fetchall()}

        def describe(v: str) -> str:
            if v not in rows:
                return v
            n, size = rows[v]
            est = "no rows yet" if n < 0 else f"~{n:,} rows"
            return f"{v} ({est}, {size // (1 << 20):,} MB)"

        conc = self._concurrently(p)
        return {
            "views": len(views),
            "detail": "; ".join(describe(v) for v in views),
            "reads": "each view's own stored query runs in full against its source tables"
                     + ("; then the result is compared with the current contents "
                        "(slower, needs temporary space)" if conc else ""),
            "writes": "the views' contents only; no source table is changed",
            "locks": ("EXCLUSIVE on each view until the plan commits: queries keep "
                      "reading the old contents, other refreshes wait") if conc else
                     ("ACCESS EXCLUSIVE on each view until the plan commits: queries "
                      "against the views wait for the whole plan"),
            "timeout": f"{self.statement_timeout_ms // 60_000} min per view",
            "on failure": "REFRESH is transactional: every view stays as it was",
        }

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        views = self._views(p)
        schema = self._schema(p)
        shape = self._shape(p, conn, views)
        info = {s[0]: s for s in shape}
        problems: List[str] = []
        missing = [v for v in views if v not in info]
        if missing:
            problems.append(f"not found in {schema}: {', '.join(missing)}")
        wrong = [f"{v} ({info[v][1]})" for v in views if v in info and info[v][1] != "m"]
        if wrong:
            problems.append(f"not a materialized view: {', '.join(wrong)}")
        if problems:
            raise ValueError("; ".join(problems))

        deps = self._deps(p, conn, views)
        listed = set(views)
        blocked = sorted({f"{v} reads {ns}.{ref}" for v in views
                          for ns, ref, pop in deps.get(v, [])
                          if not pop and not (ns == schema and ref in listed)})
        if blocked:
            problems.append("reads an empty materialized view that is not in this plan "
                            f"(add it, or refresh it first): {'; '.join(blocked)}")
        if self._concurrently(p):
            empty = [v for v in views if not info[v][2]]
            if empty:
                problems.append("CONCURRENTLY needs a view that already holds rows; "
                                f"refresh these without it first: {', '.join(empty)}")
            nokey = [v for v in views if not info[v][5]]
            if nokey:
                problems.append("CONCURRENTLY needs a unique index on plain columns with no "
                                f"WHERE clause: {', '.join(nokey)}")
        if problems:
            raise ValueError("; ".join(problems))

        order = self._order(p, views, deps)
        mode = "concurrently" if self._concurrently(p) else ""
        summary = []
        for v in order:
            after = sorted(ref for ns, ref, _ in deps.get(v, []) if ns == schema and ref in listed)
            state = "holds rows, refresh" if info[v][2] else "empty, populate"
            summary.append(f"refresh materialized view {schema}.{v} ({state}"
                           + (f"; {mode}" if mode else "")
                           + (f"; after {', '.join(after)}" if after else "") + ")")
        return {"fingerprint": _fingerprint(shape), "summary": summary,
                "snapshot": {"shape": shape, "order": order,
                             "was_empty": [v for v in order if not info[v][2]]}}

    def execute(self, p: ChangeProposal, conn) -> str:
        schema = self._schema(p)
        views = self._views(p)
        order = self._order(p, views, self._deps(p, conn, views))
        conc = " CONCURRENTLY" if self._concurrently(p) else ""
        cur = conn.cursor()
        for v in order:
            cur.execute(f"REFRESH MATERIALIZED VIEW{conc} {schema}.{v}")
        return f"{len(order)} materialized view(s) refreshed" + (" concurrently" if conc else "")

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        views = self._views(p)
        cur = conn.cursor()
        cur.execute(_MV_DONE_SQL, (self._schema(p), views))
        state = {str(v): (bool(pop), bool(mine)) for v, pop, mine in cur.fetchall()}
        checks = []
        for v in views:
            pop, mine = state.get(v, (False, False))
            ok = pop and mine
            checks.append(Check(f"{v} refreshed", ok,
                                "populated by this transaction" if ok
                                else "disappeared" if v not in state
                                else "not populated" if not pop
                                else "not rewritten by this transaction"))
        before = {s[0]: s for s in preview["snapshot"]["shape"]}
        now = {s[0]: s for s in self._shape(p, conn, views)}
        # Populated-ness is expected to change; everything else must not.
        same = all(v in now and now[v][:2] + now[v][3:] == before[v][:2] + before[v][3:]
                   for v in views)
        checks.append(Check("view definitions unchanged", same,
                            "same views, columns and queries as the preview" if same
                            else "a listed view changed during execution"))
        return checks

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        snap = preview["snapshot"]
        had_rows = [v for v in snap["order"] if v not in snap["was_empty"]]
        if had_rows:
            raise ValueError(
                f"cannot restore {', '.join(had_rows)}: they held rows before this plan, and "
                "those rows are business data the gate never copies into a plan. The source "
                "tables are unchanged; plan refresh_matviews again with a new label to "
                "refresh from them")
        schema = self._schema(p)
        cur = conn.cursor()
        for v in reversed(snap["order"]):
            cur.execute(f"REFRESH MATERIALIZED VIEW {schema}.{v} WITH NO DATA")
        return f"{len(snap['order'])} materialized view(s) returned to unpopulated (WITH NO DATA)"


def default_actions() -> Dict[str, ActionAdapter]:
    return {a.name: a for a in (DeployRoutineAction(), ReconcileSequencesAction(),
                                ApplyConstraintsAction(), ValidateConstraintsAction(),
                                AnalyzeTablesAction(), RefreshMatviewsAction(),
                                *_data_actions())}


def _data_actions():
    from ai.gate_data_actions import (CdcStartAction, CdcStopAction, CutoverCheckAction,
                                      LoadTablesAction)
    return LoadTablesAction(), CdcStartAction(), CdcStopAction(), CutoverCheckAction()


# ── the store (idempotency + lock) ──────────────────────────────────────────

def default_plan_dir() -> Path:
    return Path.home() / ".dbmigratepro" / "plans"


class PlanStore:
    """One JSON file per plan. Small, inspectable, and diff-able in review."""

    def __init__(self, root: Optional[Path] = None) -> None:
        self.root = Path(root) if root else default_plan_dir()
        self.root.mkdir(parents=True, exist_ok=True)

    def _path(self, plan_id: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{16}", plan_id or ""):
            raise ValueError(f"not a plan id: {plan_id!r}")
        return self.root / f"{plan_id}.json"

    def save(self, plan: Plan) -> None:
        tmp = self._path(plan.plan_id).with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(plan), indent=2, default=str), encoding="utf-8")
        os.replace(tmp, self._path(plan.plan_id))

    def load(self, plan_id: str) -> Plan:
        path = self._path(plan_id)
        if not path.exists():
            raise KeyError(f"no plan {plan_id}")
        return Plan(**json.loads(path.read_text(encoding="utf-8")))

    def lock(self, plan_id: str) -> bool:
        try:
            fd = os.open(str(self._path(plan_id).with_suffix(".lock")),
                         os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return True
        except FileExistsError:
            return False

    def unlock(self, plan_id: str) -> None:
        try:
            os.remove(self._path(plan_id).with_suffix(".lock"))
        except FileNotFoundError:
            pass


# ── the gate ─────────────────────────────────────────────────────────────────

def _now(clock) -> datetime:
    return clock()


def _content_hash(proposal: Dict[str, Any], fingerprint: str) -> str:
    core = {k: proposal.get(k) for k in
            ("action", "target", "payload", "environment", "requested_by")}
    core["state"] = fingerprint
    return _fingerprint(core)


class ExecutionGate:
    def __init__(self, store: Optional[PlanStore] = None, *,
                 actions: Optional[Dict[str, ActionAdapter]] = None,
                 policy: Optional[Policy] = None,
                 audit: Optional[AuditLog] = None,
                 clock: Optional[Callable[[], datetime]] = None) -> None:
        self.store = store or PlanStore()
        self.actions = actions if actions is not None else default_actions()
        self.policy = policy or Policy()
        self.audit = audit
        self._clock = clock or (lambda: datetime.now(timezone.utc))

    @staticmethod
    def _bind(adapter, endpoints: Optional[Endpoints]) -> Optional[str]:
        """Hand the operator's endpoints to an adapter that declares it needs
        them. Returns why it cannot run, or None."""
        if not getattr(adapter, "needs_endpoints", False):
            return None
        if endpoints is None or not endpoints.source or not endpoints.target:
            return (f"'{adapter.name}' needs the source and target connection settings "
                    f"from the operator (they are never part of a proposal)")
        adapter.endpoints = endpoints
        return None

    @staticmethod
    def _unbind(adapter) -> None:
        if getattr(adapter, "needs_endpoints", False):
            adapter.endpoints = None

    # audit ------------------------------------------------------------------
    def _audit(self, event: str, plan: Optional[Plan], outcome: str, **extra) -> None:
        if self.audit is None:
            return
        p = plan.proposal if plan else {}
        ctx = {"plan_id": plan.plan_id if plan else "", "environment": p.get("environment"),
               "requested_by": p.get("requested_by"), "evidence_ids": p.get("evidence_ids", []),
               "model_id": p.get("model_id", ""), "prompt_version": p.get("prompt_version", "")}
        ctx.update(extra)
        self.audit.record(tool=f"gate.{event}", arguments={"action": p.get("action"),
                                                           "target": p.get("target")},
                          outcome=outcome, extra=ctx)

    # plan -------------------------------------------------------------------
    def plan(self, proposal: ChangeProposal, conn,
             endpoints: Optional[Endpoints] = None) -> Plan:
        """Everything read-only: allowlist, lint, impact, sandbox, preview.
        A denied plan is still stored and audited — refusals are evidence."""
        pd = asdict(proposal)
        now = _now(self._clock).isoformat()

        def deny(reason: str, **kw) -> Plan:
            h = _content_hash(pd, "denied:" + reason)
            plan = Plan(h[:16], h, pd, "denied", now, denied_reason=reason, **kw)
            self.store.save(plan)
            self._audit("plan", plan, "denied", reason=reason)
            return plan

        adapter = self.actions.get(proposal.action)
        if adapter is None:
            return deny(f"'{proposal.action}' is not an allowlisted action "
                        f"({', '.join(sorted(self.actions))})")
        try:
            Environment(proposal.environment)
        except ValueError:
            return deny(f"unknown environment '{proposal.environment}'")
        if not (proposal.requested_by or "").strip():
            return deny("a proposal must say who requested it")

        lint = adapter.lint(proposal)
        if lint:
            return deny("lint: " + "; ".join(lint), lint=lint)
        need = self._bind(adapter, endpoints)
        if need:
            return deny(need)
        try:
            impact = adapter.impact(proposal, conn)
            box = adapter.sandbox(proposal, conn)
            sandbox = ("passed" if box is None else box) if getattr(adapter, "sandboxed", True) \
                else getattr(adapter, "sandbox_note",
                             "not applicable (no generated code; previewed by dry run)")
            if box:
                return deny(f"sandbox: {box}", impact=impact, sandbox=box)
            preview = adapter.preview(proposal, conn)
        except Exception as exc:
            logger.error(f"[gate] planning {proposal.action} failed: {exc}")
            return deny(f"planning failed: {exc}")
        finally:
            self._unbind(adapter)

        h = _content_hash(pd, preview["fingerprint"])
        env = Environment(proposal.environment)
        status = "awaiting_approval" if self.policy.needs_approval(env) else "ready"
        plan = Plan(h[:16], h, pd, status, now, lint=[], impact=impact,
                    sandbox=sandbox, preview=preview)
        try:
            existing = self.store.load(plan.plan_id)
            return existing                         # same content, same plan: idempotent
        except KeyError:
            pass
        self.store.save(plan)
        self._audit("plan", plan, status)
        return plan

    # approve ----------------------------------------------------------------
    def approve(self, plan_id: str, approver: str, role: str,
                decision: str = "approve", note: str = "") -> GateResult:
        plan = self.store.load(plan_id)
        if plan.status not in ("awaiting_approval", "ready"):
            return GateResult(plan_id, "refused", f"plan is {plan.status}")
        if decision not in ("approve", "reject"):
            return GateResult(plan_id, "refused", f"decision must be approve or reject")
        why = self.policy.approver_problem(plan.env, approver, role,
                                           plan.proposal["requested_by"])
        if why:
            self._audit("approve", plan, "refused", approver=approver, reason=why)
            return GateResult(plan_id, "refused", why)
        plan.approvals.append(asdict(Approval(approver, role.lower(), decision,
                                              _now(self._clock).isoformat(), note)))
        if decision == "reject":
            plan.status = "rejected"
        elif plan.status == "awaiting_approval":
            plan.status = "ready"
        self.store.save(plan)
        self._audit("approve", plan, decision, approver=approver, role=role)
        return GateResult(plan_id, "approved" if decision == "approve" else "rejected")

    def _valid_approval(self, plan: Plan) -> Optional[Dict[str, Any]]:
        now = _now(self._clock)
        for a in reversed(plan.approvals):
            if a["decision"] != "approve":
                continue
            if self.policy.approver_problem(plan.env, a["approver"], a["role"],
                                            plan.proposal["requested_by"]):
                continue
            if now - datetime.fromisoformat(a["at"]) <= self.policy.approval_ttl:
                return a
        return None

    # execute ----------------------------------------------------------------
    def _verify_integrity(self, plan: Plan) -> Optional[str]:
        fp = plan.preview.get("fingerprint", "")
        if _content_hash(plan.proposal, fp) != plan.content_hash or plan.content_hash[:16] != plan.plan_id:
            return "the stored plan no longer matches its hash; it was edited after planning"
        return None

    def execute(self, plan_id: str, conn, executor: str,
                endpoints: Optional[Endpoints] = None) -> GateResult:
        plan = self.store.load(plan_id)
        done = [e for e in plan.executions if e["kind"] == "execute" and e["status"] == "executed"]
        if done:
            return GateResult(plan_id, "already_executed", f"executed at {done[-1]['at']}")
        if plan.status not in ("ready", "awaiting_approval", "failed"):
            return GateResult(plan_id, "refused", f"plan is {plan.status}")
        if any("COMPENSATION FAILED" in (e.get("rollback") or "") for e in plan.executions):
            return GateResult(plan_id, "refused",
                              "an earlier attempt could not be undone; restore by hand, then re-plan")
        bad = self._verify_integrity(plan)
        if bad:
            self._audit("execute", plan, "refused", reason=bad)
            return GateResult(plan_id, "refused", bad)
        approval = None
        if self.policy.needs_approval(plan.env):
            approval = self._valid_approval(plan)
            if approval is None:
                return GateResult(plan_id, "not_approved",
                                  "needs a current approval from an eligible person")
        if not (executor or "").strip() or is_agent_identity(executor):
            return GateResult(plan_id, "refused", "execution must be started by a named person")
        adapter = self.actions[plan.proposal["action"]]
        need = self._bind(adapter, endpoints)
        if need:
            return GateResult(plan_id, "refused", need)
        if not self.store.lock(plan_id):
            self._unbind(adapter)
            return GateResult(plan_id, "refused", "another execution of this plan is in progress")
        try:
            return self._run(plan, conn, executor, approval)
        finally:
            self._unbind(adapter)
            self.store.unlock(plan_id)

    def _run(self, plan: Plan, conn, executor: str, approval) -> GateResult:
        adapter = self.actions[plan.proposal["action"]]
        proposal = ChangeProposal.from_dict(plan.proposal)

        # Re-preview: approve exactly what runs.
        try:
            now_fp = adapter.preview(proposal, conn)["fingerprint"]
        except Exception as exc:
            return self._finish(plan, "execute", "error", f"re-preview failed: {exc}", [], "",
                                executor, approval, keep_status=True)
        if now_fp != plan.preview["fingerprint"]:
            return self._finish(plan, "execute", "stale",
                                "the target changed since this plan was approved; make a new plan",
                                [], "", executor, approval, keep_status=True)

        cur = conn.cursor()
        checks: List[Check] = []
        rollback = ""
        try:
            if adapter.transactional:
                timeout = getattr(adapter, "statement_timeout_ms", None) \
                    or self.policy.statement_timeout_ms
                cur.execute(f"SET LOCAL statement_timeout = {int(timeout)}")
            detail = adapter.execute(proposal, conn)
            checks = adapter.postconditions(proposal, conn, plan.preview)
        except Exception as exc:
            rollback = self._undo(adapter, proposal, conn, plan)
            return self._finish(plan, "execute", "failed", f"error: {exc}", checks, rollback,
                                executor, approval)
        if all(c.ok for c in checks):
            conn.commit()
            return self._finish(plan, "execute", "executed", detail, checks, "", executor, approval)
        rollback = self._undo(adapter, proposal, conn, plan)
        failed = ", ".join(c.name for c in checks if not c.ok)
        return self._finish(plan, "execute", "failed", f"postcondition failed: {failed}",
                            checks, rollback, executor, approval)

    def _undo(self, adapter, proposal, conn, plan: Plan) -> str:
        try:
            conn.rollback()
        except Exception:
            pass
        if adapter.transactional:
            return "transaction rolled back; nothing was committed"
        try:
            msg = adapter.rollback(proposal, conn, plan.preview)
            conn.commit()
            return "compensated: " + msg
        except Exception as exc:
            try:
                conn.rollback()
            except Exception:
                pass
            return f"COMPENSATION FAILED: {exc} — restore by hand from the plan snapshot"

    def _finish(self, plan: Plan, kind: str, status: str, detail: str, checks: List[Check],
                rollback: str, executor: str, approval, keep_status: bool = False) -> GateResult:
        plan.executions.append({
            "kind": kind, "status": status, "detail": detail, "rollback": rollback,
            "at": _now(self._clock).isoformat(), "executor": executor,
            "approved_by": (approval or {}).get("approver", ""),
            "checks": [asdict(c) for c in checks]})
        if not keep_status:
            plan.status = {"executed": "executed", "rolled_back": "rolled_back"}.get(
                status, "failed" if kind == "execute" else plan.status)
        self.store.save(plan)
        self._audit(kind, plan, status, executor=executor, detail=detail,
                    approver=(approval or {}).get("approver", ""), rollback=rollback,
                    checks=[asdict(c) for c in checks])
        return GateResult(plan.plan_id, status, detail, checks, rollback)

    # rollback (post-commit) -------------------------------------------------
    def rollback(self, plan_id: str, conn, approver: str, role: str,
                 endpoints: Optional[Endpoints] = None) -> GateResult:
        """Undo a committed execution. Needs the same approval as the change
        itself, and proves the undo by re-previewing to the original state."""
        plan = self.store.load(plan_id)
        if plan.status == "rolled_back":
            return GateResult(plan_id, "already_rolled_back")
        if plan.status != "executed":
            return GateResult(plan_id, "refused", f"plan is {plan.status}; nothing committed to undo")
        if self.policy.needs_approval(plan.env):
            why = self.policy.approver_problem(plan.env, approver, role, plan.proposal["requested_by"])
            if why:
                self._audit("rollback", plan, "refused", approver=approver, reason=why)
                return GateResult(plan_id, "refused", why)
        elif not (approver or "").strip() or is_agent_identity(approver):
            return GateResult(plan_id, "refused", "rollback must be started by a named person")
        adapter = self.actions[plan.proposal["action"]]
        need = self._bind(adapter, endpoints)
        if need:
            return GateResult(plan_id, "refused", need)
        if not self.store.lock(plan_id):
            self._unbind(adapter)
            return GateResult(plan_id, "refused", "another operation on this plan is in progress")
        approval = {"approver": approver}
        proposal = ChangeProposal.from_dict(plan.proposal)
        try:
            try:
                msg = adapter.rollback(proposal, conn, plan.preview)
                try:
                    restored = adapter.preview(proposal, conn)["fingerprint"] == plan.preview["fingerprint"]
                    check = Check("state matches the pre-change preview", restored)
                except Exception as exc:
                    # The undo ran; only its verification could not. A
                    # transactional undo is then reverted below (not proved);
                    # a compensating one already happened and is reported as
                    # unverified, not as failed.
                    restored = False
                    check = Check("state matches the pre-change preview", False,
                                  f"re-preview refused: {exc}")
                if restored or not adapter.transactional:
                    conn.commit()
                else:
                    conn.rollback()
            except Exception as exc:
                try:
                    conn.rollback()
                except Exception:
                    pass
                return self._finish(plan, "rollback", "rollback_failed", str(exc), [], "",
                                    approver, approval, keep_status=True)
            if restored:
                return self._finish(plan, "rollback", "rolled_back", msg, [check], msg,
                                    approver, approval)
            return self._finish(plan, "rollback", "rollback_unverified",
                                msg + " — but the state does not match the original preview",
                                [check], msg if not adapter.transactional
                                else "rollback reverted: the target is as it was before this attempt",
                                approver, approval, keep_status=True)
        finally:
            self._unbind(adapter)
            self.store.unlock(plan_id)
