"""
Oracle table partitioning -> PostgreSQL declarative partitioning.

Oracle                         PostgreSQL
RANGE / LIST / HASH            PARTITION BY RANGE / LIST / HASH, one child per partition
composite (R-H, L-R, ...)      two-level: each child is itself PARTITION BY the sub-method
INTERVAL (range)               the existing partitions plus a DEFAULT partition: PostgreSQL
                               does not create partitions on insert, so new periods must be
                               added ahead of time (reported)
AUTOMATIC (list)               the existing partitions plus a DEFAULT partition (reported)
LIST ... VALUES (DEFAULT)      DEFAULT partition
REFERENCE / SYSTEM             no PostgreSQL equivalent: table created unpartitioned (reported)

PostgreSQL also requires every primary key and unique constraint on a partitioned
table to contain the partition key. Oracle does not (global indexes). When the
key lacks it:
  * if another table's foreign key references this table, the table is created
    UNPARTITIONED, because a widened key would break those foreign keys and
    referential integrity outranks partitioning (reported);
  * otherwise the key is widened with the partition-key columns (reported: the
    uniqueness is then per partition key, which Oracle's global index did not
    allow).
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple


@dataclass
class OraclePartition:
    name: str
    high_value: str
    position: int
    subpartitions: List["OraclePartition"] = field(default_factory=list)


@dataclass
class PartitionSpec:
    method: str                      # RANGE / LIST / HASH / REFERENCE / SYSTEM
    keys: List[str]
    partitions: List[OraclePartition]
    sub_method: str = ""             # "" / RANGE / LIST / HASH
    sub_keys: List[str] = field(default_factory=list)
    interval: str = ""
    autolist: bool = False
    referenced: bool = False         # another table's FK points at this table's PK/UK
    skip_reason: str = ""            # set when the table must stay unpartitioned
    widen: List[List[str]] = field(default_factory=list)   # PK/UK column lists that get the partition key added


def read_partitioning(conn, schema: str, table: str) -> Optional[PartitionSpec]:
    """Partitioning of an Oracle table, or None when it is not partitioned."""
    row = conn.fetchone(
        "SELECT partitioning_type, subpartitioning_type, interval, autolist FROM all_part_tables "
        "WHERE owner = :s AND table_name = :t", {"s": schema, "t": table})
    if not row:
        return None
    method, sub, interval, autolist = row[0], (row[1] or "NONE"), row[2] or "", (row[3] or "NO") == "YES"
    keys = [r[0] for r in conn.fetchall(
        "SELECT column_name FROM all_part_key_columns WHERE owner = :s AND name = :t AND object_type = 'TABLE' "
        "ORDER BY column_position", {"s": schema, "t": table})]
    sub_keys = [r[0] for r in conn.fetchall(
        "SELECT column_name FROM all_subpart_key_columns WHERE owner = :s AND name = :t AND object_type = 'TABLE' "
        "ORDER BY column_position", {"s": schema, "t": table})] if sub != "NONE" else []
    parts = {r[0]: OraclePartition(r[0], str(r[1] or ""), int(r[2])) for r in conn.fetchall(
        "SELECT partition_name, high_value, partition_position FROM all_tab_partitions "
        "WHERE table_owner = :s AND table_name = :t ORDER BY partition_position", {"s": schema, "t": table})}
    if sub != "NONE":
        for pname, sname, hv, pos in conn.fetchall(
                "SELECT partition_name, subpartition_name, high_value, subpartition_position FROM all_tab_subpartitions "
                "WHERE table_owner = :s AND table_name = :t ORDER BY partition_name, subpartition_position",
                {"s": schema, "t": table}):
            if pname in parts:
                parts[pname].subpartitions.append(OraclePartition(sname, str(hv or ""), int(pos)))
    referenced = bool(conn.fetchone(
        "SELECT COUNT(*) FROM all_constraints c WHERE c.constraint_type = 'R' "
        "AND (c.r_owner, c.r_constraint_name) IN (SELECT owner, constraint_name FROM all_constraints "
        "WHERE owner = :s AND table_name = :t AND constraint_type IN ('P', 'U')) "
        "AND NOT (c.owner = :s AND c.table_name = :t)", {"s": schema, "t": table})[0])
    spec = PartitionSpec(method, keys, sorted(parts.values(), key=lambda p: p.position),
                         "" if sub == "NONE" else sub, sub_keys, interval, autolist, referenced)
    if method in ("REFERENCE", "SYSTEM"):
        spec.skip_reason = (f"{method} partitioning has no PostgreSQL equivalent — table created unpartitioned")
    return spec


def check_keys(spec: PartitionSpec, primary_key: List[str], unique_keys: List[List[str]]) -> List[str]:
    """Decide what to do when a PK/UK lacks the partition key. Returns the
    unique-key column lists that must be widened (empty when none, or when the
    table is left unpartitioned — then spec.skip_reason is set)."""
    if spec.skip_reason:
        return []
    need = {k.upper() for k in spec.keys + spec.sub_keys}
    lacking = [cols for cols in ([primary_key] if primary_key else []) + list(unique_keys)
               if not need <= {c.upper() for c in cols}]
    if lacking and spec.referenced:
        spec.skip_reason = (
            f"its primary/unique key ({', '.join(lacking[0])}) does not contain the partition key "
            f"({', '.join(spec.keys + spec.sub_keys)}), and PostgreSQL requires that on a partitioned table; "
            f"other tables' foreign keys reference this key, so the table is created UNPARTITIONED to keep "
            f"referential integrity")
        return []
    return lacking


_TS = re.compile(r"""(?:TO_DATE|TO_TIMESTAMP)\(\s*'\s*([^']+?)\s*'.*?\)|TIMESTAMP\s*'\s*([^']+?)\s*'|DATE\s*'\s*([^']+?)\s*'""",
                 re.I | re.S)


