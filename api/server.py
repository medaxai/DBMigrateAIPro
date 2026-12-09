"""
DBMigratePro REST API — FastAPI server.

Endpoints
---------
/health                     GET   Health check
/connectors                 GET   List supported connector types
/connections                GET   List saved connections
/connections/{id}           GET   Get connection detail
/connections                POST  Save a new connection
/connections/{id}           DELETE Remove a connection

/projects                   GET   List projects
/projects                   POST  Create project
/projects/{id}              GET   Get project detail
/projects/{id}              DELETE Remove project

/migrations                 GET   List migration runs
/migrations                 POST  Start a new migration
/migrations/{run_id}        GET   Get run status & stats
/migrations/{run_id}/cancel POST  Cancel a running migration
/migrations/{run_id}/rollback POST Rollback a completed migration

/schema/profile             POST  Profile source table(s)
/schema/compare             POST  Compare source vs target schema
/schema/map                 POST  Auto-map source → target columns
/schema/advisor             POST  Get AI advisory on schema

/lineage/{run_id}           GET   Get lineage graph for a run
/lineage/{run_id}/mermaid   GET   Mermaid text for a run

/history                    GET   Migration history with filters
/history/{id}               GET   Single history record

/ws/migration/{run_id}      WS    Real-time migration progress stream

Run with::

    uvicorn api.server:app --host 0.0.0.0 --port 8000 --reload
"""
from __future__ import annotations

import asyncio
import json
import time
import uuid
from typing import Any, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, HTMLResponse, FileResponse
from pydantic import BaseModel, Field
from loguru import logger
import json as _json
from pathlib import Path as _Path


# ── App setup ─────────────────────────────────────────────────────────────────

app = FastAPI(
    title="DBMigratePro API",
    description="Next-generation AI-powered database migration platform REST API",
    version="1.0.0",
    docs_url="/docs",
    redoc_url="/redoc",
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)


# ── In-memory stores (production: replace with DB) ────────────────────────────

_connections:  Dict[str, dict] = {}
_projects:     Dict[str, dict] = {}
_migrations:   Dict[str, dict] = {}
_ws_clients:   Dict[str, List[WebSocket]] = {}    # run_id → [ws, ...]


# ── Pydantic models ───────────────────────────────────────────────────────────

class ConnectionCreate(BaseModel):
    name:     str
    db_type:  str   # postgres, oracle, mysql, mssql, mongodb, snowflake, bigquery, sqlite
    host:     Optional[str] = None
    port:     Optional[int] = None
    database: Optional[str] = None
    username: Optional[str] = None
    password: Optional[str] = None
    extra:    Dict[str, Any] = Field(default_factory=dict)


class ProjectCreate(BaseModel):
    name:          str
    description:   str = ""
    source_conn_id: str
    target_conn_id: str
    source_schema:  str = "public"
    target_schema:  str = ""


class MigrationStart(BaseModel):
    project_id:     str
    tables:         List[str] = Field(default_factory=list)   # empty = all
    batch_size:     int = 5_000
    max_workers:    int = 4
    enable_masking: bool = False
    enable_lineage: bool = True
    dry_run:        bool = False
    masking_rules:  List[Dict[str, Any]] = Field(default_factory=list)


class SchemaProfileRequest(BaseModel):
    connection_id: str
    schema:        str
    tables:        List[str] = Field(default_factory=list)   # empty = all


class SchemaCompareRequest(BaseModel):
    source_conn_id: str
    target_conn_id: str
    source_schema:  str
    target_schema:  str
    tables:         List[str] = Field(default_factory=list)


class SchemaMapRequest(BaseModel):
    source_conn_id: str
    target_conn_id: str
    source_schema:  str
    target_schema:  str


class AdvisorRequest(BaseModel):
    source_conn_id: str
    target_conn_id: str
    source_schema:  str


class RollbackRequest(BaseModel):
    run_id: str


# ── Health ────────────────────────────────────────────────────────────────────

