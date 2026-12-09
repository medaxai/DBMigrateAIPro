"""
Schema Assessor — scans ALL objects under a schema and generates a
comprehensive 12-section HTML assessment report.

Supported sources: Oracle, PostgreSQL, MySQL, MSSQL (auto-detected).
Report saved to:   <software_dir>/reports/assessment_<schema>_<timestamp>.html
"""
from __future__ import annotations

import html
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import List, Optional

from loguru import logger


# ── Report data model ─────────────────────────────────────────────────────

@dataclass
class TableInfo:
    name: str
    row_count: int = 0
    size_bytes: int = 0
    column_count: int = 0
    pk_columns: List[str] = field(default_factory=list)
    fk_count: int = 0
    index_count: int = 0
    trigger_count: int = 0
    check_count: int = 0
    unique_count: int = 0
    lob_bytes: int = 0       # LOB segments (included in size_bytes)


@dataclass
class CodeObject:
    name: str
    obj_type: str          # PROCEDURE, FUNCTION, PACKAGE, TRIGGER
    line_count: int = 0
    complexity: str = "SIMPLE"   # SIMPLE, MEDIUM, COMPLEX
    has_dynamic_sql: bool = False
    has_dbms_calls: bool = False
    has_cursors: bool = False
    has_autonomous_tx: bool = False
    auto_convertible: bool = True
    warnings: list = field(default_factory=list)


@dataclass
class ManualItem:
    category: str    # CODE, SCHEMA, DATA, SECURITY, PERFORMANCE
    severity: str    # CRITICAL, HIGH, MEDIUM, INFO
    object_name: str
    description: str
    recommendation: str


@dataclass
class IndexInfo:
    name: str
    table_name: str
    index_type: str   # NORMAL, BITMAP, FUNCTION-BASED, UNIQUE
    column_count: int = 1
    is_unique: bool = False
    status: str = "VALID"


@dataclass
class UserInfo:
    username: str
    status: str = "OPEN"
    has_dba: bool = False
    privilege_count: int = 0


@dataclass
class AssessmentReport:
    schema: str
    source_db_type: str
    source_host: str
    generated_at: str
    elapsed_sec: float = 0.0

    # Target info
    target_db_type: str = "postgres"
    db_version: str = ""
    db_edition: str = ""
    total_db_size_gb: float = 0.0
    complexity: str = "MEDIUM"      # LOW / MEDIUM / HIGH
    risk_level: str = "MEDIUM"      # LOW / MEDIUM / HIGH / CRITICAL
    migration_type: str = ""        # Homogeneous / Heterogeneous
    recommended_strategy: str = ""  # BULK_LOAD / CDC / PARALLEL_BULK
    downtime_expectation: str = ""  # Online (CDC) / Offline (bulk)

    # Core inventory
    tables: List[TableInfo] = field(default_factory=list)
    views: List[str] = field(default_factory=list)
    procedures: List[str] = field(default_factory=list)
    functions: List[str] = field(default_factory=list)
    packages: List[str] = field(default_factory=list)
    sequences: List[str] = field(default_factory=list)
    triggers: List[str] = field(default_factory=list)
    synonyms: List[str] = field(default_factory=list)

    # Data-type distribution: {oracle_type: count}
    type_distribution: dict = field(default_factory=dict)
    # Type mapping: {source_type: target_type}
    type_mapping: dict = field(default_factory=dict)
    # Issues / warnings
    issues: List[str] = field(default_factory=list)

    # Extended inventory
    indexes: List[IndexInfo] = field(default_factory=list)
    code_objects: List[CodeObject] = field(default_factory=list)
    users: List[UserInfo] = field(default_factory=list)
    manual_items: List[ManualItem] = field(default_factory=list)
    # (table, column or None) for names over PostgreSQL's 63-byte limit
    long_identifiers: list = field(default_factory=list)
    name_collisions: int = 0   # names identical after the cut — a blocker
    # Where table sizes came from: "DBA_SEGMENTS" / "USER_SEGMENTS" (exact,
    # LOBs included) or "estimate: …" (table blocks only, LOBs missing).
    size_source: str = ""
    partitioned_tables: List[str] = field(default_factory=list)
    special_type_cols: dict = field(default_factory=dict)   # {table: [col_info]}
    column_count_total: int = 0
    constraint_count: int = 0

    @property
    def total_rows(self) -> int:
        return sum(t.row_count for t in self.tables)

    @property
    def total_size_gb(self) -> float:
        return sum(t.size_bytes for t in self.tables) / 1024 ** 3


# ── Complexity classifier ──────────────────────────────────────────────────

def _classify_complexity(src_text: str, line_count: int):
    """
    Returns (complexity, auto_convertible, has_dynamic, has_dbms,
             has_cursors, has_auto, warnings).
    """
    text_upper = src_text.upper()
    has_dynamic = 'EXECUTE IMMEDIATE' in text_upper or 'DBMS_SQL' in text_upper
    # Built-in package calls are judged per call against the shared catalog:
    # only members with no automatic conversion make the object complex.
    # (Any DBMS_ reference used to mark it COMPLEX — even DBMS_OUTPUT.)
    from schema.dbms_map import REDESIGN, classify_calls
    calls = classify_calls(src_text)
    manual_calls = [f"{p}.{m}" for p, m, mp in calls
                    if mp is None or mp.strategy == REDESIGN]
    ext_calls = sorted({mp.extension for _p, _m, mp in calls if mp and mp.extension
                        and mp.strategy != REDESIGN})
    has_dbms = bool(manual_calls) or any(p in text_upper for p in ['APEX_', 'HTF.', 'HTP.'])
    has_cursors = ('CURSOR' in text_upper or '%ROWTYPE' in text_upper
                   or 'BULK COLLECT' in text_upper)
    has_auto = 'PRAGMA AUTONOMOUS_TRANSACTION' in text_upper
    has_xml = 'XMLTYPE' in text_upper or 'XMLELEMENT' in text_upper
    has_pipe = 'PIPELINED' in text_upper

    warnings = []
    if has_dynamic:
        warnings.append("Dynamic SQL — review EXECUTE IMMEDIATE")
    if manual_calls:
        warnings.append("Built-in package calls needing redesign: " + ", ".join(manual_calls))
    elif has_dbms:
        warnings.append("APEX/HTP web-toolkit calls — manual rewrite required")
    auto_calls = [f"{p}.{m}" for p, m, mp in calls if mp and mp.strategy != REDESIGN]
    if auto_calls:
        warnings.append("Built-in package calls converted automatically: " + ", ".join(auto_calls)
                        + (f" (needs extension: {', '.join(ext_calls)})" if ext_calls else ""))
    if has_auto:
        warnings.append("AUTONOMOUS TRANSACTION — no direct PG equivalent")
    if has_xml:
        warnings.append("XML processing — verify pg XML functions")
    if has_pipe:
        warnings.append("PIPELINED function — convert to RETURNS SETOF")

    if line_count > 200 or has_dbms or has_auto or has_pipe or has_xml:
        complexity = "COMPLEX"
        auto_convertible = False
    elif line_count > 50 or has_dynamic or has_cursors:
        complexity = "MEDIUM"
        auto_convertible = True
    else:
        complexity = "SIMPLE"
        auto_convertible = True

    return (complexity, auto_convertible, has_dynamic, has_dbms,
            has_cursors, has_auto, warnings)


# ── Risk calculator ────────────────────────────────────────────────────────

def _calculate_risk(rpt: AssessmentReport) -> str:
    score = 0

    # Size risk
    if rpt.total_size_gb > 100:
        score += 3
    elif rpt.total_size_gb > 10:
        score += 2
    elif rpt.total_size_gb > 1:
        score += 1

    # Code complexity
    complex_code = sum(1 for c in rpt.code_objects if c.complexity == "COMPLEX")
    if complex_code > 20:
        score += 3
    elif complex_code > 5:
        score += 2
    elif complex_code > 0:
        score += 1

    # Packages (need manual migration)
    if len(rpt.packages) > 10:
        score += 3
    elif rpt.packages:
        score += 2

    # Special types
    if rpt.special_type_cols:
        score += 1

    # Partitions
    if len(rpt.partitioned_tables) > 5:
        score += 2
    elif rpt.partitioned_tables:
        score += 1

    # Heterogeneous
    if rpt.migration_type == "Heterogeneous":
        score += 1

    # Names identical after PostgreSQL's 63-byte cut stop those tables
    # migrating at all until renamed.
    if rpt.name_collisions:
        score = max(score, 5)

    if score >= 8:
        return "CRITICAL"
    if score >= 5:
        return "HIGH"
    if score >= 3:
        return "MEDIUM"
    return "LOW"


# ── Assessor engine ───────────────────────────────────────────────────────

_TEXTUAL = ("CHAR", "TEXT", "CLOB", "LONG", "STRING", "NAME", "CITEXT")


def type_mapping_note(src: str, tgt: str, warn_types=frozenset()) -> str:
    """The Notes cell for one row of the type-mapping table.

    "Automatic" claims nothing is lost, so it is only said when that holds.
    A non-text type landing in TEXT is the mapper's fallback for something
    it has no equivalent for (or used to be, as with PostgreSQL xml): the
    values survive as strings, but the type, its validation and its
    operators do not — that needs a person to look at it.
    """
    s, t = src.upper().strip(), tgt.upper().strip()
    if s in warn_types:
        return "Review required"
    if t == "TEXT" and not any(k in s for k in _TEXTUAL):
        return "Stored as text — type not preserved; review"
    return "Automatic"


