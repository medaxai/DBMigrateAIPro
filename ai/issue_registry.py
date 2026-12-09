"""
IssueRegistry — Self-healing migration engine.

Detects 25+ common migration issues from error messages and
automatically applies the correct fix strategy — no external AI needed.

Architecture:
  IssueDetector   → classifies raw errors into known Issue types
  FixStrategy     → describes what to do to resolve an Issue
  IssueRegistry   → maps Issue → [FixStrategy list]
  AutoFixer       → executes fix strategies, updates MigrationConfig
"""

from __future__ import annotations

import re
import traceback
from dataclasses import dataclass, field
from enum import Enum, auto
from typing import Any, Callable, Dict, List, Optional, Tuple


# ── Issue taxonomy ─────────────────────────────────────────────────────────────

class IssueType(Enum):
    # Data issues
    NULL_CONSTRAINT          = auto()
    DATA_TRUNCATION          = auto()
    TYPE_MISMATCH            = auto()
    NUMBER_OVERFLOW          = auto()
    ENCODING_ERROR           = auto()
    INVALID_DATE             = auto()
    DUPLICATE_KEY            = auto()
    LOB_CONVERSION           = auto()
    SPATIAL_TYPE             = auto()
    JSON_PARSE_ERROR         = auto()

    # Schema issues
    TABLE_NOT_FOUND          = auto()
    SCHEMA_NOT_FOUND         = auto()
    COLUMN_NOT_FOUND         = auto()
    SEQUENCE_CONFLICT        = auto()
    INDEX_CONFLICT           = auto()

    # Constraint issues
    FOREIGN_KEY_VIOLATION    = auto()
    CHECK_CONSTRAINT         = auto()

    # Performance issues
    OUT_OF_MEMORY            = auto()
    BATCH_TOO_LARGE          = auto()
    QUERY_TIMEOUT            = auto()
    CONNECTION_LOST          = auto()
    TOO_MANY_CONNECTIONS     = auto()

    # Privilege issues
    INSUFFICIENT_PRIVILEGES  = auto()
    OBJECT_LOCKED            = auto()

    # Oracle source / Autonomous Database (web sweep 2026-11-17)
    SNAPSHOT_TOO_OLD         = auto()   # ORA-01555 during a long extract
    COLUMN_LIMIT             = auto()   # > 1600 columns (23ai allows 4096)
    TLS_REQUIRED             = auto()   # ADB refuses plain TCP / wallet problems
    SUPPLEMENTAL_LOGGING     = auto()   # CDC without supplemental logging
    REDO_UNAVAILABLE         = auto()   # archived redo purged (ADB keeps 7 days)
    AUTONOMOUS_TXN_LINK      = auto()   # dblink session for an autonomous transaction failed

    # Unknown
    UNKNOWN                  = auto()


class Severity(Enum):
    LOW     = "LOW"      # warning, migration continues
    MEDIUM  = "MEDIUM"   # auto-fixable, brief pause
    HIGH    = "HIGH"     # auto-fixable, requires retry
    CRITICAL = "CRITICAL" # migration phase must stop, escalate


@dataclass
class MigrationIssue:
    """A detected migration issue."""
    issue_type:  IssueType
    severity:    Severity
    table:       Optional[str]
    column:      Optional[str]
    message:     str
    raw_error:   str
    fix_applied: Optional[str] = None
    fixed:       bool = False
    retry_count: int  = 0


@dataclass
class FixResult:
    """Result of applying a fix strategy."""
    success:     bool
    description: str
    config_changes: Dict[str, Any] = field(default_factory=dict)
    retry:       bool = True


# ── Pattern matchers ──────────────────────────────────────────────────────────

