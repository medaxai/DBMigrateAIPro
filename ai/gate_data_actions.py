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


# ── CDC start / stop ─────────────────────────────────────────────────────────

import json as _json
import os as _os
import subprocess as _subprocess
import sys as _sys
import time as _time
from pathlib import Path as _Path

_REPO = _Path(__file__).resolve().parent.parent


def default_runs_root() -> _Path:
    return _Path.home() / ".dbmigratepro" / "cdc_runs"


def _alive(pid: Optional[int], marker: str) -> bool:
    """The process exists and is the one we started (its command line names
    its run folder), so a recycled pid is not mistaken for our stream."""
    if not pid:
        return False
    import psutil          # in requirements.txt; missing it must not read as "not running"
    try:
        p = psutil.Process(int(pid))
        if p.status() == psutil.STATUS_ZOMBIE:
            return False
        return marker in " ".join(p.cmdline())
    except Exception:
        return False


class _CdcBase:
    """Shared by cdc_start and cdc_stop: which stream a proposal means, where
    its run folder is, and how to start, read and stop it.

    payload: ``{"source_schema": "BANKCORE", "tables": ["ACCOUNT", ...],
    "label": ...}`` (cdc_start also takes ``start_scn``); target:
    ``{"schema": "bankcore"}``. The stream is identified the way the CDC
    engine keys its checkpoint (source + table set), so a plan always means
    one stream and one ``_cdc_checkpoint`` row."""

    transactional = False
    sandboxed = False
    needs_endpoints = True
    startup_seconds = 60.0
    stop_seconds = 60.0
    extra_fields: Tuple[str, ...] = ()

    def __init__(self, runs_root: Optional[_Path] = None,
                 command: Optional[Callable[..., List[str]]] = None,
                 preflight: Optional[Callable[[Dict[str, Any], List[str]], List[str]]] = None):
        self.runs_root = _Path(runs_root) if runs_root else default_runs_root()
        self._command = command or self._cdc_command
        self._preflight = preflight or self._oracle_preflight
        self.endpoints: Optional[Endpoints] = None

    # identity --------------------------------------------------------------
    def _parse(self, p: ChangeProposal):
        problems: List[str] = []
        schema = (p.target.get("schema") or "").lower()
        src = (p.payload.get("source_schema") or "").upper()
        if not _IDENT.match(schema):
            problems.append(f"'{schema}' is not a plain target schema name")
        if not _IDENT.match(src):
            problems.append(f"'{src}' is not a plain source schema name")
        extra = set(p.payload) - {"source_schema", "tables", "label", *self.extra_fields}
        if extra:
            problems.append(f"unknown payload field(s): {', '.join(sorted(extra))}")
        tables = p.payload.get("tables")
        out: List[str] = []
        if not isinstance(tables, list) or not tables:
            problems.append("payload.tables must be a non-empty list of table names")
        else:
            for t in tables:
                if not isinstance(t, str) or not _IDENT.match(t):
                    problems.append(f"{t!r} is not a plain table name")
                elif t.upper() in out:
                    problems.append(f"{t} is listed twice")
                else:
                    out.append(t.upper())
        return schema, src, out, problems

    def lint(self, p: ChangeProposal) -> List[str]:
        return self._parse(p)[3]

    def _link(self, src: str, tables: List[str]) -> str:
        from cdc.chain import checkpoint_name
        s = self.endpoints.source
        cfg = {"host": s.get("host"), "port": s.get("port") or 1521, "service": s.get("database")}
        return checkpoint_name("oracle_to_pg", cfg, [f"{src}.{t}" for t in tables])

    def _run_dir(self, link: str) -> _Path:
        return self.runs_root / link

    def _pid(self, run_dir: _Path) -> Optional[int]:
        try:
            return int((run_dir / "pid").read_text(encoding="utf-8").strip())
        except Exception:
            return None

    def _running(self, run_dir: _Path) -> bool:
        return _alive(self._pid(run_dir), str(run_dir))

    def _status(self, run_dir: _Path) -> str:
        try:
            return _json.loads((run_dir / "status.json").read_text(encoding="utf-8")).get("status", "")
        except Exception:
            return ""

    def _log_tail(self, run_dir: _Path, n: int = 6) -> str:
        try:
            lines = (run_dir / "cdc.log").read_text(encoding="utf-8", errors="replace").splitlines()
            return " | ".join(l.strip()[-160:] for l in lines[-n:])
        except Exception:
            return "(no log)"

    @staticmethod
    def _checkpoint(conn, link: str) -> Optional[int]:
        """The stream's applied SCN, read the way the applier writes it.

        Not ``to_regclass('_cdc_checkpoint')`` first: inside one transaction it
        keeps answering NULL after another session (the CDC process) creates
        the table, while a plain SELECT already sees it (PostgreSQL 17)."""
        cur = conn.cursor()
        cur.execute("SAVEPOINT dbm_ckpt")
        try:
            cur.execute("SELECT commit_scn FROM _cdc_checkpoint WHERE link_name = %s", [link])
            r = cur.fetchone()
        except Exception:
            cur.execute("ROLLBACK TO SAVEPOINT dbm_ckpt")
            return None
        cur.execute("RELEASE SAVEPOINT dbm_ckpt")
        return int(r[0]) if r and r[0] is not None else None

    # starting and stopping -------------------------------------------------
    def _cdc_command(self, src: str, tables: List[str], schema: str, run_dir: _Path,
                     start_scn: Optional[int]) -> List[str]:
        s, t = self.endpoints.source, self.endpoints.target
        cmd = [_sys.executable, str(_REPO / "main.py"), "cdc", "--source", "oracle",
               "--source-host", str(s.get("host")), "--source-port", str(s.get("port") or 1521),
               "--source-db", str(s.get("database")), "--source-user", str(s.get("username")),
               "--target", "postgres", "--target-host", str(t.get("host")),
               "--target-port", str(t.get("port") or 5432), "--target-db", str(t.get("database")),
               "--target-user", str(t.get("username")),
               "--tables", ",".join(f"{src}.{x}={schema}.{x.lower()}" for x in tables),
               "--run-dir", str(run_dir)]
        if start_scn:
            cmd += ["--start-scn", str(int(start_scn))]
        return cmd

    def _spawn(self, src, tables, schema, start_scn) -> Tuple[_Path, int]:
        link = self._link(src, tables)
        run_dir = self._run_dir(link)
        run_dir.mkdir(parents=True, exist_ok=True)
        for f in ("pid", "status.json", "control.json"):
            try:
                (run_dir / f).unlink()
            except FileNotFoundError:
                pass
        env = dict(_os.environ)
        # passwords travel in the environment, never on the command line
        # (visible to every user in the process list)
        env["SOURCE_PASSWORD"] = str(self.endpoints.source.get("password") or "")
        env["TARGET_PASSWORD"] = str(self.endpoints.target.get("password") or "")
        env["PYTHONIOENCODING"] = "utf-8"
        kw: Dict[str, Any] = {}
        if _os.name == "nt":
            kw["creationflags"] = 0x00000200 | 0x08000000   # new process group, no window
        else:
            kw["start_new_session"] = True
        log = open(run_dir / "cdc.log", "ab")
        try:
            proc = _subprocess.Popen(self._command(src, tables, schema, run_dir, start_scn),
                                     cwd=str(_REPO), env=env, stdout=log, stderr=_subprocess.STDOUT,
                                     stdin=_subprocess.DEVNULL, **kw)
        finally:
            log.close()
        (run_dir / "run.json").write_text(_json.dumps({
            "link": link, "launcher_pid": proc.pid, "tables": tables, "schema": schema,
            "start_scn": start_scn, "started_at": _time.strftime("%Y-%m-%dT%H:%M:%S")}, indent=2),
            encoding="utf-8")
        return run_dir, proc.pid

    def _wait_running(self, run_dir: _Path) -> Tuple[bool, str]:
        deadline = _time.monotonic() + self.startup_seconds
        while _time.monotonic() < deadline:
            pid = self._pid(run_dir)
            if pid and self._running(run_dir) and self._status(run_dir) == "RUNNING":
                return True, f"pid {pid}, status RUNNING"
            if pid and not self._running(run_dir):
                return False, "the CDC process exited: " + self._log_tail(run_dir)
            _time.sleep(1.0)
        return False, (f"not RUNNING after {self.startup_seconds:.0f}s: " + self._log_tail(run_dir))

    def _stop(self, run_dir: _Path) -> str:
        pid = self._pid(run_dir)
        if not self._running(run_dir):
            return "not running"
        (run_dir / "control.json").write_text(_json.dumps({"action": "stop"}), encoding="utf-8")
        deadline = _time.monotonic() + self.stop_seconds
        while _time.monotonic() < deadline:
            if not self._running(run_dir):
                return f"stopped pid {pid} (graceful)"
            _time.sleep(1.0)
        import psutil
        try:
            p = psutil.Process(pid)
            p.terminate()
            p.wait(15)
        except Exception:
            pass
        return f"stopped pid {pid} (terminated: no graceful stop within {self.stop_seconds:.0f}s)"

    def _oracle_preflight(self, source: Dict[str, Any], qualified: List[str]) -> List[str]:
        """Blockers from the existing CDC preflight (read-only)."""
        import oracledb
        from cdc.preflight import CDCPreflight
        c = oracledb.connect(user=source.get("username"), password=source.get("password"),
                             host=source.get("host"), port=source.get("port") or 1521,
                             service_name=source.get("database"))
        try:
            report = CDCPreflight(c, qualified).run()
        finally:
            c.close()
        return [f"{c.name}: {c.detail}" for c in report.checks
                if getattr(c.level, "value", c.level) == "blocker"]

    def sandbox(self, p: ChangeProposal, conn) -> Optional[str]:
        return None


