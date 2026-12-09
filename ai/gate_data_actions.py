"""Data-plane actions for the approved-execution gate (v2.0 spec Stage 4):
moving rows, as opposed to changing schema objects.

"Business rows bypass the LLM": these adapters take *names* only (tables, a
schema, a label) and hand them to the existing deterministic loader. No row
is read into a proposal, a plan file or the audit log; counts are the only
thing about the data the gate records.

The Oracle source is reached through :class:`ai.execution_gate.Endpoints`,
which the operator supplies when planning and executing and which is never
stored. Only the source's identity (host, port, database, user) goes into
the preview fingerprint.
"""

from __future__ import annotations

from typing import Any, Callable, Dict, List, Optional, Tuple

from loguru import logger

from ai.execution_gate import (_IDENT, Check, ChangeProposal, Endpoints, _fingerprint)


def _oracle(cfg: Dict[str, Any]):
    """A connected Oracle connector (fetchone / fetchall / disconnect)."""
    from connectors import get_connector
    from connectors.base import ConnectionConfig
    keys = ("host", "port", "database", "username", "password")
    c = get_connector("oracle")(ConnectionConfig(**{k: cfg.get(k) for k in keys}))
    c.connect()
    return c


def _engine_load(source_cfg: Dict[str, Any], target_cfg: Dict[str, Any],
                 src_schema: str, table: str, tgt_schema: str, as_of_scn: Optional[int]) -> str:
    """One table through the tool's own loader (the path `migrate` uses).
    Returns an error message, or "" on success."""
    from connectors import get_connector
    from core.engine import FlashMigrationEngine, MigrationConfig
    src = dict(source_cfg, schema=src_schema)
    if as_of_scn:
        src["extra_params"] = dict(src.get("extra_params") or {}, as_of_scn=as_of_scn)
    cfg = MigrationConfig(
        source_connector_cls=get_connector("oracle"), source_config=src,
        source_schema=src_schema, source_table=table.upper(),
        target_connector_cls=get_connector("postgres"),
        target_config=dict(target_cfg, schema=tgt_schema),
        target_schema=tgt_schema, target_table=table.lower(),
        source_db_type="oracle", target_db_type="postgres",
        enable_validation=False, drop_target_if_exists=False,
        # rows only: indexes / keys / triggers are their own approved step
        # (apply_constraints), after the load
        skip_post_data=True)
    stats = FlashMigrationEngine(cfg).run()
    return str(getattr(stats, "error", "") or "")