_PATTERNS: List[Tuple[IssueType, Severity, List[str]]] = [
    # Oracle-source specifics first: their messages also contain generic words.
    (IssueType.AUTONOMOUS_TXN_LINK, Severity.HIGH, [
        r"function dblink_(connect|exec)\(.*\) does not exist",
        r"dbm_atx_(open|conn)",
        r"password is required.*dblink|dblink.*password is required",
        r"could not establish connection.*dblink|dblink.*could not establish connection",
    ]),
    (IssueType.SNAPSHOT_TOO_OLD, Severity.HIGH, [
        r"ORA-01555",          # snapshot too old
        r"ORA-22924",          # snapshot too old (LOB)
        r"snapshot too old",
    ]),
    (IssueType.COLUMN_LIMIT, Severity.CRITICAL, [
        r"tables can have at most 1600 columns",
        r"target lists can have at most 1664 entries",
    ]),
    (IssueType.SUPPLEMENTAL_LOGGING, Severity.CRITICAL, [
        r"ORA-31541",          # supplemental logging is not enabled in CDB$ROOT
        r"ORA-01354",          # supplemental log data must be added
        r"supplemental log(ging)? (data )?(is )?not enabled",
    ]),
    (IssueType.REDO_UNAVAILABLE, Severity.CRITICAL, [
        r"ORA-01291",          # missing logfile
        r"ORA-01292",          # no log file has been specified
        r"ORA-01289",
        r"no redo logs cover",
    ]),
    (IssueType.TLS_REQUIRED, Severity.CRITICAL, [
        r"CERTIFICATE_VERIFY_FAILED",
        r"ORA-29024",          # certificate validation failure
        r"ORA-28759",          # failure to open file (wallet)
        r"ORA-28860",          # fatal SSL error
        r"DPY-4027",           # no configuration directory specified
        r"DPY-6005.*(ssl|tls|wallet)",
        r"wallet .* (expired|not found|cannot)",
        r"ORA-12506",          # listener rejected (ADB plain-TCP / ACL)
    ]),
    # NULL / NOT NULL
    (IssueType.NULL_CONSTRAINT, Severity.HIGH, [
        r"null value in column .* violates not-null constraint",
        r"column .* cannot be null",
        r"ORA-01400",          # cannot insert NULL
        r"NOT NULL constraint failed",
    ]),

    # Truncation
    (IssueType.DATA_TRUNCATION, Severity.HIGH, [
        r"value too long for type character varying",
        r"string or binary data would be truncated",
        r"ORA-12899",          # value too large for column
        r"data too long for column",
        r"Data truncated",
    ]),

    # Type mismatch
    (IssueType.TYPE_MISMATCH, Severity.HIGH, [
        r"invalid input syntax for type",
        r"column .* is of type .* but expression is of type",
        r"ORA-01722",          # invalid number
        r"cannot cast",
        r"Incorrect .* value",
        r"incompatible types",
    ]),

    # Number overflow
    (IssueType.NUMBER_OVERFLOW, Severity.MEDIUM, [
        r"numeric field overflow",
        r"out of range for type",
        r"ORA-01426",          # numeric overflow
        r"Arithmetic overflow",
    ]),

    # Encoding
    (IssueType.ENCODING_ERROR, Severity.MEDIUM, [
        r"invalid byte sequence for encoding",
        r"codec can't decode",
        r"UnicodeDecodeError",
        r"character encoding",
        r"ORA-24340",
        r"invalid multibyte character",
    ]),

    # Invalid date
    (IssueType.INVALID_DATE, Severity.MEDIUM, [
        r"invalid input syntax for type (date|timestamp)",
        r"date .* out of range",
        r"date/time field value out of range",   # PostgreSQL: year 0
        r"ORA-01858",          # non-numeric character found where numeric expected
        r"Incorrect datetime value",
    ]),

    # Duplicate key
    (IssueType.DUPLICATE_KEY, Severity.MEDIUM, [
        r"duplicate key value violates unique constraint",
        r"Violation of PRIMARY KEY constraint",
        r"ORA-00001",          # unique constraint violated
        r"Duplicate entry .* for key",
    ]),

    # LOB
    (IssueType.LOB_CONVERSION, Severity.MEDIUM, [
        r"LOB variable no longer valid",
        r"lob error",
        r"cannot read LOB",
        r"ORA-22920",
        r"ORA-22922",
    ]),

    # Spatial
    (IssueType.SPATIAL_TYPE, Severity.MEDIUM, [
        r"SDO_GEOMETRY",
        r"geometry type",
        r"PostGIS",
        r"spatial",
    ]),

    # JSON
    (IssueType.JSON_PARSE_ERROR, Severity.LOW, [
        r"invalid input syntax for type json",
        r"JSON parse error",
    ]),

    # Schema/Table not found
    (IssueType.SCHEMA_NOT_FOUND, Severity.HIGH, [
        r"schema .* does not exist",
        r"no schema has been selected",
        r"invalid schema name",
    ]),
    (IssueType.TABLE_NOT_FOUND, Severity.HIGH, [
        r"relation .* does not exist",
        r"table .* not found",
        r"ORA-00942",          # table or view does not exist
        r"Invalid object name",
    ]),

    # Sequence conflict
    (IssueType.SEQUENCE_CONFLICT, Severity.LOW, [
        r"sequence .* already exists",
        r"nextval of sequence",
    ]),

    # Index conflict
    (IssueType.INDEX_CONFLICT, Severity.LOW, [
        r"index .* already exists",
        r"relation .* already exists",
    ]),

    # Foreign key violation
    (IssueType.FOREIGN_KEY_VIOLATION, Severity.HIGH, [
        r"violates foreign key constraint",
        r"foreign key constraint .* fails",
        r"ORA-02291",
        r"ORA-02292",
        r"The INSERT statement conflicted with the FOREIGN KEY",
    ]),

    # Check constraint
    (IssueType.CHECK_CONSTRAINT, Severity.MEDIUM, [
        r"violates check constraint",
        r"ORA-02290",
        r"conflicted with the CHECK constraint",
    ]),

    # Performance
    (IssueType.OUT_OF_MEMORY, Severity.CRITICAL, [
        r"out of memory",
        r"MemoryError",
        r"ORA-04031",
        r"insufficient memory",
        r"Cannot allocate memory",
    ]),
    (IssueType.BATCH_TOO_LARGE, Severity.HIGH, [
        r"batch .* too large",
        r"statement is too large",
        r"parameter .* limit exceeded",
    ]),
    (IssueType.QUERY_TIMEOUT, Severity.HIGH, [
        r"statement timeout",
        r"query timeout",
        r"connection timed out",
        r"ORA-01013",          # user requested cancel of current operation
        r"Lock wait timeout",
    ]),
    (IssueType.CONNECTION_LOST, Severity.CRITICAL, [
        r"connection .* closed",
        r"broken pipe",
        r"connection reset",
        r"server closed the connection",
        r"ORA-03113",          # end-of-file on communication channel
        r"ORA-03114",
        r"Lost connection",
    ]),
    (IssueType.TOO_MANY_CONNECTIONS, Severity.HIGH, [
        r"too many connections",
        r"remaining connection slots are reserved",
        r"ORA-00018",
        r"maximum number of connections reached",
    ]),

    # Privileges
    (IssueType.INSUFFICIENT_PRIVILEGES, Severity.CRITICAL, [
        r"permission denied",
        r"insufficient privilege",
        r"ORA-01031",
        r"Access denied for user",
        r"does not have INSERT privilege",
    ]),
    (IssueType.OBJECT_LOCKED, Severity.HIGH, [
        r"deadlock detected",
        r"could not obtain lock",
        r"ORA-00060",          # deadlock
        r"lock timeout exceeded",
    ]),
]