class SchemaAssessor:
    """
    Connects to a source database, introspects all objects in a schema,
    and returns an AssessmentReport.

    Usage:
        assessor = SchemaAssessor(connector, "oracle", "MYSCHEMA")
        report   = assessor.run(target_db_type="postgres")
        html_path = assessor.save_html(report)
    """

    def __init__(self, connector, source_db_type: str, schema: str):
        self.conn = connector
        self.db_type = source_db_type.lower()
        self.schema = schema

    # ── Public entry point ────────────────────────────────────────────

    def run(self, target_db_type: str = "postgres",
            progress_cb=None) -> AssessmentReport:
        """
        Scan the schema and return a populated AssessmentReport.
        progress_cb(step: str, pct: int) — optional UI callback.
        """
        from core.type_mapper import TypeMapper, ColumnType

        t0 = time.time()
        rpt = AssessmentReport(
            schema=self.schema,
            source_db_type=self.db_type,
            source_host=getattr(self.conn.config, "host", "unknown"),
            generated_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            target_db_type=target_db_type,
        )

        # Determine migration type
        # Same engine family = homogeneous; this also treats PG-compatible
        # targets (edb / aurora_pg / azure_pg / alloydb) as PostgreSQL.
        from connectors import db_family
        if db_family(self.db_type) == db_family(target_db_type):
            rpt.migration_type = "Homogeneous"
        else:
            rpt.migration_type = "Heterogeneous"

        def _emit(step, pct):
            if progress_cb:
                try:
                    progress_cb(step, pct)
                except Exception:
                    pass

        mapper = TypeMapper(self.db_type, target_db_type)

        _emit("Scanning tables…", 5)
        if self.db_type == "oracle":
            self._scan_oracle(rpt, mapper)
        elif self.db_type in ("postgres", "postgresql"):
            self._scan_postgres(rpt, mapper)
        elif self.db_type in ("mysql", "mariadb"):
            self._scan_mysql(rpt, mapper)
        elif self.db_type == "mssql":
            self._scan_mssql(rpt, mapper)
        else:
            self._scan_generic(rpt, mapper)

        _emit("Extended scan…", 60)
        if self.db_type == "oracle":
            self._scan_oracle_extended(rpt)
            if db_family(target_db_type) == "postgres":
                self._scan_long_identifiers(rpt)

        _emit("Analysing type mappings…", 75)
        self._analyse_types(rpt, mapper)

        _emit("Detecting issues…", 85)
        self._detect_issues(rpt)

        _emit("Generating manual intervention list…", 90)
        self._generate_manual_items(rpt)

        _emit("Calculating risk…", 95)
        rpt.risk_level = _calculate_risk(rpt)

        # Complexity label
        complex_cnt = sum(1 for c in rpt.code_objects if c.complexity == "COMPLEX")
        medium_cnt = sum(1 for c in rpt.code_objects if c.complexity == "MEDIUM")
        if rpt.risk_level in ("CRITICAL", "HIGH") or complex_cnt > 5:
            rpt.complexity = "HIGH"
        elif rpt.risk_level == "MEDIUM" or medium_cnt > 5 or rpt.packages:
            rpt.complexity = "MEDIUM"
        else:
            rpt.complexity = "LOW"

        # Recommended strategy
        if rpt.total_size_gb > 50 or rpt.total_rows > 500_000_000:
            rpt.recommended_strategy = "PARALLEL_BULK"
            rpt.downtime_expectation = "Offline (bulk)"
        elif rpt.total_size_gb > 5:
            rpt.recommended_strategy = "BULK_LOAD"
            rpt.downtime_expectation = "Offline (bulk)"
        else:
            rpt.recommended_strategy = "BULK_LOAD"
            rpt.downtime_expectation = "Offline (bulk)"

        # Column + constraint totals
        rpt.column_count_total = sum(t.column_count for t in rpt.tables)
        rpt.constraint_count = sum(
            t.fk_count + t.check_count + t.unique_count + (1 if t.pk_columns else 0)
            for t in rpt.tables
        )

        rpt.elapsed_sec = time.time() - t0
        _emit("Done", 100)
        return rpt

    # ── Oracle scanner ────────────────────────────────────────────────

    def _scan_oracle(self, rpt: AssessmentReport, mapper) -> None:
        s = self.schema

        # Tables
        rows = self.conn.fetchall("""
            SELECT TABLE_NAME, NVL(NUM_ROWS,0), NVL(BLOCKS*8192,0)
            FROM ALL_TABLES WHERE OWNER = UPPER(:s) ORDER BY TABLE_NAME
        """, {"s": s})
        for tname, nrows, nbytes in rows:
            ti = TableInfo(name=tname, row_count=int(nrows or 0),
                           size_bytes=int(nbytes or 0))
            # Column count
            c = self.conn.fetchone(
                "SELECT COUNT(*) FROM ALL_TAB_COLUMNS "
                "WHERE OWNER = UPPER(:s) AND TABLE_NAME = :t",
                {"s": s, "t": tname}
            )
            ti.column_count = c[0] if c else 0
            # PK
            pk = self.conn.fetchall("""
                SELECT cc.COLUMN_NAME FROM ALL_CONSTRAINTS c
                JOIN ALL_CONS_COLUMNS cc
                  ON c.OWNER=cc.OWNER AND c.CONSTRAINT_NAME=cc.CONSTRAINT_NAME
                WHERE c.OWNER=UPPER(:s) AND c.TABLE_NAME=:t AND c.CONSTRAINT_TYPE='P'
                ORDER BY cc.POSITION
            """, {"s": s, "t": tname})
            ti.pk_columns = [r[0] for r in pk]
            # FK count
            fk = self.conn.fetchone(
                "SELECT COUNT(*) FROM ALL_CONSTRAINTS "
                "WHERE OWNER=UPPER(:s) AND TABLE_NAME=:t AND CONSTRAINT_TYPE='R'",
                {"s": s, "t": tname})
            ti.fk_count = fk[0] if fk else 0
            # Index count
            ix = self.conn.fetchone(
                "SELECT COUNT(*) FROM ALL_INDEXES "
                "WHERE TABLE_OWNER=UPPER(:s) AND TABLE_NAME=:t",
                {"s": s, "t": tname})
            ti.index_count = ix[0] if ix else 0
            # Trigger count
            tr = self.conn.fetchone(
                "SELECT COUNT(*) FROM ALL_TRIGGERS "
                "WHERE OWNER=UPPER(:s) AND TABLE_NAME=:t AND STATUS='ENABLED'",
                {"s": s, "t": tname})
            ti.trigger_count = tr[0] if tr else 0
            # Check + Unique constraint counts
            cku = self.conn.fetchall("""
                SELECT CONSTRAINT_TYPE, COUNT(*) FROM ALL_CONSTRAINTS
                WHERE OWNER=UPPER(:s) AND TABLE_NAME=:t
                  AND CONSTRAINT_TYPE IN ('C','U') AND GENERATED='USER NAME'
                GROUP BY CONSTRAINT_TYPE
            """, {"s": s, "t": tname})
            for ctype, cnt in cku:
                if ctype == "C":
                    ti.check_count = cnt
                elif ctype == "U":
                    ti.unique_count = cnt
            rpt.tables.append(ti)

        # Real storage per table, LOB segments included (BLOCKS*8192 above
        # counts the table segment only and assumes 8 KB blocks).
        from schema.oracle_sizes import oracle_table_sizes
        sizes, source = oracle_table_sizes(self.conn, s)
        if sizes is not None:
            for ti in rpt.tables:
                tb, lb = sizes.get(ti.name, (0, 0))
                ti.size_bytes, ti.lob_bytes = tb + lb, lb
            rpt.size_source = source
        else:
            rpt.size_source = (f"estimate: table blocks only, LOB storage not "
                               f"included ({source})")

        # Views
        rows = self.conn.fetchall(
            "SELECT VIEW_NAME FROM ALL_VIEWS WHERE OWNER=UPPER(:s) ORDER BY VIEW_NAME",
            {"s": s})
        rpt.views = [r[0] for r in rows]

        # Procedures + Functions + Packages
        rows = self.conn.fetchall("""
            SELECT OBJECT_NAME, OBJECT_TYPE FROM ALL_OBJECTS
            WHERE OWNER=UPPER(:s) AND OBJECT_TYPE IN ('PROCEDURE','FUNCTION','PACKAGE')
            ORDER BY OBJECT_TYPE, OBJECT_NAME
        """, {"s": s})
        for name, otype in rows:
            if otype == "PROCEDURE":
                rpt.procedures.append(name)
            elif otype == "FUNCTION":
                rpt.functions.append(name)
            elif otype == "PACKAGE":
                rpt.packages.append(name)

        # Sequences
        rows = self.conn.fetchall(
            "SELECT SEQUENCE_NAME FROM ALL_SEQUENCES "
            "WHERE SEQUENCE_OWNER=UPPER(:s) ORDER BY SEQUENCE_NAME",
            {"s": s})
        rpt.sequences = [r[0] for r in rows]

        # Triggers (schema-level, all tables)
        rows = self.conn.fetchall(
            "SELECT TRIGGER_NAME FROM ALL_TRIGGERS "
            "WHERE OWNER=UPPER(:s) ORDER BY TRIGGER_NAME",
            {"s": s})
        rpt.triggers = [r[0] for r in rows]

        # Synonyms
        try:
            rows = self.conn.fetchall(
                "SELECT SYNONYM_NAME FROM ALL_SYNONYMS "
                "WHERE OWNER=UPPER(:s) ORDER BY SYNONYM_NAME",
                {"s": s})
            rpt.synonyms = [r[0] for r in rows]
        except Exception:
            pass

        # Type distribution
        type_rows = self.conn.fetchall("""
            SELECT DATA_TYPE, COUNT(*) AS CNT
            FROM ALL_TAB_COLUMNS WHERE OWNER=UPPER(:s)
            GROUP BY DATA_TYPE ORDER BY CNT DESC
        """, {"s": s})
        rpt.type_distribution = {r[0]: r[1] for r in type_rows}

    # ── Oracle extended scanner ───────────────────────────────────────

    def _scan_oracle_extended(self, rpt: AssessmentReport) -> None:
        """Additional bulk queries for extended Oracle assessment."""
        s = self.schema

        # 1. DB version
        try:
            row = self.conn.fetchone(
                "SELECT banner FROM v$version "
                "WHERE banner LIKE 'Oracle%' AND ROWNUM=1", {})
            if row:
                rpt.db_version = str(row[0])
            else:
                row = self.conn.fetchone(
                    "SELECT * FROM v$version WHERE ROWNUM=1", {})
                if row:
                    rpt.db_version = str(row[0])
        except Exception:
            rpt.db_version = "Unknown"

        # 2. All indexes (bulk)
        try:
            idx_rows = self.conn.fetchall("""
                SELECT index_name, table_name, index_type,
                       uniqueness, status, column_list_count
                FROM (
                  SELECT i.index_name, i.table_name, i.index_type,
                         i.uniqueness, i.status,
                         COUNT(ic.column_name) column_list_count
                  FROM all_indexes i
                  JOIN all_ind_columns ic
                    ON ic.index_owner=i.owner AND ic.index_name=i.index_name
                  WHERE i.table_owner=UPPER(:s)
                  GROUP BY i.index_name, i.table_name, i.index_type,
                           i.uniqueness, i.status
                )
                ORDER BY table_name, index_name
            """, {"s": s})
            for iname, tname, itype, uniq, status, col_cnt in idx_rows:
                rpt.indexes.append(IndexInfo(
                    name=str(iname),
                    table_name=str(tname),
                    index_type=str(itype or "NORMAL"),
                    column_count=int(col_cnt or 1),
                    is_unique=(str(uniq).upper() == "UNIQUE"),
                    status=str(status or "VALID"),
                ))
        except Exception:
            pass

        # 3. Code objects with line counts (bulk)
        try:
            code_rows = self.conn.fetchall("""
                SELECT name, type, COUNT(*) line_count
                FROM all_source
                WHERE owner=UPPER(:s)
                  AND type IN ('PROCEDURE','FUNCTION','PACKAGE',
                               'PACKAGE BODY','TRIGGER')
                GROUP BY name, type
                ORDER BY type, name
            """, {"s": s})
            line_map = {}
            for name, otype, lc in code_rows:
                line_map[(str(name), str(otype))] = int(lc or 0)
        except Exception:
            line_map = {}

        # 4. Code object source for complexity analysis
        src_map: dict = {}
        try:
            # Try LISTAGG first (Oracle 11g+)
            src_rows = self.conn.fetchall("""
                SELECT name, type,
                       LISTAGG(text,' ') WITHIN GROUP (ORDER BY line) src
                FROM all_source
                WHERE owner=UPPER(:s)
                  AND type IN ('PROCEDURE','FUNCTION','TRIGGER')
                GROUP BY name, type
            """, {"s": s})
            for name, otype, src in src_rows:
                src_map[(str(name), str(otype))] = str(src or "")
        except Exception:
            # Fallback: fetch line by line, group in Python
            try:
                src_lines = self.conn.fetchall("""
                    SELECT name, type, text FROM all_source
                    WHERE owner=UPPER(:s)
                      AND type IN ('PROCEDURE','FUNCTION','TRIGGER')
                    ORDER BY name, type, line
                """, {"s": s})
                grouped: dict = defaultdict(list)
                for name, otype, text in src_lines:
                    grouped[(str(name), str(otype))].append(str(text or ""))
                src_map = {"".join(lines) and (k, "".join(lines))
                           for k, lines in grouped.items()}
                src_map = {k: "".join(lines) for k, lines in grouped.items()}
            except Exception:
                src_map = {}

        # Build CodeObject list
        all_keys = set(line_map.keys()) | set(src_map.keys())
        for key in all_keys:
            name, otype = key
            lc = line_map.get(key, 0)
            src_text = src_map.get(key, "")
            (complexity, auto_conv, has_dyn, has_dbms,
             has_cur, has_auto, warnings) = _classify_complexity(src_text, lc)
            rpt.code_objects.append(CodeObject(
                name=name,
                obj_type=otype,
                line_count=lc,
                complexity=complexity,
                has_dynamic_sql=has_dyn,
                has_dbms_calls=has_dbms,
                has_cursors=has_cur,
                has_autonomous_tx=has_auto,
                auto_convertible=auto_conv,
                warnings=warnings,
            ))

        # Triggers that line counts alone misjudge: a compound trigger has no
        # PostgreSQL equivalent (code migration reports it for redesign), and
        # an INSTEAD OF trigger needs its view on the target first — views
        # are not migrated automatically.
        try:
            view_trg = {str(n): str(v) for n, v in self.conn.fetchall(
                "SELECT trigger_name, table_name FROM all_triggers "
                "WHERE owner = UPPER(:s) AND base_object_type = 'VIEW'", {"s": s})}
        except Exception:
            view_trg = {}
        for co in rpt.code_objects:
            if co.obj_type != "TRIGGER":
                continue
            src_u = src_map.get((co.name, "TRIGGER"), "").upper()
            if "COMPOUND TRIGGER" in src_u:
                co.complexity, co.auto_convertible = "COMPLEX", False
                co.warnings.append("Compound trigger — no PostgreSQL equivalent; split "
                                   "into separate BEFORE/AFTER triggers with shared state")
            if co.name in view_trg:
                if co.complexity == "SIMPLE":
                    co.complexity = "MEDIUM"
                co.auto_convertible = False
                co.warnings.append(f"INSTEAD OF trigger on view {view_trg[co.name]} — "
                                   f"create the view on the target first (views are "
                                   f"not migrated automatically)")

        # Sort code objects: COMPLEX first, then alphabetically
        _corder = {"COMPLEX": 0, "MEDIUM": 1, "SIMPLE": 2}
        rpt.code_objects.sort(
            key=lambda c: (_corder.get(c.complexity, 9), c.name)
        )

        # 5. Columns with special types (bulk)
        try:
            spec_rows = self.conn.fetchall("""
                SELECT table_name, column_name, data_type, nullable
                FROM all_tab_columns
                WHERE owner=UPPER(:s)
                  AND data_type IN (
                    'CLOB','BLOB','NCLOB','XMLTYPE','RAW','LONG RAW',
                    'BFILE','SDO_GEOMETRY'
                  )
                ORDER BY table_name, column_id
            """, {"s": s})
            for tname, cname, dtype, nullable in spec_rows:
                key = str(tname)
                if key not in rpt.special_type_cols:
                    rpt.special_type_cols[key] = []
                rpt.special_type_cols[key].append({
                    "column": str(cname),
                    "type": str(dtype),
                    "nullable": str(nullable),
                })
        except Exception:
            pass

        # 6. Partitioned tables
        try:
            part_rows = self.conn.fetchall(
                "SELECT table_name FROM all_part_tables "
                "WHERE owner=UPPER(:s) ORDER BY table_name",
                {"s": s})
            rpt.partitioned_tables = [r[0] for r in part_rows]
        except Exception:
            pass

        # 7. Users/roles (try, fallback gracefully)
        try:
            user_rows = self.conn.fetchall(
                "SELECT username, account_status FROM all_users "
                "ORDER BY username", {})
            for uname, ustatus in user_rows:
                rpt.users.append(UserInfo(
                    username=str(uname),
                    status=str(ustatus or "OPEN"),
                ))
        except Exception:
            pass

    # ── PostgreSQL scanner ────────────────────────────────────────────

    def _scan_postgres(self, rpt: AssessmentReport, mapper) -> None:
        s = self.schema

        # Tables
        rows = self.conn.fetchall("""
            SELECT t.table_name,
                   COALESCE(s.n_live_tup, 0),
                   COALESCE(pg_total_relation_size(
                       (quote_ident(t.table_schema)||'.'||quote_ident(t.table_name))::regclass
                   ), 0)
            FROM information_schema.tables t
            LEFT JOIN pg_stat_user_tables s
                ON s.schemaname = t.table_schema AND s.relname = t.table_name
            WHERE t.table_schema = %s AND t.table_type = 'BASE TABLE'
            ORDER BY t.table_name
        """, (s,))
        for tname, nrows, nbytes in rows:
            ti = TableInfo(name=tname, row_count=int(nrows or 0),
                           size_bytes=int(nbytes or 0))
            c = self.conn.fetchone(
                "SELECT COUNT(*) FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s", (s, tname))
            ti.column_count = c[0] if c else 0
            rpt.tables.append(ti)

        # Views
        rows = self.conn.fetchall(
            "SELECT table_name FROM information_schema.views "
            "WHERE table_schema=%s ORDER BY table_name", (s,))
        rpt.views = [r[0] for r in rows]

        # Functions
        rows = self.conn.fetchall(
            "SELECT routine_name FROM information_schema.routines "
            "WHERE routine_schema=%s ORDER BY routine_name", (s,))
        rpt.functions = [r[0] for r in rows]

        # Sequences
        try:
            rows = self.conn.fetchall(
                "SELECT sequence_name FROM information_schema.sequences "
                "WHERE sequence_schema=%s ORDER BY sequence_name", (s,))
            rpt.sequences = [r[0] for r in rows]
        except Exception:
            pass

        # Type distribution
        rows = self.conn.fetchall("""
            SELECT data_type, COUNT(*) FROM information_schema.columns
            WHERE table_schema=%s GROUP BY data_type ORDER BY COUNT(*) DESC
        """, (s,))
        rpt.type_distribution = {r[0]: r[1] for r in rows}

    # ── MySQL scanner ─────────────────────────────────────────────────

    def _scan_mysql(self, rpt: AssessmentReport, mapper) -> None:
        s = self.schema
        rows = self.conn.fetchall("""
            SELECT TABLE_NAME, TABLE_ROWS, DATA_LENGTH+INDEX_LENGTH
            FROM information_schema.TABLES
            WHERE TABLE_SCHEMA=%s AND TABLE_TYPE='BASE TABLE'
            ORDER BY TABLE_NAME
        """, (s,))
        for tname, nrows, nbytes in rows:
            rpt.tables.append(TableInfo(name=tname,
                                        row_count=int(nrows or 0),
                                        size_bytes=int(nbytes or 0)))
        type_rows = self.conn.fetchall("""
            SELECT DATA_TYPE, COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA=%s GROUP BY DATA_TYPE ORDER BY COUNT(*) DESC
        """, (s,))
        rpt.type_distribution = {r[0]: r[1] for r in type_rows}

    # ── MSSQL scanner ─────────────────────────────────────────────────

    def _scan_mssql(self, rpt: AssessmentReport, mapper) -> None:
        s = self.schema
        rows = self.conn.fetchall("""
            SELECT t.name,
                   SUM(p.rows),
                   SUM(a.total_pages) * 8192
            FROM sys.tables t
            JOIN sys.schemas sc ON t.schema_id = sc.schema_id
            JOIN sys.indexes i ON t.object_id = i.object_id
            JOIN sys.partitions p ON i.object_id=p.object_id AND i.index_id=p.index_id
            JOIN sys.allocation_units a ON p.partition_id = a.container_id
            WHERE sc.name = ? AND i.index_id <= 1
            GROUP BY t.name ORDER BY t.name
        """, (s,))
        for tname, nrows, nbytes in rows:
            rpt.tables.append(TableInfo(name=tname,
                                        row_count=int(nrows or 0),
                                        size_bytes=int(nbytes or 0)))
        type_rows = self.conn.fetchall("""
            SELECT DATA_TYPE, COUNT(*) FROM information_schema.COLUMNS
            WHERE TABLE_SCHEMA=? GROUP BY DATA_TYPE ORDER BY COUNT(*) DESC
        """, (s,))
        rpt.type_distribution = {r[0]: r[1] for r in type_rows}

    # ── Generic / fallback scanner ────────────────────────────────────

    def _scan_generic(self, rpt: AssessmentReport, mapper) -> None:
        try:
            tables = self.conn.list_tables(self.schema)
            for t in tables:
                rpt.tables.append(TableInfo(name=t))
        except Exception:
            pass

    # ── Type analysis ─────────────────────────────────────────────────

    def _scan_long_identifiers(self, rpt: AssessmentReport) -> None:
        """Oracle allows 128-byte names; PostgreSQL keeps 63 bytes and drops
        the rest — in DDL and in every query alike, so a long name on its own
        keeps working (application SQL with the full name still resolves).
        It breaks when two names become the same after the cut: two such
        columns make CREATE TABLE fail, two such tables collide."""
        try:
            rows = self.conn.fetchall("""
                SELECT table_name, NULL FROM all_tables
                 WHERE owner = UPPER(:s) AND LENGTHB(table_name) > 63
                UNION ALL
                SELECT table_name, column_name FROM all_tab_columns
                 WHERE owner = UPPER(:s) AND LENGTHB(column_name) > 63
            """, {"s": self.schema})
        except Exception as exc:
            logger.warning(f"[Assess] long-identifier scan skipped: {exc}")
            return
        if not rows:
            return
        long_tables = [t for t, c in rows if c is None]
        long_cols = [(t, c) for t, c in rows if c is not None]
        rpt.long_identifiers = rows

        def cut(name: str) -> str:
            return name.lower().encode("utf-8")[:63].decode("utf-8", "ignore")

        collisions = []
        # Tables: a long name collides with any table sharing its first 63 bytes.
        if long_tables:
            try:
                all_tabs = [r[0] for r in self.conn.fetchall(
                    "SELECT table_name FROM all_tables WHERE owner = UPPER(:s)",
                    {"s": self.schema})]
            except Exception:
                all_tabs = long_tables
            seen: dict = {}
            for t in all_tabs:
                seen.setdefault(cut(t), []).append(t)
            collisions += [("TABLE", None, names) for names in seen.values() if len(names) > 1]
        # Columns: compare within each table that has a long column.
        for tbl in sorted({t for t, _ in long_cols}):
            try:
                cols = [r[0] for r in self.conn.fetchall(
                    "SELECT column_name FROM all_tab_columns "
                    "WHERE owner = UPPER(:s) AND table_name = :t", {"s": self.schema, "t": tbl})]
            except Exception:
                cols = [c for t, c in long_cols if t == tbl]
            seen = {}
            for c in cols:
                seen.setdefault(cut(c), []).append(c)
            collisions += [("COLUMN", tbl, names) for names in seen.values() if len(names) > 1]

        rpt.name_collisions = len(collisions)
        for kind, tbl, names in collisions:
            where = f" in table <b>{tbl}</b>" if tbl else ""
            rpt.issues.append(
                f"{kind.title()}s <b>{', '.join(names)}</b>{where} become the same name "
                f"in PostgreSQL (63-byte limit) — the migration of "
                f"{'that table' if tbl else 'these tables'} will fail until one is renamed.")
            rpt.manual_items.append(ManualItem(
                category="SCHEMA", severity="CRITICAL",
                object_name=f"{tbl}.{names[0]}" if tbl else names[0],
                description=f"{len(names)} {kind.lower()} names identical after "
                            f"PostgreSQL's 63-byte cut: {', '.join(names)}",
                recommendation="Rename one of them (in the source, or map it to a "
                               "different target name) before migrating."))
        n_long = len(long_tables) + len(long_cols)
        if n_long and not collisions:
            rpt.issues.append(
                f"<b>{n_long}</b> table/column name(s) exceed PostgreSQL's 63-byte limit "
                f"and will be shortened there. No two collide, and PostgreSQL shortens "
                f"names in queries the same way, so SQL using the full name keeps working.")

    def _analyse_types(self, rpt: AssessmentReport, mapper) -> None:
        from core.type_mapper import ColumnType
        for src_type, _cnt in rpt.type_distribution.items():
            try:
                ct = ColumnType(name=src_type)
                tgt = mapper.map(ct)
                rpt.type_mapping[src_type] = tgt.name
            except Exception:
                rpt.type_mapping[src_type] = "TEXT"

    # ── Issue detection ───────────────────────────────────────────────

    def _detect_issues(self, rpt: AssessmentReport) -> None:
        # Tables without PK
        for t in rpt.tables:
            if not t.pk_columns:
                rpt.issues.append(
                    f"Table <b>{t.name}</b> has no Primary Key — the bulk load is "
                    "unaffected, but CDC cannot apply UPDATE/DELETE to it until a "
                    "primary key (or a unique, non-null key) exists.")
        # LOB volume: stored out of row, read value by value — it dominates
        # load time and storage, and is invisible in table-segment sizes.
        lob_tables = sorted((t for t in rpt.tables if t.lob_bytes), key=lambda t: -t.lob_bytes)
        lob_total = sum(t.lob_bytes for t in lob_tables)
        if lob_total >= 1024 ** 3:
            top = ", ".join(f"{t.name} {t.lob_bytes / 1024**3:.1f} GB" for t in lob_tables[:4]
                            if t.lob_bytes >= 0.05 * 1024 ** 3)
            all_bytes = sum(t.size_bytes for t in rpt.tables) or 1
            rpt.issues.append(
                f"<b>{lob_total / 1024**3:.1f} GB</b> of LOB data "
                f"({100 * lob_total / all_bytes:.0f}% of table storage) — {top}. "
                f"LOB values are read one by one and dominate migration time; plan "
                f"the window on this volume, not on row counts.")
        if rpt.size_source.startswith("estimate"):
            rpt.issues.append(
                "Table sizes are <b>estimates</b> — LOB storage could not be read "
                f"({rpt.size_source.split('(', 1)[-1].rstrip(')')}). Grant SELECT on "
                "DBA_SEGMENTS and DBA_LOBS for exact sizes.")
        # Views are not created by the migration.
        if rpt.views:
            rpt.issues.append(
                f"<b>{len(rpt.views)}</b> view(s) found ({', '.join(rpt.views[:5])}"
                f"{'…' if len(rpt.views) > 5 else ''}) — views are <b>not migrated "
                f"automatically</b>; create them on the target after the tables "
                f"(any INSTEAD OF trigger on a view depends on it).")
        # Large tables
        for t in rpt.tables:
            if t.size_bytes > 10 * 1024 ** 3:
                if t.lob_bytes > t.size_bytes / 2:
                    # The loader caps LOB tables at 4 workers to bound memory,
                    # so more Worker Threads would not change anything.
                    rpt.issues.append(
                        f"Table <b>{t.name}</b> is {t.size_bytes/1024**3:.1f} GB, mostly "
                        "LOB data — LOB tables load with at most 4 workers to bound "
                        "memory, so its load time is set by the LOB volume.")
                else:
                    rpt.issues.append(
                        f"Table <b>{t.name}</b> is {t.size_bytes/1024**3:.1f} GB — "
                        "consider increasing Worker Threads in Performance settings.")
        # Type warnings
        warn_types = {"XMLTYPE", "SDO_GEOMETRY", "INTERVAL YEAR TO MONTH",
                      "INTERVAL DAY TO SECOND", "SYS.ANYDATA", "BFILE"}
        for src_type in rpt.type_distribution:
            tgt_type = rpt.type_mapping.get(src_type, 'TEXT')
            if src_type.upper() in warn_types:
                rpt.issues.append(
                    f"Type <b>{src_type}</b> requires special handling — "
                    f"mapped to <b>{tgt_type}</b>; "
                    "verify data integrity after migration.")
            elif type_mapping_note(src_type, tgt_type) != "Automatic":
                rpt.issues.append(
                    f"Type <b>{src_type}</b> has no equivalent on the target and is "
                    f"stored as <b>{tgt_type}</b> — values survive as strings, but the "
                    f"type's validation and operators do not.")
        # Triggers
        if rpt.triggers:
            rpt.issues.append(
                f"<b>{len(rpt.triggers)}</b> trigger(s) found — "
                "PL/SQL bodies are transpiled to PL/pgSQL on a best-effort basis; "
                "review triggers manually after migration.")
        # Packages
        if rpt.packages:
            rpt.issues.append(
                f"<b>{len(rpt.packages)}</b> package(s) found — each is flattened into "
                "schema-qualified PostgreSQL functions, applied routine by routine; "
                "package collection/record types, overloads and compound triggers "
                "are reported for manual review.")
        # Bitmap indexes (not in PG)
        bitmap_idx = [i for i in rpt.indexes if i.index_type == "BITMAP"]
        if bitmap_idx:
            rpt.issues.append(
                f"<b>{len(bitmap_idx)}</b> BITMAP index(es) found — "
                "PostgreSQL does not support bitmap indexes; "
                "these will be converted to standard B-tree indexes.")

    # ── Manual intervention generation ───────────────────────────────

    def _generate_manual_items(self, rpt: AssessmentReport) -> None:
        items = rpt.manual_items

        # Tables without PK
        no_pk = [t for t in rpt.tables if not t.pk_columns]
        for t in no_pk:
            items.append(ManualItem(
                category="SCHEMA",
                severity="HIGH",
                object_name=t.name,
                description="Table has no Primary Key",
                recommendation=(
                    "Add a surrogate primary key (SERIAL/BIGSERIAL) before "
                    "enabling CDC or parallel extraction."
                ),
            ))

        # Complex code objects
        for co in rpt.code_objects:
            if co.complexity == "COMPLEX":
                items.append(ManualItem(
                    category="CODE",
                    severity="CRITICAL",
                    object_name=f"{co.obj_type}: {co.name}",
                    description=(
                        f"Complex PL/SQL object ({co.line_count} lines). "
                        + ("; ".join(co.warnings) if co.warnings else "")
                    ),
                    recommendation=(
                        "Manual rewrite required. Review DBMS package calls, "
                        "dynamic SQL, and autonomous transactions."
                    ),
                ))
            elif co.complexity == "MEDIUM":
                items.append(ManualItem(
                    category="CODE",
                    severity="HIGH",
                    object_name=f"{co.obj_type}: {co.name}",
                    description=(
                        f"Moderate PL/SQL object ({co.line_count} lines). "
                        + ("; ".join(co.warnings) if co.warnings else "")
                    ),
                    recommendation=(
                        "Review auto-transpiled output carefully before deploying."
                    ),
                ))

        # Packages (cannot auto-migrate)
        for pkg in rpt.packages:
            items.append(ManualItem(
                category="CODE",
                severity="CRITICAL",
                object_name=f"PACKAGE: {pkg}",
                description=(
                    "Oracle package — converted automatically into schema-qualified "
                    "PostgreSQL functions (package variables become session settings). "
                    "Package-level collection/record types, overloaded routines and "
                    "compound triggers are reported per routine for manual work."
                ),
                recommendation=(
                    "Review the per-routine results after code migration; rewrite the "
                    "routines reported as failed or needing review."
                ),
            ))

        # Views (not migrated automatically)
        for v in rpt.views:
            items.append(ManualItem(
                category="SCHEMA",
                severity="HIGH",
                object_name=f"VIEW: {v}",
                description="View — not created by the migration.",
                recommendation=("Create the view on the target after the tables "
                                "(Oracle syntax such as (+) joins, DECODE or ROWNUM "
                                "needs rewriting)."),
            ))

        # Special type columns
        critical_types = {"XMLTYPE", "SDO_GEOMETRY", "BFILE"}
        for tname, cols in rpt.special_type_cols.items():
            for col in cols:
                dtype = col.get("type", "")
                sev = "HIGH" if dtype.upper() in critical_types else "MEDIUM"
                items.append(ManualItem(
                    category="DATA",
                    severity=sev,
                    object_name=f"{tname}.{col.get('column', '')}",
                    description=f"Column uses {dtype} — complex data type",
                    recommendation=(
                        "Verify PostgreSQL equivalent (xml, bytea, text). "
                        "Test data extraction and loading manually."
                    ),
                ))

        # Tables > 100 GB
        for t in rpt.tables:
            if t.size_bytes > 100 * 1024 ** 3:
                items.append(ManualItem(
                    category="PERFORMANCE",
                    severity="HIGH",
                    object_name=t.name,
                    description=(
                        f"Table is {t.size_bytes/1024**3:.1f} GB "
                        "— very large table requires special handling"
                    ),
                    recommendation=(
                        "Use parallel bulk load with multiple worker threads. "
                        "Consider table partitioning in target. "
                        "Plan for extended migration window."
                    ),
                ))

        # Partitioned tables
        for tname in rpt.partitioned_tables:
            items.append(ManualItem(
                category="SCHEMA",
                severity="MEDIUM",
                object_name=tname,
                description="Oracle partitioned table",
                recommendation=(
                    "Review PostgreSQL declarative partitioning options. "
                    "Migrate partition strategy manually if required."
                ),
            ))

        # Autonomous transactions
        auto_tx_objs = [co for co in rpt.code_objects if co.has_autonomous_tx]
        for co in auto_tx_objs:
            # Only add if not already added as COMPLEX
            if co.complexity != "COMPLEX":
                items.append(ManualItem(
                    category="CODE",
                    severity="CRITICAL",
                    object_name=f"{co.obj_type}: {co.name}",
                    description="Uses PRAGMA AUTONOMOUS_TRANSACTION",
                    recommendation=(
                        "PostgreSQL has no AUTONOMOUS_TRANSACTION equivalent. "
                        "Use dblink or pg_background extension, or redesign the logic."
                    ),
                ))

        # Sort: CRITICAL first, then HIGH, MEDIUM, INFO
        _sorder = {"CRITICAL": 0, "HIGH": 1, "MEDIUM": 2, "INFO": 3}
        items.sort(key=lambda m: (_sorder.get(m.severity, 9), m.object_name))

    # ── HTML report generation ─────────────────────────────────────────

    def save_html(self, rpt: AssessmentReport) -> Path:
        """Generate and save an HTML report. Returns the path."""
        reports_dir = Path(__file__).parent.parent / "reports"
        reports_dir.mkdir(parents=True, exist_ok=True)
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        path = reports_dir / f"assessment_{rpt.schema}_{ts}.html"
        path.write_text(self._render_html(rpt), encoding="utf-8")
        return path

    @staticmethod
    def _render_html(rpt: AssessmentReport) -> str:
        def _h(s):
            return html.escape(str(s))

        def _badge(text, color, text_color="#fff"):
            return (
                f"<span style='background:{color};color:{text_color};"
                f"padding:2px 8px;border-radius:10px;font-size:11px;"
                f"font-weight:700;letter-spacing:0.04em'>{_h(text)}</span>"
            )

        def _complexity_badge(c):
            colors = {"SIMPLE": "#1a7f37", "MEDIUM": "#9a6700", "COMPLEX": "#cf222e"}
            return _badge(c, colors.get(c, "#444"))

        def _risk_badge(r):
            colors = {
                "LOW": "#1a7f37", "MEDIUM": "#9a6700",
                "HIGH": "#cf222e", "CRITICAL": "#8b0000"
            }
            return _badge(r, colors.get(r, "#444"))

        def _sev_badge(s):
            colors = {
                "CRITICAL": "#8b0000", "HIGH": "#cf222e",
                "MEDIUM": "#9a6700", "INFO": "#1a7f37"
            }
            return _badge(s, colors.get(s, "#444"))

        def _size_str(b):
            b = int(b or 0)
            if b >= 1024 ** 3:
                return f"{b/1024**3:.2f} GB"
            if b >= 1024 ** 2:
                return f"{b/1024**2:.1f} MB"
            if b >= 1024:
                return f"{b/1024:.0f} KB"
            return f"{b} B"

        def _checkitem(text, done=False):
            icon = "&#9745;" if done else "&#9744;"
            return f"<li class='chk'>{icon} {text}</li>"

        # ── Throughput estimate ────────────────────────────────────────
        base_rps = 50_000
        has_lob = bool(rpt.special_type_cols)
        est_rps = int(base_rps * 0.8) if has_lob else base_rps
        est_hrs = (rpt.total_rows / est_rps / 3600) if rpt.total_rows > 0 else 0
        parallel_workers = min(max(2, len(rpt.tables) // 10), 16)

        # ── Section 1: Executive Summary card ─────────────────────────
        tables_with_pk = sum(1 for t in rpt.tables if t.pk_columns)
        tables_no_pk = len(rpt.tables) - tables_with_pk

        exec_summary = f"""
<div class="exec-card">
  <div class="exec-row">
    <div class="exec-block">
      <div class="exec-label">Risk Level</div>
      <div class="exec-value">{_risk_badge(rpt.risk_level)}</div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Complexity</div>
      <div class="exec-value">{_complexity_badge(rpt.complexity)}</div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Migration Type</div>
      <div class="exec-value"><b>{_h(rpt.migration_type)}</b></div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Strategy</div>
      <div class="exec-value"><b>{_h(rpt.recommended_strategy)}</b></div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Downtime Window</div>
      <div class="exec-value">{_h(rpt.downtime_expectation or "TBD")}</div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Source DB</div>
      <div class="exec-value"><b>{_h(rpt.source_db_type.upper())}</b></div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Target DB</div>
      <div class="exec-value"><b>{_h(rpt.target_db_type.upper())}</b></div>
    </div>
  </div>
  <div class="exec-row" style="margin-top:14px">
    <div class="exec-block">
      <div class="exec-label">Tables</div>
      <div class="exec-value num-big">{len(rpt.tables):,}</div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Total Rows</div>
      <div class="exec-value num-big">{rpt.total_rows:,}</div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Total Size</div>
      <div class="exec-value num-big">{rpt.total_size_gb:.2f} GB</div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Tables w/ PK</div>
      <div class="exec-value num-big" style="color:#3fb950">{tables_with_pk:,}</div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Tables w/o PK</div>
      <div class="exec-value num-big" style="color:#f85149">{tables_no_pk:,}</div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Code Objects</div>
      <div class="exec-value num-big">{len(rpt.code_objects):,}</div>
    </div>
    <div class="exec-block">
      <div class="exec-label">Manual Items</div>
      <div class="exec-value num-big" style="color:#f0883e">{len(rpt.manual_items):,}</div>
    </div>
  </div>
  <div style="margin-top:10px;color:#8b949e;font-size:12px">
    Generated: <b>{_h(rpt.generated_at)}</b>
    &nbsp;|&nbsp; Scan time: <b>{rpt.elapsed_sec:.1f}s</b>
  </div>
</div>"""

        # ── Section 2: Source System Analysis ─────────────────────────
        src_system = f"""
<table class="info-table">
  <tr><th>Property</th><th>Value</th></tr>
  <tr><td>Database Type</td><td><b>{_h(rpt.source_db_type.upper())}</b></td></tr>
  <tr><td>Version</td><td>{_h(rpt.db_version or "Not available")}</td></tr>
  <tr><td>Host</td><td>{_h(rpt.source_host)}</td></tr>
  <tr><td>Schema / Owner</td><td><code>{_h(rpt.schema)}</code></td></tr>
  <tr><td>Target DB Type</td><td><b>{_h(rpt.target_db_type.upper())}</b></td></tr>
  <tr><td>Migration Type</td><td>{_h(rpt.migration_type)}</td></tr>
  <tr><td>Total Schema Size</td><td><b>{rpt.total_size_gb:.3f} GB</b></td></tr>
</table>"""

        # ── Section 3: Schema Inventory ───────────────────────────────
        bitmap_cnt = sum(1 for i in rpt.indexes if i.index_type == "BITMAP")
        func_idx_cnt = sum(1 for i in rpt.indexes if i.index_type == "FUNCTION-BASED")
        unique_idx_cnt = sum(1 for i in rpt.indexes if i.is_unique)

        schema_inv = f"""
<div class="cards">
  <div class="card"><div class="card-val" style="color:#58a6ff">{len(rpt.tables):,}</div>
    <div class="card-lbl">Tables</div></div>
  <div class="card"><div class="card-val" style="color:#7c3aed">{len(rpt.views):,}</div>
    <div class="card-lbl">Views</div></div>
  <div class="card"><div class="card-val" style="color:#1e40af">{len(rpt.indexes):,}</div>
    <div class="card-lbl">Indexes</div></div>
  <div class="card"><div class="card-val" style="color:#065f46">{len(rpt.procedures):,}</div>
    <div class="card-lbl">Procedures</div></div>
  <div class="card"><div class="card-val" style="color:#065f46">{len(rpt.functions):,}</div>
    <div class="card-lbl">Functions</div></div>
  <div class="card"><div class="card-val" style="color:#92400e">{len(rpt.packages):,}</div>
    <div class="card-lbl">Packages</div></div>
  <div class="card"><div class="card-val" style="color:#1e40af">{len(rpt.sequences):,}</div>
    <div class="card-lbl">Sequences</div></div>
  <div class="card"><div class="card-val" style="color:#b45309">{len(rpt.triggers):,}</div>
    <div class="card-lbl">Triggers</div></div>
  <div class="card"><div class="card-val" style="color:#4b5563">{len(rpt.synonyms):,}</div>
    <div class="card-lbl">Synonyms</div></div>
  <div class="card"><div class="card-val" style="color:#0f766e">{rpt.column_count_total:,}</div>
    <div class="card-lbl">Total Columns</div></div>
  <div class="card"><div class="card-val" style="color:#0f766e">{rpt.constraint_count:,}</div>
    <div class="card-lbl">Constraints</div></div>
  <div class="card"><div class="card-val" style="color:#7c3aed">{len(rpt.partitioned_tables):,}</div>
    <div class="card-lbl">Partitioned Tables</div></div>
</div>
<table class="info-table" style="margin-top:12px">
  <tr><th>Index Type</th><th>Count</th><th>Notes</th></tr>
  <tr><td>NORMAL (B-tree)</td><td class="num">{len(rpt.indexes) - bitmap_cnt - func_idx_cnt:,}</td>
      <td>Direct PostgreSQL equivalent</td></tr>
  <tr><td>UNIQUE</td><td class="num">{unique_idx_cnt:,}</td>
      <td>Mapped to UNIQUE INDEX</td></tr>
  <tr><td>BITMAP</td><td class="num" style="color:#f85149">{bitmap_cnt:,}</td>
      <td style="color:#f85149">No PG equivalent — convert to B-tree</td></tr>
  <tr><td>FUNCTION-BASED</td><td class="num" style="color:#f0883e">{func_idx_cnt:,}</td>
      <td>Map to PostgreSQL expression indexes</td></tr>
</table>"""

        # ── Section 4: Data Profiling ──────────────────────────────────
        top20_size = sorted(rpt.tables, key=lambda t: t.size_bytes, reverse=True)[:20]
        top20_rows = sorted(rpt.tables, key=lambda t: t.row_count, reverse=True)[:20]

        tbl_size_rows = ""
        for t in top20_size:
            tbl_size_rows += f"""
            <tr>
              <td class="tn">{_h(t.name)}</td>
              <td class="num">{_size_str(t.size_bytes)}</td>
              <td class="num">{t.row_count:,}</td>
              <td class="num">{t.column_count}</td>
            </tr>"""

        tbl_row_rows = ""
        for t in top20_rows:
            tbl_row_rows += f"""
            <tr>
              <td class="tn">{_h(t.name)}</td>
              <td class="num">{t.row_count:,}</td>
              <td class="num">{_size_str(t.size_bytes)}</td>
            </tr>"""

        spec_cols_html = ""
        if rpt.special_type_cols:
            for tname, cols in rpt.special_type_cols.items():
                for col in cols:
                    dtype = col.get("type", "")
                    color = "#f85149" if dtype.upper() in {
                        "XMLTYPE", "SDO_GEOMETRY", "BFILE"
                    } else "#f0883e"
                    spec_cols_html += f"""
                    <tr>
                      <td class="tn">{_h(tname)}</td>
                      <td style="color:{color}"><code>{_h(col.get('column',''))}</code></td>
                      <td><code style="color:{color}">{_h(dtype)}</code></td>
                      <td>{_h(col.get('nullable',''))}</td>
                    </tr>"""
        else:
            spec_cols_html = (
                "<tr><td colspan='4' style='color:#8b949e;text-align:center'>"
                "No special data type columns found</td></tr>"
            )

        data_profiling = f"""
<div style="display:grid;grid-template-columns:1fr 1fr;gap:20px">
  <div>
    <h3 style="color:#e3b341">Top 20 Tables by Size</h3>
    <table>
      <thead><tr><th>Table</th><th>Size</th><th>Rows</th><th>Cols</th></tr></thead>
      <tbody>{tbl_size_rows}</tbody>
    </table>
  </div>
  <div>
    <h3 style="color:#e3b341">Top 20 Tables by Row Count</h3>
    <table>
      <thead><tr><th>Table</th><th>Rows</th><th>Size</th></tr></thead>
      <tbody>{tbl_row_rows}</tbody>
    </table>
  </div>
</div>
<h3 style="color:#f0883e;margin-top:20px">Special Data Type Columns</h3>
<table>
  <thead>
    <tr><th>Table</th><th>Column</th><th>Type</th><th>Nullable</th></tr>
  </thead>
  <tbody>{spec_cols_html}</tbody>
</table>"""

        # ── Section 5: Data Type Mapping ──────────────────────────────
        warn_types = {"XMLTYPE", "SDO_GEOMETRY", "BFILE", "SYS.ANYDATA",
                      "INTERVAL YEAR TO MONTH", "INTERVAL DAY TO SECOND",
                      "CLOB", "BLOB", "NCLOB", "RAW", "LONG RAW"}
        type_rows_html = ""
        for src, tgt in sorted(rpt.type_mapping.items()):
            cnt = rpt.type_distribution.get(src, 0)
            note = type_mapping_note(src, tgt, warn_types)
            warn = note != "Automatic"
            row_cls = " class='warn'" if warn else ""
            flag = " &#9888;" if warn else ""
            colour = "#f0883e" if warn else "#3fb950"
            type_rows_html += f"""
            <tr{row_cls}>
              <td><code>{_h(src)}{flag}</code></td>
              <td><code style="color:#3fb950">{_h(tgt)}</code></td>
              <td class="num">{cnt:,}</td>
              <td><span style='color:{colour}'>{_h(note)}</span></td>
            </tr>"""

        type_mapping_section = f"""
<table>
  <thead>
    <tr><th>Source Type</th><th>Target Type</th><th>Column Count</th><th>Notes</th></tr>
  </thead>
  <tbody>{type_rows_html}</tbody>
</table>"""

        # ── Section 6: Code & Logic Inventory ─────────────────────────
        code_rows_html = ""
        if rpt.code_objects:
            for co in rpt.code_objects:
                warn_html = ""
                if co.warnings:
                    warn_html = "<br>".join(
                        f"<small style='color:#f0883e'>&#9888; {_h(w)}</small>"
                        for w in co.warnings
                    )
                flags = []
                if co.has_dynamic_sql:
                    flags.append("<span class='flag-tag' style='background:#4a1e00'>DynSQL</span>")
                if co.has_dbms_calls:
                    flags.append("<span class='flag-tag' style='background:#1a0533'>DBMS</span>")
                if co.has_cursors:
                    flags.append("<span class='flag-tag' style='background:#0a2e1e'>Cursors</span>")
                if co.has_autonomous_tx:
                    flags.append("<span class='flag-tag' style='background:#4a0000'>AutoTX</span>")
                flags_html = " ".join(flags) if flags else ""
                auto_html = (
                    "<span style='color:#3fb950'>&#10003; Yes</span>"
                    if co.auto_convertible
                    else "<span style='color:#f85149'>&#10007; Manual</span>"
                )
                code_rows_html += f"""
                <tr>
                  <td class="tn">{_h(co.name)}</td>
                  <td><code style="color:#79c0ff">{_h(co.obj_type)}</code></td>
                  <td class="num">{co.line_count:,}</td>
                  <td>{_complexity_badge(co.complexity)}</td>
                  <td>{auto_html}</td>
                  <td>{flags_html}</td>
                  <td>{warn_html}</td>
                </tr>"""
        else:
            code_rows_html = (
                "<tr><td colspan='7' style='color:#8b949e;text-align:center'>"
                "No code objects found in schema</td></tr>"
            )

        _simple_cnt = sum(1 for c in rpt.code_objects if c.complexity == "SIMPLE")
        _medium_cnt = sum(1 for c in rpt.code_objects if c.complexity == "MEDIUM")
        _complex_cnt = sum(1 for c in rpt.code_objects if c.complexity == "COMPLEX")

        code_section = f"""
<div class="cards" style="margin-bottom:16px">
  <div class="card"><div class="card-val" style="color:#3fb950">{_simple_cnt}</div>
    <div class="card-lbl">Simple</div></div>
  <div class="card"><div class="card-val" style="color:#e3b341">{_medium_cnt}</div>
    <div class="card-lbl">Medium</div></div>
  <div class="card"><div class="card-val" style="color:#f85149">{_complex_cnt}</div>
    <div class="card-lbl">Complex</div></div>
  <div class="card"><div class="card-val" style="color:#92400e">{len(rpt.packages)}</div>
    <div class="card-lbl">Packages</div></div>
</div>
<table>
  <thead>
    <tr>
      <th>Name</th><th>Type</th><th>Lines</th><th>Complexity</th>
      <th>Auto-Convert</th><th>Flags</th><th>Warnings</th>
    </tr>
  </thead>
  <tbody>{code_rows_html}</tbody>
</table>"""

        # ── Section 7: Migration Strategy ─────────────────────────────
        phases_html = ""
        phases = [
            ("1. Schema Migration", "Create tables, sequences, indexes, constraints in target DB",
             "Automated"),
            ("2. Initial Bulk Load", "Transfer all table data using COPY/bulk insert",
             "Automated"),
            ("3. Code Migration", "Transpile procedures, functions, triggers to PL/pgSQL",
             "Semi-automated"),
            ("4. Data Validation", "Row count checks, checksum validation, sample queries",
             "Automated + Manual"),
            ("5. Cutover", "Switch application connections, decommission source",
             "Manual"),
        ]
        for phase, desc, effort in phases:
            phases_html += f"""
            <tr>
              <td style="color:#58a6ff;font-weight:600">{_h(phase)}</td>
              <td>{_h(desc)}</td>
              <td><span style="color:#79c0ff">{_h(effort)}</span></td>
            </tr>"""

        strategy_section = f"""
<div class="strategy-card">
  <div style="font-size:18px;font-weight:700;color:#58a6ff;margin-bottom:8px">
    Recommended Strategy: {_h(rpt.recommended_strategy)}
  </div>
  <div style="color:#8b949e;margin-bottom:4px">
    Downtime Expectation: <b style="color:#c9d1d9">{_h(rpt.downtime_expectation or "TBD")}</b>
  </div>
  <div style="color:#8b949e">
    Migration Type: <b style="color:#c9d1d9">{_h(rpt.migration_type)}</b>
  </div>
</div>
<h3 style="color:#e3b341;margin-top:20px">Migration Phases</h3>
<table>
  <thead><tr><th>Phase</th><th>Description</th><th>Effort</th></tr></thead>
  <tbody>{phases_html}</tbody>
</table>"""

        # ── Section 8: Performance Planning ───────────────────────────
        perf_section = f"""
<table class="info-table">
  <tr><th>Parameter</th><th>Estimate</th><th>Notes</th></tr>
  <tr>
    <td>Baseline Throughput</td>
    <td><b>{base_rps:,} rows/sec</b></td>
    <td>Oracle → PostgreSQL on average hardware</td>
  </tr>
  <tr>
    <td>Adjusted Throughput</td>
    <td><b>{est_rps:,} rows/sec</b></td>
    <td>{"LOB columns detected — reduced throughput" if has_lob else "No LOB columns — full throughput"}</td>
  </tr>
  <tr>
    <td>Total Rows</td>
    <td><b>{rpt.total_rows:,}</b></td>
    <td>Sum of all table row counts</td>
  </tr>
  <tr>
    <td>Estimated Migration Time</td>
    <td><b>{est_hrs:.1f} hours</b></td>
    <td>Single-threaded estimate; parallel reduces this</td>
  </tr>
  <tr>
    <td>Recommended Parallel Workers</td>
    <td><b>{parallel_workers}</b></td>
    <td>Based on table count ({len(rpt.tables)})</td>
  </tr>
  <tr>
    <td>Total Data Size</td>
    <td><b>{rpt.total_size_gb:.2f} GB</b></td>
    <td>Uncompressed table data</td>
  </tr>
  <tr>
    <td>Network Throughput Needed</td>
    <td><b>~{max(1, int(rpt.total_size_gb / max(est_hrs, 0.1)))} GB/hr</b></td>
    <td>Ensure network bandwidth supports this rate</td>
  </tr>
</table>
<div class="info-box" style="margin-top:14px">
  <b>Performance Recommendations:</b>
  <ul style="margin:6px 0 0 0;padding-left:20px;color:#8b949e">
    <li>Disable target table indexes and constraints during bulk load — re-enable after</li>
    <li>Use COPY protocol (PostgreSQL) for maximum throughput</li>
    <li>Set <code>maintenance_work_mem = 1GB</code> on target during index rebuild</li>
    <li>Batch size: 10,000–100,000 rows per commit for optimal performance</li>
    <li>Consider disabling WAL logging (<code>UNLOGGED</code> tables) during initial load</li>
  </ul>
</div>"""

        # ── Section 9: Security & Compliance ──────────────────────────
        user_rows_html = ""
        if rpt.users:
            for u in rpt.users[:50]:
                status_color = "#3fb950" if u.status == "OPEN" else "#f85149"
                user_rows_html += f"""
                <tr>
                  <td><code>{_h(u.username)}</code></td>
                  <td style="color:{status_color}">{_h(u.status)}</td>
                </tr>"""
        else:
            user_rows_html = (
                "<tr><td colspan='2' style='color:#8b949e;text-align:center'>"
                "User information not available</td></tr>"
            )

        security_section = f"""
<div class="info-box">
  <b>Security Migration Checklist:</b>
  <ul style="margin:6px 0 0 0;padding-left:20px;color:#8b949e">
    <li>Review and recreate Oracle roles as PostgreSQL roles</li>
    <li>Map Oracle system privileges to PostgreSQL GRANT statements</li>
    <li>Verify row-level security (Oracle VPD → PostgreSQL RLS)</li>
    <li>Review encrypted columns (Oracle TDE → PostgreSQL pgcrypto)</li>
    <li>Audit trail: Oracle FGA → PostgreSQL audit logging extension</li>
    <li>Recreate Oracle synonyms as PostgreSQL views or search_path aliases</li>
  </ul>
</div>
<h3 style="color:#e3b341;margin-top:16px">Database Users ({len(rpt.users)} found)</h3>
<table>
  <thead><tr><th>Username</th><th>Status</th></tr></thead>
  <tbody>{user_rows_html}</tbody>
</table>"""

        # ── Section 10: Data Validation Strategy ──────────────────────
        validation_section = f"""
<div class="info-box">
  <b>Validation Plan:</b>
  <ul style="margin:6px 0 0 0;padding-left:20px;color:#8b949e">
    <li><b>Row Count Validation:</b> Compare SELECT COUNT(*) on each table in source and target</li>
    <li><b>Checksum Validation:</b> Use MD5/SHA hash on key columns for critical tables</li>
    <li><b>Sample Row Validation:</b> Random sample 0.1% of rows, compare field-by-field</li>
    <li><b>Referential Integrity:</b> Verify all FK relationships are satisfied in target</li>
    <li><b>Data Type Accuracy:</b> Spot-check DATE/TIMESTAMP precision, NUMERIC scale</li>
    <li><b>LOB Content:</b> Validate CLOB/BLOB sizes match (byte count comparison)</li>
    <li><b>Sequence Values:</b> Verify sequences are reset to correct next values</li>
  </ul>
</div>
<table class="info-table" style="margin-top:14px">
  <tr><th>Validation Check</th><th>Priority</th><th>Method</th></tr>
  <tr><td>Row count — all tables</td><td>{_sev_badge("CRITICAL")}</td>
      <td>Automated SQL comparison</td></tr>
  <tr><td>PK uniqueness</td><td>{_sev_badge("CRITICAL")}</td>
      <td>SELECT COUNT / COUNT DISTINCT</td></tr>
  <tr><td>FK integrity</td><td>{_sev_badge("HIGH")}</td>
      <td>Enable FK constraints, check violations</td></tr>
  <tr><td>NULL value distribution</td><td>{_sev_badge("HIGH")}</td>
      <td>Compare NULL counts per column</td></tr>
  <tr><td>Data type fidelity</td><td>{_sev_badge("MEDIUM")}</td>
      <td>Sample-based comparison</td></tr>
  <tr><td>Application smoke test</td><td>{_sev_badge("CRITICAL")}</td>
      <td>Run application test suite against target DB</td></tr>
</table>"""

        # ── Section 11: Testing Checklist ─────────────────────────────
        testing_section = f"""
<div style="display:grid;grid-template-columns:1fr 1fr 1fr;gap:20px">
  <div>
    <h3 style="color:#58a6ff">Pre-Migration</h3>
    <ul class="checklist">
      {_checkitem("Backup source database")}
      {_checkitem("Validate source DB connectivity")}
      {_checkitem("Validate target DB connectivity")}
      {_checkitem("Review assessment report")}
      {_checkitem("Resolve all CRITICAL manual items")}
      {_checkitem("Test schema creation script")}
      {_checkitem("Verify disk space on target")}
      {_checkitem("Allocate maintenance window")}
      {_checkitem("Notify stakeholders")}
      {_checkitem("Disable application writes (if offline)")}
    </ul>
  </div>
  <div>
    <h3 style="color:#e3b341">During Migration</h3>
    <ul class="checklist">
      {_checkitem("Monitor migration progress")}
      {_checkitem("Check error log every 15 min")}
      {_checkitem("Verify row counts incrementally")}
      {_checkitem("Monitor target disk usage")}
      {_checkitem("Monitor network throughput")}
      {_checkitem("Keep rollback plan ready")}
      {_checkitem("Document any manual interventions")}
    </ul>
  </div>
  <div>
    <h3 style="color:#3fb950">Post-Migration</h3>
    <ul class="checklist">
      {_checkitem("Validate all row counts")}
      {_checkitem("Run checksum validation")}
      {_checkitem("Enable all FK constraints")}
      {_checkitem("Rebuild indexes (if disabled)")}
      {_checkitem("Update statistics (ANALYZE)")}
      {_checkitem("Test all stored procedures")}
      {_checkitem("Run application regression tests")}
      {_checkitem("Verify sequence next values")}
      {_checkitem("Check application logs for errors")}
      {_checkitem("Performance benchmark comparison")}
      {_checkitem("Sign-off from QA team")}
    </ul>
  </div>
</div>"""

        # ── Section 12: Manual Intervention Required ───────────────────
        manual_rows_html = ""
        if rpt.manual_items:
            for item in rpt.manual_items:
                cat_color = {
                    "CODE": "#7c3aed", "SCHEMA": "#1e40af",
                    "DATA": "#065f46", "SECURITY": "#92400e",
                    "PERFORMANCE": "#b45309"
                }.get(item.category, "#444")
                manual_rows_html += f"""
                <tr>
                  <td>{_sev_badge(item.severity)}</td>
                  <td><span style="background:{cat_color};color:#fff;padding:2px 7px;
                      border-radius:8px;font-size:11px">{_h(item.category)}</span></td>
                  <td class="tn">{_h(item.object_name)}</td>
                  <td>{_h(item.description)}</td>
                  <td style="color:#79c0ff">{_h(item.recommendation)}</td>
                </tr>"""
        else:
            manual_rows_html = (
                "<tr><td colspan='5' style='color:#3fb950;text-align:center'>"
                "&#10003; No manual intervention items identified</td></tr>"
            )

        critical_count = sum(1 for m in rpt.manual_items if m.severity == "CRITICAL")
        high_count = sum(1 for m in rpt.manual_items if m.severity == "HIGH")

        manual_section = f"""
<div style="background:#1a0000;border:2px solid #f85149;border-radius:8px;
            padding:14px 18px;margin-bottom:16px">
  <div style="color:#f85149;font-weight:700;font-size:15px;margin-bottom:6px">
    &#9888; Manual Intervention Required
  </div>
  <div style="color:#8b949e">
    <b style="color:#f85149">{critical_count}</b> CRITICAL &nbsp;|&nbsp;
    <b style="color:#f0883e">{high_count}</b> HIGH &nbsp;|&nbsp;
    <b>{len(rpt.manual_items)}</b> total items require human attention before going live.
  </div>
</div>
<table>
  <thead>
    <tr>
      <th>Severity</th><th>Category</th><th>Object</th>
      <th>Description</th><th>Recommendation</th>
    </tr>
  </thead>
  <tbody>{manual_rows_html}</tbody>
</table>"""

        # ── Issues section ─────────────────────────────────────────────
        issues_html = ""
        if rpt.issues:
            for iss in rpt.issues:
                issues_html += f"<li class='issue'>{iss}</li>\n"
            issues_html = f"<ul class='issues'>{issues_html}</ul>"
        else:
            issues_html = "<p class='ok'>&#10003; No critical issues detected.</p>"

        # ── Full tables table ──────────────────────────────────────────
        tbl_rows_html = ""
        for t in rpt.tables:
            pk_html = (
                f"<span class='pk'>{_h(', '.join(t.pk_columns))}</span>"
                if t.pk_columns else "<span class='no-pk'>&#9888; none</span>"
            )
            tbl_rows_html += f"""
            <tr>
              <td class="tn">{_h(t.name)}</td>
              <td class="num">{t.row_count:,}</td>
              <td class="num">{_size_str(t.size_bytes)}</td>
              <td class="num">{t.column_count}</td>
              <td>{pk_html}</td>
              <td class="num">{t.fk_count}</td>
              <td class="num">{t.index_count}</td>
              <td class="num">{t.trigger_count}</td>
              <td class="num">{t.check_count + t.unique_count}</td>
            </tr>"""

        # ── TOC items ──────────────────────────────────────────────────
        toc_items = [
            ("sec1", "1. Executive Summary"),
            ("sec2", "2. Source System"),
            ("sec3", "3. Schema Inventory"),
            ("sec4", "4. Data Profiling"),
            ("sec5", "5. Type Mapping"),
            ("sec6", "6. Code & Logic"),
            ("sec7", "7. Migration Strategy"),
            ("sec8", "8. Performance"),
            ("sec9", "9. Security"),
            ("sec10", "10. Validation"),
            ("sec11", "11. Testing"),
            ("sec12", "12. Manual Items"),
        ]
        toc_html = "\n".join(
            f'<li><a href="#{aid}" class="toc-link">{_h(label)}</a></li>'
            for aid, label in toc_items
        )

        return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8">
  <meta name="viewport" content="width=device-width, initial-scale=1.0">
  <title>Migration Assessment: {_h(rpt.schema)}</title>
  <style>
    * {{ box-sizing: border-box; margin: 0; padding: 0; }}
    body {{
      font-family: 'Segoe UI', Arial, sans-serif;
      background: #0d1117;
      color: #c9d1d9;
      display: flex;
      min-height: 100vh;
    }}

    /* ── Table of Contents sidebar ── */
    #toc {{
      position: fixed;
      top: 0;
      left: 0;
      width: 200px;
      height: 100vh;
      background: #010409;
      border-right: 1px solid #21262d;
      padding: 20px 12px;
      overflow-y: auto;
      z-index: 100;
    }}
    #toc h4 {{
      color: #58a6ff;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.08em;
      margin-bottom: 12px;
    }}
    #toc ul {{ list-style: none; }}
    #toc li {{ margin-bottom: 2px; }}
    .toc-link {{
      display: block;
      padding: 5px 8px;
      border-radius: 5px;
      color: #8b949e;
      text-decoration: none;
      font-size: 12px;
      transition: background 0.15s, color 0.15s;
    }}
    .toc-link:hover {{
      background: #161b22;
      color: #58a6ff;
    }}

    /* ── Main content ── */
    #main {{
      margin-left: 210px;
      padding: 28px 32px;
      flex: 1;
      max-width: 1400px;
    }}

    h1 {{ color: #58a6ff; margin-bottom: 4px; font-size: 22px; }}
    h2 {{
      color: #79c0ff;
      border-bottom: 1px solid #30363d;
      padding-bottom: 6px;
      margin-top: 36px;
      margin-bottom: 16px;
      font-size: 17px;
      scroll-margin-top: 20px;
    }}
    h3 {{ color: #e3b341; margin-top: 20px; margin-bottom: 10px; font-size: 14px; }}

    .meta {{ color: #8b949e; font-size: 13px; margin-bottom: 20px; }}

    /* ── Cards ── */
    .cards {{ display: flex; flex-wrap: wrap; gap: 12px; margin: 16px 0 20px; }}
    .card {{
      background: #161b22;
      border: 1px solid #30363d;
      border-radius: 8px;
      padding: 14px 20px;
      min-width: 110px;
      text-align: center;
    }}
    .card-val {{ font-size: 22px; font-weight: 700; }}
    .card-lbl {{ font-size: 10px; color: #8b949e; margin-top: 4px; text-transform: uppercase; letter-spacing: 0.06em; }}
    .num-big {{ font-size: 22px; font-weight: 700; }}

    /* ── Executive Summary card ── */
    .exec-card {{
      background: #161b22;
      border: 1px solid #30363d;
      border-radius: 10px;
      padding: 20px 24px;
      margin: 16px 0 24px;
    }}
    .exec-row {{ display: flex; flex-wrap: wrap; gap: 20px; }}
    .exec-block {{ min-width: 120px; }}
    .exec-label {{ font-size: 11px; color: #8b949e; text-transform: uppercase; letter-spacing: 0.06em; margin-bottom: 5px; }}
    .exec-value {{ font-size: 14px; color: #c9d1d9; }}

    /* ── Strategy card ── */
    .strategy-card {{
      background: #0d2137;
      border: 1px solid #1f4e79;
      border-radius: 10px;
      padding: 18px 22px;
      margin: 12px 0;
    }}

    /* ── Info box ── */
    .info-box {{
      background: #161b22;
      border: 1px solid #30363d;
      border-radius: 8px;
      padding: 14px 18px;
    }}

    /* ── Tables ── */
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 13px;
      margin: 10px 0;
    }}
    th {{
      background: #161b22;
      color: #8b949e;
      text-align: left;
      padding: 8px 10px;
      border-bottom: 2px solid #30363d;
      font-size: 11px;
      text-transform: uppercase;
      letter-spacing: 0.05em;
    }}
    td {{ padding: 7px 10px; border-bottom: 1px solid #21262d; vertical-align: top; }}
    tr:hover td {{ background: #161b22; }}
    .info-table td:first-child {{ color: #8b949e; width: 220px; }}
    .num {{ text-align: right; color: #79c0ff; font-variant-numeric: tabular-nums; }}
    .tn {{ font-family: 'Consolas', monospace; color: #e3b341; font-weight: 600; }}
    .pk {{ color: #3fb950; font-family: monospace; font-size: 12px; }}
    .no-pk {{ color: #f85149; font-weight: 600; }}
    code {{
      background: #161b22;
      padding: 2px 6px;
      border-radius: 4px;
      font-family: 'Consolas', monospace;
      font-size: 12px;
    }}
    tr.warn td {{ background: #1a1000; }}
    tr.warn code {{ color: #f0883e; }}

    /* ── Tags ── */
    .tags {{ display: flex; flex-wrap: wrap; gap: 6px; margin: 8px 0 16px; }}
    .flag-tag {{
      color: #fff;
      padding: 1px 7px;
      border-radius: 8px;
      font-size: 10px;
      font-weight: 600;
    }}

    /* ── Issues ── */
    .issues {{ list-style: none; padding: 0; }}
    .issue {{
      background: #2d1111;
      border-left: 3px solid #f85149;
      padding: 8px 12px;
      margin: 5px 0;
      border-radius: 0 6px 6px 0;
    }}
    .ok {{ color: #3fb950; font-weight: 600; }}

    /* ── Checklist ── */
    .checklist {{ list-style: none; padding: 0; }}
    .chk {{
      padding: 4px 0;
      color: #8b949e;
      font-size: 13px;
    }}

    /* ── Footer ── */
    .footer {{
      margin-top: 48px;
      color: #484f58;
      font-size: 12px;
      border-top: 1px solid #21262d;
      padding-top: 14px;
    }}

    /* ── Print styles ── */
    @media print {{
      #toc {{ display: none; }}
      #main {{ margin-left: 0; padding: 16px; }}
      body {{ background: #fff; color: #000; }}
      h1, h2 {{ color: #003399; }}
      .exec-card, .strategy-card, .info-box, .card {{
        border: 1px solid #ccc;
        background: #f9f9f9;
      }}
      table {{ font-size: 11px; }}
      .footer {{ color: #666; }}
    }}
  </style>
</head>
<body>

<!-- Table of Contents -->
<nav id="toc">
  <h4>Contents</h4>
  <ul>{toc_html}</ul>
</nav>

<!-- Main Content -->
<div id="main">

<h1>Database Migration Assessment Report</h1>
<div class="meta">
  Source: <b>{_h(rpt.source_db_type.upper())}</b> &nbsp;|&nbsp;
  Host: <b>{_h(rpt.source_host)}</b> &nbsp;|&nbsp;
  Schema: <b>{_h(rpt.schema)}</b> &nbsp;|&nbsp;
  Generated: <b>{_h(rpt.generated_at)}</b> &nbsp;|&nbsp;
  Scan time: <b>{rpt.elapsed_sec:.1f}s</b>
</div>

<!-- Section 1 -->
<h2 id="sec1">1. Executive Summary</h2>
{exec_summary}

<!-- Section 2 -->
<h2 id="sec2">2. Source System Analysis</h2>
{src_system}

<!-- Section 3 -->
<h2 id="sec3">3. Schema Inventory</h2>
{schema_inv}

<h3 style="margin-top:20px">All Tables</h3>
<table>
  <thead>
    <tr>
      <th>Table</th><th>Rows</th><th>Size</th><th>Cols</th>
      <th>Primary Key</th><th>FKs</th><th>Indexes</th>
      <th>Triggers</th><th>Constraints</th>
    </tr>
  </thead>
  <tbody>{tbl_rows_html}</tbody>
</table>

<!-- Section 4 -->
<h2 id="sec4">4. Data Profiling</h2>
{data_profiling}

<!-- Section 5 -->
<h2 id="sec5">5. Data Type Mapping</h2>
{type_mapping_section}

<!-- Section 6 -->
<h2 id="sec6">6. Code &amp; Logic Inventory</h2>
{code_section}

<!-- Section 7 -->
<h2 id="sec7">7. Migration Strategy</h2>
{strategy_section}

<!-- Section 8 -->
<h2 id="sec8">8. Performance Planning</h2>
{perf_section}

<!-- Section 9 -->
<h2 id="sec9">9. Security &amp; Compliance</h2>
{security_section}

<!-- Section 10 -->
<h2 id="sec10">10. Data Validation Strategy</h2>
{validation_section}

<!-- Section 11 -->
<h2 id="sec11">11. Testing Checklist</h2>
{testing_section}

<!-- Section 12 -->
<h2 id="sec12" style="color:#f85149">12. Manual Intervention Required</h2>
{manual_section}

<!-- Issues & Warnings -->
<h2 style="margin-top:36px">Issues &amp; Warnings</h2>
{issues_html}

<div class="footer">
  Generated by DBMigrate Pro &nbsp;&middot;&nbsp;
  Assessment of <b>{_h(rpt.schema)}</b> on <b>{_h(rpt.source_db_type.upper())}</b>
  &nbsp;&middot;&nbsp; {_h(rpt.generated_at)}
</div>

</div><!-- /main -->
</body>
</html>"""