class LoadTablesAction:
    """Full load of named Oracle tables into existing, **empty** PostgreSQL
    tables, read at one SCN so the tables are consistent with each other and
    with a CDC stream started from that SCN.

    payload: ``{"source_schema": "BANKCORE", "tables": ["ACCOUNT", ...],
    "consistent": true, "label": "initial-load"}``; target: ``{"schema":
    "bankcore"}``. Names only. ``consistent: false`` reads each table as it is
    when its turn comes (no UNDO needed, but tables changing during the load
    end up from different moments).

    Preview refuses what would only fail, or do harm, at execution: a source
    table that does not exist, a target table that does not exist, and a
    target table that already holds rows (a load appends; loading twice
    duplicates every row). It records each target table's columns, so a table
    altered after approval makes the plan stale.

    Not transactional: the loader commits in batches across workers. So:
    postcondition = for every table, the target's row count equals the
    source's count at the load SCN; the undo is ``TRUNCATE`` of the listed
    tables, which is exact *because* preview proved every one was empty. It
    is one statement and without CASCADE: a table outside the list that now
    references loaded rows makes the undo fail rather than empty that table
    too. A failed postcondition truncates every listed table, not only the
    one that differed: the load is all or nothing."""

    name = "load_tables"
    transactional = False
    sandboxed = False
    sandbox_note = "not applicable (rows move through the deterministic loader; no generated code)"
    needs_endpoints = True
    max_tables = 1000

    def __init__(self, loader: Optional[Callable[..., str]] = None,
                 oracle_connect: Optional[Callable[[Dict[str, Any]], Any]] = None):
        self._loader = loader or _engine_load
        self._oracle_connect = oracle_connect or _oracle
        self.endpoints: Optional[Endpoints] = None
        self.last_scn: Optional[int] = None

    # parsing ---------------------------------------------------------------
    def _parse(self, p: ChangeProposal) -> Tuple[str, str, List[str], List[str]]:
        problems: List[str] = []
        schema = (p.target.get("schema") or "").lower()
        src_schema = (p.payload.get("source_schema") or "").upper()
        if not _IDENT.match(schema):
            problems.append(f"'{schema}' is not a plain target schema name")
        if not _IDENT.match(src_schema):
            problems.append(f"'{src_schema}' is not a plain source schema name")
        extra = set(p.payload) - {"source_schema", "tables", "consistent", "label"}
        if extra:
            problems.append(f"unknown payload field(s): {', '.join(sorted(extra))}")
        if "consistent" in p.payload and not isinstance(p.payload["consistent"], bool):
            problems.append("'consistent' must be true or false")
        tables = p.payload.get("tables")
        if not isinstance(tables, list) or not tables:
            problems.append("payload.tables must be a non-empty list of table names")
            return schema, src_schema, [], problems
        if len(tables) > self.max_tables:
            problems.append(f"at most {self.max_tables} tables per plan")
        seen, out = set(), []
        for t in tables:
            if not isinstance(t, str) or not _IDENT.match(t):
                problems.append(f"{t!r} is not a plain table name")
                continue
            if t.upper() in seen:
                problems.append(f"{t} is listed twice")
                continue
            seen.add(t.upper())
            out.append(t.upper())
        return schema, src_schema, out, problems

    def _consistent(self, p: ChangeProposal) -> bool:
        return p.payload.get("consistent", True) is not False

    # read-only steps -------------------------------------------------------
    def lint(self, p: ChangeProposal) -> List[str]:
        return self._parse(p)[3]

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        _schema, src_schema, tables, _ = self._parse(p)
        ora = self._oracle_connect(self.endpoints.source)
        try:
            est = 0
            for t in tables:
                r = ora.fetchone("SELECT num_rows FROM all_tables WHERE owner = :1 AND table_name = :2",
                                 [src_schema, t])
                est += int(r[0]) if r and r[0] is not None else 0
        finally:
            ora.disconnect()
        return {"tables": len(tables),
                "source rows (optimizer estimate)": est,
                "read": "at one SCN (Flashback Query; needs UNDO retention for the load's length)"
                        if self._consistent(p) else "each table as it is when loaded",
                "writes": "appends to empty target tables; undo = TRUNCATE of the listed tables"}

    def sandbox(self, p: ChangeProposal, conn) -> Optional[str]:
        return None

    def _target_state(self, schema: str, tables: List[str], conn) -> Dict[str, Any]:
        cur = conn.cursor()
        state: Dict[str, Any] = {}
        for t in tables:
            cur.execute("SELECT to_regclass(format('%%I.%%I', %s, %s))", [schema, t.lower()])
            if cur.fetchone()[0] is None:
                state[t] = None
                continue
            cur.execute("SELECT string_agg(attname || ' ' || format_type(atttypid, atttypmod), ', ' "
                        "ORDER BY attnum) FROM pg_attribute WHERE attrelid = "
                        "format('%%I.%%I', %s, %s)::regclass AND attnum > 0 AND NOT attisdropped",
                        [schema, t.lower()])
            cols = cur.fetchone()[0]
            cur.execute(f'SELECT EXISTS (SELECT 1 FROM "{schema}"."{t.lower()}")')
            state[t] = {"columns": cols, "empty": not cur.fetchone()[0]}
        # No commit / rollback here: the gate owns the transaction. Re-preview
        # after an undo runs inside the undo's transaction, and ending it here
        # discarded the TRUNCATE while the preview had just seen it.
        return state

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        schema, src_schema, tables, _ = self._parse(p)
        ora = self._oracle_connect(self.endpoints.source)
        try:
            missing_src = [t for t in tables if not ora.fetchone(
                "SELECT 1 FROM all_tables WHERE owner = :1 AND table_name = :2", [src_schema, t])]
        finally:
            ora.disconnect()
        state = self._target_state(schema, tables, conn)
        problems = []
        if missing_src:
            problems.append(f"not in the source schema {src_schema}: {', '.join(missing_src)}")
        missing_tgt = [t for t, s in state.items() if s is None]
        if missing_tgt:
            problems.append(f"not in the target schema {schema} (create the tables first): "
                            f"{', '.join(t.lower() for t in missing_tgt)}")
        full = [t for t, s in state.items() if s and not s["empty"]]
        if full:
            problems.append(f"already hold rows (a load appends; it would duplicate them): "
                            f"{', '.join(t.lower() for t in full)}")
        if problems:
            raise ValueError("; ".join(problems))
        summary = [f"load {src_schema}.{t} -> {schema}.{t.lower()} (empty)" for t in tables]
        summary.append("read at one SCN, captured when execution starts" if self._consistent(p)
                       else "each table read as it is when loaded")
        fp = {"source": Endpoints.identity(self.endpoints.source), "schema": schema,
              "tables": {t: state[t]["columns"] for t in tables}, "empty": True}
        return {"fingerprint": _fingerprint(fp), "summary": summary,
                "snapshot": {"schema": schema, "tables": [t.lower() for t in tables]}}

    # mutation --------------------------------------------------------------
    def _capture_scn(self) -> int:
        ora = self._oracle_connect(self.endpoints.source)
        try:
            try:
                r = ora.fetchone("SELECT CURRENT_SCN FROM V$DATABASE")
            except Exception:
                r = ora.fetchone("SELECT DBMS_FLASHBACK.GET_SYSTEM_CHANGE_NUMBER FROM dual")
        finally:
            ora.disconnect()
        if not r or r[0] is None:
            raise RuntimeError("could not read the source SCN for a consistent load")
        return int(r[0])

    def execute(self, p: ChangeProposal, conn) -> str:
        schema, src_schema, tables, _ = self._parse(p)
        self.last_scn = self._capture_scn() if self._consistent(p) else None
        for t in tables:
            logger.info(f"[gate] load_tables: {src_schema}.{t} -> {schema}.{t.lower()}")
            err = self._loader(self.endpoints.source, self.endpoints.target,
                               src_schema, t, schema, self.last_scn)
            if err:
                raise RuntimeError(f"{t}: {err}")
        at = f" at SCN {self.last_scn} (start CDC from this SCN)" if self.last_scn else ""
        return f"loaded {len(tables)} table(s){at}"

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        schema, src_schema, tables, _ = self._parse(p)
        as_of = f" AS OF SCN {int(self.last_scn)}" if self.last_scn else ""
        ora = self._oracle_connect(self.endpoints.source)
        cur = conn.cursor()
        checks = []
        try:
            for t in tables:
                src = int(ora.fetchone(f'SELECT COUNT(*) FROM "{src_schema}"."{t}"{as_of}')[0])
                cur.execute(f'SELECT count(*) FROM "{schema}"."{t.lower()}"')
                tgt = int(cur.fetchone()[0])
                checks.append(Check(f"{t.lower()} row count", src == tgt,
                                    f"source {src}, target {tgt}"))
        finally:
            ora.disconnect()
        return checks

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        snap = preview["snapshot"]
        names = ", ".join(f'"{snap["schema"]}"."{t}"' for t in snap["tables"])
        conn.cursor().execute(f"TRUNCATE {names}")
        return (f"truncated {len(snap['tables'])} table(s) that were empty before the load "
                f"(no CASCADE)")
