"""
Oracle Connector — uses python-oracledb (the modern cx_Oracle replacement).

Thin mode  (default): pure-Python, NO Oracle Instant Client required.
                       Works out of the box: pip install oracledb
Thick mode (opt-in):  set extra_params={"thick_mode": True} for features
                       that require the Instant Client (BFILE, ADT, etc.).

Supports Oracle 12c through 23ai.
"""
from typing import Any, Iterator, Optional

from loguru import logger

from .base import (
    BaseConnector, ColumnMeta, ConnectionConfig, TableMeta, FullTableMeta,
    IndexMeta, ForeignKeyMeta, CheckConstraintMeta, UniqueConstraintMeta,
    SequenceMeta, TriggerMeta,
)


#: The span of dates a Python datetime can hold. Oracle also stores 4712 BC –
#: 1 BC, and rows written by faulty clients can hold bytes that are no date at
#: all (TO_CHAR shows 00000-00-00). The driver raises on either, failing the
#: whole fetch — one bad value used to sink a 515k-row table. Outside the span
#: the value is read as NULL; content verification counts and reports them.
DATE_IN_RANGE_SQL = "BETWEEN DATE '0001-01-01' AND TIMESTAMP '9999-12-31 23:59:59.999999'"


def guarded_date_select(col: str) -> str:
    """Select a DATE / TIMESTAMP column, NULL where Python cannot hold it."""
    return f'CASE WHEN "{col}" {DATE_IN_RANGE_SQL} THEN "{col}" END'


def count_out_of_range_dates(conn, owner: str, table: str, columns) -> dict:
    """{column: count} of non-NULL values outside DATE_IN_RANGE_SQL (one scan)."""
    columns = list(columns)
    if not columns:
        return {}
    sums = ", ".join(
        f'SUM(CASE WHEN "{c}" IS NOT NULL AND NOT ("{c}" {DATE_IN_RANGE_SQL}) '
        f'THEN 1 ELSE 0 END)' for c in columns)
    with conn.cursor() as cur:
        cur.execute(f'SELECT {sums} FROM "{owner}"."{table}"')
        row = cur.fetchone() or ()
    return {c: int(n) for c, n in zip(columns, row) if n}


# ── Connection parameters (on-premises, TCPS, Autonomous Database) ──────────

#: extra_params keys that select a TLS / wallet connection.
_WALLET_KEYS = ("config_dir", "wallet_location", "wallet_password")


def oracle_connect_kwargs(config) -> dict:
    """Keyword arguments for ``oracledb.connect`` from a ConnectionConfig.

    Three shapes, all in python-oracledb Thin mode (no Instant Client):

    * **host / port / service** — the classic TCP connection.
    * **TCPS** — ``config.ssl`` or ``extra_params['protocol'] == 'tcps'``:
      one-way TLS to the same host and service (Autonomous Database
      "walletless" TLS, or any listener with TCPS).
    * **Autonomous Database with a wallet (mTLS)** — ``extra_params`` gives
      ``config_dir`` (the unzipped wallet: ``tnsnames.ora`` + ``ewallet.pem``),
      ``wallet_location`` (defaults to ``config_dir``) and ``wallet_password``,
      and either ``extra_params['dsn']`` or ``config.database`` names the TNS
      alias (e.g. ``mydb_high``). A full connect descriptor in ``dsn`` works too.

    Autonomous Database refuses plain TCP, so without one of the last two
    shapes every connection fails before login.
    """
    ep = dict(config.extra_params or {})
    kw = {"user": config.username, "password": config.password}
    wallet = {k: ep[k] for k in _WALLET_KEYS if ep.get(k)}
    if wallet.get("config_dir") and not wallet.get("wallet_location"):
        wallet["wallet_location"] = wallet["config_dir"]

    dsn = ep.get("dsn")
    if not dsn and wallet.get("config_dir") and not config.host:
        dsn = config.database          # a TNS alias from the wallet's tnsnames.ora
    if dsn:
        kw["dsn"] = dsn
        kw.update(wallet)
        return kw

    import oracledb
    tcps = bool(getattr(config, "ssl", False)) or str(ep.get("protocol", "")).lower() == "tcps"
    pkw = {"host": config.host, "port": config.port or (1522 if tcps else 1521),
           "service_name": config.database}
    if tcps:
        pkw["protocol"] = "tcps"
        pkw["ssl_server_dn_match"] = bool(ep.get("ssl_server_dn_match", True))
    pkw.update(wallet)
    kw["params"] = oracledb.ConnectParams(**pkw)
    return kw


def autonomous_service(conn) -> Optional[str]:
    """Autonomous Database workload ('OLTP', 'DWCS', 'JDCS', ...) or None.

    ``SYS_CONTEXT('USERENV', 'CLOUD_SERVICE')`` is NULL on every other Oracle
    database. Accepts a raw python-oracledb connection or an OracleConnector.
    """
    raw = getattr(conn, "_conn", None) or conn
    try:
        with raw.cursor() as cur:
            cur.execute("SELECT SYS_CONTEXT('USERENV', 'CLOUD_SERVICE') FROM DUAL")
            row = cur.fetchone()
        return (row[0] or None) if row else None
    except Exception:
        return None


def describe_target(config) -> str:
    """Host:port/service, or the DSN alias, for log lines (never the password)."""
    ep = config.extra_params or {}
    if ep.get("dsn") or (ep.get("config_dir") and not config.host):
        return f"dsn={ep.get('dsn') or config.database}"
    proto = "tcps" if (getattr(config, "ssl", False) or str(ep.get("protocol", "")).lower() == "tcps") else "tcp"
    return f"{proto}://{config.host}:{config.port or 1521}/{config.database}"


