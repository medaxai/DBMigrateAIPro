"""Content verification by reading BOTH databases back.

Every row is reduced to a SHA-256 fingerprint of its canonical column values
(core.merkle.canonical_bytes), read independently from the Oracle source and
from the PostgreSQL target. Fingerprints are combined per bucket as a count
plus a sum modulo 2**256 — order-independent, so neither side needs sorting —
and the table digest covers every bucket. Equal digests mean the two tables
hold the same multiset of rows; a different bucket narrows a mismatch down,
and with a primary key the differing rows are named.

This replaces the earlier inline "target" fingerprint, which hashed the rows
held in memory on their way into PostgreSQL — the same rows as the source
side — and therefore could not fail, whatever the target stored.

Each side reads values in a form that compares: Oracle NUMBER as Decimal (a
float loses digits past ~15), TIMESTAMP WITH [LOCAL] TIME ZONE as UTC, LOBs
as their full content. Types with no comparable form on both sides (XMLTYPE,
BFILE, ROWID, UROWID, intervals) are left out of the fingerprint and listed
in the report — never silently.
"""
from __future__ import annotations

import datetime as _dt
import decimal
import hashlib
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Sequence, Tuple

from connectors.oracle import count_out_of_range_dates, guarded_date_select
from core.merkle import canonical_bytes

_MOD = 1 << 256
_SEP = b"\x1f"

#: Oracle types left out of the fingerprint (no value both sides render alike).
EXCLUDED_TYPES = ("XMLTYPE", "BFILE", "ROWID", "UROWID", "INTERVAL", "SDO_GEOMETRY", "ANYDATA")


def row_fingerprint(values: Sequence) -> bytes:
    return hashlib.sha256(_SEP.join(canonical_bytes(v) for v in values)).digest()


def _norm_value(v):
    """Make Oracle- and PostgreSQL-side values canonicalise identically."""
    if isinstance(v, memoryview):
        return bytes(v)
    if isinstance(v, float) and v.is_integer() and abs(v) < 1e15:
        return int(v)
    if isinstance(v, decimal.Decimal) and v == v.to_integral_value():
        return int(v)
    return v


@dataclass
class _Acc:
    """Per-bucket count and sum of fingerprints for one side."""
    buckets: int
    counts: List[int] = field(default_factory=list)
    sums: List[int] = field(default_factory=list)

    def __post_init__(self):
        self.counts = [0] * self.buckets
        self.sums = [0] * self.buckets

    def add(self, bucket: int, fp: bytes) -> None:
        self.counts[bucket] += 1
        self.sums[bucket] = (self.sums[bucket] + int.from_bytes(fp, "big")) % _MOD

    @property
    def rows(self) -> int:
        return sum(self.counts)

    def digest(self) -> str:
        h = hashlib.sha256()
        for c, s in zip(self.counts, self.sums):
            h.update(c.to_bytes(8, "big"))
            h.update(s.to_bytes(32, "big"))
        return h.hexdigest()


@dataclass
class VerifyResult:
    table: str
    rows_source: int
    rows_target: int
    digest_source: str
    digest_target: str
    columns_compared: List[str]
    columns_excluded: List[Tuple[str, str]]     # (column, type)
    mismatched_buckets: List[int]
    differing_keys: List[dict]                   # {"key": {...}, "side": "source only|target only|differs"}
    elapsed_sec: float
    key_columns: List[str]
    #: {column: n} source DATE/TIMESTAMP values outside 0001–9999 (corrupt or
    #: BC), which the load reads as NULL. Both sides compare as NULL, so a MATCH
    #: alone would hide them — summary() names them.
    out_of_range_dates: Dict[str, int] = field(default_factory=dict)

    @property
    def match(self) -> bool:
        return self.digest_source == self.digest_target and self.rows_source == self.rows_target

    def summary(self) -> str:
        state = "MATCH" if self.match else "MISMATCH"
        s = (f"{self.table}: {state} — {self.rows_source:,} source rows, {self.rows_target:,} target "
             f"rows, {len(self.columns_compared)} columns fingerprinted")
        if self.columns_excluded:
            s += f", {len(self.columns_excluded)} not comparable: " + ", ".join(
                f"{c} ({t})" for c, t in self.columns_excluded)
        if self.out_of_range_dates:
            s += (f"; {sum(self.out_of_range_dates.values()):,} date value(s) outside "
                  f"0001-9999 (corrupt or BC) loaded as NULL: " + ", ".join(
                      f"{c} ({n:,})" for c, n in self.out_of_range_dates.items()))
        if not self.match:
            s += f"; {len(self.mismatched_buckets)} bucket(s) differ"
            if self.differing_keys:
                s += f"; first differing rows: {self.differing_keys[:5]}"
        return s

    def to_dict(self) -> dict:
        return {"table": self.table, "match": self.match, "rows_source": self.rows_source,
                "rows_target": self.rows_target, "digest_source": self.digest_source,
                "digest_target": self.digest_target, "key_columns": self.key_columns,
                "columns_compared": self.columns_compared,
                "columns_excluded": [{"column": c, "type": t} for c, t in self.columns_excluded],
                "mismatched_buckets": self.mismatched_buckets,
                "differing_keys": self.differing_keys,
                "out_of_range_dates": self.out_of_range_dates,
                "elapsed_sec": round(self.elapsed_sec, 2)}


