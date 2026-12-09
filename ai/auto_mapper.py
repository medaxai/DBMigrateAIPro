"""
AutoMapper — Intelligent schema mapping engine.
Automatically maps source tables/columns to target tables/columns
using name similarity, type compatibility, and pattern matching.
Zero external APIs — pure Python string algorithms.
"""
from __future__ import annotations

import re
import yaml
from dataclasses import dataclass, field, asdict
from enum import Enum
from typing import List, Dict, Optional, Tuple
from loguru import logger


# ── Mapping strategy enum ────────────────────────────────────────────────────

class MappingStrategy(str, Enum):
    """How a column/table match was determined.

    Inherits from str so callers can do `m.strategy in ("exact", "alias")`
    without needing `.value`.
    """
    EXACT         = "exact"
    NORMALIZED    = "normalized"
    ALIAS         = "alias"
    CAMELCASE     = "camelcase"
    ABBREVIATION  = "abbreviation"
    FUZZY         = "fuzzy"
    POSITIONAL    = "positional"
    DIRECT        = "direct"          # table-level, when names are identical
    TYPE_INFERRED = "type_inferred"
    MANUAL        = "manual"
    UNKNOWN       = ""

    @classmethod
    def _missing_(cls, value):
        return cls.UNKNOWN


# ── Data models ───────────────────────────────────────────────────────────────

@dataclass
class ColumnMapping:
    source_column:   str
    target_column:   str
    confidence:      float        # 0.0 – 1.0
    match_reason:    str          # one of MappingStrategy values
    transform_needed: bool
    transform_type:  str          # 'cast', 'rename', 'split', 'combine', 'format', ''
    transform_sql:   str

    @property
    def strategy(self) -> MappingStrategy:
        """Return match_reason as a MappingStrategy enum value."""
        try:
            return MappingStrategy(self.match_reason)
        except ValueError:
            return MappingStrategy.UNKNOWN

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class TableMapping:
    source_table:       str
    target_table:       str
    confidence:         float
    match_reason:       str
    column_mappings:    List[ColumnMapping]
    unmapped_source_cols: List[str]
    unmapped_target_cols: List[str]
    overall_confidence:  float

    def to_dict(self) -> dict:
        d = asdict(self)
        d["column_mappings"] = [c.to_dict() for c in self.column_mappings]
        return d


@dataclass
class SchemaMapping:
    source_schema:         str
    target_schema:         str
    table_mappings:        List[TableMapping]
    unmapped_source_tables: List[str]
    unmapped_target_tables: List[str]
    overall_confidence:     float

    def to_dict(self) -> dict:
        return {
            "source_schema": self.source_schema,
            "target_schema": self.target_schema,
            "table_mappings": [t.to_dict() for t in self.table_mappings],
            "unmapped_source_tables": self.unmapped_source_tables,
            "unmapped_target_tables": self.unmapped_target_tables,
            "overall_confidence": round(self.overall_confidence, 3),
        }

    def to_yaml(self) -> str:
        """Export mapping as YAML config."""
        out = {"schema_mapping": {
            "source": self.source_schema,
            "target": self.target_schema,
            "tables": []
        }}
        for tm in self.table_mappings:
            tbl = {
                "source": tm.source_table,
                "target": tm.target_table,
                "confidence": round(tm.confidence, 2),
                "columns": [
                    {
                        "source": cm.source_column,
                        "target": cm.target_column,
                        "confidence": round(cm.confidence, 2),
                    }
                    for cm in tm.column_mappings
                ]
            }
            out["schema_mapping"]["tables"].append(tbl)
        return yaml.dump(out, default_flow_style=False, sort_keys=False)


# ── AutoMapper ────────────────────────────────────────────────────────────────