class CdcStartAction(_CdcBase):
    """Start the CDC stream for named tables, from the load's SCN the first
    time and from its own checkpoint after that.

    ``start_scn`` is required when the stream has no checkpoint yet (starting
    "from now" would silently drop every change made since the load) and
    refused when it has one (an explicit SCN would skip or replay changes the
    checkpoint already accounts for). Preview runs the CDC preflight on the
    source (archive log mode, supplemental logging, privileges, keys, redo
    retention ...) and refuses on any blocker, and refuses a stream that is
    already running.

    Execute launches the CDC engine as a background process with its own run
    folder (status, control, pid, log) under ~/.dbmigratepro/cdc_runs; the
    passwords are passed in its environment, not its command line.
    Postcondition: the process is alive and reports RUNNING. Undo: stop it."""

    name = "cdc_start"
    sandbox_note = "not applicable (starts the deterministic CDC engine; no generated code)"
    extra_fields = ("start_scn",)

    def lint(self, p: ChangeProposal) -> List[str]:
        out = self._parse(p)[3]
        scn = p.payload.get("start_scn")
        if scn is not None and (not isinstance(scn, int) or isinstance(scn, bool) or scn <= 0):
            out.append("start_scn must be a positive integer SCN")
        return out

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        _schema, src, tables, _ = self._parse(p)
        return {"tables": len(tables), "stream": self._link(src, tables),
                "writes": "applies every committed source change to the target tables until stopped",
                "source load": "LogMiner sessions on the source (read-only)"}

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        schema, src, tables, _ = self._parse(p)
        link = self._link(src, tables)
        run_dir = self._run_dir(link)
        cur = conn.cursor()
        missing = []
        for t in tables:
            cur.execute("SELECT to_regclass(format('%%I.%%I', %s, %s))", [schema, t.lower()])
            if cur.fetchone()[0] is None:
                missing.append(t.lower())
        ckpt = self._checkpoint(conn, link)
        scn = p.payload.get("start_scn")
        problems = []
        if missing:
            problems.append(f"not in the target schema {schema}: {', '.join(missing)}")
        if self._running(run_dir):
            problems.append(f"this stream is already running (pid {self._pid(run_dir)})")
        if ckpt is None and not scn:
            problems.append("no checkpoint yet: give start_scn (the SCN the load reported); "
                            "starting from now would drop every change made since the load")
        if ckpt is not None and scn:
            problems.append(f"the stream has a checkpoint at SCN {ckpt}; omit start_scn to resume "
                            f"from it (an explicit SCN would skip or replay changes)")
        if not problems:
            problems += [f"preflight: {b}" for b in
                         self._preflight(self.endpoints.source, [f"{src}.{t}" for t in tables])]
        if problems:
            raise ValueError("; ".join(problems))
        start = f"resume from checkpoint SCN {ckpt}" if ckpt is not None else f"start at SCN {scn}"
        summary = [f"stream {link}: {src}.{t} -> {schema}.{t.lower()}" for t in tables]
        summary += [start, "preflight passed", f"run folder {run_dir}"]
        fp = {"source": Endpoints.identity(self.endpoints.source), "link": link,
              "tables": tables, "schema": schema, "resume": ckpt is not None,
              "start_scn": scn, "running": False}
        return {"fingerprint": _fingerprint(fp), "summary": summary,
                "snapshot": {"link": link, "run_dir": str(run_dir)}}

    def execute(self, p: ChangeProposal, conn) -> str:
        schema, src, tables, _ = self._parse(p)
        ckpt = self._checkpoint(conn, self._link(src, tables))
        scn = None if ckpt is not None else p.payload.get("start_scn")
        run_dir, _launcher = self._spawn(src, tables, schema, scn)
        ok, detail = self._wait_running(run_dir)
        self._started = (ok, detail)
        return (f"CDC started ({detail})" if ok else f"CDC did not start: {detail}") + \
               (f", from SCN {scn}" if scn else ", resuming from its checkpoint")

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        ok, detail = getattr(self, "_started", (False, "not started"))
        return [Check("CDC process running", ok, detail)]

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        return self._stop(_Path(preview["snapshot"]["run_dir"]))