def _bucket_of(key_vals: Sequence, buckets: int) -> int:
    return int.from_bytes(row_fingerprint(key_vals)[:4], "big") % buckets


def _f32(v):
    """A 32-bit float as the same double on both sides: Oracle widens
    BINARY_FLOAT (87.30000305175781), the PostgreSQL driver returns REAL's
    shortest text (87.3) — one stored value, two Python floats."""
    import struct
    return struct.unpack("f", struct.pack("f", v))[0] if isinstance(v, float) else v


def _accumulate(rows: Iterable[Sequence], key_idx: List[int], buckets: int,
                keep_buckets: Optional[set] = None, f32_idx: Sequence[int] = ()):
    """Fold rows into an accumulator; when keep_buckets is given, also return
    {key tuple: fingerprint} for rows in those buckets (drill-down)."""
    acc = _Acc(buckets)
    kept: Dict[tuple, bytes] = {}
    for raw in rows:
        vals = [_norm_value(_f32(v) if i in f32_idx else v) for i, v in enumerate(raw)]
        fp = row_fingerprint(vals)
        key = tuple(vals[i] for i in key_idx) if key_idx else None
        b = _bucket_of(key, buckets) if key_idx else int.from_bytes(fp[:4], "big") % buckets
        acc.add(b, fp)
        if keep_buckets is not None and b in keep_buckets and key is not None:
            kept[key] = fp
    return acc, kept


# ── Readers ──────────────────────────────────────────────────────────────────

def _oracle_rows(conn, schema: str, table: str, columns: List[str], types: Dict[str, str],
                 batch: int = 2000):
    """Rows from Oracle with comparable Python values (see module docstring)."""
    import oracledb
    cur = conn.cursor()
    cur.execute("ALTER SESSION SET TIME_ZONE = '+00:00'")
    cur.execute("ALTER SESSION SET NLS_TIMESTAMP_TZ_FORMAT = 'YYYY-MM-DD HH24:MI:SS.FF6 TZH:TZM'")
    cur.execute("ALTER SESSION SET NLS_TIMESTAMP_FORMAT = 'YYYY-MM-DD HH24:MI:SS.FF6'")

    def handler(cursor, md):
        t = md.type_code
        if t is oracledb.DB_TYPE_NUMBER:
            return cursor.var(decimal.Decimal, arraysize=cursor.arraysize)
        if t is oracledb.DB_TYPE_CLOB:
            return cursor.var(oracledb.DB_TYPE_LONG, arraysize=cursor.arraysize)
        if t is oracledb.DB_TYPE_NCLOB:
            return cursor.var(oracledb.DB_TYPE_LONG_NVARCHAR, arraysize=cursor.arraysize)
        if t is oracledb.DB_TYPE_BLOB:
            return cursor.var(oracledb.DB_TYPE_LONG_RAW, arraysize=cursor.arraysize)
        return None

    # Time-zone columns: converted to UTC inside Oracle — the driver loses
    # region zones ('America/New_York') when it formats them itself.
    def sel(c):
        t = types.get(c, "").upper()
        if "TIME ZONE" in t:
            return f"TO_CHAR(SYS_EXTRACT_UTC(\"{c}\"), 'YYYY-MM-DD HH24:MI:SS.FF6')"
        if t == "DATE" or t.startswith("TIMESTAMP"):
            # Read exactly as the loader does (see guarded_date_select).
            return guarded_date_select(c)
        return f'"{c}"'
    tz_idx = [i for i, c in enumerate(columns) if "TIME ZONE" in types.get(c, "").upper()]

    q = conn.cursor()
    q.outputtypehandler = handler
    q.arraysize = batch
    q.prefetchrows = batch + 1
    q.execute(f'SELECT {", ".join(sel(c) for c in columns)} FROM "{schema}"."{table}"')
    while True:
        rows = q.fetchmany(batch)
        if not rows:
            break
        if not tz_idx:
            yield from rows
            continue
        for r in rows:
            r = list(r)
            for i in tz_idx:
                if r[i] is not None:
                    r[i] = _dt.datetime.strptime(r[i], "%Y-%m-%d %H:%M:%S.%f").replace(
                        tzinfo=_dt.timezone.utc)
            yield r