def _split_values(text: str) -> List[str]:
    out, depth, cur, quote = [], 0, "", False
    for ch in text:
        if ch == "'" :
            quote = not quote
        if not quote:
            depth += ch == "("
            depth -= ch == ")"
            if ch == "," and depth == 0:
                out.append(cur.strip())
                cur = ""
                continue
        cur += ch
    if cur.strip():
        out.append(cur.strip())
    return out


def pg_literal(value: str) -> str:
    """One Oracle partition bound value as a PostgreSQL bound value."""
    v = value.strip()
    if v.upper() in ("MAXVALUE", "DEFAULT"):
        return v.upper()
    m = _TS.fullmatch(v) or _TS.match(v)
    if m:
        return "'" + next(g for g in m.groups() if g) + "'"
    return v


def _child(name: str, table: str) -> str:
    return f"{table}_{name}".lower()[:63]


def pg_statements(spec: PartitionSpec, schema: str, table: str, col: Callable[[str], str]) -> Tuple[str, List[str], List[str]]:
    """(PARTITION BY clause, child CREATE statements, notes). col maps an Oracle
    column name to its quoted target name."""
    notes: List[str] = []
    keys = ", ".join(col(k) for k in spec.keys)
    clause = f" PARTITION BY {spec.method} ({keys})"
    parent = f'"{schema}"."{table}"'
    stmts: List[str] = []

    def bounds(method: str, parts: List[OraclePartition], nkeys: int) -> List[Tuple[OraclePartition, str]]:
        out, lower = [], ", ".join(["MINVALUE"] * nkeys)
        for i, p in enumerate(parts):
            vals = [pg_literal(x) for x in _split_values(p.high_value)]
            if method == "RANGE":
                upper = ", ".join(vals)
                out.append((p, f"FOR VALUES FROM ({lower}) TO ({upper})"))
                lower = upper
            elif method == "LIST":
                out.append((p, "DEFAULT" if vals == ["DEFAULT"] else f"FOR VALUES IN ({', '.join(vals)})"))
            else:
                out.append((p, f"FOR VALUES WITH (MODULUS {len(parts)}, REMAINDER {i})"))
        return out

    for p, bound in bounds(spec.method, spec.partitions, len(spec.keys)):
        child = _child(p.name, table)
        sub = ""
        if spec.sub_method and p.subpartitions:
            sub = f" PARTITION BY {spec.sub_method} ({', '.join(col(k) for k in spec.sub_keys)})"
        stmts.append(f'CREATE TABLE IF NOT EXISTS "{schema}"."{child}" PARTITION OF {parent} {bound}{sub}')
        if sub:
            for sp, sbound in bounds(spec.sub_method, p.subpartitions, len(spec.sub_keys)):
                stmts.append(f'CREATE TABLE IF NOT EXISTS "{schema}"."{_child(sp.name, table)}" '
                             f'PARTITION OF "{schema}"."{child}" {sbound}')

    has_default = any(b == "DEFAULT" for _, b in bounds(spec.method, spec.partitions, len(spec.keys))) \
        if spec.method == "LIST" else False
    if spec.interval or spec.autolist:
        if not has_default:
            stmts.append(f'CREATE TABLE IF NOT EXISTS "{schema}"."{_child("default", table)}" PARTITION OF {parent} DEFAULT')
        kind = f"INTERVAL {spec.interval}" if spec.interval else "AUTOMATIC list"
        notes.append(f"{kind} partitioning: PostgreSQL does not add partitions on insert — the "
                     f"{len(spec.partitions)} existing partition(s) were created plus a DEFAULT partition that "
                     f"catches new keys; create future partitions ahead of time (e.g. pg_partman)")
    notes.append(f"partitioned BY {spec.method}{' / ' + spec.sub_method if spec.sub_method else ''} "
                 f"({', '.join(spec.keys + spec.sub_keys)}): {len(stmts)} partition table(s)")
    return clause, stmts, notes