class CdcStopAction(_CdcBase):
    """Stop a running CDC stream gracefully (it finishes the transaction it
    is applying and records its checkpoint), e.g. before a schema change or
    at the end of a cutover. Preview refuses a stream that is not running.
    Postcondition: the process has exited (gracefully, or terminated after
    the stop timeout, which the result says); the checkpoint SCN it stopped at
    is reported. Undo: start it again, resuming from that checkpoint."""

    name = "cdc_stop"
    sandbox_note = "not applicable (signals the running CDC engine; no generated code)"

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        _schema, src, tables, _ = self._parse(p)
        return {"stream": self._link(src, tables),
                "effect": "source changes queue in the redo/archive logs until CDC is started again; "
                          "they are applied then, as long as the source still holds those logs"}

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        schema, src, tables, _ = self._parse(p)
        link = self._link(src, tables)
        run_dir = self._run_dir(link)
        if not self._running(run_dir):
            raise ValueError(f"stream {link} is not running")
        ckpt = self._checkpoint(conn, link)
        summary = [f"stop stream {link} (pid {self._pid(run_dir)}, status {self._status(run_dir) or '?'})",
                   f"applied through SCN {ckpt}" if ckpt is not None else "no checkpoint recorded yet"]
        fp = {"source": Endpoints.identity(self.endpoints.source), "link": link,
              "tables": tables, "schema": schema, "running": True}
        return {"fingerprint": _fingerprint(fp), "summary": summary,
                "snapshot": {"link": link, "run_dir": str(run_dir)}}

    def execute(self, p: ChangeProposal, conn) -> str:
        _schema, src, tables, _ = self._parse(p)
        self._stopped = self._stop(self._run_dir(self._link(src, tables)))
        return self._stopped

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        link = preview["snapshot"]["link"]
        run_dir = _Path(preview["snapshot"]["run_dir"])
        ckpt = self._checkpoint(conn, link)
        conn.rollback()
        # The checkpoint is reported, not required: a stream that has not yet
        # applied a change has no row, and that is not a failed stop.
        return [Check("CDC process exited", not self._running(run_dir), getattr(self, "_stopped", "")),
                Check("checkpoint", True,
                      f"applied through SCN {ckpt}" if ckpt is not None
                      else "no checkpoint row: the stream had not applied a change yet")]

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        schema, src, tables, _ = self._parse(p)
        run_dir, _ = self._spawn(src, tables, schema, None)
        ok, detail = self._wait_running(run_dir)
        if not ok:
            raise RuntimeError(f"CDC did not restart: {detail}")
        return f"restarted, resuming from its checkpoint ({detail})"


