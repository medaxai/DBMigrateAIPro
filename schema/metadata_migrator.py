"""
Metadata Migrator — migrates ALL database objects from source to target.

Migration order (critical for FK integrity):
  PHASE 1 — Before data load:
    1. CREATE SEQUENCE (for auto-increment columns)
    2. CREATE TABLE (columns, NOT NULL, DEFAULT)
    3. Apply sequences as column defaults

  PHASE 2 — After data load (non-blocking):
    4. CREATE INDEX CONCURRENTLY (non-blocking, parallel)
    5. ALTER TABLE ADD PRIMARY KEY
    6. ALTER TABLE ADD UNIQUE CONSTRAINT
    7. ALTER TABLE ADD CHECK CONSTRAINT
    8. ALTER TABLE ADD FOREIGN KEY (last — referenced tables must have data)
    9. CREATE TRIGGER + FUNCTION
   10. COMMENT ON TABLE / COLUMN
"""
import re
from typing import Optional

from loguru import logger
from schema.ora_date import SYSDATE_SQL, sysdate

# DDL that calls the compatibility pack (generated columns, index keys, CHECKs)
_NEEDS_COMPAT = re.compile(r"oracle_compat\.|\bora_(?:div|str|str_i|length)\s*\(")

_NAME_RE = re.compile(r'(?:CONSTRAINT|INDEX(?:\s+CONCURRENTLY)?(?:\s+IF\s+NOT\s+EXISTS)?)\s+"([^"]+)"'
                      r'|COMMENT ON (?:TABLE|COLUMN)\s+(\S+)', re.IGNORECASE)


#: Oracle hidden system columns (nested-table SETIDs, FBI virtual keys).
_HIDDEN_COL = re.compile(r"^SYS_NC\d+\$$", re.I)


def _object_name(sql: str) -> str:
    """Best-effort object name from a post-data statement, for reporting."""
    m = _NAME_RE.search(sql)
    if m:
        return m.group(1) or m.group(2)
    return " ".join(sql.split())[:60]