# ── IssueDetector ─────────────────────────────────────────────────────────────

class IssueDetector:
    """Classifies raw exception/error strings into MigrationIssue objects."""

    def detect(self, error: Exception, table: str = None,
               column: str = None) -> MigrationIssue:
        raw = str(error) + " " + (traceback.format_exc() or "")
        raw_lower = raw.lower()

        for issue_type, severity, patterns in _PATTERNS:
            for pat in patterns:
                if re.search(pat, raw_lower, re.IGNORECASE):
                    col = column or self._extract_column(raw)
                    return MigrationIssue(
                        issue_type=issue_type,
                        severity=severity,
                        table=table,
                        column=col,
                        message=self._human_message(issue_type, table, col, raw),
                        raw_error=raw[:500],
                    )

        return MigrationIssue(
            issue_type=IssueType.UNKNOWN,
            severity=Severity.HIGH,
            table=table,
            column=column,
            message=f"Unexpected error during migration of {table or 'unknown table'}",
            raw_error=raw[:500],
        )

    def _extract_column(self, raw: str) -> Optional[str]:
        m = re.search(r'column "([^"]+)"', raw)
        if m: return m.group(1)
        m = re.search(r"column '([^']+)'", raw)
        if m: return m.group(1)
        return None

    def _human_message(self, t: IssueType, table, col, raw) -> str:
        loc = f" in {table}" + (f".{col}" if col else "") if table else ""
        msgs = {
            IssueType.NULL_CONSTRAINT:       f"NULL value not allowed{loc}",
            IssueType.DATA_TRUNCATION:       f"Data too long for column{loc}",
            IssueType.TYPE_MISMATCH:         f"Data type incompatible{loc}",
            IssueType.NUMBER_OVERFLOW:       f"Number value out of range{loc}",
            IssueType.ENCODING_ERROR:        f"Character encoding issue{loc}",
            IssueType.INVALID_DATE:          f"Invalid date/timestamp value{loc}",
            IssueType.DUPLICATE_KEY:         f"Duplicate key violation{loc}",
            IssueType.LOB_CONVERSION:        f"LOB/CLOB conversion error{loc}",
            IssueType.SPATIAL_TYPE:          f"Spatial geometry type issue{loc}",
            IssueType.JSON_PARSE_ERROR:      f"Invalid JSON data{loc}",
            IssueType.TABLE_NOT_FOUND:       f"Table not found{loc}",
            IssueType.SCHEMA_NOT_FOUND:      f"Schema not found{loc}",
            IssueType.COLUMN_NOT_FOUND:      f"Column not found{loc}",
            IssueType.SEQUENCE_CONFLICT:     f"Sequence already exists{loc}",
            IssueType.INDEX_CONFLICT:        f"Index already exists{loc}",
            IssueType.FOREIGN_KEY_VIOLATION: f"Foreign key constraint failed{loc}",
            IssueType.CHECK_CONSTRAINT:      f"Check constraint violation{loc}",
            IssueType.OUT_OF_MEMORY:         f"Out of memory{loc}",
            IssueType.BATCH_TOO_LARGE:       f"Batch size too large{loc}",
            IssueType.QUERY_TIMEOUT:         f"Query timed out{loc}",
            IssueType.CONNECTION_LOST:       f"Database connection lost{loc}",
            IssueType.TOO_MANY_CONNECTIONS:  f"Too many database connections{loc}",
            IssueType.INSUFFICIENT_PRIVILEGES: f"Insufficient privileges{loc}",
            IssueType.OBJECT_LOCKED:         f"Object locked / deadlock{loc}",
            IssueType.SNAPSHOT_TOO_OLD:      f"Oracle snapshot too old (ORA-01555) during extraction{loc}",
            IssueType.COLUMN_LIMIT:          f"Table exceeds PostgreSQL's 1,600-column limit{loc}",
            IssueType.TLS_REQUIRED:          f"Oracle connection needs TCPS / a valid wallet{loc}",
            IssueType.SUPPLEMENTAL_LOGGING:  f"Supplemental logging not enabled on the Oracle source{loc}",
            IssueType.REDO_UNAVAILABLE:      f"Required archived redo is no longer available{loc}",
            IssueType.AUTONOMOUS_TXN_LINK:   f"Autonomous-transaction session (dblink) could not run{loc}",
        }
        return msgs.get(t, f"Migration error{loc}")