@app.get("/health", tags=["System"])
async def health():
    return {
        "status": "ok",
        "version": "1.0.0",
        "timestamp": time.time(),
    }


@app.get("/connectors", tags=["System"])
async def list_connector_types():
    """Return all supported DB connector types."""
    return {
        "connectors": [
            {"type": "postgres",      "label": "PostgreSQL",    "icon": "pg"},
            {"type": "oracle",        "label": "Oracle DB",     "icon": "oracle"},
            {"type": "mysql",         "label": "MySQL / MariaDB","icon": "mysql"},
            {"type": "mssql",         "label": "SQL Server",    "icon": "mssql"},
            {"type": "mongodb",       "label": "MongoDB",       "icon": "mongo"},
            {"type": "snowflake",     "label": "Snowflake",     "icon": "snowflake"},
            {"type": "bigquery",      "label": "BigQuery",      "icon": "bq"},
            {"type": "sqlite",        "label": "SQLite",        "icon": "sqlite"},
            {"type": "redis",         "label": "Redis",         "icon": "redis"},
            {"type": "elasticsearch", "label": "Elasticsearch", "icon": "elastic"},
            {"type": "dynamodb",      "label": "DynamoDB",      "icon": "dynamo"},
        ]
    }


# ── Connections ───────────────────────────────────────────────────────────────

@app.get("/connections", tags=["Connections"])
async def list_connections():
    safe = []
    for cid, c in _connections.items():
        s = dict(c)
        s.pop("password", None)
        safe.append(s)
    return {"connections": safe, "total": len(safe)}


@app.get("/connections/{conn_id}", tags=["Connections"])
async def get_connection(conn_id: str):
    if conn_id not in _connections:
        raise HTTPException(404, f"Connection '{conn_id}' not found")
    s = dict(_connections[conn_id])
    s.pop("password", None)
    return s


@app.post("/connections", status_code=201, tags=["Connections"])
async def create_connection(body: ConnectionCreate):
    conn_id = str(uuid.uuid4())
    record  = body.dict()
    record["id"]         = conn_id
    record["created_at"] = time.time()
    _connections[conn_id] = record
    logger.info(f"[API] Connection created: {body.name} ({body.db_type}) id={conn_id}")
    safe = dict(record)
    safe.pop("password", None)
    return safe


@app.delete("/connections/{conn_id}", tags=["Connections"])
async def delete_connection(conn_id: str):
    if conn_id not in _connections:
        raise HTTPException(404, f"Connection '{conn_id}' not found")
    del _connections[conn_id]
    return {"deleted": conn_id}


@app.post("/connections/{conn_id}/test", tags=["Connections"])
async def test_connection(conn_id: str):
    if conn_id not in _connections:
        raise HTTPException(404, f"Connection '{conn_id}' not found")
    # Stub — real implementation would open a connector and ping
    return {"status": "ok", "latency_ms": 12, "conn_id": conn_id}


# ── Projects ──────────────────────────────────────────────────────────────────

@app.get("/projects", tags=["Projects"])
async def list_projects():
    return {"projects": list(_projects.values()), "total": len(_projects)}


@app.post("/projects", status_code=201, tags=["Projects"])
async def create_project(body: ProjectCreate):
    for cid in [body.source_conn_id, body.target_conn_id]:
        if cid not in _connections:
            raise HTTPException(400, f"Connection '{cid}' not found")

    pid    = str(uuid.uuid4())
    record = body.dict()
    record["id"]         = pid
    record["created_at"] = time.time()
    record["run_count"]  = 0
    _projects[pid] = record
    logger.info(f"[API] Project created: {body.name} id={pid}")
    return record


@app.get("/projects/{proj_id}", tags=["Projects"])
async def get_project(proj_id: str):
    if proj_id not in _projects:
        raise HTTPException(404, f"Project '{proj_id}' not found")
    return _projects[proj_id]


