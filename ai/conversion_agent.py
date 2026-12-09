"""Conversion agent: every Oracle object ends converted, fixed, or explained.

For each object in an Oracle script the agent runs, in order of authority:

1. **Deterministic conversion** (``schema.transpiler``).
2. **Verification** (``schema.conversion_verifier``): every way the result
   could break in production, by rule.
3. **Deterministic auto-fix** (``Remediator``), re-verified after each pass.
4. **Compile check** in a rolled-back PostgreSQL sandbox, when one is given.
5. **AI repair** (``ai.repair_agent``), only with a sandbox to prove it: an
   AI fix that has not compiled and run is never accepted, and an accepted
   one is marked for review, not applied.
6. **Developer guidance** for whatever is left: what is wrong, how Oracle
   and PostgreSQL behave differently, the fix pattern, and the documentation
   that backs it. PostgreSQL passages are retrieved from the bundled manual
   (section and page cited). Oracle is cited by book and topic: its text is
   copyrighted and is not shipped, so the guidance links to it and
   summarises in our own words.

"100%" here means **100% accounted for**: each object ends in exactly one of
``converted``, ``auto_fixed``, ``ai_repaired`` (sandbox-proven, needs review)
or ``needs_developer`` (with guidance). Nothing is silently passed through,
and nothing is called converted that the verifier or the sandbox rejects.
The agent never touches a database except the caller's rolled-back sandbox.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, List, Optional, Sequence, Tuple

# ── documentation references per verifier rule ──────────────────────────────

_ORA = "https://docs.oracle.com/en/database/oracle/oracle-database/26"
_PG = "https://www.postgresql.org/docs/current"

ORACLE_BOOKS = {
    "lnpls": ("Oracle PL/SQL Language Reference 26ai", f"{_ORA}/lnpls/index.html"),
    "sqlrf": ("Oracle SQL Language Reference 26ai", f"{_ORA}/sqlrf/index.html"),
    "arpls": ("Oracle PL/SQL Packages and Types Reference 26ai", f"{_ORA}/arpls/index.html"),
    "nlspg": ("Oracle Globalization Support Guide 26ai", f"{_ORA}/nlspg/index.html"),
}
PG_PAGES = {
    "plpgsql": ("PostgreSQL: PL/pgSQL", f"{_PG}/plpgsql.html"),
    "porting": ("PostgreSQL: Porting from Oracle PL/SQL", f"{_PG}/plpgsql-porting.html"),
    "functions": ("PostgreSQL: Functions and Operators", f"{_PG}/functions.html"),
    "datatypes": ("PostgreSQL: Data Types", f"{_PG}/datatype.html"),
    "formatting": ("PostgreSQL: Data Type Formatting Functions", f"{_PG}/functions-formatting.html"),
    "datetime": ("PostgreSQL: Date/Time Functions and Operators",
                 f"{_PG}/functions-datetime.html"),
    "queries": ("PostgreSQL: Queries (WITH RECURSIVE, joins, set operations)",
                f"{_PG}/queries.html"),
    "transactions": ("PostgreSQL: Transaction Management in PL/pgSQL",
                     f"{_PG}/plpgsql-transactions.html"),
    "errors": ("PostgreSQL: Errors and Messages in PL/pgSQL", f"{_PG}/plpgsql-errors-and-messages.html"),
    "control": ("PostgreSQL: PL/pgSQL Control Structures", f"{_PG}/plpgsql-control-structures.html"),
    "statements": ("PostgreSQL: PL/pgSQL Basic Statements", f"{_PG}/plpgsql-statements.html"),
    "merge": ("PostgreSQL: MERGE", f"{_PG}/sql-merge.html"),
    "volatility": ("PostgreSQL: Function Volatility Categories", f"{_PG}/xfunc-volatility.html"),
    "ddl": ("PostgreSQL: CREATE TABLE", f"{_PG}/sql-createtable.html"),
}

#: rule -> (Oracle book, Oracle topic, PostgreSQL page, retrieval query for the manual).
#: Topics name the heading to look up in the Oracle book; deep links are not
#: used because only the book index URLs are verified.
RULE_REFERENCES: Dict[str, Tuple[str, str, str, str]] = {
    "RES001": ("sqlrf", "VARCHAR2 data type", "datatypes", "character types varchar"),
    "RES002": ("sqlrf", "NVL function", "functions", "COALESCE conditional expressions"),
    "RES003": ("sqlrf", "SYSDATE function", "datetime", "current date time functions clock_timestamp"),
    "RES004": ("sqlrf", "Selecting from the DUAL table", "queries", "SELECT without FROM"),
    "RES005": ("sqlrf", "DECODE function", "functions", "CASE conditional expression"),
    "RES006": ("sqlrf", "Hierarchical queries (CONNECT BY)", "queries", "WITH RECURSIVE query"),
    "RES007": ("sqlrf", "Joins: Oracle outer join operator (+)", "queries", "LEFT OUTER JOIN table expressions"),
    "RES008": ("sqlrf", "The UNION, INTERSECT and MINUS operators", "queries", "EXCEPT combining queries"),
    "RES009": ("sqlrf", "NVL2 function", "functions", "CASE WHEN IS NOT NULL conditional"),
    "RES010": ("arpls", "the DBMS_* package used", "porting", "porting from Oracle packages"),
    "RES011": ("arpls", "the UTL_* package used", "porting", "porting from Oracle packages"),
    "RES012": ("lnpls", "EXECUTE IMMEDIATE statement", "statements", "EXECUTE dynamic commands format"),
    "RES013": ("lnpls", "RAISE_APPLICATION_ERROR procedure", "errors", "RAISE EXCEPTION ERRCODE"),
    "RES014": ("lnpls", "Pragmas", "porting", "porting from Oracle PL/SQL"),
    "RES015": ("lnpls", "%ROWTYPE attribute", "plpgsql", "row types declarations %ROWTYPE"),
    "RES016": ("sqlrf", "NUMBER data type", "datatypes", "numeric types arbitrary precision"),
    "RES017": ("lnpls", "BULK COLLECT clause", "statements", "array_agg SELECT INTO array FOREACH"),
    "RES018": ("lnpls", "FORALL statement", "control", "FOREACH loop over array unnest insert"),
    "RES019": ("lnpls", "GOTO statement", "control", "control structures loops EXIT CONTINUE"),
    "RES020": ("lnpls", "PIPE ROW statement and pipelined table functions", "control",
               "RETURN NEXT RETURN QUERY set returning function"),
    "RES021": ("sqlrf", "Hierarchical queries (START WITH)", "queries", "WITH RECURSIVE query"),
    "RES022": ("sqlrf", "SYSTIMESTAMP function", "datetime", "clock_timestamp current_timestamp"),
    "RES023": ("lnpls", "NOCOPY parameter mode", "plpgsql", "function parameters"),
    "RES024": ("lnpls", "PLS_INTEGER and BINARY_INTEGER", "datatypes", "integer types"),
    "RES025": ("lnpls", "Implicit cursor attributes (SQL%ROWCOUNT, SQL%FOUND)", "statements",
               "GET DIAGNOSTICS ROW_COUNT FOUND"),
    "SEM001": ("sqlrf", "Nulls (empty string is NULL in Oracle)", "functions",
               "comparison NULL empty string"),
    "SEM002": ("sqlrf", "Nulls (empty string is NULL in Oracle)", "functions", "IS NULL comparison"),
    "SEM003": ("sqlrf", "SYSDATE function", "datetime", "clock_timestamp transaction start time"),
    "SEM004": ("sqlrf", "Datetime/interval arithmetic", "datetime", "date timestamp interval arithmetic"),
    "SEM005": ("lnpls", "SELECT INTO statement (NO_DATA_FOUND, TOO_MANY_ROWS)", "statements",
               "SELECT INTO STRICT"),
    "SEM006": ("sqlrf", "ROWID pseudocolumn", "ddl", "system columns ctid"),
    "SEM007": ("sqlrf", "ROWNUM pseudocolumn", "queries", "LIMIT OFFSET row_number window"),
    "SEM008": ("sqlrf", "INSTR function", "functions", "strpos position string functions"),
    "SEM009": ("sqlrf", "SUBSTR function", "functions", "substr string functions negative"),
    "SEM010": ("sqlrf", "Datetime format models (RR)", "formatting", "to_date template patterns"),
    "SEM011": ("sqlrf", "MERGE statement", "merge", "MERGE statement"),
    "SEM012": ("lnpls", "RAISE_APPLICATION_ERROR procedure", "errors", "RAISE EXCEPTION ERRCODE"),
    "SEM013": ("lnpls", "AUTONOMOUS_TRANSACTION pragma", "porting", "autonomous transaction dblink"),
    "SEM013A": ("lnpls", "AUTONOMOUS_TRANSACTION pragma", "porting", "autonomous transaction dblink"),
    "SEM014": ("sqlrf", "MONTHS_BETWEEN function", "datetime", "age interval months"),
    "SEM015": ("sqlrf", "Concatenation operator and NULL", "functions", "concat string NULL"),
    "SEM016": ("sqlrf", "Database object names and qualifiers", "ddl", "identifiers case folding"),
    "SEM017": ("lnpls", "COMMIT and ROLLBACK in PL/SQL", "transactions",
               "transaction management procedure COMMIT"),
    "SEM018": ("nlspg", "NLS_DATE_FORMAT", "formatting", "to_date format"),
    "SEM019": ("sqlrf", "CASE expressions", "functions", "CASE conditional expression"),
    "TYP001": ("sqlrf", "NUMBER data type (precision and scale)", "datatypes", "numeric precision scale"),
    "TYP002": ("sqlrf", "NUMBER data type", "datatypes", "floating point types numeric"),
    "TYP003": ("sqlrf", "DATE data type (includes time)", "datatypes", "date time types timestamp"),
    "TYP004": ("sqlrf", "CHAR data type (blank-padded)", "datatypes", "character types char padding"),
    "TYP005": ("nlspg", "Length semantics (BYTE vs CHAR)", "datatypes", "character types length"),
    "TYP006": ("sqlrf", "LONG data type", "datatypes", "text type"),
    "TYP007": ("sqlrf", "TIMESTAMP WITH LOCAL TIME ZONE", "datatypes", "timestamp with time zone"),
    "TYP008": ("lnpls", "%ROWTYPE attribute", "plpgsql", "row types record"),
    "PRF001": ("sqlrf", "COUNT function", "functions", "EXISTS subquery expressions"),
    "PRF002": ("sqlrf", "SELECT", "queries", "select list"),
    "PRF003": ("lnpls", "DETERMINISTIC clause", "volatility", "function volatility categories"),
    "PRF004": ("sqlrf", "NUMBER data type", "datatypes", "integer bigint numeric"),
    "PRF005": ("nlspg", "Linguistic sorting", "datatypes", "collation support"),
}

#: The exact PostgreSQL manual section behind each rule, by section title
#: (version prefix stripped). Read straight from the bundled manual, so the
#: citation is deterministic; search is only the fallback, because a ranked
#: search sent SEM005 to "CREATE TABLE AS" and SEM001 to composite values.
RULE_MANUAL_SECTIONS: Dict[str, str] = {
    "RES001": "8.3. Character Types",
    "RES002": "9.18.2. COALESCE",
    "RES003": "9.9.5. Current Date/Time",
    "RES005": "9.18.1. CASE",
    "RES006": "7.8.2. Recursive Queries",
    "RES007": "7.2.1.1. Joined Tables",
    "RES008": "7.4. Combining Queries (UNION, INTERSECT, EXCEPT)",
    "RES009": "9.18.1. CASE",
    "RES010": "41.13. Porting from Oracle PL/SQL",
    "RES011": "41.13. Porting from Oracle PL/SQL",
    "RES012": "41.5.4. Executing Dynamic Commands",
    "RES013": "41.9.1. Reporting Errors and Messages",
    "RES014": "41.13. Porting from Oracle PL/SQL",
    "RES015": "41.3.4. Row Types",
    "RES016": "8.1. Numeric Types",
    "RES017": "41.6.7. Looping through Arrays",
    "RES018": "41.6.7. Looping through Arrays",
    "RES019": "41.6.5. Simple Loops",
    "RES020": "41.6.1. Returning from a Function",
    "RES021": "7.8.2. Recursive Queries",
    "RES022": "9.9.5. Current Date/Time",
    "RES024": "8.1. Numeric Types",
    "RES025": "41.5.5. Obtaining the Result Status",
    "SEM001": "9.2. Comparison Functions and Operators",
    "SEM002": "9.2. Comparison Functions and Operators",
    "SEM003": "9.9.5. Current Date/Time",
    "SEM004": "9.9. Date/Time Functions and Operators",
    "SEM005": "41.5.3. Executing a Command with a Single-Row Result",
    "SEM006": "5.6. System Columns",
    "SEM007": "7.6. LIMIT and OFFSET",
    "SEM008": "9.4. String Functions and Operators",
    "SEM009": "9.4. String Functions and Operators",
    "SEM010": "9.8. Data Type Formatting Functions",
    "SEM011": "MERGE",
    "SEM012": "41.9.1. Reporting Errors and Messages",
    "SEM013": "41.13. Porting from Oracle PL/SQL",
    "SEM013A": "F.11. dblink — connect to other PostgreSQL databases",
    "SEM014": "9.9. Date/Time Functions and Operators",
    "SEM015": "9.4. String Functions and Operators",
    "SEM016": "4.1.1. Identifiers and Key Words",
    "SEM017": "41.8. Transaction Management",
    "SEM018": "9.8. Data Type Formatting Functions",
    "SEM019": "9.18.1. CASE",
    "TYP001": "8.1. Numeric Types",
    "TYP002": "8.1. Numeric Types",
    "TYP003": "8.5. Date/Time Types",
    "TYP004": "8.3. Character Types",
    "TYP005": "8.3. Character Types",
    "TYP006": "8.3. Character Types",
    "TYP007": "8.5. Date/Time Types",
    "TYP008": "41.3.4. Row Types",
    "PRF001": "9.24. Subquery Expressions",
    "PRF004": "8.1. Numeric Types",
}

#: Fallback by verifier category for rules not in the table (SYN*, new rules).
CATEGORY_REFERENCES = {
    "syntax": ("lnpls", "PL/SQL language fundamentals", "plpgsql", "PL/pgSQL structure"),
    "residual_oracle": ("lnpls", "PL/SQL language fundamentals", "porting", "porting from Oracle"),
    "unsupported": ("lnpls", "PL/SQL language fundamentals", "porting", "porting from Oracle"),
    "semantic": ("sqlrf", "SQL language basics", "porting", "porting from Oracle"),
    "type_fidelity": ("sqlrf", "Data types", "datatypes", "data types"),
    "performance": ("sqlrf", "SQL language basics", "plpgsql", "PL/pgSQL tips performance"),
}

BLOCKING = ("critical", "high")

#: Findings about speed, not correctness (an EXCEPTION block in a loop): the
#: object works as converted, so they are guidance and never block it.
ADVISORY_CATEGORIES = ("performance",)


def _blocks(f) -> bool:
    return f.severity.value in BLOCKING and f.category.value not in ADVISORY_CATEGORIES


@dataclass
class Reference:
    kind: str           # oracle | postgresql
    title: str
    url: str = ""
    locator: str = ""   # topic, or section/page of the manual
    excerpt: str = ""   # PostgreSQL manual text only (Oracle text is not shipped)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "title": self.title, "url": self.url,
                "locator": self.locator, "excerpt": self.excerpt}


@dataclass
class Guidance:
    rule_id: str
    severity: str
    problem: str
    fix: str
    line: int = 0
    snippet: str = ""
    blocking: bool = False
    references: List[Reference] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"rule_id": self.rule_id, "severity": self.severity, "problem": self.problem,
                "fix": self.fix, "line": self.line, "snippet": self.snippet,
                "blocking": self.blocking, "references": [r.to_dict() for r in self.references]}


STATUSES = ("converted", "auto_fixed", "ai_repaired", "needs_developer")


@dataclass
class ObjectOutcome:
    name: str
    kind: str
    oracle: str
    postgres: str
    status: str = "needs_developer"
    verifier_outcome: str = ""
    compile_error: str = ""
    steps: List[str] = field(default_factory=list)
    guidance: List[Guidance] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    @property
    def blocking(self) -> List[Guidance]:
        return [g for g in self.guidance if g.blocking]

    def to_dict(self) -> dict:
        return {"name": self.name, "kind": self.kind, "status": self.status,
                "verifier_outcome": self.verifier_outcome, "compile_error": self.compile_error,
                "postgres": self.postgres, "steps": list(self.steps),
                "warnings": list(self.warnings), "guidance": [g.to_dict() for g in self.guidance]}


@dataclass
class ConversionReport:
    outcomes: List[ObjectOutcome] = field(default_factory=list)
    sandbox: bool = False
    ai: bool = False

    def counts(self) -> Dict[str, int]:
        return {s: sum(1 for o in self.outcomes if o.status == s) for s in STATUSES}

    @property
    def accounted(self) -> bool:
        """Every object ended in exactly one known state."""
        return all(o.status in STATUSES for o in self.outcomes)

    def to_dict(self) -> dict:
        return {"counts": self.counts(), "total": len(self.outcomes),
                "accounted_for": self.accounted, "sandbox": self.sandbox, "ai": self.ai,
                "objects": [o.to_dict() for o in self.outcomes]}

    def render(self) -> str:
        c, n = self.counts(), len(self.outcomes)
        pct = (lambda k: f"{100 * c[k] / n:.0f}%") if n else (lambda k: "0%")
        lines = [f"Conversion report: {n} object(s), all accounted for" if self.accounted
                 else f"Conversion report: {n} object(s) - SOME UNACCOUNTED",
                 f"  converted        {c['converted']:>5}  {pct('converted')}",
                 f"  auto-fixed       {c['auto_fixed']:>5}  {pct('auto_fixed')}",
                 f"  AI-repaired      {c['ai_repaired']:>5}  {pct('ai_repaired')}   "
                 f"(compiled in the sandbox; review before applying)",
                 f"  needs developer  {c['needs_developer']:>5}  {pct('needs_developer')}   "
                 f"(guidance below)",
                 "  checks: " + ("compiled in a PostgreSQL sandbox" if self.sandbox
                                 else "verifier only - no compile check (no sandbox)")
                 + ("; AI repair on" if self.ai else "; AI repair off")]
        for o in self.outcomes:
            if o.status != "needs_developer" and not o.guidance:
                continue
            lines += ["", f"== {o.kind.upper()} {o.name}: {o.status}"
                          + (f" ({o.verifier_outcome})" if o.verifier_outcome else "")]
            if o.compile_error:
                lines.append(f"   PostgreSQL error: {o.compile_error.splitlines()[0][:200]}")
            for g in o.guidance:
                tag = "MUST FIX" if g.blocking else "note"
                lines.append(f"   [{tag}] {g.rule_id} ({g.severity}) {g.problem}")
                if g.line:
                    lines.append(f"      at line {g.line}: {g.snippet[:100]}")
                lines.append(f"      How to fix: {g.fix}")
                for r in g.references:
                    loc = f" - {r.locator}" if r.locator else ""
                    lines.append(f"      See: {r.title}{loc}" + (f" <{r.url}>" if r.url else ""))
        return "\n".join(lines)


# ── the agent ───────────────────────────────────────────────────────────────

Sandbox = Callable[[str], Optional[str]]


class ConversionAgent:
    """Convert, verify, fix, prove and explain every object in a script.

    ``kb``: a KnowledgeBase holding the PostgreSQL manual (for cited
    excerpts); None gives link-only references. ``sandbox``: compiles SQL in
    a rolled-back transaction, returning the error or None. ``provider``: a
    generative model for AI repair, used only together with a sandbox.
    """

    def __init__(self, *, kb=None, sandbox: Optional[Sandbox] = None, provider=None,
                 max_fix_passes: int = 2, max_ai_attempts: int = 2,
                 manual_excerpts: bool = True, target_schema: str = "public") -> None:
        self.kb = kb
        self.manual_excerpts = manual_excerpts
        self.sandbox = sandbox
        self.provider = provider
        self.max_fix_passes = max_fix_passes
        self.max_ai_attempts = max_ai_attempts
        #: schema the converted code targets (the sandbox's when compiling)
        self.target_schema = target_schema
        self._pg_cache: Dict[str, List[Reference]] = {}

    # references ------------------------------------------------------------

    def references_for(self, rule_id: str, category: str) -> List[Reference]:
        book, topic, page, query = RULE_REFERENCES.get(
            rule_id, CATEGORY_REFERENCES.get(category, CATEGORY_REFERENCES["semantic"]))
        title, url = ORACLE_BOOKS[book]
        refs = [Reference("oracle", title, url, topic)]
        ptitle, purl = PG_PAGES[page]
        manual: List[Reference] = []
        if self.manual_excerpts:
            manual = self._pinned_section(RULE_MANUAL_SECTIONS.get(rule_id, ""))
            if not manual and rule_id not in RULE_MANUAL_SECTIONS:
                manual = self._manual_passages(query)
        refs += manual or [Reference("postgresql", ptitle, purl)]
        return refs

    @staticmethod
    def _pinned_section(section: str) -> List[Reference]:
        if not section:
            return []
        doc = manual_sections().get(section)
        if doc is None:
            return []
        text = " ".join(doc.text.split())
        return [Reference("postgresql", f"PostgreSQL manual: {section}", "", doc.source, text[:400])]

    def _manual_passages(self, query: str, k: int = 1) -> List[Reference]:
        if self.kb is None:
            return []
        if query in self._pg_cache:
            return self._pg_cache[query]
        out: List[Reference] = []
        try:
            for r in self.kb.query(query, k=12):
                src = str(getattr(r, "source", ""))
                if src.startswith("PostgreSQL ") and "documentation" in src:
                    text = " ".join(str(getattr(r, "text", "")).split())
                    out.append(Reference("postgresql", str(getattr(r, "title", "")) or src,
                                         "", src, text[:400]))
                    if len(out) >= k:
                        break
        except Exception:
            out = []
        self._pg_cache[query] = out
        return out

    # per object ------------------------------------------------------------

    def convert_object(self, result) -> ObjectOutcome:
        """Run the pipeline on one object: a schema.code_plan.CodeUnit (the
        statements a migration creates) or a single transpiler result."""
        from schema.code_plan import CodeUnit
        if not isinstance(result, CodeUnit):
            result = CodeUnit(result.object_name or "block", result.object_type, result.original,
                              [result.converted] if result.converted.strip() else [],
                              warnings=list(result.warnings),
                              blockers=list(getattr(result, "blockers", []) or []))
        return self._convert_unit(result)

    def _convert_unit(self, unit) -> ObjectOutcome:
        from schema.conversion_verifier import ConversionVerifier, Remediator
        verifier = ConversionVerifier()
        statements = list(unit.statements)
        o = ObjectOutcome(unit.name, unit.kind, unit.oracle, unit.postgres,
                          warnings=list(unit.warnings) + list(unit.notes))
        o.steps.append("converted as the migration converts it")
        report = verifier.verify(o.oracle, o.postgres, o.name, o.kind)
        fixed = False
        # Auto-fixes rewrite one statement's text; an object the migration
        # creates as several statements (trigger function + trigger, a
        # package's routines) is checked as it is.
        for _ in range(self.max_fix_passes if len(statements) == 1 else 0):
            if not any(f.auto_fixable for f in report.findings):
                break
            res, new_report = Remediator().apply_and_reverify(
                o.oracle, o.postgres, report.findings, verifier, o.name, o.kind)
            if not res.changed or _blocking_count(new_report) > _blocking_count(report):
                break
            o.postgres, report, fixed = res.remediated, new_report, True
            statements = [res.remediated]
            o.steps.append("auto-fixed: " + "; ".join(res.applied))

        if self.sandbox is not None and statements:
            compile_unit = getattr(self.sandbox, "compile_unit", None)
            o.compile_error = (compile_unit(statements) if compile_unit
                               else self.sandbox(o.postgres)) or ""
            o.steps.append("compile check: " + ("failed" if o.compile_error else "passed"))

        blockers = list(unit.blockers)
        needs_work = bool(blockers or o.compile_error or _blocking_count(report))
        if needs_work and self.provider is not None and self.sandbox is not None:
            repaired = self._ai_repair(o, report)
            if repaired is not None:
                o.postgres, report = repaired
                o.compile_error, blockers = "", []
                o.status = "ai_repaired"
                needs_work = False

        o.verifier_outcome = report.outcome.value
        o.guidance = self._guidance(report, blockers, o.compile_error)
        if o.status != "ai_repaired":
            o.status = "needs_developer" if needs_work else ("auto_fixed" if fixed else "converted")
        return o

    def _ai_repair(self, o: ObjectOutcome, report):
        from ai.repair_agent import RepairAgent
        from schema.conversion_verifier import ConversionVerifier
        problem = o.compile_error or "\n".join(
            f"{f.rule_id}: {f.message} Fix: {f.remediation}"
            for f in report.findings if _blocks(f))
        r = RepairAgent(self.provider, self.kb, self.max_ai_attempts).repair(
            o.name.split(".")[-1], o.oracle, o.postgres, problem, self.sandbox)
        o.steps.append(f"AI repair: {r.status} after {len(r.attempts)} attempt(s)")
        if r.status != "repaired":
            return None
        new_report = ConversionVerifier().verify(o.oracle, r.sql, o.name, o.kind)
        if _blocking_count(new_report) > 0:
            o.steps.append("AI repair rejected: the verifier still finds blocking problems")
            return None
        o.steps.append("AI repair compiled in the sandbox and passed the verifier; review it")
        return r.sql, new_report

    def _guidance(self, report, blockers: Sequence[str], compile_error: str) -> List[Guidance]:
        out: List[Guidance] = []
        if compile_error:
            out.append(Guidance("PG-COMPILE", "critical",
                                f"PostgreSQL rejects the converted object: "
                                f"{compile_error.splitlines()[0][:300]}",
                                "Correct the statement PostgreSQL names; the notes below list "
                                "the Oracle constructs most likely responsible.",
                                blocking=True,
                                references=[Reference("postgresql", *PG_PAGES["porting"])]))
        for b in blockers:
            out.append(Guidance("CONV-BLOCKER", "critical", b,
                                "This construct has no automatic PL/pgSQL equivalent; rewrite "
                                "it by hand using the referenced pattern.", blocking=True,
                                references=self.references_for("", "unsupported")))
        seen = set()
        for f in sorted(report.findings, key=lambda f: _SEV_ORDER.get(f.severity.value, 9)):
            key = (f.rule_id, f.line)
            if key in seen:
                continue
            seen.add(key)
            out.append(Guidance(f.rule_id, f.severity.value, f.message, f.remediation, f.line,
                                f.snippet, _blocks(f),
                                self.references_for(f.rule_id, f.category.value)))
        return out

    # whole script ------------------------------------------------------------

    def convert(self, oracle_script: str) -> ConversionReport:
        """Convert every code object in the script the way a migration does
        (schema/code_plan.py: types, triggers, routines, packages with their
        cross-package context), then verify, compile and explain each."""
        from schema.code_plan import plan, split_oracle_script
        report = ConversionReport(sandbox=self.sandbox is not None,
                                  ai=self.provider is not None and self.sandbox is not None)
        objects, disabled = split_oracle_script(oracle_script)
        if not objects:
            # an anonymous block; tables, indexes and grants are not code
            if re.search(r"(?i)\b(?:BEGIN|DECLARE)\b", oracle_script or ""):
                return self._convert_blocks(oracle_script, report)
            return report
        schema = getattr(self.sandbox, "schema", None) or self.target_schema
        units = plan(objects, schema, disabled=disabled,
                     column_types=getattr(self.sandbox, "column_types", None),
                     column_resolver=getattr(self.sandbox, "column_resolver", None))
        for u in units:
            try:
                report.outcomes.append(self.convert_object(u))
            except Exception as exc:          # one bad object must not hide the rest
                o = ObjectOutcome(u.name, u.kind, u.oracle, u.postgres, status="needs_developer")
                o.guidance = [Guidance("AGENT-ERROR", "critical",
                                       f"The conversion agent failed on this object: {exc}",
                                       "Convert it by hand and report the failure.",
                                       blocking=True)]
                report.outcomes.append(o)
        return report

    def _convert_blocks(self, oracle_script: str, report: ConversionReport) -> ConversionReport:
        """Text with no named object (an anonymous block, a fragment)."""
        from schema.transpiler import BatchTranspiler
        for r in BatchTranspiler().transpile_file(normalize_source(oracle_script)):
            try:
                report.outcomes.append(self.convert_object(r))
            except Exception as exc:          # one bad object must not hide the rest
                o = ObjectOutcome(r.object_name or "block", r.object_type, r.original,
                                  r.converted, status="needs_developer")
                o.guidance = [Guidance("AGENT-ERROR", "critical",
                                       f"The conversion agent failed on this object: {exc}",
                                       "Convert it by hand and report the failure.",
                                       blocking=True)]
                report.outcomes.append(o)
        return report


_SEV_ORDER = {"critical": 0, "high": 1, "medium": 2, "low": 3, "info": 4}

class PgSandbox:
    """Compile checks on a real PostgreSQL that never persist anything.

    One transaction is opened and never committed: the Oracle-compatibility
    helpers are installed inside it, and each object is created under its own
    savepoint, rolled back right after. ``close()`` rolls the whole
    transaction back. Point ``schema`` at a schema holding the migrated tables
    and types (for example the target of a migration run): PostgreSQL
    resolves %ROWTYPE, %TYPE and argument types when a routine is created, so
    against an empty schema those references fail for reasons that are not
    conversion defects.
    """

    def __init__(self, dsn: str, schema: str = "dbm_agent_sandbox") -> None:
        import psycopg
        from ai.repair_agent import pg_sandbox
        from schema.compat_pack import install, search_path
        self.schema = schema
        self._conn = psycopg.connect(dsn, autocommit=False)
        cur = self._cur = self._conn.cursor()
        cur.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
        install(cur)
        cur.execute(f"SET LOCAL search_path TO {search_path(schema)}")
        cur.execute("SET LOCAL statement_timeout = '30s'")
        self._check = pg_sandbox(cur, search_path(schema), smoke=False)
        self._made: set = set()          # routines this run created: never dropped again
        #: the target tables' column types, for the type-aware repair a
        #: migration applies (schema/type_repair.py)
        try:
            from schema.type_repair import load_column_types
            self.column_types = load_column_types(cur, schema)
        except Exception:
            self.column_types = None
        #: t.c%TYPE in package records, from the same schema
        from schema.package_types import pg_column_resolver
        self.column_resolver = pg_column_resolver(cur, schema)

    def __call__(self, sql: str) -> Optional[str]:
        """Compile one candidate and roll it back (the AI repair loop)."""
        return self._check(sql)

    _ROUTINE = re.compile(r'(?is)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\s+'
                          r'(?:"?([\w$#]+)"?\s*\.\s*)?"?([\w$#]+)"?\s*\(')
    _TRIGGER = re.compile(r'(?is)^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:CONSTRAINT\s+)?TRIGGER\s+'
                          r'("?[\w$#]+"?)\s.*?\bON\s+((?:"[^"]+"|[\w$#]+)(?:\.(?:"[^"]+"|[\w$#]+))?)')
    _TYPE = re.compile(r'(?is)^\s*CREATE\s+(?:TYPE|DOMAIN)\s+(?:"?([\w$#]+)"?\s*\.\s*)?"?([\w$#]+)"?')

    def compile_unit(self, statements: List[str]) -> Optional[str]:
        """Create one object's statements, as the migration would, and keep
        them for the rest of the run, so objects that use it (a trigger and
        the package routine it calls, a routine and its type) compile as they
        would in the migration; the whole run is rolled back by close().
        A same-named object already in the schema (a sandbox pointed at a
        migrated schema) is dropped first, inside that transaction."""
        cur = self._cur
        cur.execute("SAVEPOINT unit")
        try:
            for st in statements:
                if self._skip_existing_type(cur, st):
                    continue
                self._make_room(cur, st)
                cur.execute(st)
            cur.execute("RELEASE SAVEPOINT unit")
            return None
        except Exception as exc:
            cur.execute("ROLLBACK TO SAVEPOINT unit")
            return str(exc).strip()

    def _make_room(self, cur, st: str) -> None:
        m = self._ROUTINE.match(st)
        if m:
            schema, name = (m.group(1) or self.schema), m.group(2).lower()
            if (schema, name) not in self._made:
                self._made.add((schema, name))
                cur.execute(
                    "SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n "
                    "ON n.oid = p.pronamespace WHERE n.nspname = %s AND p.proname = %s", (schema, name))
                for (sig,) in cur.fetchall():
                    cur.execute(f"DROP ROUTINE {sig} CASCADE")
            return
        m = self._TRIGGER.match(st)
        if m:
            cur.execute(f"DROP TRIGGER IF EXISTS {m.group(1)} ON {m.group(2)}")

    def _skip_existing_type(self, cur, st: str) -> bool:
        """A type already on the target is used as it is: dropping it would
        drop the table columns of that type for the rest of the run."""
        m = self._TYPE.match(st)
        if not m:
            return False
        cur.execute("SELECT 1 FROM pg_type t JOIN pg_namespace n ON n.oid = t.typnamespace "
                    "WHERE n.nspname = %s AND t.typname = %s",
                    (m.group(1) or self.schema, m.group(2).lower()))
        return cur.fetchone() is not None

    def close(self) -> None:
        try:
            self._conn.rollback()
        finally:
            self._conn.close()


_MANUAL: Optional[Dict[str, object]] = None


def manual_sections() -> Dict[str, object]:
    """The bundled PostgreSQL manual, keyed by section title without the
    version prefix ("41.8. Transaction Management"). Loaded once."""
    global _MANUAL
    if _MANUAL is None:
        try:
            from ai.copilot.kb import _postgres_doc_documents
            docs = _postgres_doc_documents()
        except Exception:
            docs = []
        _MANUAL = {}
        for d in docs:
            key = d.title.split(": ", 1)[1] if ": " in d.title else d.title
            _MANUAL.setdefault(key, d)
    return _MANUAL

_DICTIONARY_HEAD = None


def normalize_source(text: str) -> str:
    """Give dictionary-form source its CREATE header.

    Oracle's ALL_SOURCE / DBA_SOURCE store code without "CREATE OR REPLACE"
    ("TRIGGER trg_x AFTER INSERT ..."), and code exported from them keeps that
    form. The converter needs the header to recognise the object: without
    it a trigger was not rebuilt as a trigger function and stayed
    Oracle-shaped. The app's own reader adds the header the same way
    (ui/db_explorer.py)."""
    import re
    global _DICTIONARY_HEAD
    if _DICTIONARY_HEAD is None:
        _DICTIONARY_HEAD = re.compile(
            r"^(?:\s|--[^\n]*\n|/\*.*?\*/)*"
            r"(?=(?:EDITIONABLE\s+|NONEDITIONABLE\s+)?"
            r"(?:PROCEDURE|FUNCTION|PACKAGE\s+BODY|PACKAGE|TRIGGER|TYPE\s+BODY|TYPE)\s+[\w\"$#.]+)",
            re.IGNORECASE | re.DOTALL)
    m = _DICTIONARY_HEAD.match(text or "")
    if not m:
        return text
    return text[:m.end()] + "CREATE OR REPLACE " + text[m.end():]


def _blocking_count(report) -> int:
    return sum(1 for f in report.findings if _blocks(f))