# ── AutoFixer ─────────────────────────────────────────────────────────────────

class AutoFixer:
    """
    Applies automatic fix strategies for detected issues.
    Each fix updates the migration config and returns whether to retry.
    """

    def fix(self, issue: MigrationIssue, config: dict,
            target_connector=None, target_schema: str = "") -> FixResult:
        """
        Apply the best fix for this issue.
        Returns FixResult with config_changes to apply before retry.
        """
        handler = self._HANDLERS.get(issue.issue_type, self._fix_unknown)
        try:
            result = handler(self, issue, config, target_connector, target_schema)
            if result.success:
                issue.fix_applied = result.description
                issue.fixed = True
            return result
        except Exception as e:
            return FixResult(
                success=False,
                description=f"Auto-fix failed: {e}",
                retry=False
            )

    # ── Fix handlers ──────────────────────────────────────────────────────────

    def _fix_null_constraint(self, issue, config, tgt, schema):
        """Make the problematic column nullable on target."""
        if tgt and issue.table and issue.column:
            try:
                tgt.fetchone(
                    f"ALTER TABLE {schema}.{issue.table} "
                    f"ALTER COLUMN {issue.column} DROP NOT NULL"
                )
                return FixResult(
                    success=True,
                    description=f"Made {issue.column} nullable on {issue.table}",
                    config_changes={},
                    retry=True
                )
            except Exception:
                pass
        return FixResult(
            success=True,
            description="Enabling NULL coercion (empty strings → NULL)",
            config_changes={"coerce_nulls": True},
            retry=True
        )

    def _fix_data_truncation(self, issue, config, tgt, schema):
        """Expand VARCHAR column size to TEXT on target."""
        if tgt and issue.table and issue.column:
            try:
                tgt.fetchone(
                    f"ALTER TABLE {schema}.{issue.table} "
                    f"ALTER COLUMN {issue.column} TYPE TEXT"
                )
                return FixResult(
                    success=True,
                    description=f"Expanded {issue.column} to TEXT on {issue.table}",
                    retry=True
                )
            except Exception:
                pass
        return FixResult(
            success=True,
            description="Enabling string truncation mode",
            config_changes={"truncate_strings": True},
            retry=True
        )

    def _fix_type_mismatch(self, issue, config, tgt, schema):
        """Enable loose type casting."""
        return FixResult(
            success=True,
            description="Enabling loose type casting (values cast to TEXT if type fails)",
            config_changes={"loose_type_cast": True},
            retry=True
        )

    def _fix_number_overflow(self, issue, config, tgt, schema):
        """Expand numeric column precision on target."""
        if tgt and issue.table and issue.column:
            try:
                tgt.fetchone(
                    f"ALTER TABLE {schema}.{issue.table} "
                    f"ALTER COLUMN {issue.column} TYPE NUMERIC"
                )
                return FixResult(
                    success=True,
                    description=f"Expanded {issue.column} to NUMERIC on {issue.table}",
                    retry=True
                )
            except Exception:
                pass
        return FixResult(
            success=True,
            description="Enabling numeric overflow coercion (cap at max)",
            config_changes={"coerce_overflow": True},
            retry=True
        )

    def _fix_encoding_error(self, issue, config, tgt, schema):
        """Force UTF-8 encoding with error replacement."""
        return FixResult(
            success=True,
            description="Forcing UTF-8 encoding with invalid character replacement",
            config_changes={"encoding": "utf-8", "encoding_errors": "replace"},
            retry=True
        )

    def _fix_invalid_date(self, issue, config, tgt, schema):
        """Replace invalid dates with NULL."""
        return FixResult(
            success=True,
            description="Replacing invalid date values with NULL",
            config_changes={"invalid_date_as_null": True},
            retry=True
        )

    def _fix_duplicate_key(self, issue, config, tgt, schema):
        """Switch to INSERT ON CONFLICT DO NOTHING (upsert mode)."""
        return FixResult(
            success=True,
            description="Switching to UPSERT mode (ON CONFLICT DO NOTHING)",
            config_changes={"on_conflict": "ignore"},
            retry=True
        )

    def _fix_lob_conversion(self, issue, config, tgt, schema):
        """Reduce batch size and switch to text-mode LOB reading."""
        old_batch = config.get("batch_size", 50_000)
        new_batch = max(500, old_batch // 10)
        return FixResult(
            success=True,
            description=f"LOB mode: reduced batch to {new_batch}, reading LOBs as text",
            config_changes={"batch_size": new_batch, "lob_as_text": True},
            retry=True
        )

    def _fix_spatial_type(self, issue, config, tgt, schema):
        """Convert spatial to WKT text if PostGIS not available."""
        return FixResult(
            success=True,
            description="Spatial columns: converting SDO_GEOMETRY to WKT text",
            config_changes={"spatial_as_wkt": True},
            retry=True
        )

    def _fix_json_parse(self, issue, config, tgt, schema):
        """Store invalid JSON as text."""
        return FixResult(
            success=True,
            description="Storing malformed JSON as TEXT instead of JSONB",
            config_changes={"json_as_text": True},
            retry=True
        )

    def _fix_schema_not_found(self, issue, config, tgt, schema):
        """Auto-create the missing schema."""
        if tgt:
            try:
                tgt.fetchone(f"CREATE SCHEMA IF NOT EXISTS {schema}")
                return FixResult(
                    success=True,
                    description=f"Created schema '{schema}' on target",
                    retry=True
                )
            except Exception as e:
                return FixResult(success=False, description=str(e), retry=False)
        return FixResult(success=False, description="No target connector available", retry=False)

    def _fix_table_not_found(self, issue, config, tgt, schema):
        """Table will be re-created; trigger schema migration step."""
        return FixResult(
            success=True,
            description=f"Table {issue.table} missing on target — will re-create DDL",
            config_changes={"recreate_table": issue.table},
            retry=True
        )

    def _fix_sequence_conflict(self, issue, config, tgt, schema):
        """Drop and recreate conflicting sequence."""
        if tgt and issue.table:
            try:
                seq_name = f"{issue.table}_seq"
                tgt.fetchone(f"DROP SEQUENCE IF EXISTS {schema}.{seq_name}")
                return FixResult(
                    success=True,
                    description=f"Dropped conflicting sequence {seq_name}",
                    retry=True
                )
            except Exception:
                pass
        return FixResult(
            success=True,
            description="Skipping sequence conflict (sequence already correct)",
            config_changes={"skip_sequences": True},
            retry=True
        )

    def _fix_index_conflict(self, issue, config, tgt, schema):
        """Drop conflicting index before recreating."""
        return FixResult(
            success=True,
            description="Dropping and re-creating conflicting index",
            config_changes={"drop_existing_indexes": True},
            retry=True
        )

    def _fix_foreign_key_violation(self, issue, config, tgt, schema):
        """Disable all FK constraints on target, re-enable after load."""
        if tgt:
            try:
                tgt.fetchone(f"SET session_replication_role = replica")
                return FixResult(
                    success=True,
                    description="Disabled FK checks on target (session_replication_role=replica)",
                    config_changes={"fk_disabled": True},
                    retry=True
                )
            except Exception:
                pass
        return FixResult(
            success=True,
            description="Enabling FK-deferred mode for bulk load",
            config_changes={"defer_fk": True},
            retry=True
        )

    def _fix_check_constraint(self, issue, config, tgt, schema):
        """Temporarily disable check constraints."""
        return FixResult(
            success=True,
            description="Disabling check constraints for bulk load (re-enabled after)",
            config_changes={"disable_checks": True},
            retry=True
        )

    def _fix_out_of_memory(self, issue, config, tgt, schema):
        """Drastically reduce batch size and workers."""
        old_batch = config.get("batch_size", 50_000)
        old_workers = config.get("workers", 8)
        new_batch   = max(1_000, old_batch // 4)
        new_workers = max(1, old_workers // 2)
        return FixResult(
            success=True,
            description=f"OOM: reduced batch {old_batch}→{new_batch}, workers {old_workers}→{new_workers}",
            config_changes={"batch_size": new_batch, "workers": new_workers},
            retry=True
        )

    def _fix_batch_too_large(self, issue, config, tgt, schema):
        old_batch = config.get("batch_size", 50_000)
        new_batch = max(5_000, old_batch // 2)
        return FixResult(
            success=True,
            description=f"Reduced batch size: {old_batch} → {new_batch}",
            config_changes={"batch_size": new_batch},
            retry=True
        )

    def _fix_query_timeout(self, issue, config, tgt, schema):
        """Reduce batch size and increase statement timeout."""
        old_batch = config.get("batch_size", 50_000)
        new_batch = max(5_000, old_batch // 2)
        return FixResult(
            success=True,
            description=f"Timeout: reduced batch to {new_batch}, increasing statement_timeout",
            config_changes={"batch_size": new_batch, "statement_timeout": 3600},
            retry=True
        )

    def _fix_connection_lost(self, issue, config, tgt, schema):
        """Mark for reconnect and retry."""
        return FixResult(
            success=True,
            description="Connection lost — will reconnect and retry from checkpoint",
            config_changes={"reconnect": True},
            retry=True
        )

    def _fix_too_many_connections(self, issue, config, tgt, schema):
        """Reduce worker count to free up connections."""
        old_workers = config.get("workers", 8)
        new_workers = max(1, old_workers // 2)
        return FixResult(
            success=True,
            description=f"Too many connections: reduced workers {old_workers} → {new_workers}",
            config_changes={"workers": new_workers},
            retry=True
        )

    def _fix_insufficient_privileges(self, issue, config, tgt, schema):
        """Cannot auto-fix — surface the exact grant needed."""
        grants_needed = {
            "oracle":   "GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO migration_user",
            "postgres": "GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO migration_user",
            "mysql":    "GRANT SELECT ON {schema}.* TO 'migration_user'@'%'",
            "mssql":    "GRANT SELECT ON SCHEMA::{schema} TO migration_user",
        }
        return FixResult(
            success=False,
            description=(
                f"Insufficient privileges — manual fix required.\n"
                f"Run: {grants_needed.get(config.get('source_type','oracle'))}"
            ),
            retry=False
        )

    def _fix_object_locked(self, issue, config, tgt, schema):
        """Wait and retry for deadlock/lock timeout."""
        import time
        time.sleep(2)
        return FixResult(
            success=True,
            description="Lock detected — waited 2s and will retry",
            config_changes={},
            retry=True
        )

    def _fix_snapshot_too_old(self, issue, config, tgt, schema):
        """Shorter queries need less undo: smaller chunks, fewer parallel scans."""
        old_batch = config.get("batch_size", 50_000)
        old_workers = config.get("workers", 8)
        new_batch = max(5_000, old_batch // 2)
        new_workers = max(1, old_workers // 2)
        return FixResult(
            success=True,
            description=(f"ORA-01555: chunks {old_batch}→{new_batch}, workers "
                         f"{old_workers}→{new_workers} so each read finishes inside undo "
                         f"retention. If it recurs, raise UNDO_RETENTION to the load time "
                         f"or avoid heavy DML on the table during the load."),
            config_changes={"batch_size": new_batch, "workers": new_workers},
            retry=True,
        )

    def _fix_column_limit(self, issue, config, tgt, schema):
        return FixResult(
            success=False,
            description=("PostgreSQL allows at most 1,600 columns per table (Oracle 23ai/26ai "
                         "with MAX_COLUMNS=EXTENDED allows 4,096). Split the table vertically "
                         "(1:1 side table on the primary key) or move sparse columns into jsonb."),
            retry=False,
        )

    def _fix_tls_required(self, issue, config, tgt, schema):
        """Autonomous Database refuses plain TCP: try TCPS once, then explain wallets."""
        ep = dict(config.get("source_extra_params") or {})
        if str(ep.get("protocol", "")).lower() != "tcps" and not ep.get("config_dir"):
            ep["protocol"] = "tcps"
            return FixResult(
                success=True,
                description="Retrying the Oracle connection over TCPS (Autonomous Database "
                            "refuses plain TCP; port is usually 1522)",
                config_changes={"source_extra_params": ep},
                retry=True,
            )
        return FixResult(
            success=False,
            description=("TLS still fails. For a wallet (mTLS) connection give config_dir "
                         "(unzipped wallet with tnsnames.ora + ewallet.pem), wallet_password "
                         "and the TNS alias (e.g. mydb_high); wallets expire — download a "
                         "fresh one if it is older than its validity period."),
            retry=False,
        )

    def _fix_supplemental_logging(self, issue, config, tgt, schema):
        return FixResult(
            success=False,
            description=("Enable supplemental logging before CDC. On-premises: ALTER DATABASE "
                         "ADD SUPPLEMENTAL LOG DATA; Autonomous Database (as ADMIN): ALTER "
                         "PLUGGABLE DATABASE ADD SUPPLEMENTAL LOG DATA (not available on "
                         "Always Free). Then per table: ALTER TABLE t ADD SUPPLEMENTAL LOG "
                         "DATA (ALL) COLUMNS. Run `main.py cdc-preflight` to confirm."),
            retry=False,
        )

    def _fix_redo_unavailable(self, issue, config, tgt, schema):
        return FixResult(
            success=False,
            description=("The redo CDC needs has been purged (Autonomous Database keeps "
                         "archived redo 7 days). Restart with a fresh initial load and start "
                         "CDC from that load's SCN; keep CDC outages shorter than retention."),
            retry=False,
        )

    def _fix_autonomous_txn_link(self, issue, config, tgt, schema):
        raw = (issue.raw_error or "").lower()
        if "does not exist" in raw and "dblink_" in raw:
            how = ("Install the extension on the target as a privileged user: "
                   "CREATE EXTENSION dblink;")
        else:
            how = ("The second session could not log in. Create a dblink foreign server "
                   "with a user mapping (CREATE SERVER dbm_atx FOREIGN DATA WRAPPER dblink_fdw "
                   "OPTIONS (host '...', dbname '...'); CREATE USER MAPPING FOR <role> SERVER "
                   "dbm_atx OPTIONS (user '...', password '...')) and point the wrappers at it: "
                   "ALTER DATABASE <db> SET dbmigrate.atx_conn = 'dbm_atx';")
        return FixResult(
            success=False,
            description="Converted PRAGMA AUTONOMOUS_TRANSACTION routines run their body in a "
                        "second session through dblink. " + how,
            retry=False,
        )

    def _fix_unknown(self, issue, config, tgt, schema):
        """Generic fallback: reduce batch and retry once."""
        old_batch = config.get("batch_size", 50_000)
        new_batch = max(5_000, old_batch // 2)
        issue.retry_count = issue.retry_count + 1
        if issue.retry_count > 3:
            return FixResult(
                success=False,
                description="Max retries exceeded — skipping table",
                retry=False
            )
        return FixResult(
            success=True,
            description=f"Unknown error — reduced batch to {new_batch} and retrying",
            config_changes={"batch_size": new_batch},
            retry=True
        )

    # ── Handler dispatch table ─────────────────────────────────────────────────

    _HANDLERS: Dict[IssueType, Callable] = {
        IssueType.NULL_CONSTRAINT:          _fix_null_constraint,
        IssueType.DATA_TRUNCATION:          _fix_data_truncation,
        IssueType.TYPE_MISMATCH:            _fix_type_mismatch,
        IssueType.NUMBER_OVERFLOW:          _fix_number_overflow,
        IssueType.ENCODING_ERROR:           _fix_encoding_error,
        IssueType.INVALID_DATE:             _fix_invalid_date,
        IssueType.DUPLICATE_KEY:            _fix_duplicate_key,
        IssueType.LOB_CONVERSION:           _fix_lob_conversion,
        IssueType.SPATIAL_TYPE:             _fix_spatial_type,
        IssueType.JSON_PARSE_ERROR:         _fix_json_parse,
        IssueType.SCHEMA_NOT_FOUND:         _fix_schema_not_found,
        IssueType.TABLE_NOT_FOUND:          _fix_table_not_found,
        IssueType.SEQUENCE_CONFLICT:        _fix_sequence_conflict,
        IssueType.INDEX_CONFLICT:           _fix_index_conflict,
        IssueType.FOREIGN_KEY_VIOLATION:    _fix_foreign_key_violation,
        IssueType.CHECK_CONSTRAINT:         _fix_check_constraint,
        IssueType.OUT_OF_MEMORY:            _fix_out_of_memory,
        IssueType.BATCH_TOO_LARGE:          _fix_batch_too_large,
        IssueType.QUERY_TIMEOUT:            _fix_query_timeout,
        IssueType.CONNECTION_LOST:          _fix_connection_lost,
        IssueType.TOO_MANY_CONNECTIONS:     _fix_too_many_connections,
        IssueType.INSUFFICIENT_PRIVILEGES:  _fix_insufficient_privileges,
        IssueType.OBJECT_LOCKED:            _fix_object_locked,
        IssueType.SNAPSHOT_TOO_OLD:         _fix_snapshot_too_old,
        IssueType.COLUMN_LIMIT:             _fix_column_limit,
        IssueType.TLS_REQUIRED:             _fix_tls_required,
        IssueType.SUPPLEMENTAL_LOGGING:     _fix_supplemental_logging,
        IssueType.REDO_UNAVAILABLE:         _fix_redo_unavailable,
        IssueType.AUTONOMOUS_TXN_LINK:      _fix_autonomous_txn_link,
        IssueType.UNKNOWN:                  _fix_unknown,
    }