@app.delete("/projects/{proj_id}", tags=["Projects"])
async def delete_project(proj_id: str):
    if proj_id not in _projects:
        raise HTTPException(404, f"Project '{proj_id}' not found")
    del _projects[proj_id]
    return {"deleted": proj_id}


# ── Migrations ────────────────────────────────────────────────────────────────

@app.get("/migrations", tags=["Migrations"])
async def list_migrations(
    project_id: Optional[str] = Query(None),
    status:     Optional[str] = Query(None),
    limit:      int           = Query(50, ge=1, le=500),
    offset:     int           = Query(0, ge=0),
):
    runs = list(_migrations.values())
    if project_id:
        runs = [r for r in runs if r.get("project_id") == project_id]
    if status:
        runs = [r for r in runs if r.get("status") == status]
    runs.sort(key=lambda r: r.get("started_at", 0), reverse=True)
    return {
        "migrations": runs[offset: offset + limit],
        "total": len(runs),
    }


@app.post("/migrations", status_code=202, tags=["Migrations"])
async def start_migration(body: MigrationStart):
    if body.project_id not in _projects:
        raise HTTPException(400, f"Project '{body.project_id}' not found")

    run_id = str(uuid.uuid4())
    record = body.dict()
    record["run_id"]     = run_id
    record["status"]     = "queued"
    record["started_at"] = time.time()
    record["progress"]   = {"tables_done": 0, "rows_migrated": 0, "current_table": ""}
    _migrations[run_id]  = record

    # Start async background task
    asyncio.create_task(_run_migration_task(run_id, body))

    logger.info(f"[API] Migration queued: run_id={run_id} project={body.project_id}")
    return {"run_id": run_id, "status": "queued"}


@app.get("/migrations/{run_id}", tags=["Migrations"])
async def get_migration(run_id: str):
    if run_id not in _migrations:
        raise HTTPException(404, f"Migration run '{run_id}' not found")
    return _migrations[run_id]


@app.post("/migrations/{run_id}/cancel", tags=["Migrations"])
async def cancel_migration(run_id: str):
    if run_id not in _migrations:
        raise HTTPException(404, f"Migration run '{run_id}' not found")
    run = _migrations[run_id]
    if run["status"] not in ("queued", "running"):
        raise HTTPException(400, f"Cannot cancel migration in status '{run['status']}'")
    run["status"] = "cancelling"
    return {"run_id": run_id, "status": "cancelling"}


@app.post("/migrations/{run_id}/rollback", tags=["Migrations"])
async def rollback_migration(run_id: str):
    if run_id not in _migrations:
        raise HTTPException(404, f"Migration run '{run_id}' not found")
    run = _migrations[run_id]
    if run["status"] not in ("completed", "failed"):
        raise HTTPException(400, f"Cannot rollback migration in status '{run['status']}'")

    # Stub — real impl calls RollbackEngine
    run["status"] = "rolled_back"
    run["rolled_back_at"] = time.time()
    await _broadcast(run_id, {"event": "rollback", "run_id": run_id})
    logger.info(f"[API] Migration rolled back: run_id={run_id}")
    return {"run_id": run_id, "status": "rolled_back"}


# ── Schema endpoints ──────────────────────────────────────────────────────────

@app.post("/schema/profile", tags=["Schema"])
async def profile_schema(body: SchemaProfileRequest):
    if body.connection_id not in _connections:
        raise HTTPException(400, f"Connection '{body.connection_id}' not found")
    # Stub — real impl calls DataProfiler
    return {
        "connection_id": body.connection_id,
        "schema":        body.schema,
        "tables":        body.tables or ["<all>"],
        "status":        "profiled",
        "note":          "Connect DataProfiler for full stats",
    }


@app.post("/schema/compare", tags=["Schema"])
async def compare_schemas(body: SchemaCompareRequest):
    # Stub — real impl calls SchemaComparator
    return {
        "source":   body.source_schema,
        "target":   body.target_schema,
        "missing_tables":  [],
        "extra_tables":    [],
        "altered_tables":  [],
        "status":   "compared",
    }