def _pg_rows(conn, schema: str, table: str, columns: List[str], batch: int = 2000):
    """Stream the target table through a server-side cursor (bounded memory),
    inside its own transaction so it works on autocommit connections too."""
    cols = ", ".join(f'"{c}"' for c in columns)
    with conn.transaction():
        with conn.cursor(name=f"dbm_verify_{time.time_ns()}") as cur:
            cur.itersize = batch
            cur.execute(f'SELECT {cols} FROM "{schema}"."{table}"')
            for row in cur:
                yield row


# ── Entry point ──────────────────────────────────────────────────────────────

def verify_table(ora_conn, pg_conn, src_schema: str, src_table: str,
                 tgt_schema: str, tgt_table: str, *, buckets: int = 256,
                 max_differing: int = 20) -> VerifyResult:
    """Read the table from both databases and compare every row's fingerprint.

    ``ora_conn`` / ``pg_conn`` are raw driver connections (python-oracledb,
    psycopg 3). Target column names are the source names lower-cased, as the
    migration creates them."""
    t0 = time.perf_counter()
    cur = ora_conn.cursor()
    # Virtual columns are derived (PostgreSQL recomputes them as generated
    # columns, added after the load): they are not part of the loaded data.
    cur.execute("""SELECT c.column_name, c.data_type FROM all_tab_columns c
                    WHERE c.owner = UPPER(:o) AND c.table_name = UPPER(:t)
                      AND NOT EXISTS (SELECT 1 FROM all_tab_cols v WHERE v.owner = c.owner
                                      AND v.table_name = c.table_name AND v.column_name = c.column_name
                                      AND v.virtual_column = 'YES'
                                      AND v.data_type NOT LIKE '%XMLTYPE')
                    ORDER BY c.column_id""",
                o=src_schema, t=src_table)
    all_cols = [(c, d) for c, d in cur.fetchall()]
    compared = [(c, d) for c, d in all_cols if not any(x in d.upper() for x in EXCLUDED_TYPES)]
    excluded = [(c, d) for c, d in all_cols if (c, d) not in compared]
    cur.execute("""SELECT cc.column_name FROM all_constraints c
                     JOIN all_cons_columns cc ON cc.owner = c.owner AND cc.constraint_name = c.constraint_name
                    WHERE c.owner = UPPER(:o) AND c.table_name = UPPER(:t) AND c.constraint_type = 'P'
                    ORDER BY cc.position""", o=src_schema, t=src_table)
    pk = [r[0] for r in cur.fetchall()]
    src_cols = [c for c, _ in compared]
    key_idx = [src_cols.index(k) for k in pk if k in src_cols] if pk else []
    if len(key_idx) != len(pk):
        key_idx = []
    tgt_cols = [c.lower() for c in src_cols]
    types = dict(compared)
    f32 = {i for i, c in enumerate(src_cols) if types[c].upper() == 'BINARY_FLOAT'}
    date_cols = [c for c in src_cols if types[c].upper() == "DATE"
                 or (types[c].upper().startswith("TIMESTAMP") and "TIME ZONE" not in types[c].upper())]
    out_of_range = count_out_of_range_dates(ora_conn, src_schema, src_table, date_cols)

    s_acc, _ = _accumulate(_oracle_rows(ora_conn, src_schema, src_table, src_cols, types),
                           key_idx, buckets, f32_idx=f32)
    t_acc, _ = _accumulate(_pg_rows(pg_conn, tgt_schema, tgt_table, tgt_cols), key_idx, buckets, f32_idx=f32)
    bad = [b for b in range(buckets)
           if s_acc.counts[b] != t_acc.counts[b] or s_acc.sums[b] != t_acc.sums[b]]

    differing: List[dict] = []
    if bad and key_idx:
        keep = set(bad)
        _a, s_kept = _accumulate(_oracle_rows(ora_conn, src_schema, src_table, src_cols, types),
                                 key_idx, buckets, keep, f32)
        _b, t_kept = _accumulate(_pg_rows(pg_conn, tgt_schema, tgt_table, tgt_cols),
                                 key_idx, buckets, keep, f32)
        key_names = [src_cols[i] for i in key_idx]
        for k in sorted(set(s_kept) | set(t_kept), key=lambda x: str(x)):
            if s_kept.get(k) == t_kept.get(k):
                continue
            side = ("source only" if k not in t_kept else
                    "target only" if k not in s_kept else "values differ")
            differing.append({"key": {n: str(v) for n, v in zip(key_names, k)}, "side": side})
            if len(differing) >= max_differing:
                break

    return VerifyResult(
        table=f"{src_schema}.{src_table}", rows_source=s_acc.rows, rows_target=t_acc.rows,
        digest_source=s_acc.digest(), digest_target=t_acc.digest(),
        columns_compared=src_cols, columns_excluded=excluded, mismatched_buckets=bad,
        differing_keys=differing, elapsed_sec=time.perf_counter() - t0,
        key_columns=[src_cols[i] for i in key_idx], out_of_range_dates=out_of_range)