class MetadataMigrator:

    def __init__(self, source_conn, target_conn,
                 source_db_type: str, target_db_type: str,
                 progress_cb=None):
        self.src  = source_conn
        self.tgt  = target_conn
        # Normalize engine aliases to their family so PG-compatible targets
        # (edb, aurora_pg, azure_pg, alloydb, …) take the postgres DDL paths.
        try:
            from connectors import db_family
            self.src_db = db_family(source_db_type)
            self.tgt_db = db_family(target_db_type)
        except Exception:
            self.src_db = source_db_type.lower()
            self.tgt_db = target_db_type.lower()
        self._cb  = progress_cb   # callable(step: str, detail: str)

    def _pg_major(self) -> int:
        """Target PostgreSQL major version (0 when unknown or not PostgreSQL)."""
        if getattr(self, "_pg_major_cache", None) is None:
            major = 0
            try:
                raw = getattr(self.tgt, "_conn", None) or self.tgt
                info = getattr(raw, "info", None)
                if info is not None and getattr(info, "server_version", None):
                    major = int(info.server_version) // 10000
                else:
                    row = self.tgt.fetchone("SHOW server_version_num")
                    major = int(row[0]) // 10000 if row else 0
            except Exception:
                major = 0
            self._pg_major_cache = major
        return self._pg_major_cache

    def _emit(self, step: str, detail: str = "") -> None:
        logger.info(f"[META] {step}" + (f" — {detail}" if detail else ""))
        if self._cb:
            try:
                self._cb(step, detail)
            except Exception:
                pass

    # ────────────────────────────────────────────────────────────
    # Phase 1: Pre-data objects
    # ────────────────────────────────────────────────────────────
    def apply_pre_data(self, full_meta, target_schema: str, target_table: str,
                       type_mapper, drop_if_exists: bool = False) -> str:
        """
        Create target table with full DDL.
        Returns the CREATE TABLE DDL string.
        """
        self._emit("Schema", "Extracting metadata from source")

        # ── DROP if requested ────────────────────────────────────
        if drop_if_exists:
            drop_sql = f'DROP TABLE IF EXISTS "{target_schema}"."{target_table}" CASCADE'
            self._exec(drop_sql)
            self._emit("Drop", f'Dropped {target_schema}.{target_table}')

        # ── Sequences (create BEFORE table so defaults can reference them) ──
        for seq in full_meta.sequences:
            tgt_seq_name = self._translate_sequence_name(seq.name, target_table)
            sql = self._build_create_sequence(seq, tgt_seq_name, target_schema)
            self._exec_safe(sql, f"sequence {tgt_seq_name}")
            self._emit("Sequence", f"Created sequence {tgt_seq_name}")

        # ── Object / collection types its columns use (created first) ──
        if self.tgt_db == "postgres" and self.src_db == "oracle" and \
                any(getattr(c, "udt", "") for c in full_meta.columns):
            self._ensure_udts(full_meta.schema, target_schema)

        # ── CREATE TABLE ─────────────────────────────────────────
        ddl = self._build_create_table(
            full_meta, target_schema, target_table, type_mapper
        )
        if self.tgt_db == "postgres" and re.search(r"\bgeometry\(", ddl):
            self._require_postgis(target_table, ddl)
        self._exec(ddl)
        self._emit("Table DDL", f"Created {target_schema}.{target_table} "
                   f"({len(full_meta.columns)} columns)")
        children, self._partition_children = getattr(self, "_partition_children", []) or [], []
        for child in children:
            self._exec(child)
        if children:
            self._emit("Partitions", f"{len(children)} partition table(s) for {target_table}")
        if getattr(full_meta, "temporary", None) is not None and self.tgt_db == "postgres":
            self._register_gtt(target_schema, target_table, full_meta.temporary)

        # ── Attach sequence defaults ─────────────────────────────
        for seq in full_meta.sequences:
            if seq.owned_column:
                col = seq.owned_column.split(".")[-1]
                tgt_seq = f'"{target_schema}"."{self._translate_sequence_name(seq.name, target_table)}"'
                sql = (
                    f'ALTER TABLE "{target_schema}"."{target_table}" '
                    f'ALTER COLUMN "{col}" SET DEFAULT nextval(\'{tgt_seq}\')'
                )
                self._exec_safe(sql, f"default for {col}")

        return ddl

    # ────────────────────────────────────────────────────────────
    # Phase 2: Post-data objects
    # ────────────────────────────────────────────────────────────
    def collect_all_sql(self, full_meta, target_schema: str, target_table: str) -> dict:
        """
        Build all post-data SQL without executing. Returns categorised dict.
        Also includes pre-data SQL (CREATE TABLE, CREATE SEQUENCE) for artifact files.
        """
        fqt = f'"{target_schema}"."{target_table}"'
        out = {
            "create_table": [],
            "sequences": [],
            "primary_keys": [],
            "unique_constraints": [],
            "check_constraints": [],
            "indexes": [],
            "foreign_keys": [],
            "triggers": [],
            "comments": [],
            # USER, not ALL: ALL also disables the internal triggers that
            # enforce foreign keys and needs superuser. Re-enabling is per
            # trigger (filled below) so a trigger disabled in the source is
            # not switched on by the restore script.
            "disable_triggers": [
                f'ALTER TABLE {fqt} DISABLE TRIGGER USER;'
            ],
            "enable_triggers": [],
            # What differs from the source on purpose, with the reason (reported).
            "notes": [],
            # Oracle virtual columns, added after the load (before keys and
            # indexes, which may use them).
            "virtual_columns": [],
            "drop_table": [
                f'DROP TABLE IF EXISTS {fqt} CASCADE;'
            ],
        }

        # Partitioning: what was recreated, or why not; keys lacking the
        # partition key are widened (PostgreSQL requires it).
        spec = getattr(full_meta, "partitioning", None)
        widen_keys: list = []
        if spec is not None and self.tgt_db == "postgres":
            if spec.skip_reason:
                out["notes"].append(f"NOT PARTITIONED — {spec.skip_reason}")
            elif spec.partitions:
                from schema.partitioning import pg_statements
                _, _, pnotes = pg_statements(spec, target_schema, target_table, lambda c: f'"{self._tgt_name(c)}"')
                out["notes"].extend(pnotes)
                if spec.widen:
                    widen_keys = list(spec.keys) + list(spec.sub_keys)
                for cols in spec.widen:
                    out["notes"].append(
                        f"key ({', '.join(cols)}) widened with the partition key ({', '.join(widen_keys)}): "
                        f"PostgreSQL requires it on a partitioned table, so uniqueness is now per partition key")

        def _with_part_key(cols):
            if not widen_keys:
                return list(cols)
            have = {c.upper() for c in cols}
            return list(cols) + [k for k in widen_keys if k.upper() not in have]

        # PK
        if full_meta.primary_key:
            pk_cols = ", ".join(f'"{self._tgt_name(c)}"' for c in _with_part_key(full_meta.primary_key))
            pk_name = self._ident(f"pk_{target_table}")
            out["primary_keys"].append(
                f'ALTER TABLE {fqt} ADD CONSTRAINT "{pk_name}" PRIMARY KEY ({pk_cols});'
            )

        # Unique
        nullable = {c.name.upper(): getattr(c, "nullable", True) for c in full_meta.columns}
        for uc in full_meta.unique_constraints:
            if any(_HIDDEN_COL.match(c) for c in uc.columns):
                out["notes"].append(f"UNIQUE {uc.name}: Oracle-internal key on hidden column(s) "
                                    f"(nested-table storage) — not applicable on the target")
                continue
            cols = ", ".join(f'"{self._tgt_name(c)}"' for c in _with_part_key(uc.columns))
            uq_name = self._ident(self._tgt_name(f"uq_{target_table}_{uc.name}"))
            out["unique_constraints"].append(
                f'ALTER TABLE {fqt} ADD CONSTRAINT "{uq_name}" UNIQUE ({cols});'
            )
            # Oracle and PostgreSQL disagree on a composite unique key that is
            # partly NULL: Oracle rejects a second (1, NULL), PostgreSQL treats
            # NULLs as distinct and accepts it. Rows where EVERY key column is
            # NULL are allowed in both. A partial NULLS NOT DISTINCT index
            # (PostgreSQL 15+) adds exactly Oracle's rule; the plain constraint
            # stays so foreign keys can still reference the key.
            nullable_cols = [c for c in uc.columns if nullable.get(c.upper(), True)]
            if (self.src_db == "oracle" and self.tgt_db == "postgres"
                    and len(uc.columns) > 1 and nullable_cols):
                if self._pg_major() >= 15:
                    idx = self._ident(self._tgt_name(f"uqn_{target_table}_{uc.name}"))
                    where = " OR ".join(f'"{self._tgt_name(c)}" IS NOT NULL' for c in uc.columns)
                    out["unique_constraints"].append(
                        f'CREATE UNIQUE INDEX IF NOT EXISTS "{idx}" ON {fqt} ({cols}) '
                        f'NULLS NOT DISTINCT WHERE ({where});')
                    out["notes"].append(
                        f"UNIQUE {uq_name}: partly-NULL keys enforced Oracle's way by index {idx}")
                else:
                    out["notes"].append(
                        f"UNIQUE {uq_name}: PostgreSQL < 15 accepts duplicate partly-NULL keys "
                        f"that Oracle rejects (NULLS NOT DISTINCT needs 15+)")

        # Check
        date_cols = [c.name for c in full_meta.columns if (c.data_type or "").upper() == "DATE"]
        for cc in full_meta.check_constraints:
            condition = self._translate_condition(cc.condition)
            # Oracle DATE +/- n means days; the target column is a timestamp,
            # where "timestamp - integer" does not exist.
            for dc in date_cols if self.tgt_db == "postgres" else []:
                condition = re.sub(
                    rf'(?i)("?\b{re.escape(dc)}\b"?)\s*([+-])\s*(\d+(?:\.\d+)?)(?![\w.])',
                    lambda m: f"{m.group(1)} {m.group(2)} {m.group(3)} * INTERVAL '1 day'", condition)
            ck_name = self._ident(self._tgt_name(f"ck_{target_table}_{cc.name}"))
            out["check_constraints"].append(
                f'ALTER TABLE {fqt} ADD CONSTRAINT "{ck_name}" CHECK ({condition});'
            )

        # Indexes
        char_cols = {c.name.upper() for c in full_meta.columns
                     if (c.data_type or "").upper() in ("CHAR", "NCHAR")} if self.tgt_db == "postgres" else set()
        for idx in full_meta.indexes:
            if idx.is_primary or idx.name.endswith("_pkey"):
                continue
            tgt_idx_name = self._ident(self._tgt_name(f"idx_{target_table}_{idx.name}"))
            if getattr(idx, "skip_reason", ""):
                out["notes"].append(f"INDEX {idx.name}: not created — {idx.skip_reason}")
                continue
            exprs = list(getattr(idx, "expressions", []) or [])
            if any(_HIDDEN_COL.match(c) and not (i < len(exprs) and exprs[i]) for i, c in enumerate(idx.columns)):
                out["notes"].append(f"INDEX {idx.name}: Oracle-internal index on hidden column(s) "
                                    f"(nested-table storage) — not applicable on the target")
                continue
            desc = list(getattr(idx, "descending", []) or [])
            # A virtual column's index: Oracle lists its expression, but the
            # column itself exists on the target (a generated column).
            vnames = {v[0].name.upper() if isinstance(v, tuple) else v.name.upper()
                      for v in getattr(full_meta, "virtual_columns", []) or []}
            exprs = [None if (i < len(idx.columns) and idx.columns[i].upper() in vnames) else e
                     for i, e in enumerate(exprs)]
            # Oracle's partial unique index idiom: UNIQUE (CASE WHEN c THEN a END,
            # CASE WHEN c THEN b END) indexes only rows where c holds (all-NULL
            # keys are not indexed) → UNIQUE (a, b) WHERE c.
            partial = self._partial_index(exprs) if exprs and all(exprs) else None
            if partial:
                cols_p, cond_p = partial
                out["indexes"].append(
                    f'CREATE {"UNIQUE " if idx.is_unique else ""}INDEX IF NOT EXISTS "{tgt_idx_name}" '
                    f'ON {fqt} ({", ".join(cols_p)}) WHERE {cond_p};')
                out["notes"].append(f"INDEX {idx.name}: Oracle's CASE WHEN ... partial-index idiom created as "
                                    f"a partial index (WHERE {cond_p})")
                continue
            keys = []
            for i, c in enumerate(idx.columns):
                expr = exprs[i] if i < len(exprs) else None
                key = self._index_expr(expr, char_cols) if expr else f'"{self._tgt_name(c)}"'
                if idx.index_type == "GIN" and self.tgt_db == "postgres":
                    key = f"(to_tsvector('simple', {key}))"
                    out["notes"].append(f"INDEX {idx.name}: Oracle Text index recreated as a GIN full-text "
                                        f"index — CONTAINS() queries become to_tsvector(...) @@ to_tsquery(...)")
                if i < len(desc) and desc[i]:
                    key += " DESC"
                keys.append(key)
            cols = ", ".join(keys)
            uniq = "UNIQUE " if idx.is_unique else ""
            idx_type = idx.index_type if idx.index_type in ("BTREE","HASH","GIN","GIST","BRIN") else "BTREE"
            where = f" WHERE {idx.condition}" if idx.condition else ""
            out["indexes"].append(
                f'CREATE {uniq}INDEX IF NOT EXISTS "{tgt_idx_name}" '
                f'ON {fqt} USING {idx_type} ({cols}){where};'
            )

        # Virtual columns → generated columns, computed by PostgreSQL for
        # every row (STORED: works on 12+ and can be indexed, which a
        # PostgreSQL 18 VIRTUAL column cannot).
        for col, expr in getattr(full_meta, "virtual_columns", []) or []:
            sql = self._virtual_column_sql(fqt, col, expr)
            if sql:
                out["virtual_columns"].append(sql)
                out["notes"].append(f"{self._tgt_name(col.name)}: Oracle virtual column created as a "
                                    f"generated column (STORED), after the table's other columns")
            else:
                out["notes"].append(f"{col.name}: virtual column without an expression — not created")

        # FKs — use TARGET schema for referenced tables (not source schema)
        for fk in full_meta.foreign_keys:
            cols     = ", ".join(f'"{self._tgt_name(c)}"' for c in fk.columns)
            ref_cols = ", ".join(f'"{self._tgt_name(c)}"' for c in fk.ref_columns)
            fk_name  = self._ident(self._tgt_name(f"fk_{target_table}_{fk.name}"))
            # Referenced table lives in the TARGET schema, not the source schema
            ref_tbl  = f'"{target_schema}"."{self._tgt_name(fk.ref_table)}"'
            if not getattr(fk, "enabled", True):
                # A disabled FK enforces nothing in the source, and its data
                # may violate it. PostgreSQL 18 has the same thing — NOT
                # ENFORCED keeps the constraint as metadata; before 18 there is
                # no disabled FK and creating one would reject rows the source
                # accepts, so it is left out.
                if self._pg_version() >= 180000:
                    out["foreign_keys"].append(
                        f'ALTER TABLE {fqt} ADD CONSTRAINT "{fk_name}" '
                        f'FOREIGN KEY ({cols}) REFERENCES {ref_tbl} ({ref_cols}) NOT ENFORCED;')
                    out["notes"].append(f"FK {fk_name}: disabled in the source — created NOT ENFORCED")
                else:
                    out["notes"].append(
                        f"FK {fk_name}: disabled in the source — not created (PostgreSQL 18+ "
                        f"would keep it as NOT ENFORCED)")
                continue
            # ENABLE NOVALIDATE: new rows checked, existing rows not. NOT VALID
            # is PostgreSQL's equivalent; VALIDATE CONSTRAINT can follow later.
            not_valid = "" if getattr(fk, "validated", True) else " NOT VALID"
            if not_valid:
                out["notes"].append(
                    f"FK {fk_name}: NOVALIDATE in the source — created NOT VALID "
                    f"(existing rows not checked)")
            out["foreign_keys"].append(
                f'ALTER TABLE {fqt} ADD CONSTRAINT "{fk_name}" '
                f'FOREIGN KEY ({cols}) REFERENCES {ref_tbl} ({ref_cols}) '
                f'ON DELETE {fk.on_delete} ON UPDATE {fk.on_update}{not_valid};'
            )

        # Triggers
        for trig in full_meta.triggers:
            sqls = self._build_trigger_ddl(trig, target_schema, target_table)
            out["triggers"].extend(s + ";" if not s.rstrip().endswith(";") else s for s in sqls)
            if getattr(trig, "enabled", True):
                out["enable_triggers"].append(
                    f'ALTER TABLE {fqt} ENABLE TRIGGER "{self._ident(trig.name)}";')

        # Comments
        if full_meta.table_comment:
            out["comments"].append(
                f"COMMENT ON TABLE {fqt} IS {self._quote_str(full_meta.table_comment)};"
            )
        for col, cmt in full_meta.column_comments.items():
            # Target case: on PostgreSQL the columns were created lowercase,
            # and the Oracle-case name made every column comment fail with
            # 'column "EMP_ID" ... does not exist' (logged, comment lost).
            out["comments"].append(
                f'COMMENT ON COLUMN {fqt}."{self._tgt_name(col)}" IS {self._quote_str(cmt)};'
            )

        # Sequences
        for seq in full_meta.sequences:
            tgt_seq_name = self._translate_sequence_name(seq.name, target_table)
            out["sequences"].append(self._build_create_sequence(seq, tgt_seq_name, target_schema) + ";")

        return out

    def _pg_version(self) -> int:
        """Target server_version_num (0 when unknown or not PostgreSQL)."""
        if not hasattr(self, "_pg_version_num"):
            self._pg_version_num = 0
            try:
                if getattr(self, "tgt_db", "postgres") == "postgres":
                    row = self.tgt.fetchall("SHOW server_version_num")
                    self._pg_version_num = int(row[0][0]) if row else 0
            except Exception:
                self._pg_version_num = 0
        return self._pg_version_num

    def _virtual_column_sql(self, fqt: str, col, expr: str) -> Optional[str]:
        """ALTER TABLE ... ADD COLUMN c <type> GENERATED ALWAYS AS (expr) STORED."""
        if not (expr or "").strip():
            return None
        from schema.transpiler import PLSQLTranspiler
        t = PLSQLTranspiler()
        t.concat_style = "coalesce"          # a generated column needs IMMUTABLE (concat is STABLE)
        pg_expr = t.convert_query(expr).converted.strip()
        # Oracle's quoted upper-case column names are lower case on the target.
        pg_expr = re.sub(r'"([A-Z0-9_$#]+)"', lambda m: f'"{m.group(1).lower()}"', pg_expr)
        dt = (col.data_type or "").upper()
        if dt in ("VARCHAR2", "NVARCHAR2", "CHAR", "NCHAR") and col.length:
            ora = f"{dt}({col.length})"
        elif dt == "NUMBER" and col.precision is not None:
            ora = f"NUMBER({col.precision},{col.scale or 0})"
        else:
            ora = dt
        pg_type = PLSQLTranspiler._map_type(ora)
        # Created with the Oracle compatibility pack on the search path: the
        # expression's functions are bound now, so the column works for any
        # caller later.
        schema = fqt.split(".")[0]
        return (f"SET LOCAL search_path TO {schema}, oracle_compat, public; "
                f'ALTER TABLE {fqt} ADD COLUMN "{self._tgt_name(col.name)}" {pg_type} '
                f'GENERATED ALWAYS AS ({self._immutable(pg_expr)}) STORED;')

    def apply_foreign_keys(self, full_meta, target_schema: str, target_table: str) -> dict:
        """Create this table's foreign keys only. Multi-table runs call this
        in a second pass, once EVERY table has its primary and unique keys:
        an FK needs the referenced table's key to exist, and applying it in
        the same per-table pass (alphabetical) failed every FK that pointed
        at a table later in the list — 4 of ERAS's 11, silently."""
        sql_dict = self.collect_all_sql(full_meta, target_schema, target_table)
        res = {"foreign_keys": 0, "failed": [], "notes": []}
        for sql in sql_dict["foreign_keys"]:
            err = self._exec_fk(sql, res["notes"])
            if err is None:
                res["foreign_keys"] += 1
            else:
                res["failed"].append(("FK", _object_name(sql), err))
        return res

    _FK_SQL = re.compile(
        r'ALTER TABLE (?P<t>"[^"]+"\."[^"]+"|\S+) ADD CONSTRAINT "[^"]+" FOREIGN KEY \((?P<cols>[^)]*)\) '
        r'REFERENCES (?P<rt>"[^"]+"\."[^"]+"|\S+) \((?P<rcols>[^)]*)\)')

    def _exec_fk(self, sql: str, notes: list) -> Optional[str]:
        """Create one FK; when PostgreSQL rejects it because the key columns
        have incompatible types, align the referencing columns to the
        referenced key's exact type and retry.

        Oracle declares a child NUMBER(30,0) against a parent NUMBER(10): they
        map to numeric and bigint, which PostgreSQL cannot compare in a
        foreign key ("foreign key constraint ... cannot be implemented" —
        8 of SCOTT's 550). Every child value already exists in the parent
        (Oracle enforced the FK), so the parent's type always holds them."""
        err = self._exec_capture(sql, "FK")
        if err is None or "cannot be implemented" not in err:
            return err
        m = self._FK_SQL.search(sql)
        if not m:
            return err
        cols = [c.strip().strip('"') for c in m.group("cols").split(",")]
        rcols = [c.strip().strip('"') for c in m.group("rcols").split(",")]
        changed = []
        for col, rcol in zip(cols, rcols):
            try:
                want = self.tgt.fetchall(
                    "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                    "WHERE a.attrelid = %s::regclass AND a.attname = %s", (m.group("rt"), rcol))
                have = self.tgt.fetchall(
                    "SELECT format_type(a.atttypid, a.atttypmod) FROM pg_attribute a "
                    "WHERE a.attrelid = %s::regclass AND a.attname = %s", (m.group("t"), col))
            except Exception:
                return err
            if not want or not have or want[0][0] == have[0][0]:
                continue
            alter = (f'ALTER TABLE {m.group("t")} ALTER COLUMN "{col}" TYPE {want[0][0]} '
                     f'USING "{col}"::{want[0][0]}')
            e2 = self._exec_capture(alter, "FK type alignment")
            if e2 is not None:
                return f"{err} (aligning {col} to {want[0][0]} failed: {e2})"
            changed.append(f"{col}: {have[0][0]} -> {want[0][0]}")
        if not changed:
            return err
        err2 = self._exec_capture(sql, "FK")
        if err2 is None:
            notes.append(f"FK {_object_name(sql)}: referencing column type aligned to the referenced "
                         f"key ({'; '.join(changed)})")
        return err2

    def apply_post_data(self, full_meta, target_schema: str, target_table: str,
                        include_fks: bool = True, include_triggers: bool = True) -> dict:
        """
        Apply all post-data objects. Returns a summary dict.
        Objects applied in dependency order.

        ``include_fks=False``: leave FKs to apply_foreign_keys() in a later
        pass over all tables. ``include_triggers=False``: another step owns
        the triggers (Oracle runs: code migration converts them properly).
        """
        sql_dict = self.collect_all_sql(full_meta, target_schema, target_table)

        results = {
            "primary_key": False,
            "indexes": 0,
            "unique_constraints": 0,
            "check_constraints": 0,
            "foreign_keys": 0,
            "triggers": 0,
            "comments": 0,
            # Every object that could not be created: (kind, name, error).
            # Used to be a debug-log warning only, so a missing FK or index
            # left the migration summary reading "Errors: 0".
            "failed": [],
            "notes": list(sql_dict.get("notes", [])),
        }

        def _apply(kind: str, sql: str) -> bool:
            err = self._exec_capture(sql, kind)
            if err is not None:
                results["failed"].append((kind, _object_name(sql), err))
            return err is None

        # 0. Oracle virtual columns (keys and indexes may refer to them)
        for sql in sql_dict.get("virtual_columns", []):
            _apply("VIRTUAL COLUMN", sql)

        # 1. Primary Key
        for sql in sql_dict["primary_keys"]:
            if _apply("PK", sql):
                results["primary_key"] = True

        # 2. Unique
        for sql in sql_dict["unique_constraints"]:
            if _apply("UNIQUE", sql):
                results["unique_constraints"] += 1

        # 3. Check
        for sql in sql_dict["check_constraints"]:
            if _apply("CHECK", sql):
                results["check_constraints"] += 1

        # 4. Indexes
        for sql in sql_dict["indexes"]:
            if _apply("INDEX", sql):
                results["indexes"] += 1

        # 5. Foreign Keys — created after the data, so ADD CONSTRAINT checks
        # every loaded row; an orphan row in the source makes it fail here.
        for sql in (sql_dict["foreign_keys"] if include_fks else []):
            err = self._exec_fk(sql, results["notes"])
            if err is None:
                results["foreign_keys"] += 1
            else:
                results["failed"].append(("FK", _object_name(sql), err))

        # 6. Triggers — one unit per trigger (function, drop, create, and a
        # disable when the source trigger is disabled); counted once each.
        for trig in (full_meta.triggers if include_triggers else []):
            err = None
            for sql in self._build_trigger_ddl(trig, target_schema, target_table):
                err = self._exec_capture(sql, "TRIGGER")
                if err is not None:
                    break
            if err is None:
                results["triggers"] += 1
            else:
                results["failed"].append(("TRIGGER", trig.name, err))

        # 7. Comments
        for sql in sql_dict["comments"]:
            if _apply("COMMENT", sql):
                results["comments"] += 1

        # 8. Reset identity sequences so future inserts don't collide with the
        # migrated id values (the backing sequence still starts at 1 after load).
        results["identity_reset"] = 0
        for col in full_meta.columns:
            if (getattr(col, "identity", "") or "") in ("a", "d"):
                if self._reset_identity(target_schema, target_table, col):
                    results["identity_reset"] += 1

        self._emit("Metadata Complete", str(results))
        return results

    def _reset_identity(self, target_schema: str, target_table: str, col) -> bool:
        """Advance an identity column's sequence past the max migrated value.

        Only meaningful on PostgreSQL-family targets. No-op (returns False) for
        an empty table or if the ALTER is unsupported on the target.
        """
        if self.tgt_db != "postgres":
            return False
        tgt_col = self._tgt_name(col.name)
        fq = f'"{target_schema}"."{target_table}"'
        try:
            row = self.tgt.fetchone(f'SELECT MAX("{tgt_col}") FROM {fq}')
        except Exception as e:
            logger.warning(f"[META] identity reset (read max) skipped for {tgt_col}: {e}")
            # Without this the failed SELECT (e.g. on a table that could not be
            # created) left the transaction aborted, and the NEXT table's
            # primary key failed with "current transaction is aborted".
            try:
                if hasattr(self.tgt, "_conn") and self.tgt._conn:
                    self.tgt._conn.rollback()
            except Exception:
                pass
            return False
        mx = row[0] if row else None
        if mx is None:
            return False   # empty table — leave the sequence at its default start
        ok = self._exec_safe(
            f'ALTER TABLE {fq} ALTER COLUMN "{tgt_col}" RESTART WITH {int(mx) + 1}',
            "IDENTITY",
        )
        if ok:
            self._emit("Identity reset", f"{tgt_col} -> {int(mx) + 1}")
        return ok

    # ────────────────────────────────────────────────────────────
    # DDL builders
    # ────────────────────────────────────────────────────────────
    def _register_gtt(self, schema: str, table: str, delete_rows: bool) -> None:
        """An Oracle global temporary table: the UNLOGGED table just created
        becomes the template each session copies (catalog DDL-04)."""
        from schema.gtt import register_sql
        try:
            have = self.tgt.fetchall(
                "SELECT to_regprocedure('oracle_compat.ora_gtt_register(regclass,boolean)')")[0][0]
        except Exception:
            have = None
        if not have:
            try:
                from schema.compat_pack import install
                install(self.tgt._conn.cursor())
            except Exception as exc:
                logger.warning(f"compatibility pack not installed for global temporary table {table}: {exc}")
        if self._exec_safe(register_sql(schema, table, delete_rows), f"global temporary table {table}"):
            self._emit("Temporary", f"{schema}.{table} is a global temporary table: each session gets "
                       f"its own copy (ON COMMIT {'DELETE' if delete_rows else 'PRESERVE'} ROWS)")

    _UDT_LOCK = __import__("threading").Lock()
    _UDT_DONE: set = set()

    def _ensure_udts(self, source_schema: str, target_schema: str) -> None:
        """Create the source schema's object and collection types on the
        target (composite types, array domains — schema/type_converter.py)
        before a table with such a column. Once per target schema; the
        code phase later adds their methods. Idempotent DDL, serialised
        across the parallel table workers."""
        key = (id(self.tgt), target_schema.lower())
        with self._UDT_LOCK:
            if key in self._UDT_DONE:
                return
            from schema.type_converter import convert_oracle_types
            srcs: dict = {}
            for name, text in self.src.fetchall(
                    "SELECT name, text FROM all_source WHERE owner = UPPER(:s) AND type = 'TYPE' "
                    "ORDER BY name, line", {"s": source_schema}):
                srcs.setdefault(name, {"TYPE": ""})["TYPE"] += text or ""
            sp = f"PERFORM set_config('search_path', '\"{target_schema}\", public', true);"
            for tname, stmts, note in convert_oracle_types(srcs, target_schema):
                for st in stmts:
                    st = st.replace("DO $type$ BEGIN", f"DO $type$ BEGIN\n  {sp}", 1)
                    self._exec_safe(st, f"type {tname}")
            self._UDT_DONE.add(key)

    def _udt_column_type(self, col, tgt_schema: str) -> str:
        """PostgreSQL type of an object / collection / REF column."""
        udt = col.udt
        if udt.upper().startswith("REF "):
            # PostgreSQL has no object references: a REF column holds a copy
            # of the referenced object (the converted code's REF(x) is the row).
            logger.info(f"[META] {col.name}: REF {udt[4:].lower()} holds a copy of the object")
            udt = udt[4:]
        return f'"{tgt_schema}".{udt.lower()}'

    def _build_create_table(self, full_meta, tgt_schema, tgt_table, type_mapper) -> str:
        from core.type_mapper import ColumnType
        ddl_cols = []

        for col in full_meta.columns:
            if getattr(col, "udt", ""):
                null_str = "" if col.nullable else " NOT NULL"
                ddl_cols.append(f'  "{self._tgt_name(col.name)}" {self._udt_column_type(col, tgt_schema)}{null_str}')
                continue
            # Array columns (e.g. integer[], text[]): map the BASE element type
            # and re-append "[]" — otherwise the type mapper strips the array
            # dimension and the target column can't hold the array.
            _raw_dtype = (col.data_type or "").strip()
            _is_array = _raw_dtype.endswith("[]")
            _base_dtype = _raw_dtype[:-2].strip() if _is_array else _raw_dtype

            src_type = ColumnType(
                name=_base_dtype,
                precision=col.precision,
                scale=col.scale,
                nullable=col.nullable,
                length=col.length,
            )
            tgt_type = type_mapper.map_with_context(src_type, table_name=full_meta.name, column_name=col.name)

            # Build type string with proper precision/scale/length
            tgt_ddl_type = tgt_type.name

            # Types that never take parameters
            _no_param_types = {
                "SMALLINT", "INTEGER", "BIGINT", "TEXT", "BYTEA", "BOOLEAN",
                "REAL", "DOUBLE PRECISION", "DATE", "JSONB", "UUID",
                "TIMESTAMPTZ", "INTERVAL", "SERIAL", "BIGSERIAL",
            }
            if tgt_ddl_type.upper() in _no_param_types:
                pass  # Use bare type name
            elif tgt_type.precision is not None and tgt_type.scale is not None and tgt_type.scale > 0:
                # NUMERIC(p,s) — decimal with scale
                tgt_ddl_type = f"{tgt_type.name}({tgt_type.precision},{tgt_type.scale})"
            elif tgt_type.precision is not None and tgt_type.name.upper() == "NUMERIC":
                # NUMERIC(p) — precision-only
                tgt_ddl_type = f"NUMERIC({tgt_type.precision})"
            elif tgt_type.length and tgt_type.name.upper() in ("VARCHAR", "VARCHAR2", "CHAR", "NCHAR", "NVARCHAR"):
                tgt_ddl_type = f"{tgt_type.name}({tgt_type.length})"
            elif tgt_type.name.upper() == "TIMESTAMP" and col.precision is not None:
                # Preserve fractional seconds: TIMESTAMP(6)
                tgt_ddl_type = f"TIMESTAMP({col.precision})"

            # Re-append the array dimension stripped off before mapping.
            if _is_array:
                tgt_ddl_type = f"{tgt_ddl_type}[]"

            null_str = "" if col.nullable else " NOT NULL"

            # Identity / auto-increment column. Emit GENERATED ... AS IDENTITY
            # so the target keeps its backing sequence; identity implies NOT NULL
            # and cannot also carry a DEFAULT.
            #
            # PostgreSQL permits identity only on smallint, integer and
            # bigint. Oracle's NUMBER with no precision maps to unconstrained
            # NUMERIC, and emitting identity on that fails the CREATE outright
            # with "identity column type must be smallint, integer, or
            # bigint" — taking the whole table with it. So the clause is
            # emitted only where the target type accepts it, and a column that
            # misses out is named in the log rather than passed over in
            # silence: it keeps its values (they arrive from the source) but
            # will not generate new ones.
            identity_str = ""
            _ident = getattr(col, "identity", "") or ""
            if _ident in ("a", "d"):
                _base = tgt_ddl_type.split("(")[0].strip().upper()
                if not _is_array and _base in ("SMALLINT", "INTEGER", "INT", "BIGINT"):
                    _kind = "ALWAYS" if _ident == "a" else "BY DEFAULT"
                    identity_str = f" GENERATED {_kind} AS IDENTITY"
                    null_str = ""
                else:
                    logger.warning(
                        f"[META] {tgt_schema}.{tgt_table}.{col.name} is an "
                        f"identity column in the source, but {tgt_ddl_type} cannot "
                        f"carry IDENTITY in PostgreSQL (only smallint/integer/"
                        f"bigint can). Migrated as a plain column: existing ids "
                        f"are preserved, new inserts must supply one. Map the "
                        f"column to bigint to keep it auto-generating."
                    )

            # Default value (translate from source dialect to target)
            # Look up default by original name first, then normalised name
            default_str = ""
            if not identity_str:
                default_expr = (full_meta.column_defaults.get(col.name)
                                or full_meta.column_defaults.get(col.name.upper())
                                or full_meta.column_defaults.get(col.name.lower(), ""))
                if default_expr:
                    translated_default = self._translate_default(default_expr, tgt_schema, tgt_table)
                    # SYS_GUID() is RAW(16): on a bytea column a uuid default
                    # is a type error that failed the whole CREATE TABLE.
                    if translated_default == "gen_random_uuid()" and tgt_ddl_type.upper().startswith("BYTEA"):
                        translated_default = "decode(replace(gen_random_uuid()::text, '-', ''), 'hex')"
                    if translated_default:
                        default_str = f" DEFAULT {translated_default}"

            tgt_col_name = self._tgt_name(col.name)
            ddl_cols.append(
                f'  "{tgt_col_name}" {tgt_ddl_type}{identity_str}{default_str}{null_str}'
            )

        part_clause = ""
        spec = self._partition_spec(full_meta)
        if spec is not None:
            from schema.partitioning import pg_statements
            part_clause, self._partition_children, _ = pg_statements(
                spec, tgt_schema, tgt_table, lambda c: f'"{self._tgt_name(c)}"')
        return (
            f'CREATE {"UNLOGGED " if getattr(full_meta, "temporary", None) is not None else ""}'
            f'TABLE IF NOT EXISTS "{tgt_schema}"."{tgt_table}" (\n'
            + ",\n".join(ddl_cols)
            + f"\n){part_clause};"
        )

    def _require_postgis(self, table: str, ddl: str) -> None:
        """SDO_GEOMETRY maps to PostGIS geometry. Enable the extension when the
        server has it; otherwise fail this table with the actual remedy
        instead of 'type "geometry" does not exist'."""
        if getattr(self, "_postgis", None) is None:
            try:
                self.tgt.fetchall("CREATE EXTENSION IF NOT EXISTS postgis")
                self._postgis = True
            except Exception as exc:
                try:
                    self.tgt._conn.rollback()
                except Exception:
                    pass
                self._postgis = False
                self._postgis_error = str(exc).strip().splitlines()[0]
        if not self._postgis:
            cols = re.findall(r'"([^"]+)" geometry\(', ddl)
            raise RuntimeError(
                f"{', '.join(cols)}: spatial (SDO_GEOMETRY) column(s) need PostGIS, and it is not available "
                f"in the target database ({self._postgis_error}). Install PostGIS on the PostgreSQL server, "
                f"run CREATE EXTENSION postgis, and migrate {table} again")

    def _partition_spec(self, full_meta):
        """The partitioning to recreate on the target, or None (not partitioned,
        not PostgreSQL, or left unpartitioned for a reason that is reported)."""
        spec = getattr(full_meta, "partitioning", None)
        if spec is None or self.tgt_db != "postgres" or spec.skip_reason or not spec.partitions:
            return None
        return spec

    def _build_create_sequence(self, seq, name: str, schema: str) -> str:
        cycle = "CYCLE" if seq.cycle else "NO CYCLE"
        return (
            f'CREATE SEQUENCE IF NOT EXISTS "{schema}"."{name}" '
            f'START {seq.start_value} INCREMENT {seq.increment_by} '
            f'MINVALUE {seq.min_value} MAXVALUE {seq.max_value} {cycle}'
        )

    def _build_trigger_ddl(self, trig, schema: str, table: str) -> list:
        """Returns list of SQL statements: [CREATE FUNCTION ..., CREATE TRIGGER ...]"""
        sqls = []
        fn_name = self._ident(f'trg_{table}_{trig.name}')
        tname = self._ident(trig.name)

        body = trig.body
        if self.src_db == "oracle" and self.tgt_db == "postgres":
            # The schema-wide converter's body rules (schema.trigger_converter).
            # This path had its own copy whose `\b:NEW\.` never matched — a
            # colon after a space has no word boundary — so every trigger kept
            # :NEW and failed with `syntax error at or near ":"`; its bodies
            # also ended without RETURN, which fails every row at run time.
            from schema.trigger_converter import _split_block, translate_trigger_body
            decls, stmts = _split_block(body)
            decls = translate_trigger_body(decls).strip()
            stmts = translate_trigger_body(stmts).strip()
            decl_section = f"DECLARE\n{decls}\n" if decls else ""
            body_stripped = (f"#variable_conflict use_column\n{decl_section}"
                             f"BEGIN\n{stmts}\n  RETURN COALESCE(NEW, OLD);\nEND;")
        else:
            body_stripped = self._translate_trigger_body(body).strip()
            # body from pg_proc.prosrc already contains full BEGIN...END block
            if not body_stripped.upper().startswith(("BEGIN", "DECLARE")):
                body_stripped = f"BEGIN\n  {body_stripped}\n  RETURN NEW;\nEND;"
        fn_sql = (
            f'CREATE OR REPLACE FUNCTION "{schema}"."{fn_name}"() '
            f'RETURNS TRIGGER LANGUAGE plpgsql AS $trigger_body$\n'
            f'{body_stripped}\n$trigger_body$'
        )
        sqls.append(fn_sql)

        # Create the trigger.
        # NOTE: "CREATE OR REPLACE TRIGGER" is PostgreSQL 14+ only — on older
        # servers it fails with `syntax error at or near "TRIGGER"`. Emit a
        # version-portable "DROP TRIGGER IF EXISTS ... ON ..." followed by a plain
        # "CREATE TRIGGER", which is valid on every supported PostgreSQL version.
        events = " OR ".join(trig.events)
        when_clause = f" WHEN ({trig.when_clause})" if trig.when_clause else ""
        sqls.append(f'DROP TRIGGER IF EXISTS "{tname}" ON "{schema}"."{table}"')
        trig_sql = (
            f'CREATE TRIGGER "{tname}" '
            f'{trig.timing} {events} ON "{schema}"."{table}" '
            f'FOR EACH ROW{when_clause} '
            f'EXECUTE FUNCTION "{schema}"."{fn_name}"()'
        )
        sqls.append(trig_sql)
        if not getattr(trig, "enabled", True):
            # Disabled in the source → created, then left disabled.
            sqls.append(f'ALTER TABLE "{schema}"."{table}" DISABLE TRIGGER "{tname}"')
        return sqls

    # ────────────────────────────────────────────────────────────
    # Identifier normalisation
    # ────────────────────────────────────────────────────────────
    def _ident(self, name: str) -> str:
        """Fit a generated name to the target's identifier limit. PostgreSQL:
        63 bytes, long names keep a prefix + hash so they stay distinct (see
        schema.identifiers). Other targets keep the previous 63-char cut."""
        if self.tgt_db == "postgres":
            from schema.identifiers import pg_ident
            return pg_ident(name)
        return name[:63]

    def _tgt_name(self, name: str) -> str:
        """
        Normalise an identifier for the target database.
        PostgreSQL folds unquoted names to lowercase, so Oracle's UPPERCASE
        column / table / constraint names must be lowercased for PG targets.
        Other targets keep the original case.
        """
        if self.tgt_db == "postgres":
            return name.lower()
        return name

    # ────────────────────────────────────────────────────────────
    # Translation helpers
    # ────────────────────────────────────────────────────────────
    def _translate_default(self, expr: str, schema: str = "", table: str = "") -> str:
        """Translate source default expression to target dialect."""
        e = expr.strip()
        # Oracle 12c+ DEFAULT seq.NEXTVAL ("OWNER"."SEQ"."NEXTVAL" in the
        # dictionary): nextval on the migrated sequence. It used to be dropped
        # (left to sequences "owned" by the column, which these are not), so
        # every insert that relied on it failed with a NOT NULL violation (71
        # BANKCORE columns). Bound by name at insert time (::text::regclass):
        # the sequences are created after the tables.
        m = re.fullmatch(r'(?is)(?:"?[\w$#]+"?\s*\.\s*)?"?([\w$#]+)"?\s*\.\s*"?NEXTVAL"?', e)
        if m and self.tgt_db == "postgres" and schema:
            seq = self._translate_sequence_name(m.group(1), table)
            return f"nextval('\"{schema}\".\"{seq}\"'::text::regclass)"
        # Oracle -> PostgreSQL common defaults
        translations = {
            "SYSDATE":           SYSDATE_SQL,     # whole seconds (schema/ora_date.py)
            "SYSTIMESTAMP":      "CURRENT_TIMESTAMP",
            "SYS_GUID()":        "gen_random_uuid()",
            "1":                 "1",
            "0":                 "0",
            "NULL":              "NULL",
            "CURRENT_TIMESTAMP": "CURRENT_TIMESTAMP",
            "NOW()":             "NOW()",
        }
        upper = e.upper()
        for src, tgt in translations.items():
            if upper == src.upper():
                return tgt
        # Skip nextval sequences — handled separately
        if "nextval" in e.lower():
            return ""
        # Translate common functions, skip complex expressions we can't safely translate
        if re.search(r'[A-Za-z_]\w*\s*\(', e):
            e = sysdate(e)
            e = re.sub(r'\bSYSTIMESTAMP\b', 'CURRENT_TIMESTAMP', e, flags=re.IGNORECASE)
        return e

    def _partial_index(self, exprs):
        """(key columns, condition) when every key is ``CASE WHEN <same c>
        THEN <column> END`` — Oracle's way to index (and keep unique) only
        the rows where c holds — else None."""
        conds, cols = set(), []
        for e in exprs:
            m = re.fullmatch(r'(?is)\s*CASE\s+WHEN\s+(.+?)\s+THEN\s+("?[A-Za-z_][\w$#]*"?)\s*(?:ELSE\s+NULL\s+)?END\s*', e)
            if not m:
                return None
            conds.add(re.sub(r"\s+", " ", m.group(1)).upper())
            cols.append(f'"{self._tgt_name(m.group(2).strip(chr(34)))}"')
        if len(conds) != 1:
            return None
        cond = next(iter(conds))
        cond = self._index_expr(cond)
        return cols, cond

    @staticmethod
    def _immutable(expr: str) -> str:
        """Functions PostgreSQL marks STABLE (locale / time zone settings) used
        in a generated column or an index → the compatibility pack's
        IMMUTABLE wrappers (Oracle requires DETERMINISTIC there too)."""
        expr = re.sub(r"(?i)(?<![\w.])to_char\s*\(", "oracle_compat.ora_to_char_i(", expr)
        return re.sub(r"(?i)(?<![\w.])to_number\s*\(", "oracle_compat.ora_to_number_i(", expr)

    #: String functions the compatibility pack gives a CHAR overload (SEM-21).
    _CHAR_FNS = ("SUBSTR", "REPLACE", "RPAD", "LPAD", "LTRIM", "RTRIM", "TRANSLATE",
                 "INITCAP", "REGEXP_REPLACE", "LENGTH")

    def _index_expr(self, expr: str, char_cols=()) -> str:
        """An Oracle function-based index key as a PostgreSQL index expression
        (parenthesised, as CREATE INDEX requires for expressions).

        A string function applied to a CHAR column is bound to the
        compatibility pack's CHAR version, the one converted code calls
        (padding kept, as in Oracle), so those queries can use the index."""
        from schema.null_concat import null_tolerant_concat
        e = expr.strip()
        if char_cols:
            def _bind(m: re.Match) -> str:
                if m.group(2).strip('"').upper() not in char_cols:
                    return m.group(0)
                fn = m.group(1).upper()
                return f"oracle_compat.{'ora_length' if fn == 'LENGTH' else fn.lower()}({m.group(2)}"
            e = re.sub(rf'(?i)(?<![.\w])({"|".join(self._CHAR_FNS)})\s*\(\s*("[^"]+"|\w+)(?=\s*[,)])', _bind, e)
        e = null_tolerant_concat(e, style="coalesce")   # Oracle's || (IMMUTABLE form)
        # JSON_VALUE("COL" FORMAT JSON , '$.a.b' RETURNING ...) -> (col::jsonb #>> '{a,b}')
        e = re.sub(r"""(?is)JSON_VALUE\s*\(\s*("[^"]+"|\w+)(?:\s+FORMAT\s+JSON)?\s*,\s*'\$\.([\w.]+)'(?:[^()]|\([^()]*\))*\)""",
                   lambda m: f"({m.group(1)}::jsonb #>> '{{{m.group(2).replace('.', ',')}}}')", e)
        # A TIMESTAMP WITH TIME ZONE key is indexed by Oracle as
        # SYS_EXTRACT_UTC(col); timestamptz already orders by UTC instant.
        e = re.sub(r'(?i)\bSYS_EXTRACT_UTC\s*\(\s*("[^"]+"|\w+)\s*\)', r"\1", e)
        e = re.sub(r"(?i)\bNVL\s*\(", "COALESCE(", e)
        e = re.sub(r"(?i)\bSUBSTR\s*\(", "substr(", e)
        e = re.sub(r"(?i)\bSYSDATE\b", "CURRENT_DATE", e)
        e = re.sub(r'"([A-Za-z0-9_$#]+)"', lambda m: f'"{self._tgt_name(m.group(1))}"', e)
        if re.fullmatch(r'"[^"]+"', e):
            return e                      # a DESC key Oracle stores as an expression
        return f"({self._immutable(e)})"

    def _translate_condition(self, condition: str) -> str:
        """Translate CHECK condition from source to target dialect."""
        c = condition
        c = re.sub(r'\bSYSDATE\b', 'CURRENT_DATE', c, flags=re.IGNORECASE)
        c = re.sub(r'\bNVL\s*\(([^,]+),([^)]+)\)', r'COALESCE(\1,\2)', c, flags=re.IGNORECASE)
        c = re.sub(r'\bDECODE\s*\(', 'CASE WHEN ', c, flags=re.IGNORECASE)  # simplified
        if self.tgt_db == "postgres":
            c = self._is_json_predicate(c)
            from schema.null_concat import null_tolerant_concat
            c = null_tolerant_concat(c, style="coalesce")      # Oracle's NULL-tolerant ||
            # LENGTH counts a CHAR column's padding in Oracle (SEM-21):
            # CHECK (LENGTH(code) = 5) on CHAR(5) holds for 'A1'.
            c = re.sub(r"(?i)(?<![.\w])LENGTH\s*\(", "oracle_compat.ora_length(", c)
        return c

    @staticmethod
    def _is_json_predicate(c: str) -> str:
        """Oracle's IS JSON [FORMAT JSON] [(STRICT|LAX)] [ALLOW SCALARS]
        [(WITH|WITHOUT UNIQUE KEYS)] → PostgreSQL 16+'s IS JSON [WITH UNIQUE
        KEYS]. PostgreSQL parses JSON strictly (RFC 8259), which is Oracle's
        STRICT; LAX-only syntax (unquoted keys, single quotes) is rejected."""
        def opts(m: re.Match) -> str:
            o = m.group(2).upper()
            uniq = " WITH UNIQUE KEYS" if re.search(r"\bWITH\s+UNIQUE\b", o) else ""
            return m.group(1) + uniq

        return re.sub(r"(?i)(\bIS\s+(?:NOT\s+)?JSON\b)((?:\s*\(?\s*(?:FORMAT\s+JSON|STRICT|LAX|ALLOW\s+SCALARS|"
                      r"(?:WITH|WITHOUT)\s+UNIQUE(?:\s+KEYS)?)\s*\)?)*)", opts, c)

    def _translate_trigger_body(self, body: str) -> str:
        """Light touch Oracle->PG trigger body translation."""
        b = body
        b = re.sub(r':\s*NEW\.', 'NEW.', b, flags=re.IGNORECASE)
        b = re.sub(r':\s*OLD\.', 'OLD.', b, flags=re.IGNORECASE)
        b = sysdate(b)
        b = re.sub(r'\bDBMS_OUTPUT\.PUT_LINE\s*\(([^)]+)\)',
                   r'RAISE NOTICE \'%\', \1', b, flags=re.IGNORECASE)
        return b

    def _translate_sequence_name(self, src_name: str, table: str) -> str:
        """Normalize sequence name for target."""
        name = src_name.lower().replace('"', '')
        if len(name) > 55:
            name = f"seq_{table[:40]}"
        return name

    @staticmethod
    def _quote_str(s: str) -> str:
        return "'" + s.replace("'", "''") + "'"

    # ────────────────────────────────────────────────────────────
    # SQL execution helpers
    # ────────────────────────────────────────────────────────────
    def _exec(self, sql: str) -> None:
        """Execute SQL on target — raises on error."""
        # Set lock timeout to prevent hanging on locked tables
        try:
            if hasattr(self.tgt, '_conn') and self.tgt._conn:
                with self.tgt._conn.cursor() as _c:
                    _c.execute("SET lock_timeout = '30s'")
        except Exception:
            pass
        self.tgt.fetchall(sql)

    def _exec_capture(self, sql: str, label: str = "") -> Optional[str]:
        """Execute SQL; return None on success, else the first line of the
        error (the transaction is rolled back so later objects still run)."""
        if _NEEDS_COMPAT.search(sql) and getattr(self, "tgt_db", None) == "postgres":
            self._ensure_compat()
        try:
            self.tgt.fetchall(sql)
            return None
        except Exception as e:
            logger.warning(f"[META] {label}: {e}")
            try:
                if hasattr(self.tgt, '_conn') and self.tgt._conn:
                    self.tgt._conn.rollback()
            except Exception:
                pass
            return (str(e).strip().splitlines() or [type(e).__name__])[0]

    _COMPAT_LOCK = __import__("threading").Lock()
    _COMPAT_DONE: set = set()

    def _ensure_compat(self) -> None:
        """Generated columns, index keys and CHECKs can call the compatibility
        pack (oracle_compat.ora_to_char_i, ora_str_i, ...). It used to be
        installed only in the code phase, after the tables, so on a fresh
        database such a column failed to create. Installed here once per
        target database, before the first statement that needs it (the code
        phase installs it again with the source's NLS_DATE_FORMAT)."""
        cfg = getattr(self.tgt, "config", None)
        key = (getattr(cfg, "host", None), getattr(cfg, "port", None), getattr(cfg, "database", None))
        with self._COMPAT_LOCK:
            if key in self._COMPAT_DONE:
                return
            try:
                have = self.tgt.fetchall("SELECT to_regprocedure('oracle_compat.ora_str_i(numeric)')")[0][0]
                if not have:
                    from schema.compat_pack import install
                    failed = install(self.tgt._conn.cursor())
                    self.tgt._conn.commit()
                    if failed:
                        logger.warning(f"[META] compatibility pack: {len(failed)} statement(s) skipped: {failed[0]}")
                self._COMPAT_DONE.add(key)
            except Exception as exc:
                logger.warning(f"[META] compatibility pack not installed: {exc}")
                try:
                    self.tgt._conn.rollback()
                except Exception:
                    pass

    def _exec_safe(self, sql: str, label: str = "", autocommit: bool = False) -> bool:
        """Execute SQL, log warning on error, return True on success."""
        if _NEEDS_COMPAT.search(sql) and getattr(self, "tgt_db", None) == "postgres":
            self._ensure_compat()
        try:
            if autocommit and hasattr(self.tgt, '_conn') and hasattr(self.tgt._conn, 'autocommit'):
                old = self.tgt._conn.autocommit
                self.tgt._conn.autocommit = True
                self.tgt.fetchall(sql)
                self.tgt._conn.autocommit = old
            else:
                self.tgt.fetchall(sql)
            return True
        except Exception as e:
            logger.warning(f"[META] {label}: {e}")
            # Try to recover transaction
            try:
                if hasattr(self.tgt, '_conn') and self.tgt._conn:
                    self.tgt._conn.rollback()
            except Exception:
                pass
            return False