@app.post("/schema/map", tags=["Schema"])
async def map_schemas(body: SchemaMapRequest):
    # Stub — real impl calls AutoMapper
    return {
        "source_schema": body.source_schema,
        "target_schema": body.target_schema,
        "mappings":      [],
        "confidence":    0.0,
        "status":        "mapped",
    }


@app.post("/schema/advisor", tags=["Schema"])
async def schema_advisor(body: AdvisorRequest):
    # Stub — real impl calls SchemaAdvisor
    return {
        "issues":          [],
        "recommendations": [],
        "risk_score":      0,
        "status":          "analysed",
    }


# ── Lineage ───────────────────────────────────────────────────────────────────

@app.get("/lineage/{run_id}", tags=["Lineage"])
async def get_lineage(run_id: str):
    if run_id not in _migrations:
        raise HTTPException(404, f"Migration run '{run_id}' not found")
    # Stub — real impl reads LineageTracker SQLite DB
    return {
        "run_id":   run_id,
        "nodes":    [],
        "edges":    [],
        "format":   "cytoscape",
    }


@app.get("/lineage/{run_id}/mermaid", tags=["Lineage"])
async def get_lineage_mermaid(run_id: str):
    if run_id not in _migrations:
        raise HTTPException(404, f"Migration run '{run_id}' not found")
    mermaid = "flowchart LR\n  source[(Source DB)] --> target[(Target DB)]\n"
    return {"run_id": run_id, "mermaid": mermaid}


# ── History ───────────────────────────────────────────────────────────────────

@app.get("/history", tags=["History"])
async def get_history(
    status:     Optional[str] = Query(None),
    db_type:    Optional[str] = Query(None),
    limit:      int           = Query(50, ge=1, le=1000),
    offset:     int           = Query(0, ge=0),
):
    runs = list(_migrations.values())
    if status:
        runs = [r for r in runs if r.get("status") == status]
    runs.sort(key=lambda r: r.get("started_at", 0), reverse=True)
    return {
        "history": runs[offset: offset + limit],
        "total": len(runs),
    }


@app.get("/history/{run_id}", tags=["History"])
async def get_history_item(run_id: str):
    if run_id not in _migrations:
        raise HTTPException(404, f"Run '{run_id}' not found")
    return _migrations[run_id]


# ── WebSocket ─────────────────────────────────────────────────────────────────

@app.websocket("/ws/migration/{run_id}")
async def ws_migration(websocket: WebSocket, run_id: str):
    await websocket.accept()
    _ws_clients.setdefault(run_id, []).append(websocket)
    logger.info(f"[WS] Client connected for run_id={run_id}")

    try:
        # Send current state immediately
        if run_id in _migrations:
            await websocket.send_json({
                "event":   "state",
                "run_id":  run_id,
                "payload": _migrations[run_id],
            })

        # Keep alive until migration done or client disconnects
        while True:
            try:
                data = await asyncio.wait_for(websocket.receive_text(), timeout=30)
                if data == "ping":
                    await websocket.send_text("pong")
            except asyncio.TimeoutError:
                await websocket.send_text("ping")

    except WebSocketDisconnect:
        logger.info(f"[WS] Client disconnected for run_id={run_id}")
    finally:
        clients = _ws_clients.get(run_id, [])
        if websocket in clients:
            clients.remove(websocket)


# ── Internal helpers ──────────────────────────────────────────────────────────

async def _broadcast(run_id: str, payload: dict):
    """Send a JSON message to all WS clients watching this run."""
    clients = _ws_clients.get(run_id, [])
    dead    = []
    for ws in clients:
        try:
            await ws.send_json(payload)
        except Exception:
            dead.append(ws)
    for ws in dead:
        clients.remove(ws)