# ── cutover check ────────────────────────────────────────────────────────────

class CutoverCheckAction(_CdcBase):
    """Go / no-go before the application is switched to PostgreSQL. Run it
    after Oracle application writes and jobs are stopped.

    payload: ``{"source_schema": "BANKCORE", "tables": [..., "DBM_HEARTBEAT"],
    "heartbeat_table": "DBM_HEARTBEAT", "drain_seconds": 900}``; target:
    ``{"schema": ...}``. The tables are the CDC stream's tables (the stream is
    identified by them), and the heartbeat table must be one of them, with the
    columns of :data:`cdc.cutover.HEARTBEAT_DDL`.

    Execute (``cdc/cutover.py``): commit one marker row to the heartbeat table
    on Oracle and take that commit's SCN as the boundary, then wait until the
    stream's durable checkpoint on PostgreSQL has reached it. The checkpoint
    advances in the transaction that applies the data, so reaching the
    boundary proves every change committed before the marker has landed — a
    decidable answer, unlike a lag figure. Without a heartbeat table there is
    no such answer (CURRENT_SCN may never be reached), so one is required.

    Postconditions, which together are the verdict (all pass = GO): the
    stream drained through the boundary, and every listed table has the same
    row count on both sides. The only write is the marker row on Oracle; the
    target is not changed, so there is nothing to undo, and a NO-GO leaves
    everything as it was. Preview refuses a stream that is not running (it
    could not drain)."""

    name = "cutover_check"
    sandbox_note = "not applicable (reads; one heartbeat row written on the source)"
    extra_fields = ("heartbeat_table", "drain_seconds")
    max_drain_seconds = 7200

    def __init__(self, *a, oracle_connect: Optional[Callable[[Dict[str, Any]], Any]] = None,
                 poll_seconds: float = 2.0, **kw):
        super().__init__(*a, **kw)
        self._oracle_connect = oracle_connect or self._oracledb
        self.poll_seconds = poll_seconds
        self._result: Dict[str, Any] = {}

    @staticmethod
    def _oracledb(cfg: Dict[str, Any]):
        import oracledb
        return oracledb.connect(user=cfg.get("username"), password=cfg.get("password"),
                                host=cfg.get("host"), port=cfg.get("port") or 1521,
                                service_name=cfg.get("database"))

    def lint(self, p: ChangeProposal) -> List[str]:
        _schema, _src, tables, out = self._parse(p)
        hb = p.payload.get("heartbeat_table")
        if not isinstance(hb, str) or not _IDENT.match(hb or ""):
            out.append("heartbeat_table must name a table (a captured table with marker_id, "
                       "beat_at, beats): without one the drain cannot be decided")
        elif tables and hb.upper() not in tables:
            out.append(f"heartbeat_table {hb} must be one of the stream's tables, or CDC never "
                       f"applies the marker and the drain cannot complete")
        ds = p.payload.get("drain_seconds", 900)
        if not isinstance(ds, int) or isinstance(ds, bool) or not 10 <= ds <= self.max_drain_seconds:
            out.append(f"drain_seconds must be an integer from 10 to {self.max_drain_seconds}")
        return out

    def impact(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        _schema, src, tables, _ = self._parse(p)
        return {"stream": self._link(src, tables),
                "source write": f"one marker row in {src}.{p.payload['heartbeat_table'].upper()}",
                "target": "read only (checkpoint and row counts)",
                "precondition": "stop Oracle application writes and jobs first, or counts can differ"}

    def preview(self, p: ChangeProposal, conn) -> Dict[str, Any]:
        schema, src, tables, _ = self._parse(p)
        link = self._link(src, tables)
        run_dir = self._run_dir(link)
        problems = []
        if not self._running(run_dir):
            problems.append(f"stream {link} is not running: start it (cdc_start) so it can drain")
        cur = conn.cursor()
        missing = []
        for t in tables:
            cur.execute("SELECT to_regclass(format('%%I.%%I', %s, %s))", [schema, t.lower()])
            if cur.fetchone()[0] is None:
                missing.append(t.lower())
        if missing:
            problems.append(f"not in the target schema {schema}: {', '.join(missing)}")
        if problems:
            raise ValueError("; ".join(problems))
        ckpt = self._checkpoint(conn, link)
        hb = p.payload["heartbeat_table"].upper()
        summary = [f"stream {link} running (pid {self._pid(run_dir)}), applied through "
                   f"{'SCN ' + str(ckpt) if ckpt is not None else '(no checkpoint yet)'}",
                   f"write one marker to {src}.{hb}, wait up to "
                   f"{p.payload.get('drain_seconds', 900)}s for the checkpoint to reach it",
                   "compare row counts: " + ", ".join(t.lower() for t in tables if t != hb),
                   "GO only if drained and every count matches"]
        fp = {"source": Endpoints.identity(self.endpoints.source), "link": link,
              "tables": tables, "schema": schema, "running": True}
        return {"fingerprint": _fingerprint(fp), "summary": summary,
                "snapshot": {"link": link, "run_dir": str(run_dir)}}

    def execute(self, p: ChangeProposal, conn) -> str:
        from cdc.cutover import drain_to, write_heartbeat_marker
        schema, src, tables, _ = self._parse(p)
        hb = p.payload["heartbeat_table"].upper()
        link = self._link(src, tables)
        ora = self._oracle_connect(self.endpoints.source)
        try:
            boundary = write_heartbeat_marker(ora, f'"{src}"."{hb}"')
        finally:
            ora.close()
        drained = drain_to(conn, link, boundary,
                           timeout_seconds=float(p.payload.get("drain_seconds", 900)),
                           poll_seconds=self.poll_seconds)
        counts = []
        ora = self._oracle_connect(self.endpoints.source)
        try:
            oc = ora.cursor()
            cur = conn.cursor()
            for t in tables:
                if t == hb:
                    continue
                oc.execute(f'SELECT COUNT(*) FROM "{src}"."{t}"')
                s = int(oc.fetchone()[0])
                cur.execute(f'SELECT count(*) FROM "{schema}"."{t.lower()}"')
                counts.append((t.lower(), s, int(cur.fetchone()[0])))
        finally:
            ora.close()
        conn.rollback()
        self._result = {"drained": drained, "counts": counts}
        go = drained.drained and all(s == g for _t, s, g in counts)
        return (f"{'GO' if go else 'NO-GO'}: boundary SCN {boundary}, applied through "
                f"{drained.applied_scn}; {sum(s == g for _t, s, g in counts)}/{len(counts)} "
                f"table counts match")

    def postconditions(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> List[Check]:
        d = self._result.get("drained")
        checks = [Check("CDC drained through the marker", bool(d and d.drained),
                        d.message if d else "no drain result")]
        for t, s, g in self._result.get("counts", []):
            checks.append(Check(f"{t} row count", s == g, f"source {s}, target {g}"))
        return checks

    def rollback(self, p: ChangeProposal, conn, preview: Dict[str, Any]) -> str:
        return "nothing to undo: the target was only read (one heartbeat row was written on the source)"
