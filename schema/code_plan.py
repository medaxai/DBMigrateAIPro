"""Oracle code objects -> the PostgreSQL statements a migration creates.

The same steps the migration's code phase runs (ui/main_window.py,
MigrationWorker._migrate_code_objects) on the same building blocks, for
source given as text instead of read from a live database:

* object/collection types first (schema/type_converter.py);
* triggers through the trigger converter (a trigger function plus CREATE
  TRIGGER), compound triggers one per timing point;
* procedures and functions with their local subprograms hoisted, procedures
  that commit kept as PROCEDUREs;
* packages flattened by PackageConverter with every package's exceptions,
  types, state and pipelined functions known, so pkg.e_name and pkg.routine
  resolve as they do in a migration;
* every routine with its package calls rewritten and its search_path set.

What a migration also reads from the live source (column types for %TYPE in
package state, conditional-compilation flags, synonyms, database links,
global temporary tables) is not in a script and is left out.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple

_KINDS = r"PACKAGE\s+BODY|PACKAGE|TYPE\s+BODY|TYPE|PROCEDURE|FUNCTION|TRIGGER"

#: The start of a code object: CREATE [OR REPLACE] [EDITIONABLE] KIND name, or
#: the dictionary form (ALL_SOURCE text) without CREATE.
_HEAD = re.compile(
    rf"^[ \t]*(?:CREATE\s+(?:OR\s+REPLACE\s+)?)?(?:EDITIONABLE\s+|NONEDITIONABLE\s+)?"
    rf"({_KINDS})\s+((?:\"[^\"]+\"|[\w$#]+)(?:\s*\.\s*(?:\"[^\"]+\"|[\w$#]+))?)",
    re.IGNORECASE | re.MULTILINE)
_CREATE = re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:EDITIONABLE\s+|NONEDITIONABLE\s+)?",
                     re.IGNORECASE)
_SLASH = re.compile(r"^[ \t]*/[ \t]*$", re.MULTILINE)
_DISABLE = re.compile(r"\bALTER\s+TRIGGER\s+((?:\"[^\"]+\"|[\w$#]+)(?:\.(?:\"[^\"]+\"|[\w$#]+))?)\s+DISABLE\b",
                      re.IGNORECASE)


@dataclass
class CodeUnit:
    """One object as the migration creates it."""
    name: str
    kind: str                              # PROCEDURE, FUNCTION, TRIGGER, PACKAGE, TYPE
    oracle: str
    statements: List[str] = field(default_factory=list)
    notes: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)
    blockers: List[str] = field(default_factory=list)

    @property
    def postgres(self) -> str:
        return "\n\n".join(s.rstrip().rstrip(";") + ";" for s in self.statements)


def _bare(name: str) -> str:
    return name.split(".")[-1].strip().strip('"').upper()


def split_oracle_script(text: str) -> Tuple[Dict[Tuple[str, str], str], Set[str]]:
    """``({(NAME, KIND): dictionary-form source}, {disabled trigger names})``.

    Each PL/SQL unit ends at SQL*Plus's "/" line (or the end of the text);
    other statements in the script (tables, grants) are not code and are
    skipped. Sources are returned the way ALL_SOURCE stores them (no CREATE),
    which is what the migration converts."""
    objects: Dict[Tuple[str, str], str] = {}
    disabled = {_bare(m.group(1)) for m in _DISABLE.finditer(text or "")}
    # Without CREATE (ALL_SOURCE form) an object starts the script or follows
    # a finished statement (";" or a "/" line): elsewhere "TYPE x" is a
    # clause (ORGANIZATION EXTERNAL (TYPE ORACLE_LOADER ...)).
    before = re.compile(r"(?:\s|--[^\n]*\n|/\*.*?\*/)*\Z", re.DOTALL)
    pos = 0
    while True:
        m = _HEAD.search(text, pos)
        if not m:
            break
        if not re.match(r"\s*CREATE\b", m.group(0), re.IGNORECASE):
            prev = text[:m.start()]
            prev = prev[:before.search(prev).start()]
            if prev and not prev.endswith((";", "/")):
                pos = m.end()
                continue
        end = _SLASH.search(text, m.end())
        stop = end.start() if end else len(text)
        nxt = _HEAD.search(text, m.end())
        if not end and nxt:                       # no "/": the next object starts it
            stop = nxt.start()
        src = _CREATE.sub("", text[m.start():stop].strip(), count=1).rstrip()
        kind = re.sub(r"\s+", " ", m.group(1).upper())
        objects[(_bare(m.group(2)), kind)] = src + "\n"
        pos = end.end() if end else stop
    return objects, disabled


def plan(objects: Dict[Tuple[str, str], str], target_schema: str, *,
         disabled: Iterable[str] = (), tables: Optional[Dict[str, str]] = None,
         column_types: Optional[dict] = None, column_resolver=None) -> List[CodeUnit]:
    """The statements a migration creates for ``objects`` (as returned by
    :func:`split_oracle_script`), in the migration's order: types,
    standalone routines and triggers, packages. ``tables`` maps a source
    table name (lower case) to its target name; ``column_types`` is
    schema/type_repair.load_column_types() of the target, when known;
    ``column_resolver`` answers (TABLE, COLUMN) -> PostgreSQL type for
    t.c%TYPE in package records and state (package_types.py)."""
    from schema.compat_pack import with_search_path
    from schema.package_calls import package_routines, rewrite_package_calls
    from schema.package_converter import PackageConverter
    from schema.transpiler import PLSQLTranspiler
    from schema.type_converter import build_catalog, convert_oracle_types

    tables = {k.lower(): v for k, v in (tables or {}).items()}
    disabled = {d.upper() for d in disabled}
    packages: Dict[str, Dict[str, str]] = {}
    type_srcs: Dict[str, Dict[str, str]] = {}
    standalone: Dict[Tuple[str, str], str] = {}
    for (name, kind), src in sorted(objects.items()):
        if kind in ("PACKAGE", "PACKAGE BODY"):
            packages.setdefault(name, {})[kind] = src
        elif kind in ("TYPE", "TYPE BODY"):
            type_srcs.setdefault(name, {})[kind] = src
        else:
            standalone[(name, kind)] = src

    pkg_routines = {p: package_routines(parts.get("PACKAGE", ""), parts.get("PACKAGE BODY", ""))
                    for p, parts in packages.items()}
    specs = {n: p.get("PACKAGE", "") for n, p in packages.items()}

    def fix_calls(text: str) -> str:
        from schema.type_repair import repair as type_repair
        text = rewrite_package_calls(text, pkg_routines, target_schema)
        if column_types:
            text, _ = type_repair(text, column_types)
        from schema.txn_blocks import fix_transaction_control
        return with_search_path(fix_transaction_control(text), target_schema)

    type_catalog = build_catalog(type_srcs)
    t = PLSQLTranspiler(type_catalog=type_catalog, txn_procedures=PLSQLTranspiler.txn_procedures(
        {n: s for (n, k), s in standalone.items() if k == "PROCEDURE"}))
    t.package_exceptions = PackageConverter.exceptions_by_package(specs)
    t.package_types = PackageConverter.types_by_package(specs)
    t.package_names = {n.upper() for n in packages}
    t.pipelined = PLSQLTranspiler.pipelined_functions(
        {**{n: s for (n, k), s in objects.items() if k == "FUNCTION"}, **specs})
    t.column_resolver = column_resolver
    t.package_state = PackageConverter.state_by_package(specs, column_resolver)

    units: List[CodeUnit] = []

    for tname, stmts, note in convert_oracle_types(type_srcs, target_schema, column_resolver):
        # "T (METHODS)" is the type body's functions; "T" the type itself.
        base = tname.split(" (")[0]
        part = "TYPE BODY" if tname.endswith("(METHODS)") else "TYPE"
        u = CodeUnit(tname, "TYPE", type_srcs.get(base, {}).get(part, ""), list(stmts or []))
        if note:
            (u.notes if stmts else u.blockers).append(note)
        units.append(u)

    for (name, kind), src in standalone.items():
        u = CodeUnit(name, kind, src)
        units.append(u)
        try:
            if kind == "TRIGGER" and re.search(r"\bCOMPOUND\s+TRIGGER\b", src, re.IGNORECASE):
                from schema.compound_trigger import convert_compound_trigger, parse_compound
                pc = parse_compound(src)
                table = tables.get(pc[2].lower(), pc[2].lower()) if pc else ""
                stmts, notes = convert_compound_trigger(src, target_schema, table)
                u.notes += notes or []
                if stmts is None:
                    u.blockers.append("; ".join(notes or ["compound trigger shape not recognised"]))
                    continue
                u.statements = [fix_calls(s) for s in stmts]
                if name in disabled:
                    u.statements += [f'ALTER TABLE "{target_schema}"."{table}" DISABLE TRIGGER {m.group(1)}'
                                     for m in re.finditer(r'(?m)^CREATE TRIGGER ("[^"]+")', "\n".join(stmts))]
                continue
            if kind == "TRIGGER":
                from schema.trigger_converter import convert_oracle_trigger, parse_oracle_trigger
                parsed = parse_oracle_trigger(src)
                if parsed is None:
                    u.blockers.append("unrecognised trigger source")
                    continue
                table = tables.get(parsed.table.lower(), parsed.table.lower())
                u.statements = [fix_calls(s) for s in convert_oracle_trigger(src, target_schema, table, t)]
                if name in disabled:
                    u.statements.append(f'ALTER TABLE "{target_schema}"."{table}" DISABLE TRIGGER "{parsed.name}"')
                    u.notes.append("left disabled, as in the source")
                continue
            body = src
            if kind in ("PROCEDURE", "FUNCTION"):
                from schema.local_subprograms import hoist
                body, local = hoist(src, name.lower())
                for lname, lsrc in local:
                    u.statements.append(fix_calls(t.transpile(lsrc).converted))
                    u.notes.append(f"local subprogram {lname} created as a routine of its own")
            res = t.transpile(body)
            u.warnings += list(res.warnings or [])
            if res.success and res.converted.strip():
                u.statements.append(fix_calls(res.converted))
            else:
                u.blockers += list(getattr(res, "blockers", []) or []) or [
                    "the converter could not produce PL/pgSQL"]
                if res.converted.strip():
                    u.statements.append(fix_calls(res.converted))
        except Exception as exc:              # reported on the object, never hides the rest
            u.blockers.append(f"conversion error: {exc}")

    for pname, parts in sorted(packages.items()):
        spec, body = parts.get("PACKAGE", ""), parts.get("PACKAGE BODY", "")
        u = CodeUnit(pname, "PACKAGE", spec + ("\n" + body if body else ""))
        units.append(u)
        try:
            res = PackageConverter().convert(
                pname, spec, body, target_schema=target_schema, type_catalog=type_catalog,
                column_resolver=column_resolver, synonyms=None,
                package_exceptions=t.package_exceptions, package_types=t.package_types,
                package_state=t.package_state, pipelined=t.pipelined)
        except Exception as exc:
            u.blockers.append(f"conversion error: {exc}")
            continue
        u.warnings += list(getattr(res, "warnings", []) or [])
        routines = list(getattr(res, "routines", []) or [])
        if not routines:
            u.blockers.append("the converter could not produce PL/pgSQL")
        u.statements = [fix_calls(sql) for _, sql in routines]
        for ov in getattr(res, "overloaded", []) or []:
            u.blockers.append(f"{pname}.{ov}: overload with the same PostgreSQL argument types as "
                              f"another version (e.g. DATE vs TIMESTAMP) — rename one by hand")
    return units