async def _run_migration_task(run_id: str, body: MigrationStart):
    """Simulated async migration task (replace with real FlashMigrationEngine call)."""
    run = _migrations[run_id]
    run["status"] = "running"
    await _broadcast(run_id, {"event": "started", "run_id": run_id})

    total_tables = len(body.tables) or 5
    for i in range(total_tables):
        if run.get("status") == "cancelling":
            run["status"] = "cancelled"
            await _broadcast(run_id, {"event": "cancelled", "run_id": run_id})
            return

        table_name = body.tables[i] if i < len(body.tables) else f"table_{i+1}"
        run["progress"]["current_table"] = table_name
        await _broadcast(run_id, {
            "event":        "progress",
            "run_id":       run_id,
            "table":        table_name,
            "tables_done":  i,
            "total_tables": total_tables,
        })
        await asyncio.sleep(0.5)   # Simulate work
        run["progress"]["tables_done"]   = i + 1
        run["progress"]["rows_migrated"] += 10_000

    run["status"]      = "completed"
    run["finished_at"] = time.time()
    await _broadcast(run_id, {
        "event":   "completed",
        "run_id":  run_id,
        "payload": run,
    })
    logger.info(f"[API] Migration completed: run_id={run_id}")


# ── CDC live dashboard ────────────────────────────────────────────────────────

def _cdc_status_path() -> _Path:
    return _Path.home() / ".dbmigrate_pro" / "cdc_status.json"


def _dashboard_html_path() -> _Path:
    return _Path(__file__).resolve().parent / "static" / "cdc_dashboard.html"


@app.get("/cdc/status", tags=["CDC"])
async def cdc_status():
    """Live CDC metrics snapshot written by a running `cdc` process. Returns a
    NOT_RUNNING placeholder when no run has published a snapshot yet."""
    path = _cdc_status_path()
    if not path.exists():
        return JSONResponse({
            "status": "NOT_RUNNING",
            "project": "", "source": {}, "target": {}, "tables_tracked": [],
            "started_at": None, "runtime_seconds": 0, "initial_load": {},
            "captured_total": 0, "applied_total": 0, "lag_seconds": 0,
            "dml_by_type": {"insert": 0, "update": 0, "delete": 0,
                            "insert_pct": 0, "update_pct": 0, "delete_pct": 0},
            "top_tables": [], "all_tables": [],
            "summary": {"captured_scn": 0, "applied_scn": 0, "txns_applied": 0,
                        "failed_txns": 0, "error_count": 0, "checkpoint_time": None},
            "throughput": [], "log": [],
        })
    try:
        data = _json.loads(path.read_text(encoding="utf-8"))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"could not read CDC status: {e}")
    # The file keeps whatever status the run last wrote. A process that is
    # killed or closed never writes "STOPPED", so its final snapshot says
    # RUNNING and keeps saying it: this endpoint reported a live stream five
    # hours after the process had gone, while the table it named was not
    # replicating. Age the snapshot before serving it.
    from cdc.metrics import annotate_staleness

    return JSONResponse(annotate_staleness(data))


@app.get("/cdc", response_class=HTMLResponse, tags=["CDC"])
async def cdc_dashboard():
    """Serve the CDC monitoring dashboard (reads /cdc/status on a timer)."""
    html = _dashboard_html_path()
    if not html.exists():
        raise HTTPException(status_code=404, detail="dashboard not built")
    return FileResponse(str(html), media_type="text/html")


class CDCControl(BaseModel):
    action: str   # stop | pause | resume


def _cdc_control_path() -> _Path:
    return _Path.home() / ".dbmigrate_pro" / "cdc_control.json"


@app.post("/cdc/control", tags=["CDC"])
async def cdc_control(body: CDCControl):
    """Signal a running `cdc` process to stop/pause/resume via a control file it
    polls. No-op (still 200) if no CDC is running — the file is simply picked up
    by the next run that reads it."""
    action = (body.action or "").lower()
    if action not in ("stop", "pause", "resume"):
        raise HTTPException(status_code=400, detail="action must be stop|pause|resume")
    path = _cdc_control_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(_json.dumps({"action": action, "ts": time.time()}), encoding="utf-8")
    logger.info(f"[API] CDC control: {action}")
    return {"ok": True, "action": action}