class OracleConnector(BaseConnector):
    """
    High-performance Oracle connector using python-oracledb.

    Thin mode  — no Oracle client libraries needed, pure Python.
    Thick mode — enable via extra_params={'thick_mode': True, 'lib_dir': '...'}
                 Required only for: Direct Path Export, BFILE, Object types,
                 Oracle wallet (wallets work in thin mode too via DSN).
    """

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)

    def _import_oracledb(self):
        """Import oracledb and initialise thick mode if requested."""
        try:
            import oracledb
        except ImportError:
            raise RuntimeError(
                "oracledb not installed.\n"
                "Run:  pip install oracledb\n"
                "Note: cx_Oracle is discontinued and does not support Python 3.12+. "
                "oracledb is the official replacement and requires NO Oracle Client in Thin mode."
            )

        thick = (self.config.extra_params or {}).get("thick_mode", False)
        if thick:
            lib_dir = (self.config.extra_params or {}).get("lib_dir", None)
            try:
                oracledb.init_oracle_client(lib_dir=lib_dir)
                logger.info("oracledb: Thick mode initialised")
            except Exception as e:
                logger.warning(f"oracledb thick mode init failed (falling back to thin): {e}")
        else:
            logger.debug("oracledb: running in Thin mode (no Instant Client required)")

        return oracledb

    def connect(self) -> None:
        oracledb = self._import_oracledb()

        port = self.config.port or 1521

        # Connection timeout — prevent indefinite hangs when Oracle is
        # unreachable or slow.  Default 30s; override via extra_params.
        timeout = (self.config.extra_params or {}).get("connect_timeout", 30)

        kwargs = oracle_connect_kwargs(self.config)
        try:
            self._conn = oracledb.connect(**kwargs, tcp_connect_timeout=float(timeout))
        except TypeError:
            # Older oracledb versions may not support tcp_connect_timeout
            self._conn = oracledb.connect(**kwargs)

        self._conn.outputtypehandler = self._output_type_handler
        # Performance: server-side statement cache
        self._conn.stmtcachesize = 50
        # Call timeout — kill queries that take too long (5 min default)
        try:
            self._conn.call_timeout = int(
                (self.config.extra_params or {}).get("call_timeout", 300_000)
            )
        except Exception:
            pass
        logger.info(
            f"Oracle connected (thin): {describe_target(self.config)} "
            f"(timeout={timeout}s)"
        )

    @staticmethod
    def _output_type_handler(cursor, name, default_type, size, precision, scale):
        """Return LOBs as strings/bytes instead of LOB locators — simplifies streaming."""
        import oracledb
        if default_type == oracledb.DB_TYPE_CLOB:
            return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)
        if default_type == oracledb.DB_TYPE_BLOB:
            return cursor.var(oracledb.DB_TYPE_LONG_RAW, arraysize=cursor.arraysize)

    def disconnect(self) -> None:
        if self._conn:
            self._conn.close()
            self._conn = None

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        with self._conn.cursor() as cur:
            try:
                cur.execute(sql, params or {})
                return cur.fetchone()
            except Exception as e:
                if "ORA-01775" in str(e) and "ALL_" in sql:
                    user_sql, user_params = self._rewrite_all_to_user(sql, params)
                    logger.warning("[Oracle] ORA-01775 on fetchone — retrying with USER_* views")
                    cur2 = self._conn.cursor()
                    cur2.execute(user_sql, user_params)
                    result = cur2.fetchone()
                    cur2.close()
                    return result
                raise

    @staticmethod
    def _rewrite_all_to_user(sql: str, params: Any = None) -> tuple[str, dict]:
        """Rewrite ALL_* view references to USER_* and strip OWNER filters."""
        import re
        user_sql = sql
        for all_v, usr_v in [
            ("ALL_TAB_COLUMNS", "USER_TAB_COLUMNS"),
            ("ALL_TABLES", "USER_TABLES"),
            ("ALL_CONSTRAINTS", "USER_CONSTRAINTS"),
            ("ALL_CONS_COLUMNS", "USER_CONS_COLUMNS"),
            ("ALL_COL_COMMENTS", "USER_COL_COMMENTS"),
            ("ALL_TAB_COMMENTS", "USER_TAB_COMMENTS"),
            ("ALL_INDEXES", "USER_INDEXES"),
            ("ALL_IND_COLUMNS", "USER_IND_COLUMNS"),
            ("ALL_TRIGGERS", "USER_TRIGGERS"),
            ("ALL_SOURCE", "USER_SOURCE"),
            ("ALL_SYNONYMS", "USER_SYNONYMS"),
            ("ALL_SEQUENCES", "USER_SEQUENCES"),
            ("ALL_OBJECTS", "USER_OBJECTS"),
        ]:
            user_sql = user_sql.replace(all_v, usr_v)
        # USER_* views don't have OWNER column — strip OWNER filters
        for pat in [
            r"\bWHERE\s+\w*\.?OWNER\s*=\s*UPPER\s*\(\s*:\w+\s*\)\s*AND\b",
            r"\bAND\s+\w*\.?OWNER\s*=\s*UPPER\s*\(\s*:\w+\s*\)",
            r"\bWHERE\s+\w*\.?OWNER\s*=\s*UPPER\s*\(\s*:\w+\s*\)",
            # Also handle TABLE_OWNER and SEQUENCE_OWNER
            r"\bWHERE\s+\w*\.?TABLE_OWNER\s*=\s*UPPER\s*\(\s*:\w+\s*\)\s*AND\b",
            r"\bAND\s+\w*\.?TABLE_OWNER\s*=\s*UPPER\s*\(\s*:\w+\s*\)",
            r"\bWHERE\s+\w*\.?SEQUENCE_OWNER\s*=\s*UPPER\s*\(\s*:\w+\s*\)\s*AND\b",
            r"\bAND\s+\w*\.?SEQUENCE_OWNER\s*=\s*UPPER\s*\(\s*:\w+\s*\)",
        ]:
            user_sql = re.sub(pat, lambda m: "WHERE" if m.group().strip().upper().startswith("WHERE") and "AND" in m.group().upper() else "", user_sql, flags=re.IGNORECASE)
        # Final pass: clean dangling WHERE at end
        user_sql = re.sub(r"\bWHERE\s*$", "", user_sql.strip(), flags=re.IGNORECASE)
        # Remove :s / :schema params that no longer exist in USER_* queries
        user_params = {k: v for k, v in (params or {}).items()
                       if k not in ("s", "schema")}
        return user_sql, user_params

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        with self._conn.cursor() as cur:
            try:
                cur.execute(sql, params or {})
                return cur.fetchall()
            except Exception as e:
                if "ORA-01775" in str(e) and "ALL_" in sql:
                    user_sql, user_params = self._rewrite_all_to_user(sql, params)
                    logger.warning("[Oracle] ORA-01775 synonym loop — retrying with USER_* views")
                    cur2 = self._conn.cursor()
                    cur2.execute(user_sql, user_params)
                    result = cur2.fetchall()
                    cur2.close()
                    return result
                raise

    def stream_rows(
        self,
        table: str,
        where: str,
        columns: list[str],
        batch_size: int = 10_000,
        order_by: str = "",
        tz_as_text: bool = False,
    ) -> Iterator[list[tuple]]:
        """
        Stream rows using oracledb arraysize for large fetch batches.
        Minimises round-trips — critical for 1TB throughput.

        ``tz_as_text`` (the text COPY pipe; the Arrow path keeps driver types):

        * TIMESTAMP WITH [LOCAL] TIME ZONE columns are converted to UTC INSIDE
          Oracle (SYS_EXTRACT_UTC) and returned as "... +00:00" text. The
          driver's own conversion drops the zone — and fetching as text in
          the driver kept numeric offsets but lost REGION zones
          ('America/New_York'): content verification found 4 of 6 such
          values hours off on the target.
        * NUMBER is fetched as Decimal. As a float it kept ~16 significant
          digits: 7298.951585042265625 landed as 7298.951585042266, silently,
          on every row of a table — row counts cannot see that.
        """
        tz_cols: set = set()
        date_cols: set = set()
        if tz_as_text:
            owner, _, tname = table.replace('"', "").rpartition(".")
            try:
                with self._conn.cursor() as tcur:
                    tcur.execute(
                        "SELECT column_name, data_type FROM all_tab_columns "
                        "WHERE (table_name = :t OR table_name = UPPER(:t)) "
                        "AND (:o IS NULL OR owner = :o OR owner = UPPER(:o)) "
                        "AND (data_type = 'DATE' OR data_type LIKE 'TIMESTAMP%')",
                        t=tname, o=owner or None)
                    for col, dtype in tcur.fetchall():
                        (tz_cols if "TIME ZONE" in dtype else date_cols).add(col)
            except Exception as exc:
                logger.warning(f"[Oracle] could not read date columns of {table}: {exc}")

        def _select(c: str) -> str:
            if c in tz_cols:
                return (f"CASE WHEN \"{c}\" IS NULL THEN NULL ELSE "
                        f"TO_CHAR(SYS_EXTRACT_UTC(\"{c}\"), 'YYYY-MM-DD HH24:MI:SS.FF6') "
                        f"|| ' +00:00' END")
            if c in date_cols:
                return guarded_date_select(c)
            return f'"{c}"'

        col_list = ", ".join(_select(c) for c in columns)
        sql = f"SELECT {col_list} FROM {table}"
        # Consistent-snapshot read (Oracle Flashback Query). When the migrate
        # flow captures a snapshot SCN and passes it via extra_params, every
        # partition reads the table AS OF exactly that SCN. Paired with starting
        # CDC from the same SCN, the snapshot→stream handoff becomes point-in-time
        # consistent — no gap, no double-count. Unset (default) → current path.
        as_of_scn = None
        cfg = getattr(self, "config", None)
        if cfg is not None and getattr(cfg, "extra_params", None):
            as_of_scn = cfg.extra_params.get("as_of_scn")
        if as_of_scn:
            # int() guards against injection — an SCN is always an integer.
            sql += f" AS OF SCN {int(as_of_scn)}"
        if where:
            sql += f" WHERE {where}"
        if order_by:
            sql += f" ORDER BY {order_by}"

        if tz_as_text:
            with self._conn.cursor() as s:
                s.execute("ALTER SESSION SET TIME_ZONE = '+00:00'")
                s.execute("ALTER SESSION SET NLS_TIMESTAMP_TZ_FORMAT = "
                          "'YYYY-MM-DD HH24:MI:SS.FF6 TZH:TZM'")
                s.execute("ALTER SESSION SET NLS_TIMESTAMP_FORMAT = "
                          "'YYYY-MM-DD HH24:MI:SS.FF6'")

        def _tz_handler(cursor, metadata):
            # A cursor-level handler REPLACES the connection-level one, so
            # the LOB-as-inline-value rule of _output_type_handler has to be
            # repeated here. Without it every CLOB came back as a locator and
            # each str() was a server round trip — ~95% of the COPY pipe's
            # time on a CLOB table.
            import oracledb
            lob_inline = {
                oracledb.DB_TYPE_CLOB:  oracledb.DB_TYPE_LONG,
                oracledb.DB_TYPE_NCLOB: oracledb.DB_TYPE_LONG_NVARCHAR,
                oracledb.DB_TYPE_BLOB:  oracledb.DB_TYPE_LONG_RAW,
            }
            if metadata.type_code in lob_inline:
                return cursor.var(lob_inline[metadata.type_code],
                                  arraysize=cursor.arraysize)
            if metadata.type_code is oracledb.DB_TYPE_NUMBER:
                import decimal
                return cursor.var(decimal.Decimal, arraysize=cursor.arraysize)
            return None

        with self._conn.cursor() as cur:
            if tz_as_text:
                cur.outputtypehandler = _tz_handler
            cur.arraysize    = batch_size
            # Oracle-recommended: prefetchrows = arraysize + 1.
            # Setting them equal silently disables pre-fetching on the wire;
            # the +1 triggers the round-trip overlap that gives 20-40% speedup.
            cur.prefetchrows = batch_size + 1
            cur.execute(sql)
            while True:
                rows = cur.fetchmany(batch_size)
                if not rows:
                    break
                yield rows

    def list_tables(self, schema: str) -> list[str]:
        # Try ALL_TABLES first; fall back to DBA_TABLES / USER_TABLES
        # if there's a synonym loop (ORA-01775)
        for view in ("ALL_TABLES", "DBA_TABLES"):
            try:
                # Tables Oracle maintains for other objects are not application
                # tables: materialized-view containers and logs, nested-table
                # storage, IOT overflow segments, domain-index (Oracle Text)
                # tables, AQ queue tables and the recycle bin. Migrated as
                # tables they collided with the objects that own them.
                sql = f"""
                    SELECT t.TABLE_NAME FROM {view} t
                    WHERE t.OWNER = UPPER(:schema)
                      AND t.TABLE_NAME NOT LIKE 'BIN$%'
                      AND t.TABLE_NAME NOT LIKE 'MLOG$\\_%' ESCAPE '\\'
                      AND t.TABLE_NAME NOT LIKE 'RUPD$\\_%' ESCAPE '\\'
                      AND NVL(t.NESTED, 'NO') = 'NO'
                      AND NVL(t.SECONDARY, 'N') = 'N'
                      AND NVL(t.IOT_TYPE, '-') <> 'IOT_OVERFLOW'
                      AND NOT EXISTS (SELECT 1 FROM ALL_MVIEWS m
                                      WHERE m.OWNER = t.OWNER AND m.MVIEW_NAME = t.TABLE_NAME)
                      AND NOT EXISTS (SELECT 1 FROM ALL_QUEUE_TABLES q
                                      WHERE q.OWNER = t.OWNER AND q.QUEUE_TABLE = t.TABLE_NAME)
                      AND t.TABLE_NAME NOT LIKE 'AQ$\\_%' ESCAPE '\\'
                    ORDER BY t.TABLE_NAME
                """
                rows = self.fetchall(sql, {"schema": schema})
                return [r[0] for r in rows]
            except Exception as e:
                if "ORA-01775" in str(e) or "ORA-00942" in str(e):
                    continue  # Try next view
                raise

        # Last resort: USER_TABLES (no OWNER filter — assumes connected as schema)
        try:
            rows = self.fetchall(
                "SELECT TABLE_NAME FROM USER_TABLES ORDER BY TABLE_NAME"
            )
            return [r[0] for r in rows]
        except Exception:
            return []

    def list_schemas(self) -> list[str]:
        """Return all schemas (usernames) visible to the connected user."""
        rows = self.fetchall(
            "SELECT USERNAME FROM ALL_USERS ORDER BY USERNAME", {}
        )
        return [r[0] for r in rows]

    def resolve_case(self, schema: str, table: str) -> tuple[str, str]:
        """The owner and table name Oracle actually stored.

        Oracle folds an *unquoted* identifier to upper case and stores a
        *quoted* one exactly as written, so both ``EMP`` and
        ``ITEM_DUMMY_NEW_v1`` are real, distinct stored names. Every metadata
        query here used ``TABLE_NAME = UPPER(:t)``, which cannot match a name
        that was created quoted: ALL_TAB_COLUMNS returned no rows, the table
        looked like it had no columns, and the load emitted

            CREATE TABLE "scott_smoke"."item_dummy_new_v1" ()
            COPY "scott_smoke"."item_dummy_new_v1" () FROM STDIN

        PostgreSQL accepts a zero-column table, so DDL "succeeded" and every
        chunk then failed on the empty column list — 4,217 rows, none loaded.
        Row-count verification caught it; nothing before that did.

        Resolution matches the name as given first, then the upper-cased form,
        so a user typing ``scott.emp`` still finds ``SCOTT.EMP``. A name that
        matches nothing falls back to upper case, leaving the behaviour of
        every other path unchanged.
        """
        try:
            row = self.fetchone(
                """
                SELECT OWNER, TABLE_NAME FROM ALL_TABLES
                WHERE (OWNER = :s OR OWNER = UPPER(:s))
                  AND (TABLE_NAME = :t OR TABLE_NAME = UPPER(:t))
                ORDER BY CASE WHEN TABLE_NAME = :t THEN 0 ELSE 1 END,
                         CASE WHEN OWNER = :s THEN 0 ELSE 1 END
                """,
                {"s": schema, "t": table},
            )
        except Exception as exc:
            # Resolution is an optimisation over "assume upper case"; a
            # dictionary that cannot be read must not fail the migration.
            logger.debug(f"[Oracle] case resolution skipped for {schema}.{table}: {exc}")
            return schema.upper(), table.upper()
        if row:
            return str(row[0]), str(row[1])
        return schema.upper(), table.upper()

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        schema, table = self.resolve_case(schema, table)
        stats_sql = """
            SELECT NUM_ROWS, BLOCKS * 8192
            FROM ALL_TABLES
            WHERE OWNER = :s AND TABLE_NAME = :t
        """
        row = self.fetchone(stats_sql, {"s": schema, "t": table})
        row_count  = row[0] or 0 if row else 0
        size_bytes = row[1] or 0 if row else 0

        col_sql = """
            SELECT
                c.COLUMN_NAME,
                c.DATA_TYPE,
                c.NULLABLE,
                c.DATA_PRECISION,
                c.DATA_SCALE,
                c.CHAR_LENGTH,
                c.DATA_TYPE_OWNER,
                c.DATA_TYPE_MOD
            FROM ALL_TAB_COLUMNS c
            WHERE c.OWNER = :s AND c.TABLE_NAME = :t
            ORDER BY c.COLUMN_ID
        """
        col_rows = self.fetchall(col_sql, {"s": schema, "t": table})

        pk_sql = """
            SELECT cc.COLUMN_NAME
            FROM ALL_CONSTRAINTS c
            JOIN ALL_CONS_COLUMNS cc
              ON c.OWNER = cc.OWNER
             AND c.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
            WHERE c.OWNER = :s
              AND c.TABLE_NAME = :t
              AND c.CONSTRAINT_TYPE = 'P'
        """
        pk_rows = self.fetchall(pk_sql, {"s": schema, "t": table})
        pk_cols = {r[0] for r in pk_rows}

        # Identity columns. ColumnMeta.identity uses PostgreSQL's attidentity
        # letters ("a" = GENERATED ALWAYS, "d" = BY DEFAULT), and the target
        # DDL writer already emits GENERATED ... AS IDENTITY from it and
        # advances the backing sequence past the migrated data. Nothing read
        # this on the Oracle side, so an Oracle identity column arrived as a
        # plain NOT NULL column with no default: the rows migrate (their ids
        # come from the source) but the table is no longer insertable without
        # supplying the id by hand.
        ident_map: dict[str, str] = {}
        try:
            for r in self.fetchall(
                """
                SELECT COLUMN_NAME, GENERATION_TYPE
                FROM ALL_TAB_IDENTITY_COLS
                WHERE OWNER = :s AND TABLE_NAME = :t
                """,
                {"s": schema, "t": table},
            ):
                ident_map[r[0]] = "a" if (r[1] or "").upper().startswith("ALWAYS") else "d"
        except Exception as e:
            # ALL_TAB_IDENTITY_COLS exists from 12c; older releases have no
            # identity columns to find.
            logger.debug(f"[Oracle] identity column lookup skipped: {e}")

        # Virtual columns are computed from other columns: they are not read
        # or loaded (PostgreSQL rejects values for a generated column) and are
        # added on the target as GENERATED ... STORED after the load.
        # XMLType is NOT one: binary-XML storage keeps the document in a hidden
        # SYS_NC BLOB and flags the visible column VIRTUAL_COLUMN = 'YES'.
        # Treated as virtual, a 51,000-row XML column was silently left off
        # the target (and out of verification, which then reported MATCH).
        # A nested-table column (and a REF) is flagged VIRTUAL_COLUMN = 'YES'
        # too, but holds data: user-defined types are never computed columns.
        virtual: set = set()
        try:
            virtual = {r[0] for r in self.fetchall(
                "SELECT COLUMN_NAME FROM ALL_TAB_COLS WHERE OWNER = :s AND TABLE_NAME = :t "
                "AND VIRTUAL_COLUMN = 'YES' AND HIDDEN_COLUMN = 'NO' "
                "AND DATA_TYPE NOT LIKE '%XMLTYPE' AND (DATA_TYPE_OWNER IS NULL OR DATA_TYPE_OWNER IN "
                "('SYS', 'PUBLIC', 'MDSYS', 'XDB'))", {"s": schema, "t": table})}
        except Exception as e:
            logger.debug(f"[Oracle] virtual column lookup skipped: {e}")

        def _udt(r) -> str:
            owner = (r[6] if len(r) > 6 else None) or ""
            if not owner or owner.upper() in ("SYS", "PUBLIC", "MDSYS", "XDB", "ORDSYS", "CTXSYS"):
                return ""
            mod = (r[7] if len(r) > 7 else None) or ""
            return f"REF {r[1]}" if mod.upper() == "REF" else str(r[1]).upper()

        all_columns = [
            ColumnMeta(
                name=r[0], data_type=r[1],
                nullable=(r[2] == "Y"),
                precision=r[3], scale=r[4], length=r[5],
                is_primary_key=(r[0] in pk_cols),
                identity=ident_map.get(r[0], ""),
                udt=_udt(r),
            )
            for r in col_rows
        ]
        return TableMeta(
            schema=schema, name=table,
            row_count=row_count, size_bytes=size_bytes,
            columns=[c for c in all_columns if c.name not in virtual],
            virtual_columns=[c for c in all_columns if c.name in virtual],
        )

    @staticmethod
    def _sequence_belongs_to_table(seq_name: str, defaults_blob: str) -> bool:
        """True when this table's column defaults reference the sequence.

        Oracle names an identity column's backing sequence ISEQ$$_<objnum>.
        GENERATED ... AS IDENTITY in the target DDL creates its own, so
        carrying those across would be noise at best and a name collision at
        worst — they are excluded even though a default does name them.
        """
        name = (seq_name or "").upper()
        if not name or name.startswith("ISEQ$$"):
            return False
        return name in (defaults_blob or "")

    def get_full_table_meta(self, schema: str, table: str) -> FullTableMeta:
        """
        Full Oracle metadata: columns, PK, unique/check/FK constraints,
        indexes, triggers, sequences, column defaults and comments.
        """
        # Every query below matches the stored name exactly (see resolve_case),
        # so resolve before the first one — not only inside get_table_meta.
        schema, table = self.resolve_case(schema, table)
        tm = self.get_table_meta(schema, table)

        # ── Column defaults + comments ────────────────────────────────
        col_extra = self.fetchall("""
            SELECT c.COLUMN_NAME, c.DATA_DEFAULT, cm.COMMENTS
            FROM ALL_TAB_COLUMNS c
            LEFT JOIN ALL_COL_COMMENTS cm
                ON cm.OWNER = c.OWNER
               AND cm.TABLE_NAME = c.TABLE_NAME
               AND cm.COLUMN_NAME = c.COLUMN_NAME
            WHERE c.OWNER = :s AND c.TABLE_NAME = :t
            ORDER BY c.COLUMN_ID
        """, {"s": schema, "t": table})
        column_defaults, column_comments = {}, {}
        for cname, default, comment in col_extra:
            if default is not None and str(default).strip():
                column_defaults[cname] = str(default).strip()
            if comment:
                column_comments[cname] = str(comment)

        # ── Table comment ─────────────────────────────────────────────
        tc_row = self.fetchone(
            "SELECT COMMENTS FROM ALL_TAB_COMMENTS "
            "WHERE OWNER = :s AND TABLE_NAME = :t",
            {"s": schema, "t": table},
        )
        table_comment = tc_row[0] if tc_row and tc_row[0] else ""

        # ── Primary key ───────────────────────────────────────────────
        primary_key = [r[0] for r in self.fetchall("""
            SELECT cc.COLUMN_NAME
            FROM ALL_CONSTRAINTS c
            JOIN ALL_CONS_COLUMNS cc
                ON c.OWNER = cc.OWNER AND c.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
            WHERE c.OWNER = :s AND c.TABLE_NAME = :t
              AND c.CONSTRAINT_TYPE = 'P'
            ORDER BY cc.POSITION
        """, {"s": schema, "t": table})]

        # ── Unique constraints ─────────────────────────────────────────
        uq_rows = self.fetchall("""
            SELECT c.CONSTRAINT_NAME, cc.COLUMN_NAME
            FROM ALL_CONSTRAINTS c
            JOIN ALL_CONS_COLUMNS cc
                ON c.OWNER = cc.OWNER AND c.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
            WHERE c.OWNER = :s AND c.TABLE_NAME = :t
              AND c.CONSTRAINT_TYPE = 'U'
            ORDER BY c.CONSTRAINT_NAME, cc.POSITION
        """, {"s": schema, "t": table})
        uq_dict: dict = {}
        for cname, colname in uq_rows:
            uq_dict.setdefault(cname, []).append(colname)
        unique_constraints = [UniqueConstraintMeta(name=k, columns=v) for k, v in uq_dict.items()]

        # ── Check constraints (user-defined only) ─────────────────────
        ck_rows = self.fetchall("""
            SELECT CONSTRAINT_NAME, SEARCH_CONDITION
            FROM ALL_CONSTRAINTS
            WHERE OWNER = :s AND TABLE_NAME = :t
              AND CONSTRAINT_TYPE = 'C' AND GENERATED = 'USER NAME'
        """, {"s": schema, "t": table})
        check_constraints = [
            CheckConstraintMeta(name=r[0], condition=str(r[1]).strip())
            for r in ck_rows
            if r[1] and "IS NOT NULL" not in str(r[1]).upper()
        ]

        # ── Foreign keys ──────────────────────────────────────────────
        try:
            fk_rows = self.fetchall("""
                SELECT c.CONSTRAINT_NAME, cc.COLUMN_NAME,
                       rc.OWNER, rc.TABLE_NAME, rcc.COLUMN_NAME, c.DELETE_RULE,
                       c.STATUS, c.VALIDATED
                FROM ALL_CONSTRAINTS c
                JOIN ALL_CONS_COLUMNS cc
                    ON c.OWNER = cc.OWNER AND c.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
                JOIN ALL_CONSTRAINTS rc
                    ON rc.OWNER = c.R_OWNER AND rc.CONSTRAINT_NAME = c.R_CONSTRAINT_NAME
                JOIN ALL_CONS_COLUMNS rcc
                    ON rc.OWNER = rcc.OWNER AND rc.CONSTRAINT_NAME = rcc.CONSTRAINT_NAME
                   AND cc.POSITION = rcc.POSITION
                WHERE c.OWNER = :s AND c.TABLE_NAME = :t
                  AND c.CONSTRAINT_TYPE = 'R'
                ORDER BY c.CONSTRAINT_NAME, cc.POSITION
            """, {"s": schema, "t": table})
        except Exception:
            # Fallback: simpler USER_ query for ORA-01775 or permission issues
            try:
                fk_rows = self.fetchall("""
                    SELECT c.CONSTRAINT_NAME, cc.COLUMN_NAME,
                           rc.OWNER, rc.TABLE_NAME, rcc.COLUMN_NAME, c.DELETE_RULE,
                           c.STATUS, c.VALIDATED
                    FROM USER_CONSTRAINTS c
                    JOIN USER_CONS_COLUMNS cc
                        ON c.CONSTRAINT_NAME = cc.CONSTRAINT_NAME
                    JOIN USER_CONSTRAINTS rc
                        ON rc.CONSTRAINT_NAME = c.R_CONSTRAINT_NAME
                    JOIN USER_CONS_COLUMNS rcc
                        ON rc.CONSTRAINT_NAME = rcc.CONSTRAINT_NAME
                       AND cc.POSITION = rcc.POSITION
                    WHERE c.TABLE_NAME = :t
                      AND c.CONSTRAINT_TYPE = 'R'
                    ORDER BY c.CONSTRAINT_NAME, cc.POSITION
                """, {"t": table})
            except Exception:
                fk_rows = []
        fk_dict: dict = {}
        for cname, col, r_owner, r_table, r_col, del_rule, status, validated in fk_rows:
            if cname not in fk_dict:
                fk_dict[cname] = {"cols": [], "r_schema": r_owner,
                                  "r_table": r_table, "r_cols": [],
                                  "del_rule": del_rule or "NO ACTION",
                                  "enabled": (status or "ENABLED") == "ENABLED",
                                  "validated": (validated or "VALIDATED") == "VALIDATED"}
            fk_dict[cname]["cols"].append(col)
            fk_dict[cname]["r_cols"].append(r_col)
        foreign_keys = [
            ForeignKeyMeta(name=k, columns=v["cols"], ref_schema=v["r_schema"],
                           ref_table=v["r_table"], ref_columns=v["r_cols"],
                           on_delete=v["del_rule"], on_update="NO ACTION",
                           enabled=v["enabled"], validated=v["validated"])
            for k, v in fk_dict.items()
        ]

        # ── PK-backed index names (to mark is_primary) ────────────────
        pk_idx: set = set()
        try:
            for r in self.fetchall(
                "SELECT INDEX_NAME FROM ALL_CONSTRAINTS WHERE OWNER = :s "
                "AND TABLE_NAME = :t AND CONSTRAINT_TYPE = 'P' "
                "AND INDEX_NAME IS NOT NULL",
                {"s": schema, "t": table},
            ):
                if r[0]:
                    pk_idx.add(r[0])
        except Exception:
            pass

        try:
            idx_rows = self.fetchall("""
                SELECT i.INDEX_NAME, i.UNIQUENESS, ic.COLUMN_NAME
                FROM ALL_INDEXES i
                JOIN ALL_IND_COLUMNS ic
                    ON i.OWNER = ic.INDEX_OWNER AND i.INDEX_NAME = ic.INDEX_NAME
                WHERE i.TABLE_OWNER = :s AND i.TABLE_NAME = :t
                ORDER BY i.INDEX_NAME, ic.COLUMN_POSITION
            """, {"s": schema, "t": table})
        except Exception:
            try:
                idx_rows = self.fetchall("""
                    SELECT i.INDEX_NAME, i.UNIQUENESS, ic.COLUMN_NAME
                    FROM USER_INDEXES i
                    JOIN USER_IND_COLUMNS ic ON i.INDEX_NAME = ic.INDEX_NAME
                    WHERE i.TABLE_NAME = :t
                    ORDER BY i.INDEX_NAME, ic.COLUMN_POSITION
                """, {"t": table})
            except Exception:
                idx_rows = []
        idx_dict: dict = {}
        for iname, uniqueness, col in idx_rows:
            if iname not in idx_dict:
                idx_dict[iname] = {"cols": [], "unique": uniqueness == "UNIQUE",
                                   "primary": iname in pk_idx}
            idx_dict[iname]["cols"].append(col)
        # Function-based and descending indexes list a hidden SYS_NC...$
        # column in ALL_IND_COLUMNS; the real expression is in
        # ALL_IND_EXPRESSIONS. Bitmap join indexes name another table's
        # column; domain indexes (Oracle Text, spatial) carry an indextype.
        detail: dict = {}
        try:
            for iname, pos, ctab, desc, itype, ityp_name in self.fetchall("""
                SELECT ic.INDEX_NAME, ic.COLUMN_POSITION, ic.TABLE_NAME, ic.DESCEND, i.INDEX_TYPE, i.ITYP_NAME
                FROM ALL_IND_COLUMNS ic JOIN ALL_INDEXES i ON i.OWNER = ic.INDEX_OWNER AND i.INDEX_NAME = ic.INDEX_NAME
                WHERE i.TABLE_OWNER = :s AND i.TABLE_NAME = :t ORDER BY ic.INDEX_NAME, ic.COLUMN_POSITION
            """, {"s": schema, "t": table}):
                d = detail.setdefault(iname, {"exprs": {}, "desc": [], "join": False, "type": itype, "ityp": ityp_name})
                d["desc"].append(desc == "DESC")
                d["join"] = d["join"] or ctab != table
            for iname, pos, expr in self.fetchall(
                    "SELECT INDEX_NAME, COLUMN_POSITION, COLUMN_EXPRESSION FROM ALL_IND_EXPRESSIONS "
                    "WHERE TABLE_OWNER = :s AND TABLE_NAME = :t", {"s": schema, "t": table}):
                if iname in detail:
                    detail[iname]["exprs"][int(pos)] = str(expr or "").strip()
        except Exception as e:
            logger.warning(f"[Oracle] index expressions of {schema}.{table} not readable ({e})")
        indexes = []
        for k, v in idx_dict.items():
            d = detail.get(k, {})
            exprs = [d.get("exprs", {}).get(i + 1) for i in range(len(v["cols"]))]
            skip = ""
            if d.get("join"):
                skip = "bitmap join index (indexes another table's column) has no PostgreSQL equivalent"
            elif any('"."' in c for c in v["cols"]):
                # "HOME_ADDRESS"."CITY": an attribute of an object column,
                # which is a composite on the target — index (col).attr
                for i, c in enumerate(v["cols"]):
                    if '"."' in c and not exprs[i]:
                        col, _, attr = c.partition(".")
                        exprs[i] = f"({col}).{attr}"
            if skip:
                pass
            elif d.get("type") == "DOMAIN" and (d.get("ityp") or "").upper() not in ("CONTEXT", "SPATIAL_INDEX",
                                                                                     "SPATIAL_INDEX_V2"):
                skip = f"domain index ({d.get('ityp')}) has no PostgreSQL equivalent"
            indexes.append(IndexMeta(
                name=k, columns=v["cols"], is_unique=v["unique"], is_primary=v["primary"],
                index_type="GIN" if (d.get("ityp") or "").upper() == "CONTEXT"
                else "GIST" if (d.get("ityp") or "").upper().startswith("SPATIAL") else "BTREE",
                expressions=exprs, descending=d.get("desc", []), skip_reason=skip))

        # ── Triggers ─────────────────────────────────────────────────
        # Disabled triggers are read too: they used to be filtered out here,
        # so a trigger switched off in Oracle silently vanished from the
        # target. It is now created and left disabled, matching the source.
        try:
            trig_rows = self.fetchall("""
                SELECT TRIGGER_NAME, TRIGGER_TYPE, TRIGGERING_EVENT, TRIGGER_BODY, STATUS
                FROM ALL_TRIGGERS
                WHERE OWNER = :s AND TABLE_NAME = :t
            """, {"s": schema, "t": table})
        except Exception:
            try:
                trig_rows = self.fetchall("""
                    SELECT TRIGGER_NAME, TRIGGER_TYPE, TRIGGERING_EVENT, TRIGGER_BODY, STATUS
                    FROM USER_TRIGGERS
                    WHERE TABLE_NAME = :t
                """, {"t": table})
            except Exception:
                trig_rows = []
        triggers = []
        for tname, ttype, event_str, tbody, tstatus in trig_rows:
            timing = ("BEFORE" if "BEFORE" in str(ttype).upper() else
                      "INSTEAD OF" if "INSTEAD OF" in str(ttype).upper() else "AFTER")
            events = [e.strip() for e in str(event_str).split("OR") if e.strip()]
            triggers.append(TriggerMeta(name=tname, timing=timing, events=events,
                                        body=str(tbody) if tbody else "",
                                        enabled=(tstatus or "ENABLED") == "ENABLED"))

        # ── Sequences linked to this table's column defaults ──────────
        #
        # The match is made in Python, against the column defaults already
        # read above. It used to be an EXISTS subquery doing
        # UPPER(c.DATA_DEFAULT) LIKE '%' || s.SEQUENCE_NAME || '%', but
        # ALL_TAB_COLUMNS.DATA_DEFAULT is a LONG and Oracle will not apply
        # UPPER/LIKE to one: the query raised
        #   ORA-00932: inconsistent datatypes: expected CHAR got LONG
        # for every table on every Oracle source, and a bare
        # "except Exception: seq_rows = []" reported that as "this table has
        # no sequences". No Oracle sequence was ever migrated, which is why a
        # fully loaded target schema had none at all. The driver returns the
        # same LONG as a string without complaint, so the comparison just
        # belongs on this side of the wire.
        _defaults_blob = " ".join(column_defaults.values()).upper()
        try:
            seq_rows = [
                r for r in self.fetchall("""
                    SELECT s.SEQUENCE_NAME, s.MIN_VALUE, s.MAX_VALUE,
                           s.INCREMENT_BY, s.CYCLE_FLAG, s.LAST_NUMBER
                    FROM ALL_SEQUENCES s
                    WHERE s.SEQUENCE_OWNER = :s
                """, {"s": schema})
                if self._sequence_belongs_to_table(str(r[0]), _defaults_blob)
            ]
        except Exception as e:
            seq_rows = []
            logger.warning(
                f"[Oracle] sequence lookup failed for {schema}.{table} ({e}). "
                f"Any sequence this table's defaults rely on will be missing "
                f"from the target."
            )
        sequences = [
            SequenceMeta(
                name=r[0], start_value=int(r[5] or 1),
                increment_by=int(r[3] or 1), min_value=int(r[1] or 1),
                max_value=min(int(r[2] or 9223372036854775807), 9223372036854775807),
                cycle=(r[4] == "Y"),
            )
            for r in seq_rows
        ]

        temporary = None
        try:
            trow = self.fetchone("SELECT temporary, duration FROM all_tables WHERE owner = :s AND table_name = :t",
                                 {"s": schema, "t": table})
            if trow and trow[0] == "Y":
                temporary = (trow[1] or "SYS$TRANSACTION").upper() != "SYS$SESSION"
        except Exception:
            pass

        partitioning = None
        try:
            from schema.partitioning import read_partitioning, check_keys
            partitioning = read_partitioning(self, schema, table)
            if partitioning is not None:
                partitioning.widen = check_keys(partitioning, primary_key,
                                                [uc.columns for uc in unique_constraints])
        except Exception as e:
            logger.warning(f"[Oracle] partitioning of {schema}.{table} not readable ({e}) — "
                           f"the table will be created unpartitioned")

        return FullTableMeta(
            schema=tm.schema, name=tm.name, temporary=temporary, partitioning=partitioning,
            row_count=tm.row_count, size_bytes=tm.size_bytes,
            columns=tm.columns,
            primary_key=primary_key,
            indexes=indexes,
            foreign_keys=foreign_keys,
            check_constraints=check_constraints,
            unique_constraints=unique_constraints,
            sequences=sequences,
            triggers=triggers,
            column_comments=column_comments,
            table_comment=table_comment,
            column_defaults={k: v for k, v in column_defaults.items()
                             if k not in {c.name for c in tm.virtual_columns}},
            virtual_columns=[(c, column_defaults.get(c.name, "")) for c in tm.virtual_columns],
        )

    def bulk_load(
        self,
        table: str,
        schema: str,
        data_iter: Iterator[bytes],
        columns: list[str],
    ) -> int:
        """Bulk insert rows using oracledb executemany (Oracle is usually a SOURCE)."""
        placeholders = ", ".join(f":{i+1}" for i in range(len(columns)))
        col_list = ", ".join(f'"{c}"' for c in columns)
        sql = f'INSERT INTO "{schema}"."{table}" ({col_list}) VALUES ({placeholders})'
        total = 0
        with self._conn.cursor() as cur:
            for rows in data_iter:
                cur.executemany(sql, rows, batcherrors=True)
                total += len(rows)
        self._conn.commit()
        return total

    def get_ddl(self, schema: str, table: str) -> str:
        """Get Oracle DDL via DBMS_METADATA."""
        # GET_DDL takes the stored name; upper-casing it raises ORA-31603
        # ("object not found") for anything created with a quoted name.
        schema, table = self.resolve_case(schema, table)
        row = self.fetchone(
            "SELECT DBMS_METADATA.GET_DDL('TABLE', :t, :s) FROM DUAL",
            {"t": table, "s": schema},
        )
        return str(row[0]) if row else ""
