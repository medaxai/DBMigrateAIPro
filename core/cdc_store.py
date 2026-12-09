"""
CDCSessionStore — Persist CDC sessions to disk so they can be
restarted / resumed after the application is closed and reopened.

Sessions are stored in ~/DBMigratePro/cdc_sessions.json.

Each session captures full connection details, table map, last known SCN,
and status (running / paused / stopped / completed / error).
"""
from __future__ import annotations

import json
import uuid
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Dict, List, Optional

from loguru import logger


# ── Enums ────────────────────────────────────────────────────────────────────

class CDCSessionStatus(Enum):
    RUNNING   = "running"
    PAUSED    = "paused"
    STOPPED   = "stopped"
    COMPLETED = "completed"
    ERROR     = "error"


# ── Session dataclass ────────────────────────────────────────────────────────

@dataclass
class CDCSession:
    """One persisted CDC replication session."""
    id:             str
    name:           str                        # human label, e.g. "Oracle HR → PG"
    source_db_type: str                        # oracle | mysql | postgres
    target_db_type: str                        # postgres
    source_config:  dict                       # connection dict
    target_config:  dict                       # connection dict
    source_schema:  str            = ""
    target_schema:  str            = ""
    table_map:      dict           = field(default_factory=dict)
    status:         CDCSessionStatus = CDCSessionStatus.STOPPED
    last_scn:       Optional[int]  = None      # resume point
    total_events:   int            = 0
    error_message:  str            = ""
    created_at:     str            = ""
    updated_at:     str            = ""
    stopped_at:     str            = ""

    def to_dict(self) -> dict:
        d = asdict(self)
        d["status"] = self.status.value
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "CDCSession":
        d = dict(d)
        d["status"] = CDCSessionStatus(d.get("status", "stopped"))
        # Drop unknown keys
        valid = cls.__dataclass_fields__
        return cls(**{k: v for k, v in d.items() if k in valid})


# ── Store ────────────────────────────────────────────────────────────────────

class CDCSessionStore:
    """
    CRUD manager for CDC sessions with JSON file persistence.

    Usage::

        store = CDCSessionStore()
        session = store.save_session(
            name="Oracle HR → PG",
            source_db_type="oracle",
            ...
        )
        store.update_status(session.id, CDCSessionStatus.RUNNING)
        sessions = store.list_sessions()
    """

    DEFAULT_PATH = Path.home() / "DBMigratePro" / "cdc_sessions.json"

    def __init__(self, path: Optional[Path] = None) -> None:
        self._path = Path(path) if path else self.DEFAULT_PATH
        self._sessions: Dict[str, CDCSession] = {}
        self._load()

    # ── Create / Update ─────────────────────────────────────────────────────

    def save_session(
        self,
        name: str,
        source_db_type: str,
        target_db_type: str,
        source_config: dict,
        target_config: dict,
        source_schema: str = "",
        target_schema: str = "",
        table_map: dict = None,
        status: CDCSessionStatus = CDCSessionStatus.STOPPED,
        last_scn: int = None,
        session_id: str = None,
    ) -> CDCSession:
        """Create or update a CDC session."""
        now = datetime.now(timezone.utc).isoformat()
        sid = session_id or uuid.uuid4().hex[:12]

        existing = self._sessions.get(sid)
        if existing:
            # Update existing
            existing.name = name
            existing.source_config = source_config
            existing.target_config = target_config
            existing.source_schema = source_schema
            existing.target_schema = target_schema
            existing.table_map = table_map or existing.table_map
            existing.status = status
            existing.last_scn = last_scn if last_scn is not None else existing.last_scn
            existing.updated_at = now
            if status in (CDCSessionStatus.STOPPED, CDCSessionStatus.ERROR,
                          CDCSessionStatus.COMPLETED):
                existing.stopped_at = now
            self._save()
            return existing

        session = CDCSession(
            id=sid,
            name=name,
            source_db_type=source_db_type,
            target_db_type=target_db_type,
            source_config=self._sanitize_config(source_config),
            target_config=self._sanitize_config(target_config),
            source_schema=source_schema,
            target_schema=target_schema,
            table_map=table_map or {},
            status=status,
            last_scn=last_scn,
            created_at=now,
            updated_at=now,
        )
        self._sessions[sid] = session
        self._save()
        logger.info(f"CDC session saved: {name} ({sid})")
        return session

    def update_status(
        self,
        session_id: str,
        status: CDCSessionStatus,
        last_scn: int = None,
        total_events: int = None,
        error_message: str = "",
    ) -> Optional[CDCSession]:
        """Update a session's status and optional fields."""
        session = self._sessions.get(session_id)
        if session is None:
            return None
        session.status = status
        session.updated_at = datetime.now(timezone.utc).isoformat()
        if last_scn is not None:
            session.last_scn = last_scn
        if total_events is not None:
            session.total_events = total_events
        if error_message:
            session.error_message = error_message
        if status in (CDCSessionStatus.STOPPED, CDCSessionStatus.ERROR,
                      CDCSessionStatus.COMPLETED):
            session.stopped_at = session.updated_at
        self._save()
        return session

    def delete_session(self, session_id: str) -> None:
        """Remove a session permanently."""
        self._sessions.pop(session_id, None)
        self._save()

    # ── Query ───────────────────────────────────────────────────────────────

    def list_sessions(
        self, status: Optional[CDCSessionStatus] = None
    ) -> List[CDCSession]:
        """Return all sessions, optionally filtered by status."""
        sessions = list(self._sessions.values())
        if status is not None:
            sessions = [s for s in sessions if s.status == status]
        sessions.sort(key=lambda s: s.updated_at or s.created_at, reverse=True)
        return sessions

    def get_session(self, session_id: str) -> Optional[CDCSession]:
        return self._sessions.get(session_id)

    # ── Persistence ─────────────────────────────────────────────────────────

    def _load(self) -> None:
        if not self._path.exists():
            self._sessions = {}
            return
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
            self._sessions = {
                s["id"]: CDCSession.from_dict(s)
                for s in raw.get("sessions", [])
            }
            logger.debug(f"Loaded {len(self._sessions)} CDC sessions from {self._path}")
        except Exception as exc:
            logger.error(f"Failed to load CDC sessions: {exc}")
            self._sessions = {}

    def _save(self) -> None:
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "version": 1,
                "sessions": [s.to_dict() for s in self._sessions.values()],
            }
            self._path.write_text(
                json.dumps(payload, indent=2, ensure_ascii=False, default=str),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.error(f"Failed to save CDC sessions: {exc}")

    @staticmethod
    def _sanitize_config(cfg: dict) -> dict:
        """Strip password from persisted config (user re-enters on restart)."""
        safe = dict(cfg)
        if "password" in safe:
            safe["password"] = "***"
        return safe
