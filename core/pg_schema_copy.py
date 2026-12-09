"""
core/pg_schema_copy.py — catalog-complete PostgreSQL → PostgreSQL schema copy.

Reads one source schema from the system catalog and produces the DDL that
re-creates it — optionally under a different schema name — in two groups:

  pre  (before the data load): schema, enum / domain / composite types,
       sequences, functions and procedures, tables (columns, defaults,
       identity and generated columns, collations, partitioning)
  post (after the data load): primary-key / unique / exclusion / check
       constraints, foreign keys, views, materialized views, indexes,
       triggers, comments, sequence ownership and sequence values

The definitions come from the server's own deparsers (pg_get_functiondef,
pg_get_viewdef, pg_get_constraintdef, pg_get_indexdef, pg_get_triggerdef,
pg_get_expr), read with the source schema on the search_path so references
to its own objects come out unqualified and land in the target schema.

``apply`` runs a group in repeated passes: a statement that fails because
something it depends on is not there yet (a view over a later view, a table
default calling a function that returns that table's row type) is retried
after the rest, until a pass makes no progress. Whatever still fails is
returned — never dropped silently. Objects this module does not copy
(aggregates, rules, row-level-security policies, plain inheritance, grants,
range types) are listed by ``not_copied`` so the run report can say so.

Requires a PostgreSQL 13+ source (pg_trigger.tgparentid).
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Tuple


@dataclass
class DDL:
    group: str          # "pre" | "post"
    kind: str           # "type", "sequence", "function", "table", "constraint", ...
    name: str
    sql: str
    table: str = ""     # owning table for table-scoped objects ("" otherwise)


@dataclass
class SchemaCopy:
    src_schema: str
    tgt_schema: str
    pre: List[DDL] = field(default_factory=list)
    post: List[DDL] = field(default_factory=list)
    not_copied: List[str] = field(default_factory=list)
    #: table -> [column names to load] (generated columns excluded)
    load_columns: dict = field(default_factory=dict)


def qi(name: str) -> str:
    """Quote an identifier."""
    return '"' + name.replace('"', '""') + '"'


def ql(text: str) -> str:
    """Quote a literal."""
    return "'" + text.replace("'", "''") + "'"


# Objects that belong to an extension are re-created by CREATE EXTENSION, not by us.
_NOT_EXT = ("NOT EXISTS (SELECT 1 FROM pg_depend e WHERE e.objid = {oid} "
            "AND e.deptype = 'e')")


def _rows(cur, sql, params=()):
    cur.execute(sql, params)
    return cur.fetchall()


def _remap_qualified(text: str, src: str, tgt: str) -> str:
    """Rewrite schema-qualified references "src".x / src.x to the target schema."""
    if src == tgt:
        return text
    pat = r'(?<![\w$"])(?:"%s"|%s)\.(?=[\w"])' % (re.escape(src), re.escape(src))
    return re.sub(pat, qi(tgt) + ".", text)


def extract(conn, src_schema: str, tgt_schema: Optional[str] = None) -> SchemaCopy:
    """Read ``src_schema`` and build the DDL that re-creates it as ``tgt_schema``."""
    tgt_schema = tgt_schema or src_schema
    sc = SchemaCopy(src_schema, tgt_schema)
    cur = conn.cursor()
    # Deparse with the source schema visible: its objects print unqualified.
    # (Restored at the end rather than rolled back: the caller's transaction
    # may hold an imported snapshot it still needs.)
    cur.execute("SHOW search_path")
    saved_path = cur.fetchone()[0]
    cur.execute("SELECT set_config('search_path', %s, true)", (qi(src_schema),))
    nsp = _rows(cur, "SELECT oid FROM pg_namespace WHERE nspname = %s", (src_schema,))
    if not nsp:
        raise ValueError(f"schema {src_schema!r} not found on the source")
    ns = nsp[0][0]
    T = qi(tgt_schema)

    def rq(text):
        return _remap_qualified(text, src_schema, tgt_schema)

    sc.pre.append(DDL("pre", "schema", tgt_schema, f"CREATE SCHEMA IF NOT EXISTS {T}"))

    # Extensions installed in the schema: their objects are skipped below
    # (_NOT_EXT) because CREATE EXTENSION brings them — so it must run.
    for (ext,) in _rows(cur, "SELECT extname FROM pg_extension WHERE extnamespace = %s "
                             "ORDER BY extname", (ns,)):
        sc.pre.append(DDL("pre", "extension", ext,
                          f"CREATE EXTENSION IF NOT EXISTS {qi(ext)} SCHEMA {T}"))

    # ── Types ────────────────────────────────────────────────────────────
    for name, labels in _rows(cur, f"""
            SELECT t.typname, array_agg(e.enumlabel ORDER BY e.enumsortorder)
            FROM pg_type t JOIN pg_enum e ON e.enumtypid = t.oid
            WHERE t.typnamespace = %s AND {_NOT_EXT.format(oid='t.oid')}
            GROUP BY t.typname ORDER BY t.typname""", (ns,)):
        vals = ", ".join(ql(v) for v in labels)
        sc.pre.append(DDL("pre", "type", name, f"CREATE TYPE {T}.{qi(name)} AS ENUM ({vals})"))

    for oid, name, base, notnull, default, coll in _rows(cur, f"""
            SELECT t.oid, t.typname, format_type(t.typbasetype, t.typtypmod), t.typnotnull,
                   t.typdefault,
                   CASE WHEN t.typcollation <> b.typcollation THEN c.collname END
            FROM pg_type t JOIN pg_type b ON b.oid = t.typbasetype
            LEFT JOIN pg_collation c ON c.oid = t.typcollation
            WHERE t.typnamespace = %s AND t.typtype = 'd'
              AND {_NOT_EXT.format(oid='t.oid')} ORDER BY t.typname""", (ns,)):
        sql = f"CREATE DOMAIN {T}.{qi(name)} AS {rq(base)}"
        if coll:
            sql += f" COLLATE {qi(coll)}"
        if default is not None:
            sql += f" DEFAULT {rq(default)}"
        if notnull:
            sql += " NOT NULL"
        for cname, cdef in _rows(cur, """
                SELECT conname, pg_get_constraintdef(oid) FROM pg_constraint
                WHERE contypid = %s AND contype = 'c' ORDER BY conname""", (oid,)):
            sql += f" CONSTRAINT {qi(cname)} {rq(cdef)}"
        sc.pre.append(DDL("pre", "type", name, sql))

    for name, attrs in _rows(cur, f"""
            SELECT t.typname,
                   array_agg(quote_ident(a.attname) || ' ' || format_type(a.atttypid, a.atttypmod)
                             ORDER BY a.attnum)
            FROM pg_type t JOIN pg_class c ON c.oid = t.typrelid AND c.relkind = 'c'
            JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum > 0 AND NOT a.attisdropped
            WHERE t.typnamespace = %s AND t.typtype = 'c'
              AND {_NOT_EXT.format(oid='t.oid')}
            GROUP BY t.typname ORDER BY t.typname""", (ns,)):
        sc.pre.append(DDL("pre", "type", name,
                          f"CREATE TYPE {T}.{qi(name)} AS ({rq(', '.join(attrs))})"))

    for (name,) in _rows(cur, f"""
            SELECT t.typname FROM pg_type t WHERE t.typnamespace = %s AND t.typtype = 'r'
              AND {_NOT_EXT.format(oid='t.oid')}""", (ns,)):
        sc.not_copied.append(f"range type {name}")

    # ── Sequences (identity sequences come with their column) ───────────
    seqs = _rows(cur, f"""
            SELECT c.relname, format_type(s.seqtypid, NULL), s.seqstart, s.seqincrement,
                   s.seqmin, s.seqmax, s.seqcache, s.seqcycle, ps.last_value, c.oid
            FROM pg_class c JOIN pg_sequence s ON s.seqrelid = c.oid
            JOIN pg_sequences ps ON ps.schemaname = %s AND ps.sequencename = c.relname
            WHERE c.relnamespace = %s AND c.relkind = 'S'
              AND {_NOT_EXT.format(oid='c.oid')}
              AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid
                              AND d.classid = 'pg_class'::regclass AND d.deptype = 'i')
            ORDER BY c.relname""", (src_schema, ns))
    for name, typ, start, inc, mn, mx, cache, cycle, last, _oid in seqs:
        sc.pre.append(DDL("pre", "sequence", name,
            f"CREATE SEQUENCE {T}.{qi(name)} AS {typ} INCREMENT BY {inc} MINVALUE {mn} "
            f"MAXVALUE {mx} START WITH {start} CACHE {cache}{' CYCLE' if cycle else ''}"))

    # ── Functions / procedures / aggregates ──────────────────────────────
    aggregates: List[DDL] = []
    for oid, name, kind, args in _rows(cur, f"""
            SELECT p.oid, p.proname, p.prokind, pg_get_function_identity_arguments(p.oid)
            FROM pg_proc p WHERE p.pronamespace = %s AND {_NOT_EXT.format(oid='p.oid')}
            ORDER BY p.proname, p.oid""", (ns,)):
        if kind == "a":
            agg = _aggregate_ddl(cur, oid, T, name, args)
            if agg is None:
                sc.not_copied.append(f"aggregate {name}({args}) (ordered-set)")
            else:
                aggregates.append(DDL("pre", "aggregate", f"{name}({args})", rq(agg)))
            continue
        (defn,) = _rows(cur, "SELECT pg_get_functiondef(%s)", (oid,))[0]
        sc.pre.append(DDL("pre", "function", f"{name}({args})", rq(defn)))
    # after every function: an aggregate's state functions may be our own
    sc.pre.extend(aggregates)

    # ── Tables ───────────────────────────────────────────────────────────
    tables = _rows(cur, f"""
            SELECT c.oid, c.relname, c.relkind, c.relpersistence, c.relispartition,
                   CASE WHEN c.relkind = 'p' THEN pg_get_partkeydef(c.oid) END,
                   CASE WHEN c.relispartition THEN
                        (SELECT pc.relname FROM pg_inherits i JOIN pg_class pc ON pc.oid = i.inhparent
                         WHERE i.inhrelid = c.oid) END,
                   CASE WHEN c.relispartition THEN pg_get_expr(c.relpartbound, c.oid) END
            FROM pg_class c
            WHERE c.relnamespace = %s AND c.relkind IN ('r', 'p')
              AND {_NOT_EXT.format(oid='c.oid')}
            ORDER BY c.relispartition, c.relname""", (ns,))
    for oid, name, kind, persistence, is_part, partkey, parent, bound in tables:
        cols = _rows(cur, """
            SELECT a.attname, format_type(a.atttypid, a.atttypmod), a.attnotnull,
                   pg_get_expr(d.adbin, d.adrelid), a.attidentity, a.attgenerated,
                   CASE WHEN a.attcollation <> t.typcollation THEN co.collname END,
                   a.attislocal
            FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
            LEFT JOIN pg_attrdef d ON d.adrelid = a.attrelid AND d.adnum = a.attnum
            LEFT JOIN pg_collation co ON co.oid = a.attcollation
            WHERE a.attrelid = %s AND a.attnum > 0 AND NOT a.attisdropped
            ORDER BY a.attnum""", (oid,))
        sc.load_columns[name] = [c[0] for c in cols if not c[5]]
        if not is_part and _rows(cur, "SELECT 1 FROM pg_inherits WHERE inhrelid = %s", (oid,)):
            sc.not_copied.append(f"inheritance of table {name} (copied as a standalone table)")
        if is_part:
            sql = (f"CREATE TABLE {T}.{qi(name)} PARTITION OF {T}.{qi(parent)} {bound}")
            sc.pre.append(DDL("pre", "table", name, sql, name))
            continue
        lines = []
        for cname, ctype, notnull, default, ident, gen, coll, _local in cols:
            line = f"{qi(cname)} {rq(ctype)}"
            if coll:
                line += f" COLLATE {qi(coll)}"
            if gen == "s":
                line += f" GENERATED ALWAYS AS ({rq(default)}) STORED"
            elif ident:
                line += (" GENERATED ALWAYS AS IDENTITY" if ident == "a"
                         else " GENERATED BY DEFAULT AS IDENTITY")
            elif default is not None:
                line += f" DEFAULT {rq(default)}"
            if notnull:
                line += " NOT NULL"
            lines.append(line)
        unlogged = "UNLOGGED " if persistence == "u" else ""
        sql = f"CREATE {unlogged}TABLE {T}.{qi(name)} ({', '.join(lines)})"
        if partkey:
            sql += f" PARTITION BY {rq(partkey)}"
        sc.pre.append(DDL("pre", "table", name, sql, name))

    # ── Constraints (post) ───────────────────────────────────────────────
    # Partition children inherit their parent's constraints (conparentid);
    # NOT NULL is part of the column definition.
    cons = _rows(cur, """
            SELECT c.relname, k.conname, k.contype, pg_get_constraintdef(k.oid)
            FROM pg_constraint k JOIN pg_class c ON c.oid = k.conrelid
            WHERE k.connamespace = %s AND k.contype IN ('p', 'u', 'x', 'c', 'f')
              AND k.conparentid = 0 AND k.conislocal
            ORDER BY CASE k.contype WHEN 'p' THEN 0 WHEN 'u' THEN 1 WHEN 'x' THEN 2
                                     WHEN 'c' THEN 3 ELSE 4 END, c.relname, k.conname""", (ns,))
    for tbl, cname, ctype, cdef in cons:
        kind = "foreign key" if ctype == "f" else "constraint"
        sc.post.append(DDL("post", kind, f"{tbl}.{cname}",
            f"ALTER TABLE {T}.{qi(tbl)} ADD CONSTRAINT {qi(cname)} {rq(cdef)}", tbl))

    # ── Views and materialized views ─────────────────────────────────────
    for name, kind, vdef in _rows(cur, f"""
            SELECT c.relname, c.relkind, pg_get_viewdef(c.oid, true)
            FROM pg_class c WHERE c.relnamespace = %s AND c.relkind IN ('v', 'm')
              AND {_NOT_EXT.format(oid='c.oid')}
            ORDER BY c.relname""", (ns,)):
        body = rq(vdef).rstrip().rstrip(";")
        if kind == "v":
            sc.post.append(DDL("post", "view", name, f"CREATE VIEW {T}.{qi(name)} AS {body}"))
        else:
            sc.post.append(DDL("post", "materialized view", name,
                               f"CREATE MATERIALIZED VIEW {T}.{qi(name)} AS {body} WITH DATA"))

    # ── Indexes not backing a constraint, not cloned from a partitioned parent ─
    for iname, idef, tbl in _rows(cur, """
            SELECT i.relname, pg_get_indexdef(x.indexrelid), t.relname
            FROM pg_index x JOIN pg_class i ON i.oid = x.indexrelid
            JOIN pg_class t ON t.oid = x.indrelid
            WHERE t.relnamespace = %s
              AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conindid = x.indexrelid
                              AND k.contype IN ('p', 'u', 'x'))
              AND NOT EXISTS (SELECT 1 FROM pg_inherits h WHERE h.inhrelid = x.indexrelid)
            ORDER BY i.relname""", (ns,)):
        # On a partitioned table the deparser says "ON ONLY parent" (pg_dump
        # then attaches each partition's index). Without ONLY, CREATE INDEX
        # builds and attaches the partition indexes itself.
        idef = re.sub(r" ON ONLY ", " ON ", idef, count=1)
        sc.post.append(DDL("post", "index", iname, rq(idef), tbl))

    # ── Triggers ─────────────────────────────────────────────────────────
    for tbl, tname, tdef in _rows(cur, """
            SELECT c.relname, t.tgname, pg_get_triggerdef(t.oid)
            FROM pg_trigger t JOIN pg_class c ON c.oid = t.tgrelid
            WHERE c.relnamespace = %s AND NOT t.tgisinternal AND t.tgparentid = 0
            ORDER BY c.relname, t.tgname""", (ns,)):
        sc.post.append(DDL("post", "trigger", f"{tbl}.{tname}", rq(tdef), tbl))
    for tbl, tname, enabled in _rows(cur, """
            SELECT c.relname, t.tgname, t.tgenabled FROM pg_trigger t
            JOIN pg_class c ON c.oid = t.tgrelid
            WHERE c.relnamespace = %s AND NOT t.tgisinternal AND t.tgparentid = 0
              AND t.tgenabled <> 'O'""", (ns,)):
        verb = {"D": "DISABLE TRIGGER", "R": "ENABLE REPLICA TRIGGER",
                "A": "ENABLE ALWAYS TRIGGER"}[enabled]
        sc.post.append(DDL("post", "trigger", f"{tbl}.{tname}",
                           f"ALTER TABLE {T}.{qi(tbl)} {verb} {qi(tname)}", tbl))

    # ── Not copied: rules, policies ──────────────────────────────────────
    for tbl, rname in _rows(cur, """
            SELECT c.relname, r.rulename FROM pg_rewrite r JOIN pg_class c ON c.oid = r.ev_class
            WHERE c.relnamespace = %s AND r.rulename <> '_RETURN'""", (ns,)):
        sc.not_copied.append(f"rule {tbl}.{rname}")
    for tbl, pname in _rows(cur, """
            SELECT c.relname, p.polname FROM pg_policy p JOIN pg_class c ON c.oid = p.polrelid
            WHERE c.relnamespace = %s""", (ns,)):
        sc.not_copied.append(f"row-level security policy {tbl}.{pname}")

    # ── Comments ─────────────────────────────────────────────────────────
    for target, text, rel, relkind in _rows(cur, """
            SELECT CASE WHEN d.objsubid > 0 THEN 'COLUMN %%T.' || quote_ident(c.relname) || '.'
                        || quote_ident(a.attname)
                        ELSE CASE c.relkind WHEN 'v' THEN 'VIEW' WHEN 'm' THEN 'MATERIALIZED VIEW'
                             WHEN 'S' THEN 'SEQUENCE' ELSE 'TABLE' END
                        || ' %%T.' || quote_ident(c.relname) END,
                   d.description, c.relname, c.relkind
            FROM pg_description d JOIN pg_class c ON c.oid = d.objoid
             AND d.classoid = 'pg_class'::regclass
            LEFT JOIN pg_attribute a ON a.attrelid = c.oid AND a.attnum = d.objsubid
            WHERE c.relnamespace = %s AND c.relkind IN ('r', 'p', 'v', 'm', 'S')""", (ns,)):
        sc.post.append(DDL("post", "comment", target,
                           f"COMMENT ON {target.replace('%T', T)} IS {ql(text)}",
                           rel if relkind in ("r", "p") else ""))
    for fname, args, kind, text in _rows(cur, """
            SELECT p.proname, pg_get_function_identity_arguments(p.oid), p.prokind, d.description
            FROM pg_description d JOIN pg_proc p ON p.oid = d.objoid
             AND d.classoid = 'pg_proc'::regclass WHERE p.pronamespace = %s""", (ns,)):
        what = "PROCEDURE" if kind == "p" else "FUNCTION"
        sc.post.append(DDL("post", "comment", fname,
                           f"COMMENT ON {what} {T}.{qi(fname)}({rq(args)}) IS {ql(text)}"))
    for tname, text in _rows(cur, """
            SELECT t.typname, d.description FROM pg_description d JOIN pg_type t ON t.oid = d.objoid
             AND d.classoid = 'pg_type'::regclass WHERE t.typnamespace = %s""", (ns,)):
        sc.post.append(DDL("post", "comment", tname,
                           f"COMMENT ON TYPE {T}.{qi(tname)} IS {ql(text)}"))

    # ── Sequence ownership and values ────────────────────────────────────
    for seq, tbl, col in _rows(cur, """
            SELECT s.relname, t.relname, a.attname FROM pg_depend d
            JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'
            JOIN pg_class t ON t.oid = d.refobjid
            JOIN pg_attribute a ON a.attrelid = t.oid AND a.attnum = d.refobjsubid
            WHERE d.deptype = 'a' AND d.classid = 'pg_class'::regclass
              AND s.relnamespace = %s""", (ns,)):
        sc.post.append(DDL("post", "sequence", seq,
            f"ALTER SEQUENCE {T}.{qi(seq)} OWNED BY {T}.{qi(tbl)}.{qi(col)}", tbl))
    for name, *_rest, last, _oid in seqs:
        if last is not None:
            sc.post.append(DDL("post", "sequence value", name,
                f"SELECT setval({ql(T + '.' + qi(name))}, {last}, true)"))
    for tbl, col, last in _rows(cur, """
            SELECT t.relname, a.attname, ps.last_value
            FROM pg_attribute a JOIN pg_class t ON t.oid = a.attrelid
            JOIN pg_depend d ON d.refobjid = t.oid AND d.refobjsubid = a.attnum AND d.deptype = 'i'
            JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'
            JOIN pg_sequences ps ON ps.schemaname = %s AND ps.sequencename = s.relname
            WHERE t.relnamespace = %s AND a.attidentity <> ''""", (src_schema, ns)):
        if last is not None:
            sc.post.append(DDL("post", "sequence value", f"{tbl}.{col}",
                f"SELECT setval(pg_get_serial_sequence({ql(T + '.' + qi(tbl))}, {ql(col)}), "
                f"{last}, true)", tbl))
    cur.execute("SELECT set_config('search_path', %s, true)", (saved_path,))
    return sc


#: duplicate_object, duplicate_function, duplicate_table, duplicate_schema
_ALREADY_THERE = {"42710", "42723", "42P07", "42P06"}


def select_tables(ddls: List[DDL], tables) -> List[DDL]:
    """Keep schema-wide objects and the table-scoped ones of ``tables``."""
    if not tables:
        return list(ddls)
    keep = {t.lower() for t in tables}
    return [d for d in ddls if not d.table or d.table.lower() in keep]


def _aggregate_ddl(cur, oid, T: str, name: str, args: str) -> Optional[str]:
    """CREATE AGGREGATE for a normal aggregate (None for ordered-set ones)."""
    row = _rows(cur, """
        SELECT a.aggkind, a.aggtransfn::regproc::text, format_type(a.aggtranstype, NULL),
               a.aggtransspace, NULLIF(a.aggfinalfn, 0)::regproc::text, a.aggfinalextra,
               NULLIF(a.aggcombinefn, 0)::regproc::text, NULLIF(a.aggserialfn, 0)::regproc::text,
               NULLIF(a.aggdeserialfn, 0)::regproc::text, a.agginitval,
               NULLIF(a.aggmtransfn, 0)::regproc::text, NULLIF(a.aggminvtransfn, 0)::regproc::text,
               CASE WHEN a.aggmtranstype <> 0 THEN format_type(a.aggmtranstype, NULL) END,
               a.aggminitval, NULLIF(a.aggsortop, 0)::regoperator::text, p.proparallel
        FROM pg_aggregate a JOIN pg_proc p ON p.oid = a.aggfnoid WHERE a.aggfnoid = %s""", (oid,))
    if not row or row[0][0] != "n":
        return None
    (_k, sfunc, stype, sspace, ffunc, fextra, cfunc, serfunc, deserfunc, init,
     msfunc, minvfunc, mstype, minit, sortop, parallel) = row[0]
    opts = [f"SFUNC = {sfunc}", f"STYPE = {stype}"]
    if sspace:
        opts.append(f"SSPACE = {sspace}")
    if ffunc:
        opts.append(f"FINALFUNC = {ffunc}")
        if fextra:
            opts.append("FINALFUNC_EXTRA")
    for key, val in (("COMBINEFUNC", cfunc), ("SERIALFUNC", serfunc),
                     ("DESERIALFUNC", deserfunc), ("MSFUNC", msfunc),
                     ("MINVFUNC", minvfunc), ("MSTYPE", mstype)):
        if val:
            opts.append(f"{key} = {val}")
    if init is not None:
        opts.append(f"INITCOND = {ql(init)}")
    if minit is not None:
        opts.append(f"MINITCOND = {ql(minit)}")
    if sortop:
        opts.append(f"SORTOP = OPERATOR({sortop.split('(')[0]})")
    opts.append("PARALLEL = " + {"s": "SAFE", "r": "RESTRICTED", "u": "UNSAFE"}[parallel])
    return f"CREATE AGGREGATE {T}.{qi(name)}({args or '*'}) ({', '.join(opts)})"


def apply(conn, ddls: List[DDL], tgt_schema: str,
          log: Optional[Callable[[str], None]] = None,
          tolerate_existing: bool = False) -> List[Tuple[DDL, str]]:
    """Run ``ddls`` on the target in dependency-tolerant passes.

    Each statement runs in its own savepoint; failures are retried after the
    rest of the group until a pass makes no progress. Returns the statements
    that never succeeded with their last error. With ``tolerate_existing``
    an object that is already on the target counts as done (re-runs and
    table-at-a-time copies). The caller commits.
    """
    cur = conn.cursor()
    cur.execute("SELECT set_config('search_path', %s, true)", (f"{qi(tgt_schema)}, public",))
    cur.execute("SET LOCAL check_function_bodies = off")
    pending = list(ddls)
    errors: dict = {}
    while pending:
        failed = []
        for d in pending:
            cur.execute("SAVEPOINT dbm_ddl")
            try:
                cur.execute(d.sql)
                cur.execute("RELEASE SAVEPOINT dbm_ddl")
                errors.pop(id(d), None)
            except Exception as e:
                cur.execute("ROLLBACK TO SAVEPOINT dbm_ddl")
                if tolerate_existing and getattr(e, "sqlstate", None) in _ALREADY_THERE:
                    errors.pop(id(d), None)
                    continue
                errors[id(d)] = str(e).strip().splitlines()[0]
                failed.append(d)
        if len(failed) == len(pending):
            break
        pending = failed
    out = [(d, errors[id(d)]) for d in pending]
    if log:
        for d, err in out:
            log(f"{d.kind} {d.name}: {err}")
    return out