class AutoMapper:
    """
    Maps source schema to target schema automatically.

    Matching strategies (in order of confidence):
    1. EXACT        – exact name match (case-insensitive)                    → 1.00
    2. NORMALIZED   – match after removing underscores / camelCase split     → 0.90
    3. ALIAS        – known column aliases (emp_id ↔ employee_id)            → 0.85
    4. PREFIX/SUFFIX – table prefix removal (tbl_, t_, dim_, fact_)         → 0.80
    5. ABBREVIATION  – std abbreviations (dept=department, mgr=manager)      → 0.75
    6. FUZZY        – Levenshtein distance ≤ 2                               → 0.60
    7. POSITIONAL   – same position + compatible type                        → 0.40
    """

    # ── Vocabulary tables ────────────────────────────────────────────────────

    _COL_ALIASES: Dict[str, List[str]] = {
        "emp_id":      ["employee_id", "empid", "emp_no", "employeeid"],
        "dept_id":     ["department_id", "deptid", "dept_no", "departmentid"],
        "mgr_id":      ["manager_id", "mngr_id", "managerid"],
        "cust_id":     ["customer_id", "client_id", "customerid"],
        "usr_id":      ["user_id", "userid", "user_no"],
        "prod_id":     ["product_id", "item_id", "productid"],
        "ord_id":      ["order_id", "orderid"],
        "inv_id":      ["invoice_id", "invoiceid"],
        "qty":         ["quantity", "amount", "count"],
        "amt":         ["amount", "total", "total_amount"],
        "dt":          ["date", "timestamp", "datetime"],
        "ts":          ["timestamp", "created_at", "updated_at"],
        "desc":        ["description", "details", "remarks", "notes"],
        "addr":        ["address", "street_address"],
        "tel":         ["phone", "telephone", "mobile", "phone_number"],
        "dob":         ["date_of_birth", "birth_date", "birthdate"],
        "fname":       ["first_name", "firstname", "given_name"],
        "lname":       ["last_name", "lastname", "surname", "family_name"],
        "fullname":    ["full_name", "name", "display_name"],
        "acct_id":     ["account_id", "accountid"],
        "cat_id":      ["category_id", "categoryid"],
        "loc_id":      ["location_id", "locationid"],
        "stat":        ["status", "state"],
        "flg":         ["flag", "indicator"],
        "cd":          ["code", "type_code"],
        "nm":          ["name", "title"],
        "no":          ["number", "num"],
    }

    _TABLE_ABBREVS: Dict[str, str] = {
        "emp": "employee",
        "dept": "department",
        "cust": "customer",
        "ord": "order",
        "prod": "product",
        "inv": "invoice",
        "acct": "account",
        "addr": "address",
        "mgr": "manager",
        "cat": "category",
        "loc": "location",
        "usr": "user",
        "grp": "group",
        "org": "organization",
        "trans": "transaction",
        "ref": "reference",
        "cfg": "configuration",
        "prf": "profile",
        "doc": "document",
        "msg": "message",
    }

    _TABLE_PREFIXES = [
        "tbl_", "t_", "tb_", "dim_", "fact_", "stg_", "stage_",
        "tmp_", "temp_", "bkp_", "bak_", "old_", "arc_", "arch_",
        "v_", "vw_", "view_", "lkp_", "lk_", "lookup_", "ref_",
    ]

    # Type compatibility groups for positional matching
    _TYPE_GROUPS = {
        "integer": {"int", "integer", "bigint", "smallint", "tinyint", "number",
                    "number(10)", "number(19)", "number(5)", "int4", "int8", "serial", "bigserial"},
        "decimal": {"numeric", "decimal", "number", "float", "real", "double precision",
                    "binary_float", "binary_double", "money"},
        "text":    {"varchar", "varchar2", "nvarchar", "nvarchar2", "char", "nchar",
                    "text", "clob", "nclob", "string", "character varying"},
        "binary":  {"bytea", "blob", "raw", "binary", "varbinary", "image"},
        "date":    {"date", "datetime", "timestamp", "timestamptz", "datetime2",
                    "timestamp with time zone", "smalldatetime"},
        "bool":    {"boolean", "bool", "bit", "number(1)"},
        "uuid":    {"uuid", "uniqueidentifier", "varchar2(36)"},
        "json":    {"json", "jsonb", "clob", "nclob", "text"},
    }

    def __init__(self):
        # Build reverse alias lookup
        self._alias_lookup: Dict[str, str] = {}
        for canonical, aliases in self._COL_ALIASES.items():
            for alias in aliases:
                self._alias_lookup[alias.lower()] = canonical
            self._alias_lookup[canonical.lower()] = canonical

    # ── Public API ────────────────────────────────────────────────────────────

    def map_schemas(self, source_tables: list, target_tables: list) -> SchemaMapping:
        """
        Map entire source schema to target schema.

        Args:
            source_tables: List of TableMeta from source connector.
            target_tables: List of TableMeta from target connector.

        Returns:
            SchemaMapping with table and column mappings.
        """
        src_names = {self._get_name(t): t for t in source_tables}
        tgt_names = {self._get_name(t): t for t in target_tables}

        table_mappings = []
        matched_src: set = set()
        matched_tgt: set = set()

        # Try to match each source table to a target table
        for src_name, src_meta in src_names.items():
            best_match, confidence, reason = self._find_best_table_match(
                src_name, list(tgt_names.keys())
            )
            if best_match and confidence >= 0.4:
                tgt_meta = tgt_names[best_match]
                tm = self.map_tables(src_meta, tgt_meta)
                tm.confidence = confidence
                tm.match_reason = reason
                table_mappings.append(tm)
                matched_src.add(src_name)
                matched_tgt.add(best_match)

        unmapped_src = [n for n in src_names if n not in matched_src]
        unmapped_tgt = [n for n in tgt_names if n not in matched_tgt]

        overall = (
            sum(tm.overall_confidence for tm in table_mappings) / len(table_mappings)
            if table_mappings else 0.0
        )

        logger.info(
            f"[AutoMapper] Schema mapped: {len(table_mappings)} tables matched, "
            f"{len(unmapped_src)} unmapped source, {len(unmapped_tgt)} unmapped target"
        )

        return SchemaMapping(
            source_schema=getattr(source_tables[0], "schema", "") if source_tables else "",
            target_schema=getattr(target_tables[0], "schema", "") if target_tables else "",
            table_mappings=table_mappings,
            unmapped_source_tables=unmapped_src,
            unmapped_target_tables=unmapped_tgt,
            overall_confidence=round(overall, 3),
        )

    def map_tables(self, source_meta, target_meta) -> TableMapping:
        """
        Map columns of source table to target table.

        Args:
            source_meta: TableMeta from source connector.
            target_meta: TableMeta from target connector.
        """
        src_cols = getattr(source_meta, "columns", [])
        tgt_cols = getattr(target_meta, "columns", [])

        col_mappings = self.map_columns(src_cols, tgt_cols)

        mapped_src = {cm.source_column.upper() for cm in col_mappings}
        mapped_tgt = {cm.target_column.upper() for cm in col_mappings}
        all_src = {c.name.upper() for c in src_cols}
        all_tgt = {c.name.upper() for c in tgt_cols}

        unmapped_src = [c.name for c in src_cols if c.name.upper() not in mapped_src]
        unmapped_tgt = [c.name for c in tgt_cols if c.name.upper() not in mapped_tgt]

        col_conf = (
            sum(cm.confidence for cm in col_mappings) / len(col_mappings)
            if col_mappings else 0.0
        )

        return TableMapping(
            source_table=self._get_name(source_meta),
            target_table=self._get_name(target_meta),
            confidence=1.0,             # Will be overwritten by map_schemas
            match_reason="direct",
            column_mappings=col_mappings,
            unmapped_source_cols=unmapped_src,
            unmapped_target_cols=unmapped_tgt,
            overall_confidence=round(col_conf, 3),
        )

    def map_columns(self, source_cols: list, target_cols: list) -> List[ColumnMapping]:
        """
        Map source columns to target columns.

        Args:
            source_cols: List of ColumnMeta from source.
            target_cols: List of ColumnMeta from target.
        """
        tgt_by_name = {c.name.upper(): c for c in target_cols}
        tgt_available = list(tgt_by_name.keys())

        mappings = []
        matched_tgt: set = set()

        for i, src_col in enumerate(source_cols):
            src_name = src_col.name
            src_type = getattr(src_col, "data_type", "")

            best_tgt, confidence, reason = self._find_best_col_match(
                src_name, src_type, tgt_available, source_cols, target_cols, i
            )

            if best_tgt and confidence >= 0.35 and best_tgt not in matched_tgt:
                tgt_col = tgt_by_name[best_tgt]
                tgt_type = getattr(tgt_col, "data_type", "")

                needs_transform, transform_type, transform_sql = self._suggest_transform(
                    src_col, tgt_col
                )

                mappings.append(ColumnMapping(
                    source_column=src_name,
                    target_column=tgt_col.name,
                    confidence=round(confidence, 3),
                    match_reason=reason,
                    transform_needed=needs_transform,
                    transform_type=transform_type,
                    transform_sql=transform_sql,
                ))
                matched_tgt.add(best_tgt)

        return mappings

    # ── Table matching ────────────────────────────────────────────────────────

    def _find_best_table_match(
        self, src_name: str, tgt_names: List[str]
    ) -> Tuple[Optional[str], float, str]:
        """Find the best matching target table for a source table name."""
        src_norm = self._normalize_name(src_name)

        best_name  = None
        best_conf  = 0.0
        best_reason = ""

        for tgt in tgt_names:
            tgt_norm = self._normalize_name(tgt)

            # 1. Exact match
            if src_name.upper() == tgt.upper():
                return tgt, 1.0, "exact"

            # 2. Normalized match
            if src_norm == tgt_norm:
                conf, reason = 0.90, "normalized"
            # 3. Abbreviation expansion
            elif self._expand_abbrevs(src_norm) == self._expand_abbrevs(tgt_norm):
                conf, reason = 0.75, "abbreviation"
            # 4. Fuzzy (Levenshtein)
            else:
                dist = self._levenshtein(src_norm, tgt_norm)
                max_len = max(len(src_norm), len(tgt_norm), 1)
                similarity = 1.0 - dist / max_len
                if similarity >= 0.7:
                    conf   = similarity * 0.65
                    reason = "fuzzy"
                else:
                    continue

            if conf > best_conf:
                best_conf   = conf
                best_name   = tgt
                best_reason = reason

        return best_name, best_conf, best_reason

    # ── Column matching ───────────────────────────────────────────────────────

    def _find_best_col_match(
        self, src_name: str, src_type: str,
        tgt_names: List[str],
        source_cols: list, target_cols: list,
        position: int
    ) -> Tuple[Optional[str], float, str]:
        """Find the best target column for a source column."""
        src_norm = self._normalize_name(src_name)
        src_canonical = self._alias_lookup.get(src_norm, src_norm)

        best = None
        best_conf  = 0.0
        best_reason = ""

        for tgt in tgt_names:
            tgt_norm = self._normalize_name(tgt)
            tgt_canonical = self._alias_lookup.get(tgt_norm, tgt_norm)

            # 1. Exact match
            if src_name.upper() == tgt.upper():
                return tgt, 1.0, "exact"

            # 2. Normalized match
            if src_norm == tgt_norm:
                conf, reason = 0.90, "normalized"

            # 3. Alias match
            elif src_canonical == tgt_canonical and src_canonical != src_norm:
                conf, reason = 0.85, "alias"

            # 4. CamelCase / underscore split equivalence
            elif self._camel_to_snake(src_name) == self._camel_to_snake(tgt):
                conf, reason = 0.88, "camelcase"

            # 5. Abbreviation expansion
            elif self._expand_abbrevs(src_norm) == self._expand_abbrevs(tgt_norm):
                conf, reason = 0.75, "abbreviation"

            # 6. Fuzzy
            else:
                dist = self._levenshtein(src_norm, tgt_norm)
                max_len = max(len(src_norm), len(tgt_norm), 1)
                sim = 1.0 - dist / max_len
                if sim >= 0.75:
                    conf, reason = sim * 0.60, "fuzzy"
                else:
                    continue

            if conf > best_conf:
                best_conf   = conf
                best        = tgt
                best_reason = reason

        # 7. Positional match (same index, compatible types)
        if best_conf < 0.35 and position < len(target_cols):
            tgt_col = target_cols[position]
            if self._types_compatible(src_type, getattr(tgt_col, "data_type", "")):
                return tgt_col.name.upper(), 0.40, "positional"

        return best, best_conf, best_reason

    # ── Transform suggestion ───────────────────────────────────────────────────

    def _suggest_transform(self, src_col, tgt_col) -> Tuple[bool, str, str]:
        """Suggest a SQL transform if source and target differ."""
        src_name = src_col.name
        tgt_name = tgt_col.name
        src_type = getattr(src_col, "data_type", "").upper()
        tgt_type = getattr(tgt_col, "data_type", "").upper()

        transforms = []

        # Rename needed?
        if src_name.upper() != tgt_name.upper():
            transforms.append(("rename", f"-- rename: {src_name} → {tgt_name}"))

        # Type cast needed?
        if src_type and tgt_type and src_type != tgt_type:
            if not self._types_compatible(src_type, tgt_type):
                sql = f"CAST({src_name} AS {tgt_type})"
                transforms.append(("cast", sql))

        if not transforms:
            return False, "", ""

        transform_type = transforms[0][0]
        transform_sql  = " -- ".join(t[1] for t in transforms)
        return True, transform_type, transform_sql

    # ── String utilities ───────────────────────────────────────────────────────

    def _normalize_name(self, name: str) -> str:
        """
        Normalize a DB object name for comparison:
        - lowercase
        - remove common prefixes (tbl_, dim_, etc.)
        - replace spaces/hyphens with underscores
        - strip trailing _s (basic plural removal)
        """
        n = name.lower().strip()
        # Remove table prefixes
        for pfx in self._TABLE_PREFIXES:
            if n.startswith(pfx):
                n = n[len(pfx):]
                break
        # Normalize separators
        n = re.sub(r"[-\s]", "_", n)
        # CamelCase → snake_case
        n = self._camel_to_snake(n)
        return n

    def _camel_to_snake(self, name: str) -> str:
        """Convert CamelCase to snake_case."""
        s = re.sub(r"([A-Z]+)([A-Z][a-z])", r"\1_\2", name)
        s = re.sub(r"([a-z\d])([A-Z])", r"\1_\2", s)
        return s.lower()

    def _expand_abbrevs(self, name: str) -> str:
        """Expand known abbreviations in a normalized name."""
        parts = name.split("_")
        expanded = []
        for part in parts:
            expanded.append(self._TABLE_ABBREVS.get(part, part))
        return "_".join(expanded)

    def _types_compatible(self, src_type: str, tgt_type: str) -> bool:
        """Check if two DB types are in the same compatibility group."""
        src_lower = src_type.lower().split("(")[0].strip()
        tgt_lower = tgt_type.lower().split("(")[0].strip()

        if src_lower == tgt_lower:
            return True

        for group in self._TYPE_GROUPS.values():
            if src_lower in group and tgt_lower in group:
                return True

        return False

    def _levenshtein(self, s1: str, s2: str) -> int:
        """Compute Levenshtein edit distance between two strings."""
        if s1 == s2:
            return 0
        if not s1:
            return len(s2)
        if not s2:
            return len(s1)

        # Build matrix
        rows = len(s1) + 1
        cols = len(s2) + 1
        prev = list(range(cols))

        for i in range(1, rows):
            curr = [i] + [0] * (cols - 1)
            for j in range(1, cols):
                cost = 0 if s1[i - 1] == s2[j - 1] else 1
                curr[j] = min(prev[j] + 1, curr[j - 1] + 1, prev[j - 1] + cost)
            prev = curr

        return prev[cols - 1]

    # ── Helper ────────────────────────────────────────────────────────────────

    @staticmethod
    def _get_name(meta) -> str:
        """Get table name from TableMeta, handling both .name and .table_name."""
        return getattr(meta, "table_name", None) or getattr(meta, "name", str(meta))
