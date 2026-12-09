"""
Due Diligence Engine — comprehensive source database analysis for migration readiness.

Performs deep analysis of:
  1. Database Size & Growth (tablespace, data files, growth rate)
  2. Encryption & Security (TDE, column encryption, SSL, users/roles)
  3. PII Detection (email, SSN, phone, credit card, passport patterns)
  4. Data Retention & Archival (old data, temporal tables, audit logs)
  5. Activity Analysis (frequently updated tables, hot tables, DML rates)
  6. Resource Utilization (CPU, memory, I/O, connections, sessions)
  7. Target Server Sizing Recommendation (CPU, RAM, storage, IOPS)

Zero external APIs — pure SQL queries + heuristics.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Dict, List, Optional

from loguru import logger


# ── Data Models ──────────────────────────────────────────────────────────────

class DDSeverity(Enum):
    CRITICAL = "critical"
    WARNING  = "warning"
    INFO     = "info"
    OK       = "ok"


class DDCategory(Enum):
    SIZE            = "Database Size"
    ENCRYPTION      = "Encryption & Security"
    PII             = "PII Detection"
    RETENTION       = "Data Retention"
    ACTIVITY        = "Table Activity"
    RESOURCE        = "Resource Utilization"
    TARGET_SIZING   = "Target Sizing"


@dataclass
class DDFinding:
    """A single due diligence finding."""
    category:       DDCategory
    severity:       DDSeverity
    title:          str
    value:          str
    description:    str
    recommendation: str = ""
    sql_used:       str = ""


@dataclass
class SizingRecommendation:
    """Target server sizing recommendation."""
    cpu_cores:      int
    ram_gb:         int
    storage_gb:     int
    storage_type:   str   # SSD / NVMe / HDD
    iops_required:  int
    network_mbps:   int
    pg_shared_buffers:  str
    pg_effective_cache: str
    pg_work_mem:    str
    pg_max_connections: int
    cloud_instance: str   # e.g. "AWS r6g.2xlarge"
    rationale:      str


@dataclass
class DueDiligenceReport:
    """Complete due diligence report."""
    source_db_type:  str
    source_host:     str
    source_schema:   str
    findings:        List[DDFinding] = field(default_factory=list)
    sizing:          Optional[SizingRecommendation] = None
    generated_at:    datetime = field(default_factory=datetime.utcnow)

    # Summary metrics
    total_size_gb:   float = 0.0
    total_tables:    int = 0
    total_rows:      int = 0
    total_indexes:   int = 0
    pii_columns:     int = 0
    encrypted_cols:  int = 0
    hot_tables:      int = 0
    lob_size_gb:     float = 0.0   # of total_size_gb: LOB segments (cold, out of row)
    rows_note:       str = ""      # how total_rows was obtained (estimate from stats)
    user_sessions:   int = 0       # active USER sessions (background processes excluded)

    @property
    def risk_score(self) -> int:
        crit = sum(1 for f in self.findings if f.severity == DDSeverity.CRITICAL)
        warn = sum(1 for f in self.findings if f.severity == DDSeverity.WARNING)
        return min(100, crit * 25 + warn * 10)

    @property
    def risk_level(self) -> str:
        s = self.risk_score
        if s >= 75: return "CRITICAL"
        if s >= 50: return "HIGH"
        if s >= 25: return "MEDIUM"
        return "LOW"


# ── Due Diligence Engine ─────────────────────────────────────────────────────

class DueDiligenceEngine:
    """
    Runs comprehensive due diligence analysis on a source database.
    All analysis is done via SQL queries — zero external APIs.
    """

    def __init__(self, connector, db_type: str, schema: str, host: str = ""):
        self.conn = connector
        self.db_type = db_type.lower()
        self.schema = schema
        self.host = host

    def run(self, progress_cb=None) -> DueDiligenceReport:
        """Execute full due diligence analysis."""
        report = DueDiligenceReport(
            source_db_type=self.db_type,
            source_host=self.host,
            source_schema=self.schema,
        )

        steps = [
            ("Analyzing database size...", self._analyze_size),
            ("Checking encryption & security...", self._analyze_encryption),
            ("Scanning for PII data...", self._analyze_pii),
            ("Analyzing data retention...", self._analyze_retention),
            ("Detecting table activity patterns...", self._analyze_activity),
            ("Checking resource utilization...", self._analyze_resources),
        ]

        for i, (label, fn) in enumerate(steps):
            if progress_cb:
                progress_cb(label, int((i / len(steps)) * 100))
            try:
                findings = fn(report)
                report.findings.extend(findings)
            except Exception as e:
                logger.warning(f"Due diligence step failed ({label}): {e}")
                report.findings.append(DDFinding(
                    category=DDCategory.SIZE,
                    severity=DDSeverity.WARNING,
                    title=f"Analysis step failed: {label}",
                    value="Error",
                    description=str(e),
                ))

        # Generate target sizing based on collected metrics
        report.sizing = self._recommend_target_sizing(report)
        report.findings.extend(self._sizing_findings(report.sizing))

        if progress_cb:
            progress_cb("Due diligence complete", 100)

        logger.success(
            f"Due diligence complete: {len(report.findings)} findings, "
            f"risk={report.risk_level} ({report.risk_score})"
        )
        return report

    # ══════════════════════════════════════════════════════════════════════
    # 1. DATABASE SIZE ANALYSIS
    # ══════════════════════════════════════════════════════════════════════

    def _analyze_size(self, report: DueDiligenceReport) -> List[DDFinding]:
        findings = []

        if self.db_type == "oracle":
            # Total DB size — all segments the schema owns (tables, LOBs, indexes).
            # A failed read is UNKNOWN, never 0 GB: sizing is derived from it.
            row = self._safe_fetchone(
                "SELECT SUM(bytes)/1024/1024/1024 FROM dba_segments WHERE owner = UPPER(:s)",
                {"s": self.schema}
            )
            if row is None:
                row = self._safe_fetchone("SELECT SUM(bytes)/1024/1024/1024 FROM user_segments "
                                          "WHERE USER = UPPER(:s)", {"s": self.schema})
            total_gb = float(row[0]) if row and row[0] else 0
            if row is None or row[0] is None:
                findings.append(DDFinding(
                    category=DDCategory.SIZE, severity=DDSeverity.WARNING,
                    title="Database size could not be read",
                    value="UNKNOWN",
                    description="DBA_SEGMENTS is not readable by this user, so the size "
                                "below and the target sizing derived from it are not reliable.",
                    recommendation="GRANT SELECT ON DBA_SEGMENTS (and DBA_LOBS) to the "
                                   "assessment user, then re-run.",
                ))

            # Table count + row count (optimizer statistics — an estimate)
            tbl_row = self._safe_fetchone(
                "SELECT COUNT(*), SUM(NVL(num_rows,0)), MIN(last_analyzed), "
                "SUM(CASE WHEN last_analyzed IS NULL THEN 1 ELSE 0 END) "
                "FROM all_tables WHERE owner = UPPER(:s)",
                {"s": self.schema}
            )
            tbl_count = int(tbl_row[0]) if tbl_row else 0
            total_rows = int(tbl_row[1]) if tbl_row and tbl_row[1] else 0
            if tbl_row:
                oldest = tbl_row[2].strftime("%Y-%m-%d") if tbl_row[2] else "never"
                never = int(tbl_row[3] or 0)
                report.rows_note = (f"estimated from optimizer statistics (oldest gathered "
                                    f"{oldest}{f'; {never} table(s) never analyzed' if never else ''})")

            # Index count
            idx_row = self._safe_fetchone(
                "SELECT COUNT(*) FROM all_indexes WHERE owner = UPPER(:s)",
                {"s": self.schema}
            )
            idx_count = int(idx_row[0]) if idx_row else 0

            # Largest tables by real storage, LOB segments included — table
            # blocks alone showed AUDIT_LOG as 135 MB when it held 13.7 GB.
            from schema.oracle_sizes import oracle_table_sizes
            sizes, _src = oracle_table_sizes(self.conn, self.schema)
            stats_rows = {str(r[0]): int(r[1] or 0) for r in self._safe_fetchall(
                "SELECT table_name, NVL(num_rows,0) FROM all_tables WHERE owner = UPPER(:s)",
                {"s": self.schema})}
            if sizes:
                report.lob_size_gb = sum(lb for _tb, lb in sizes.values()) / 1024 ** 3
                ranked = sorted(sizes.items(), key=lambda kv: -(kv[1][0] + kv[1][1]))[:10]
                top_tables = [(t, stats_rows.get(t, 0), (tb + lb) / 1048576, lb / 1048576)
                              for t, (tb, lb) in ranked]
            else:
                top_tables = self._safe_fetchall(
                    "SELECT table_name, NVL(num_rows,0), "
                    "NVL(blocks*8192,0)/1024/1024 AS size_mb "
                    "FROM all_tables WHERE owner = UPPER(:s) "
                    "ORDER BY blocks DESC NULLS LAST FETCH FIRST 10 ROWS ONLY",
                    {"s": self.schema}
                )

            # Tablespace usage
            ts_rows = self._safe_fetchall(
                "SELECT tablespace_name, "
                "SUM(bytes)/1024/1024/1024 AS used_gb "
                "FROM dba_segments WHERE owner = UPPER(:s) "
                "GROUP BY tablespace_name ORDER BY used_gb DESC",
                {"s": self.schema}
            )

        elif self.db_type == "postgres":
            row = self._safe_fetchone(
                "SELECT pg_database_size(current_database())::FLOAT / 1024/1024/1024"
            )
            total_gb = float(row[0]) if row and row[0] else 0

            tbl_row = self._safe_fetchone(
                "SELECT COUNT(*), SUM(n_live_tup) FROM pg_stat_user_tables "
                "WHERE schemaname = %s", (self.schema,)
            )
            tbl_count = int(tbl_row[0]) if tbl_row else 0
            total_rows = int(tbl_row[1]) if tbl_row and tbl_row[1] else 0

            idx_row = self._safe_fetchone(
                "SELECT COUNT(*) FROM pg_indexes WHERE schemaname = %s", (self.schema,)
            )
            idx_count = int(idx_row[0]) if idx_row else 0

            top_tables = self._safe_fetchall(
                "SELECT relname, n_live_tup, "
                "pg_total_relation_size(c.oid)::FLOAT/1024/1024 "
                "FROM pg_class c JOIN pg_namespace n ON c.relnamespace=n.oid "
                "WHERE n.nspname=%s AND c.relkind='r' "
                "ORDER BY pg_total_relation_size(c.oid) DESC LIMIT 10",
                (self.schema,)
            )
            ts_rows = []

        elif self.db_type in ("mysql", "mariadb"):
            row = self._safe_fetchone(
                "SELECT SUM(data_length + index_length)/1024/1024/1024 "
                "FROM information_schema.tables WHERE table_schema = %s",
                (self.schema,)
            )
            total_gb = float(row[0]) if row and row[0] else 0

            tbl_row = self._safe_fetchone(
                "SELECT COUNT(*), SUM(table_rows) FROM information_schema.tables "
                "WHERE table_schema = %s AND table_type = 'BASE TABLE'",
                (self.schema,)
            )
            tbl_count = int(tbl_row[0]) if tbl_row else 0
            total_rows = int(tbl_row[1]) if tbl_row and tbl_row[1] else 0

            idx_row = self._safe_fetchone(
                "SELECT COUNT(DISTINCT index_name) FROM information_schema.statistics "
                "WHERE table_schema = %s", (self.schema,)
            )
            idx_count = int(idx_row[0]) if idx_row else 0

            top_tables = self._safe_fetchall(
                "SELECT table_name, table_rows, "
                "(data_length + index_length)/1024/1024 "
                "FROM information_schema.tables "
                "WHERE table_schema = %s ORDER BY data_length DESC LIMIT 10",
                (self.schema,)
            )
            ts_rows = []
        else:
            total_gb = 0; tbl_count = 0; total_rows = 0; idx_count = 0
            top_tables = []; ts_rows = []

        report.total_size_gb = total_gb
        report.total_tables = tbl_count
        report.total_rows = total_rows
        report.total_indexes = idx_count

        lob_note = ""
        if report.lob_size_gb and total_gb:
            lob_note = (f" {report.lob_size_gb:.2f} GB of it ({100 * report.lob_size_gb / total_gb:.0f}%) "
                        f"is LOB data stored out of row, which drives storage and load time "
                        f"but needs little memory.")
        rows_txt = f"~{total_rows:,} rows ({report.rows_note})" if report.rows_note else f"{total_rows:,} rows"
        findings.append(DDFinding(
            category=DDCategory.SIZE,
            severity=DDSeverity.INFO,
            title="Total Database Size",
            value=f"{total_gb:.2f} GB",
            description=f"Schema '{self.schema}' occupies {total_gb:.2f} GB across {tbl_count} tables "
                        f"with {rows_txt} and {idx_count} indexes.{lob_note}",
        ))

        if total_gb > 500:
            findings.append(DDFinding(
                category=DDCategory.SIZE, severity=DDSeverity.CRITICAL,
                title="Very Large Database (>500 GB)",
                value=f"{total_gb:.1f} GB",
                description="Database exceeds 500 GB. Migration will require careful planning for downtime window, network bandwidth, and target storage provisioning.",
                recommendation="Use FlashDirectPipe with 256 workers. Plan for 2-4 hour migration window. Ensure target has 1.5x storage.",
            ))
        elif total_gb > 100:
            findings.append(DDFinding(
                category=DDCategory.SIZE, severity=DDSeverity.WARNING,
                title="Large Database (>100 GB)",
                value=f"{total_gb:.1f} GB",
                description="Database exceeds 100 GB. FlashDirectPipe recommended for optimal throughput.",
                recommendation="Use parallel migration with auto-tuned workers.",
            ))

        # Top tables
        if top_tables:
            def _line(r):
                s = f"  {r[0]}: {int(r[1] or 0):,} rows, {float(r[2] or 0):,.1f} MB"
                if len(r) > 3 and r[3]:
                    s += f" (of which LOB {float(r[3]):,.1f} MB)"
                return s
            top_str = "\n".join(_line(r) for r in top_tables[:5])
            findings.append(DDFinding(
                category=DDCategory.SIZE, severity=DDSeverity.INFO,
                title="Top 5 Largest Tables",
                value=f"{len(top_tables)} tables analyzed",
                description=top_str,
            ))

        return findings

    # ══════════════════════════════════════════════════════════════════════
    # 2. ENCRYPTION & SECURITY
    # ══════════════════════════════════════════════════════════════════════

    def _analyze_encryption(self, report: DueDiligenceReport) -> List[DDFinding]:
        findings = []

        if self.db_type == "oracle":
            # TDE (Transparent Data Encryption)
            tde_row = self._safe_fetchone(
                "SELECT COUNT(*) FROM dba_encrypted_columns WHERE owner = UPPER(:s)",
                {"s": self.schema}
            )
            enc_count = int(tde_row[0]) if tde_row else 0
            report.encrypted_cols = enc_count

            if enc_count > 0:
                findings.append(DDFinding(
                    category=DDCategory.ENCRYPTION, severity=DDSeverity.WARNING,
                    title="Encrypted Columns Detected (TDE)",
                    value=f"{enc_count} columns",
                    description=f"{enc_count} columns use Oracle TDE. Target PostgreSQL must use pgcrypto or application-level encryption.",
                    recommendation="Install pgcrypto extension. Map TDE columns to pgp_sym_encrypt() or application-level AES.",
                ))
            else:
                findings.append(DDFinding(
                    category=DDCategory.ENCRYPTION, severity=DDSeverity.INFO,
                    title="No Column-Level Encryption",
                    value="None detected",
                    description="No TDE-encrypted columns found. Standard migration applies.",
                ))

            # Users & Roles — database-wide (not per schema). Oracle-maintained
            # accounts and roles are excluded: they are not recreated on PostgreSQL.
            user_row = self._safe_fetchone(
                "SELECT COUNT(*) FROM dba_users WHERE account_status = 'OPEN' "
                "AND oracle_maintained = 'N'"
            )
            role_row = self._safe_fetchone(
                "SELECT COUNT(*) FROM dba_roles WHERE oracle_maintained = 'N'"
            )
            grants_row = self._safe_fetchone(
                "SELECT COUNT(DISTINCT grantee) FROM dba_tab_privs WHERE owner = UPPER(:s)",
                {"s": self.schema}
            )
            u = str(int(user_row[0])) if user_row else "unknown"
            r = str(int(role_row[0])) if role_row else "unknown"
            g = str(int(grants_row[0])) if grants_row else "unknown"
            findings.append(DDFinding(
                category=DDCategory.ENCRYPTION, severity=DDSeverity.INFO,
                title="Users & Roles",
                value=f"{u} users, {r} roles (database-wide); {g} grantee(s) on this schema",
                description="Open, non-Oracle-maintained accounts and custom roles in the "
                            "database, and how many users/roles hold privileges on this "
                            "schema's objects. Passwords are not migrated.",
                recommendation="Export user/role definitions. Recreate on target with equivalent permissions.",
            ))

        elif self.db_type == "postgres":
            # Check for pgcrypto usage
            enc_row = self._safe_fetchone(
                "SELECT COUNT(*) FROM pg_extension WHERE extname = 'pgcrypto'"
            )
            has_pgcrypto = int(enc_row[0]) if enc_row else 0
            findings.append(DDFinding(
                category=DDCategory.ENCRYPTION, severity=DDSeverity.INFO,
                title="pgcrypto Extension",
                value="Installed" if has_pgcrypto else "Not installed",
                description="pgcrypto provides encryption functions for column-level encryption.",
            ))

            # SSL connections
            ssl_row = self._safe_fetchone("SHOW ssl")
            findings.append(DDFinding(
                category=DDCategory.ENCRYPTION, severity=DDSeverity.INFO,
                title="SSL/TLS Status",
                value=str(ssl_row[0]) if ssl_row else "unknown",
                description="SSL encryption status for client connections.",
            ))

        elif self.db_type in ("mysql", "mariadb"):
            # Check SSL
            ssl_rows = self._safe_fetchall("SHOW VARIABLES LIKE 'have_ssl'")
            ssl_val = ssl_rows[0][1] if ssl_rows else "unknown"
            findings.append(DDFinding(
                category=DDCategory.ENCRYPTION, severity=DDSeverity.INFO,
                title="SSL/TLS Status",
                value=ssl_val,
                description="MySQL SSL encryption for connections.",
            ))

        return findings

    # ══════════════════════════════════════════════════════════════════════
    # 3. PII DETECTION
    # ══════════════════════════════════════════════════════════════════════

    def _analyze_pii(self, report: DueDiligenceReport) -> List[DDFinding]:
        findings = []

        # (table, column) for every table column. Oracle: one catalog query
        # over all tables (it used to read only the first 50 tables).
        cols: List[tuple] = []
        if self.db_type == "oracle":
            cols = [(str(t), str(c)) for t, c in self._safe_fetchall(
                "SELECT c.table_name, c.column_name FROM all_tab_columns c "
                "JOIN all_tables t ON t.owner = c.owner AND t.table_name = c.table_name "
                "WHERE c.owner = UPPER(:s)", {"s": self.schema})]
        if not cols:
            try:
                for t in self.conn.list_tables(self.schema):
                    try:
                        meta = self.conn.get_table_meta(self.schema, t)
                        cols += [(meta.name, col.name) for col in meta.columns]
                    except Exception:
                        pass
            except Exception:
                pass

        # Matched against whole parts of the column name (split on "_"), or
        # the whole name — not substrings: "PAN" is in COMPANY, "CELL" in
        # CANCELLED, "SIN" in BUSINESS, "TEL" in HOTEL, "STATE" in STATEMENT.
        _PII_PATTERNS = {
            "Personal Name": ["FIRST_NAME", "FIRSTNAME", "LAST_NAME", "LASTNAME", "SURNAME",
                              "FULL_NAME", "FULLNAME", "MIDDLE_NAME", "MIDDLE_INITIAL",
                              "MAIDEN_NAME", "GIVEN_NAME", "FAMILY_NAME"],
            "Email":        ["EMAIL", "E_MAIL", "EMAILADDRESS", "EMAIL_ADDRESS"],
            "Phone":        ["PHONE", "MOBILE", "CELL", "CELLPHONE", "TEL", "FAX", "TELEPHONE"],
            "SSN / Tax ID": ["SSN", "SOCIAL_SECURITY", "SOCIALSECURITY", "SIN", "NIN", "TAX_ID",
                             "TAXID", "NATIONAL_ID", "AADHAAR", "PAN_NUMBER"],
            "Credit Card":  ["CREDIT_CARD", "CREDITCARD", "CARD_NUMBER", "CARDNUMBER", "CCN", "CVV"],
            "Passport":     ["PASSPORT", "PASSPORT_NO", "PASSPORT_NUMBER"],
            "Date of Birth":["DOB", "DATE_OF_BIRTH", "BIRTHDATE", "BIRTH_DATE", "BIRTHDAY"],
            "Gender":       ["GENDER", "SEX"],
            "Address":      ["ADDRESS", "STREET", "CITY", "ZIP", "POSTAL", "ZIP_CODE",
                             "POSTCODE", "POSTAL_CODE"],
            "Salary":       ["SALARY", "COMPENSATION", "WAGE", "PAY_RATE", "INCOME"],
            "Bank Account": ["BANK_ACCOUNT", "ACCOUNT_NUMBER", "IBAN", "ROUTING", "SWIFT"],
            "IP Address":   ["IP_ADDRESS", "IPADDRESS", "CLIENT_IP", "SOURCE_IP"],
            "Password":     ["PASSWORD", "PASSWD", "PWD", "PASS_HASH", "PASSWORD_HASH"],
            "Medical":      ["DIAGNOSIS", "MEDICAL", "HEALTH", "PATIENT", "PRESCRIPTION"],
        }

        def _matches(column: str, pattern: str) -> bool:
            return f"_{pattern}_" in f"_{column.upper()}_"

        pii_found: Dict[str, List] = {}
        for tname, cname in cols:
            for pii_type, patterns in _PII_PATTERNS.items():
                if any(_matches(cname, p) for p in patterns):
                    pii_found.setdefault(pii_type, []).append(f"{tname}.{cname}")
                    break

        total_pii = sum(len(v) for v in pii_found.values())
        report.pii_columns = total_pii

        if total_pii > 0:
            findings.append(DDFinding(
                category=DDCategory.PII,
                severity=DDSeverity.CRITICAL if total_pii > 10 else DDSeverity.WARNING,
                title=f"PII Data Detected: {total_pii} columns across {len(pii_found)} categories",
                value=f"{total_pii} PII columns",
                description="Personally Identifiable Information detected based on column naming patterns. Requires data masking or encryption strategy.",
                recommendation="Implement data masking for non-production environments. Use column-level encryption for sensitive data. Ensure GDPR/HIPAA compliance.",
            ))

            for pii_type, columns in sorted(pii_found.items()):
                findings.append(DDFinding(
                    category=DDCategory.PII,
                    severity=DDSeverity.WARNING if pii_type in ("SSN", "Credit Card", "Password", "Bank Account") else DDSeverity.INFO,
                    title=f"PII: {pii_type} ({len(columns)} columns)",
                    value=", ".join(columns[:5]) + ("..." if len(columns) > 5 else ""),
                    description=f"{len(columns)} column(s) likely contain {pii_type} data.",
                    recommendation=f"Review and classify {pii_type} columns. Apply appropriate data protection measures.",
                ))
        else:
            findings.append(DDFinding(
                category=DDCategory.PII, severity=DDSeverity.OK,
                title="No PII Columns Detected",
                value="0 columns",
                description="No column names matching common PII patterns were found. Manual review recommended for custom naming conventions.",
            ))

        return findings

    # ══════════════════════════════════════════════════════════════════════
    # 4. DATA RETENTION ANALYSIS
    # ══════════════════════════════════════════════════════════════════════

    def _analyze_retention(self, report: DueDiligenceReport) -> List[DDFinding]:
        findings = []

        # Detect audit/log/history tables
        try:
            tables = self.conn.list_tables(self.schema)
        except Exception:
            tables = []

        audit_tables = [t for t in tables if any(k in t.upper() for k in
            ["AUDIT", "LOG", "HISTORY", "ARCHIVE", "BACKUP", "OLD_", "_OLD", "TEMP_", "_TEMP"])]

        if audit_tables:
            findings.append(DDFinding(
                category=DDCategory.RETENTION,
                severity=DDSeverity.INFO,
                title=f"Audit/Log Tables Detected: {len(audit_tables)}",
                value=", ".join(audit_tables[:8]),
                description=f"{len(audit_tables)} tables appear to be audit/log/history tables. Consider whether all historical data needs to be migrated.",
                recommendation="Review retention policy. Consider migrating only recent data (e.g., last 2 years) and archiving older data.",
            ))

        # Large tables that might benefit from archival
        try:
            for t in tables:
                try:
                    meta = self.conn.get_table_meta(self.schema, t)
                    if meta.row_count and meta.row_count > 50_000_000:
                        findings.append(DDFinding(
                            category=DDCategory.RETENTION,
                            severity=DDSeverity.WARNING,
                            title=f"Very Large Table: {t} ({meta.row_count:,} rows)",
                            value=f"{meta.row_count:,} rows, {meta.size_bytes/1024**3:.1f} GB",
                            description=f"Table {t} has over 50M rows. Consider data archival or partitioning before migration.",
                            recommendation="Archive old data before migration. Use date-based partitioning on target.",
                        ))
                except Exception:
                    pass
        except Exception:
            pass

        return findings

    # ══════════════════════════════════════════════════════════════════════
    # 5. TABLE ACTIVITY ANALYSIS
    # ══════════════════════════════════════════════════════════════════════

    def _analyze_activity(self, report: DueDiligenceReport) -> List[DDFinding]:
        findings = []

        if self.db_type == "postgres":
            # pg_stat_user_tables has DML stats
            rows = self._safe_fetchall(
                "SELECT relname, n_tup_ins, n_tup_upd, n_tup_del, n_live_tup, "
                "n_dead_tup, last_vacuum, last_autovacuum, last_analyze "
                "FROM pg_stat_user_tables WHERE schemaname = %s "
                "ORDER BY (n_tup_upd + n_tup_del) DESC LIMIT 10",
                (self.schema,)
            )
            if rows:
                hot_count = sum(1 for r in rows if (r[2] or 0) + (r[3] or 0) > 100000)
                report.hot_tables = hot_count
                findings.append(DDFinding(
                    category=DDCategory.ACTIVITY, severity=DDSeverity.INFO,
                    title=f"Top Active Tables (by UPDATE+DELETE)",
                    value=f"{hot_count} hot tables",
                    description="\n".join(
                        f"  {r[0]}: {int(r[1] or 0):,} INS, {int(r[2] or 0):,} UPD, {int(r[3] or 0):,} DEL"
                        for r in rows[:5]
                    ),
                    recommendation="Hot tables with high UPDATE/DELETE rates may need autovacuum tuning on target.",
                ))

                # Dead tuples (bloat)
                bloated = [(r[0], r[5]) for r in rows if r[5] and r[5] > 100000]
                if bloated:
                    findings.append(DDFinding(
                        category=DDCategory.ACTIVITY, severity=DDSeverity.WARNING,
                        title=f"Table Bloat Detected: {len(bloated)} tables with >100K dead tuples",
                        value=", ".join(f"{t[0]}({int(t[1]):,})" for t in bloated[:5]),
                        description="High dead tuple count indicates table bloat. VACUUM before migration for smaller data transfer.",
                        recommendation="Run VACUUM FULL on bloated tables before migration to reduce data size.",
                    ))

        elif self.db_type == "oracle":
            # Use DBA_TAB_MODIFICATIONS for DML activity
            # Table-level rows only (partition rows repeat the table), and no
            # recycle-bin objects (BIN$...). Counts are DML since statistics
            # were last gathered, not a rate.
            rows = self._safe_fetchall(
                "SELECT table_name, inserts, updates, deletes, timestamp "
                "FROM all_tab_modifications WHERE table_owner = UPPER(:s) "
                "AND partition_name IS NULL AND table_name NOT LIKE 'BIN$%' "
                "ORDER BY (inserts + updates + deletes) DESC FETCH FIRST 10 ROWS ONLY",
                {"s": self.schema}
            )
            if rows:
                hot_count = sum(1 for r in rows if (r[2] or 0) + (r[3] or 0) > 100000)
                report.hot_tables = hot_count
                findings.append(DDFinding(
                    category=DDCategory.ACTIVITY, severity=DDSeverity.INFO,
                    title="Most Changed Tables (DML since statistics were last gathered)",
                    value=f"{hot_count} hot tables",
                    description="\n".join(
                        f"  {r[0]}: {int(r[1] or 0):,} INS, {int(r[2] or 0):,} UPD, {int(r[3] or 0):,} DEL"
                        for r in rows[:5]
                    ),
                    recommendation="Frequently updated tables need CDC or close-to-cutover re-sync.",
                ))

        elif self.db_type in ("mysql", "mariadb"):
            rows = self._safe_fetchall(
                "SELECT table_name, table_rows, update_time "
                "FROM information_schema.tables "
                "WHERE table_schema = %s AND table_type = 'BASE TABLE' "
                "ORDER BY update_time DESC LIMIT 10",
                (self.schema,)
            )
            if rows:
                findings.append(DDFinding(
                    category=DDCategory.ACTIVITY, severity=DDSeverity.INFO,
                    title="Recently Updated Tables",
                    value=f"{len(rows)} tables",
                    description="\n".join(
                        f"  {r[0]}: {int(r[1] or 0):,} rows, last update: {r[2] or 'unknown'}"
                        for r in rows[:5]
                    ),
                ))

        return findings

    # ══════════════════════════════════════════════════════════════════════
    # 6. RESOURCE UTILIZATION
    # ══════════════════════════════════════════════════════════════════════

    def _analyze_resources(self, report: DueDiligenceReport) -> List[DDFinding]:
        findings = []

        if self.db_type == "oracle":
            # SGA/PGA
            sga = self._safe_fetchone("SELECT SUM(value)/1024/1024/1024 FROM v$sga")
            pga = self._safe_fetchone("SELECT value/1024/1024/1024 FROM v$pgastat WHERE name = 'total PGA allocated'")
            # USER sessions only: v$session also lists Oracle's own background
            # processes, which counted ~60 "active sessions" on an idle server.
            sessions = self._safe_fetchone(
                "SELECT COUNT(*), SUM(CASE WHEN status = 'ACTIVE' THEN 1 ELSE 0 END) "
                "FROM v$session WHERE type = 'USER'")

            # Oracle memory is reported for reference only. It does not map 1:1
            # onto PostgreSQL settings (the old "shared_buffers = 60% of SGA"
            # contradicted the sizing below); the Target Sizing section is the
            # single recommendation.
            if sga and sga[0]:
                findings.append(DDFinding(
                    category=DDCategory.RESOURCE, severity=DDSeverity.INFO,
                    title="Oracle SGA Size", value=f"{float(sga[0]):.1f} GB",
                    description="System Global Area — shared memory configured on the source. "
                                "Reference only: it is not a PostgreSQL setting; see Target Sizing.",
                ))
            if pga and pga[0]:
                findings.append(DDFinding(
                    category=DDCategory.RESOURCE, severity=DDSeverity.INFO,
                    title="Oracle PGA Allocated", value=f"{float(pga[0]):.1f} GB",
                    description="Program Global Area currently allocated (per-process memory). "
                                "Reference only; see Target Sizing.",
                ))
            if sessions:
                total_s, active_s = int(sessions[0] or 0), int(sessions[1] or 0)
                report.user_sessions = total_s
                findings.append(DDFinding(
                    category=DDCategory.RESOURCE, severity=DDSeverity.INFO,
                    title="User Sessions (now)", value=f"{total_s} connected, {active_s} active",
                    description="Application/user sessions at the moment of the scan (Oracle "
                                "background processes excluded). A single snapshot — measure "
                                "at peak before final sizing.",
                ))

        elif self.db_type == "postgres":
            # Connection count
            conn_row = self._safe_fetchone(
                "SELECT COUNT(*), (SELECT setting FROM pg_settings WHERE name='max_connections') "
                "FROM pg_stat_activity"
            )
            if conn_row:
                findings.append(DDFinding(
                    category=DDCategory.RESOURCE, severity=DDSeverity.INFO,
                    title="Active Connections",
                    value=f"{conn_row[0]} / {conn_row[1]} max",
                    description=f"Current connections: {conn_row[0]} out of max {conn_row[1]}.",
                ))

            # DB cache hit ratio
            cache = self._safe_fetchone(
                "SELECT ROUND(100.0 * sum(blks_hit) / NULLIF(sum(blks_hit) + sum(blks_read), 0), 2) "
                "FROM pg_stat_database WHERE datname = current_database()"
            )
            if cache and cache[0]:
                ratio = float(cache[0])
                findings.append(DDFinding(
                    category=DDCategory.RESOURCE,
                    severity=DDSeverity.WARNING if ratio < 95 else DDSeverity.OK,
                    title="Cache Hit Ratio",
                    value=f"{ratio}%",
                    description=f"Buffer cache hit ratio is {ratio}%. Target should be >99% for OLTP.",
                    recommendation="Increase shared_buffers if ratio < 99%." if ratio < 99 else "",
                ))

            # Temp files (disk sorting)
            temp = self._safe_fetchone(
                "SELECT temp_files, temp_bytes/1024/1024 FROM pg_stat_database "
                "WHERE datname = current_database()"
            )
            if temp and temp[0] and int(temp[0]) > 0:
                findings.append(DDFinding(
                    category=DDCategory.RESOURCE, severity=DDSeverity.WARNING,
                    title="Disk Sorting Detected",
                    value=f"{int(temp[0]):,} temp files ({float(temp[1] or 0):.0f} MB)",
                    description="Queries are spilling to disk for sorting. Increase work_mem on target.",
                    recommendation="SET work_mem = '256MB' or higher on target PostgreSQL.",
                ))

        return findings

    # ══════════════════════════════════════════════════════════════════════
    # 7. TARGET SERVER SIZING
    # ══════════════════════════════════════════════════════════════════════

    def _recommend_target_sizing(self, report: DueDiligenceReport) -> SizingRecommendation:
        """Calculate target server sizing based on source analysis."""
        gb = report.total_size_gb
        rows = report.total_rows
        tables = report.total_tables
        lob_gb = min(report.lob_size_gb, gb)
        hot_gb = max(gb - lob_gb, 0.0)   # tables + indexes: what benefits from cache

        # CPU: by the non-LOB data volume (no CPU workload was measured — see
        # rationale), with 4 cores minimum once there is >10 GB to load so the
        # parallel load has workers.
        if hot_gb > 500:
            cpu = 32
        elif hot_gb > 100:
            cpu = 16
        elif hot_gb > 10:
            cpu = 8
        elif hot_gb > 1:
            cpu = 4
        else:
            cpu = 2
        if gb > 10:
            cpu = max(cpu, 4)

        # RAM: enough to cache the non-LOB data ~4x over, minimum 8 GB, rounded
        # up to a power of two. LOB segments are read once per value and need
        # storage and I/O, not memory — "4x total size" asked 128 GB for a
        # 32 GB schema of which 31.6 GB was LOB.
        ram = 8
        while ram < min(512, hot_gb * 4):
            ram *= 2

        # Storage: 2.5x source — data, indexes, WAL, temp and growth headroom
        storage = max(50, int(gb * 2.5))

        # Instance: the smallest memory-optimised size meeting both CPU and RAM
        _catalog = [(2, 16, "AWS r6g.large / Azure E2s_v5"),
                    (4, 32, "AWS r6g.xlarge / Azure E4s_v5"),
                    (8, 64, "AWS r6g.2xlarge / Azure E8s_v5"),
                    (16, 128, "AWS r6g.4xlarge / Azure E16s_v5"),
                    (32, 256, "AWS r6g.8xlarge / Azure E32s_v5"),
                    (64, 512, "AWS r6g.16xlarge / Azure E64s_v5")]
        instance = next((name for c, r, name in _catalog if c >= cpu and r >= ram),
                        _catalog[-1][2])

        # IOPS
        if gb > 100:
            iops = 10000
            storage_type = "NVMe SSD (io2/gp3)"
        elif gb > 10:
            iops = 5000
            storage_type = "SSD (gp3)"
        else:
            iops = 3000
            storage_type = "SSD (gp3)"

        # Network
        network = 1000 if gb > 100 else 500

        # PostgreSQL settings
        max_conn = max(100, min(500, report.user_sessions * 2))
        shared_buffers = f"{max(1, ram // 4)}GB"
        effective_cache = f"{max(2, int(ram * 0.75))}GB"
        # work_mem is per sort/hash node per connection: keep the worst case
        # (every connection using it once) within a quarter of RAM.
        work_mem = f"{max(4, min(256, int(ram * 1024 * 0.25 / max_conn)))}MB"

        lob_txt = (f" ({lob_gb:.1f} GB of it LOB data stored out of row, so memory is "
                   f"sized on the remaining {hot_gb:.1f} GB)") if lob_gb >= 0.1 else ""
        rationale = (
            f"INITIAL ESTIMATE — confidence LOW: derived from data volume only; no CPU, "
            f"I/O or query workload was measured. Validate with a representative load "
            f"test before ordering hardware. "
            f"Inputs: {gb:.1f} GB source{lob_txt}, {tables} tables, ~{rows:,} rows, "
            f"{report.user_sessions} user sessions at scan time. "
            f"RAM {ram} GB gives shared_buffers {shared_buffers} (25%). "
            f"Storage {storage} GB = 2.5x source for data, indexes, WAL and temp headroom. "
            f"work_mem {work_mem} keeps {max_conn} connections x work_mem within 25% of RAM."
        )

        return SizingRecommendation(
            cpu_cores=cpu, ram_gb=ram, storage_gb=storage,
            storage_type=storage_type, iops_required=iops,
            network_mbps=network,
            pg_shared_buffers=shared_buffers,
            pg_effective_cache=effective_cache,
            pg_work_mem=work_mem,
            pg_max_connections=max_conn,
            cloud_instance=instance,
            rationale=rationale,
        )

    def _sizing_findings(self, sizing: SizingRecommendation) -> List[DDFinding]:
        """Convert sizing recommendation to findings."""
        return [
            DDFinding(
                category=DDCategory.TARGET_SIZING, severity=DDSeverity.INFO,
                title="Sizing confidence: LOW (initial estimate)",
                value="Data volume only — no workload measured",
                description=("The figures below are a starting point derived from data "
                             "volume. CPU, I/O, peak sessions and query mix were not "
                             "measured, so they cannot certify a server size."),
                recommendation=("Replay a representative workload (or measure AWR/"
                                "v$sysmetric at peak) on the candidate size before sign-off."),
            ),
            DDFinding(
                category=DDCategory.TARGET_SIZING, severity=DDSeverity.INFO,
                title="Recommended: CPU",
                value=f"{sizing.cpu_cores} cores",
                description=f"Minimum CPU cores for target server. Supports parallel migration workers and production OLTP queries.",
            ),
            DDFinding(
                category=DDCategory.TARGET_SIZING, severity=DDSeverity.INFO,
                title="Recommended: RAM",
                value=f"{sizing.ram_gb} GB",
                description=f"Total RAM. PostgreSQL shared_buffers={sizing.pg_shared_buffers}, effective_cache_size={sizing.pg_effective_cache}.",
            ),
            DDFinding(
                category=DDCategory.TARGET_SIZING, severity=DDSeverity.INFO,
                title="Recommended: Storage",
                value=f"{sizing.storage_gb} GB {sizing.storage_type}",
                description=f"Storage includes data, indexes, WAL, and temp space. IOPS: {sizing.iops_required:,}.",
            ),
            DDFinding(
                category=DDCategory.TARGET_SIZING, severity=DDSeverity.INFO,
                title="Recommended: Cloud Instance",
                value=sizing.cloud_instance,
                description=sizing.rationale,
            ),
            DDFinding(
                category=DDCategory.TARGET_SIZING, severity=DDSeverity.INFO,
                title="PostgreSQL Configuration",
                value=f"shared_buffers={sizing.pg_shared_buffers}",
                description=(
                    f"shared_buffers = {sizing.pg_shared_buffers}\n"
                    f"effective_cache_size = {sizing.pg_effective_cache}\n"
                    f"work_mem = {sizing.pg_work_mem}\n"
                    f"max_connections = {sizing.pg_max_connections}\n"
                    f"max_wal_size = 4GB\n"
                    f"checkpoint_completion_target = 0.9"
                ),
                recommendation="Apply these settings to postgresql.conf before migration.",
            ),
        ]

    # ── Helpers ───────────────────────────────────────────────────────────

    def _safe_fetchone(self, sql, params=None):
        try:
            return self.conn.fetchone(sql, params)
        except Exception:
            return None

    def _safe_fetchall(self, sql, params=None):
        try:
            return self.conn.fetchall(sql, params)
        except Exception:
            return []
