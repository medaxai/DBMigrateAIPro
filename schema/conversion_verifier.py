"""
Source-to-Target Conversion Verifier
====================================

Validates *converted* PostgreSQL / PL/pgSQL code against its *original* Oracle
implementation. Where the transpiler answers "what does this become?", the
verifier answers the question an enterprise migration actually has to sign off:

    "Is the converted code correct, complete, and behaviourally equivalent —
     and if not, exactly where, why, and what is the fix?"

Six independent analysis passes run over every object:

  1. SYNTAX          — will the target even parse / load?
  2. RESIDUAL        — Oracle constructs that survived untranslated
  3. STRUCTURAL      — logic dropped between source and target
  4. SEMANTIC        — code that loads and runs but behaves differently
  5. TYPE_FIDELITY   — precision / scale / domain drift
  6. PERFORMANCE     — constructs that are correct but pathological on PG

Every finding carries a severity, a confidence, a source line, and a concrete
remediation. Findings whose fix is deterministic are marked ``auto_fixable``
and can be applied by :class:`Remediator`.

Usage::

    from schema.transpiler import PLSQLTranspiler
    from schema.conversion_verifier import ConversionVerifier

    conv = PLSQLTranspiler().transpile(oracle_src)
    report = ConversionVerifier().verify(conv.original, conv.converted,
                                         object_name=conv.object_name,
                                         object_type=conv.object_type)
    print(report.summary())
    for f in report.findings:
        print(f.line, f.severity, f.message, "->", f.remediation)
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from enum import Enum
from typing import Callable, Iterable, Optional

# ── Taxonomy ──────────────────────────────────────────────────────────────────


class Severity(str, Enum):
    """How badly this hurts, ordered worst-first."""
    CRITICAL = "critical"   # will not load, or silently corrupts data
    HIGH = "high"           # wrong results / runtime failure on a live path
    MEDIUM = "medium"       # behavioural drift under specific inputs
    LOW = "low"             # cosmetic, stylistic, or defensive
    INFO = "info"           # informational only

    @property
    def rank(self) -> int:
        return _SEVERITY_RANK[self]


_SEVERITY_RANK = {
    Severity.CRITICAL: 0,
    Severity.HIGH: 1,
    Severity.MEDIUM: 2,
    Severity.LOW: 3,
    Severity.INFO: 4,
}


class Category(str, Enum):
    SYNTAX = "syntax"
    RESIDUAL = "residual_oracle"
    STRUCTURAL = "structural"
    SEMANTIC = "semantic"
    TYPE_FIDELITY = "type_fidelity"
    PERFORMANCE = "performance"
    UNSUPPORTED = "unsupported"


class Confidence(str, Enum):
    CERTAIN = "certain"     # deterministic — the construct is present
    LIKELY = "likely"       # pattern match, small false-positive surface
    POSSIBLE = "possible"   # heuristic, needs human eyes


class Outcome(str, Enum):
    """Per-object conversion verdict — the vendor-facing classification."""
    CLEAN = "converted_clean"
    CONVERTED_WITH_CHANGES = "converted_with_changes"
    NEEDS_REVIEW = "requires_manual_review"
    PARTIAL = "partially_converted"
    UNSUPPORTED = "unsupported"
    FAILED = "failed"


# ── Findings ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Fix:
    """A deterministic remediation, applied as a regex substitution."""
    description: str
    pattern: str
    replacement: str
    flags: int = re.IGNORECASE


@dataclass
class Finding:
    rule_id: str
    severity: Severity
    category: Category
    message: str
    remediation: str
    line: int = 0
    snippet: str = ""
    object_name: str = ""
    confidence: Confidence = Confidence.LIKELY
    fix: Optional[Fix] = None

    @property
    def auto_fixable(self) -> bool:
        return self.fix is not None

    def to_dict(self) -> dict:
        return {
            "rule_id": self.rule_id,
            "severity": self.severity.value,
            "category": self.category.value,
            "message": self.message,
            "remediation": self.remediation,
            "line": self.line,
            "snippet": self.snippet,
            "object_name": self.object_name,
            "confidence": self.confidence.value,
            "auto_fixable": self.auto_fixable,
        }


@dataclass
class VerificationReport:
    object_name: str = ""
    object_type: str = "unknown"
    findings: list[Finding] = field(default_factory=list)
    original_lines: int = 0
    converted_lines: int = 0

    # ── Counts ────────────────────────────────────────────────────────────

    def by_severity(self, sev: Severity) -> list[Finding]:
        return [f for f in self.findings if f.severity is sev]

    def by_category(self, cat: Category) -> list[Finding]:
        return [f for f in self.findings if f.category is cat]

    @property
    def critical(self) -> int:
        return len(self.by_severity(Severity.CRITICAL))

    @property
    def high(self) -> int:
        return len(self.by_severity(Severity.HIGH))

    @property
    def medium(self) -> int:
        return len(self.by_severity(Severity.MEDIUM))

    @property
    def auto_fixable(self) -> list[Finding]:
        return [f for f in self.findings if f.auto_fixable]

    # ── Verdict ───────────────────────────────────────────────────────────

    @property
    def outcome(self) -> Outcome:
        """
        Classify the object.

        UNSUPPORTED is tested before FAILED deliberately. When the source uses
        a construct PostgreSQL has no equivalent for — a package, an autonomous
        transaction — any syntax breakage in the output is a downstream symptom
        of that fact. Reporting "unsupported" tells the migration engineer why
        the object needs rewriting; reporting "failed" only tells them that it
        does.
        """
        if self.by_category(Category.UNSUPPORTED):
            return Outcome.UNSUPPORTED
        if self.by_category(Category.SYNTAX) and self.critical:
            return Outcome.FAILED
        if self.by_category(Category.RESIDUAL):
            return Outcome.PARTIAL
        if self.critical or self.high:
            return Outcome.NEEDS_REVIEW
        if self.medium:
            return Outcome.CONVERTED_WITH_CHANGES
        return Outcome.CLEAN

    @property
    def passed(self) -> bool:
        """True when the object is safe to deploy without human review."""
        return self.outcome in (Outcome.CLEAN, Outcome.CONVERTED_WITH_CHANGES)

    @property
    def requires_manual_intervention(self) -> bool:
        return self.outcome in (
            Outcome.FAILED, Outcome.UNSUPPORTED,
            Outcome.PARTIAL, Outcome.NEEDS_REVIEW,
        )

    # ── Rendering ─────────────────────────────────────────────────────────

    def sorted_findings(self) -> list[Finding]:
        return sorted(self.findings, key=lambda f: (f.severity.rank, f.line))

    def summary(self) -> str:
        name = self.object_name or "<anonymous>"
        lines = [
            f"Conversion verification — {self.object_type} {name}",
            f"  outcome : {self.outcome.value}",
            f"  findings: {len(self.findings)} "
            f"(critical={self.critical} high={self.high} medium={self.medium})",
        ]
        if self.auto_fixable:
            lines.append(f"  auto-fixable: {len(self.auto_fixable)}")
        for f in self.sorted_findings():
            lines.append(f"  [{f.severity.value.upper():8}] L{f.line:<4} "
                         f"{f.rule_id}: {f.message}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "object_name": self.object_name,
            "object_type": self.object_type,
            "outcome": self.outcome.value,
            "passed": self.passed,
            "original_lines": self.original_lines,
            "converted_lines": self.converted_lines,
            "counts": {
                "total": len(self.findings),
                "critical": self.critical,
                "high": self.high,
                "medium": self.medium,
                "auto_fixable": len(self.auto_fixable),
            },
            "findings": [f.to_dict() for f in self.sorted_findings()],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


# ── Lexical helpers ───────────────────────────────────────────────────────────


def mask_literals(src: str) -> str:
    """
    Blank out string-literal *contents* and comments, preserving every byte
    offset and newline so line numbers computed on the mask are valid for the
    original text.

    This is what keeps the rule engine from firing on words that merely appear
    inside a message string or a comment — the single largest source of false
    positives in regex-based SQL analysis.
    """
    out = list(src)
    i, n = 0, len(src)
    while i < n:
        c = src[i]
        # Single-quoted literal (Oracle/PG escape a quote by doubling it)
        if c == "'":
            j = i + 1
            while j < n:
                if src[j] == "'":
                    if j + 1 < n and src[j + 1] == "'":
                        j += 2
                        continue
                    break
                j += 1
            for k in range(i + 1, min(j, n)):
                if out[k] != "\n":
                    out[k] = " "
            i = j + 1
        # Quoted identifier — preserved, identifiers are semantically relevant
        elif c == '"':
            j = i + 1
            while j < n and src[j] != '"':
                j += 1
            i = j + 1
        # -- line comment
        elif c == "-" and i + 1 < n and src[i + 1] == "-":
            j = src.find("\n", i)
            j = n if j == -1 else j
            for k in range(i, j):
                out[k] = " "
            i = j
        # /* block comment */
        elif c == "/" and i + 1 < n and src[i + 1] == "*":
            j = src.find("*/", i + 2)
            j = n if j == -1 else j + 2
            for k in range(i, j):
                if out[k] != "\n":
                    out[k] = " "
            i = j
        else:
            i += 1
    return "".join(out)


def line_of(src: str, offset: int) -> int:
    """1-based line number for a byte offset."""
    return src.count("\n", 0, offset) + 1


def snippet_at(src: str, offset: int, width: int = 90) -> str:
    start = src.rfind("\n", 0, offset) + 1
    end = src.find("\n", offset)
    end = len(src) if end == -1 else end
    text = src[start:end].strip()
    return text[:width]


def strip_comments(src: str) -> str:
    """Remove comments entirely (used for structural counting)."""
    masked = mask_literals(src)
    return masked


# ── Declarative rule table ────────────────────────────────────────────────────


@dataclass(frozen=True)
class PatternRule:
    """A rule that fires on a regex match against masked source."""
    rule_id: str
    pattern: str
    severity: Severity
    category: Category
    message: str
    remediation: str
    confidence: Confidence = Confidence.LIKELY
    target: str = "converted"          # converted | original | both
    fix: Optional[Fix] = None
    flags: int = re.IGNORECASE
    # Only fire when this second pattern is ALSO present (or absent, if negated)
    requires: Optional[str] = None
    requires_absent: Optional[str] = None
    #: Only fire when the ORIGINAL (Oracle) text matches this — for rules
    #: about something the conversion did to a source construct.
    requires_in_original: Optional[str] = None
    #: Scan the unmasked text. Needed only by rules whose evidence lives inside
    #: a string literal — date/number format masks being the main case. Every
    #: other rule must stay on masked text to avoid firing on prose.
    raw: bool = False
    #: Skip the rule entirely when the CONVERTED text matches this — the
    #: construct was handled (e.g. an autonomous transaction turned into a
    #: dblink wrapper), so the source-side warning no longer applies.
    suppress_if_converted: Optional[str] = None


# ── 1. Residual Oracle constructs left in "converted" output ──────────────────

RESIDUAL_RULES: list[PatternRule] = [
    PatternRule(
        "RES001", r"\bVARCHAR2\s*\(", Severity.CRITICAL, Category.RESIDUAL,
        "VARCHAR2 survived into the converted output — PostgreSQL has no VARCHAR2 type",
        "Replace VARCHAR2(n) with VARCHAR(n) or TEXT.",
        Confidence.CERTAIN,
        fix=Fix("VARCHAR2 -> VARCHAR", r"\bVARCHAR2\b", "VARCHAR"),
    ),
    PatternRule(
        "RES002", r"\bNVL\s*\(", Severity.CRITICAL, Category.RESIDUAL,
        "NVL() left untranslated — not a PostgreSQL function",
        "Replace NVL(a, b) with COALESCE(a, b).",
        Confidence.CERTAIN,
        fix=Fix("NVL -> COALESCE", r"\bNVL\s*\(", "COALESCE("),
    ),
    PatternRule(
        "RES003", r"\bSYSDATE\b", Severity.CRITICAL, Category.RESIDUAL,
        "SYSDATE left untranslated — not a PostgreSQL keyword",
        "Use clock_timestamp() for per-call time, or CURRENT_TIMESTAMP for "
        "transaction-start time. See SEM003 for the semantic difference.",
        Confidence.CERTAIN,
        fix=Fix("SYSDATE -> clock_timestamp()", r"\bSYSDATE\b", "clock_timestamp()"),
    ),
    PatternRule(
        "RES004", r"\bFROM\s+DUAL\b", Severity.CRITICAL, Category.RESIDUAL,
        "FROM DUAL left untranslated — PostgreSQL has no DUAL table",
        "Drop the FROM clause entirely: SELECT expr; is valid in PostgreSQL.",
        Confidence.CERTAIN,
        fix=Fix("drop FROM DUAL", r"\s+FROM\s+DUAL\b", ""),
    ),
    PatternRule(
        # Oracle's DECODE takes 3+ arguments; decode(text, 'hex') with two is
        # PostgreSQL's own function (SYS_GUID() converts to it).
        "RES005", r"\bDECODE\s*\((?!(?:[^(),]|\((?:[^()]|\([^()]*\))*\))*,\s*'[^']*'\s*\))",
        Severity.CRITICAL, Category.RESIDUAL,
        "DECODE() left untranslated — not a PostgreSQL function",
        "Rewrite as CASE WHEN expr = search THEN result ... ELSE default END.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "RES006", r"\bCONNECT\s+BY\b", Severity.CRITICAL, Category.RESIDUAL,
        "CONNECT BY hierarchical query left untranslated",
        "Rewrite as WITH RECURSIVE. START WITH becomes the anchor member; "
        "CONNECT BY PRIOR becomes the recursive member's join condition.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "RES007", r"\(\s*\+\s*\)", Severity.CRITICAL, Category.RESIDUAL,
        "Oracle (+) outer-join operator left untranslated",
        "Rewrite using ANSI joins: t1.c = t2.c (+) becomes "
        "t1 LEFT JOIN t2 ON t1.c = t2.c.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "RES008", r"\bMINUS\b", Severity.HIGH, Category.RESIDUAL,
        "MINUS set operator left untranslated",
        "Replace MINUS with EXCEPT.",
        Confidence.CERTAIN,
        fix=Fix("MINUS -> EXCEPT", r"\bMINUS\b", "EXCEPT"),
    ),
    PatternRule(
        "RES009", r"\bNVL2\s*\(", Severity.HIGH, Category.RESIDUAL,
        "NVL2() left untranslated",
        "Replace NVL2(a, b, c) with CASE WHEN a IS NOT NULL THEN b ELSE c END.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        # The compatibility pack provides DBMS_PIPE, DBMS_ALERT, DBMS_AQ(ADM),
        # DBMS_SQL and DBMS_XMLGEN with Oracle's API (schema/compat_pack.py
        # _PACKAGES): calls to those are converted code, not leftovers.
        "RES010", r"\bDBMS_(?!(?:PIPE|ALERT|AQ|AQADM|SQL|XMLGEN|PARALLEL_EXECUTE)\s*\.)\w+\s*\.",
        Severity.HIGH, Category.RESIDUAL,
        "DBMS_* package call left in the converted body",
        "No DBMS_* packages exist in PostgreSQL. Map to the equivalent "
        "extension (pgcrypto, pg_cron, dblink) or application code.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        # UTL_FILE, UTL_HTTP and UTL_SMTP are in the compatibility pack.
        "RES011", r"\bUTL_(?!(?:FILE|HTTP|SMTP)\s*\.)\w+\s*\.", Severity.HIGH, Category.RESIDUAL,
        "UTL_* package call left in the converted body",
        "Map UTL_FILE to COPY/pg_read_file, UTL_HTTP to the http extension, "
        "UTL_SMTP to application code.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "RES012", r"\bEXECUTE\s+IMMEDIATE\b", Severity.HIGH, Category.RESIDUAL,
        "EXECUTE IMMEDIATE left untranslated",
        "PL/pgSQL uses bare EXECUTE for dynamic SQL.",
        Confidence.CERTAIN,
        fix=Fix("EXECUTE IMMEDIATE -> EXECUTE", r"\bEXECUTE\s+IMMEDIATE\b", "EXECUTE"),
    ),
    PatternRule(
        "RES013", r"\bRAISE_APPLICATION_ERROR\s*\(", Severity.HIGH, Category.RESIDUAL,
        "RAISE_APPLICATION_ERROR left untranslated",
        "Use RAISE EXCEPTION 'text' USING ERRCODE = '<sqlstate>'. See SEM012 "
        "about preserving the -20nnn error number.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "RES014", r"\bPRAGMA\b", Severity.HIGH, Category.RESIDUAL,
        "PRAGMA directive left in the converted body",
        "PL/pgSQL has no PRAGMA. Remove it and handle the intent explicitly.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        # Only where PL/pgSQL does not take it: a parameter (followed by
        # ",", ")" or DEFAULT) or a return type. A local variable declared
        # "v t%ROWTYPE;" is valid PL/pgSQL.
        "RES015", r"\bRETURNS\s+(?:SETOF\s+)?[\w.]+%ROWTYPE\b|\b[\w.]+%ROWTYPE(?=\s*(?:,|\)|\bDEFAULT\b))",
        Severity.HIGH, Category.RESIDUAL,
        "%ROWTYPE left untranslated",
        "PL/pgSQL supports table%ROWTYPE for local variables but not for "
        "parameter or return types — use RECORD or a composite type there.",
        Confidence.LIKELY,
    ),
    PatternRule(
        "RES016", r"\bNUMBER\s*(\(|\s|,|;|\))", Severity.HIGH, Category.RESIDUAL,
        "Oracle NUMBER type survived into the converted output",
        "Map to NUMERIC(p,s), or to INTEGER/BIGINT when scale is 0 — see PRF004.",
        Confidence.LIKELY,
        fix=Fix("NUMBER -> NUMERIC", r"\bNUMBER\b", "NUMERIC"),
    ),
    PatternRule(
        "RES017", r"\bBULK\s+COLLECT\b", Severity.HIGH, Category.UNSUPPORTED,
        "BULK COLLECT has no PL/pgSQL equivalent",
        "Use SELECT array_agg(col) INTO arr FROM ..., then FOREACH over the array.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "RES018", r"\bFORALL\b", Severity.HIGH, Category.UNSUPPORTED,
        "FORALL bulk DML has no PL/pgSQL equivalent",
        "Rewrite as a single set-based DML using unnest(array), which is faster "
        "than FORALL was on Oracle.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "RES019", r"\bGOTO\b", Severity.HIGH, Category.UNSUPPORTED,
        "GOTO is not supported in PL/pgSQL",
        "Restructure with loops, EXIT/CONTINUE labels, or an early RETURN.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "RES020", r"\bPIPE\s+ROW\b", Severity.HIGH, Category.UNSUPPORTED,
        "PIPE ROW has no PL/pgSQL equivalent",
        "Declare the function RETURNS SETOF <type> and use RETURN NEXT.",
        Confidence.CERTAIN,
        fix=Fix("PIPE ROW -> RETURN NEXT",
               r"\bPIPE\s+ROW\s*\(([^)]*)\)", r"RETURN NEXT \1"),
    ),
    PatternRule(
        "RES021", r"\bSTART\s+WITH\b", Severity.HIGH, Category.RESIDUAL,
        "START WITH clause left untranslated",
        "Becomes the non-recursive anchor SELECT of a WITH RECURSIVE query.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "RES022", r"\bSYSTIMESTAMP\b", Severity.HIGH, Category.RESIDUAL,
        "SYSTIMESTAMP left untranslated",
        "Use clock_timestamp() (per-call) or CURRENT_TIMESTAMP (transaction start).",
        Confidence.CERTAIN,
        fix=Fix("SYSTIMESTAMP -> clock_timestamp()",
               r"\bSYSTIMESTAMP\b", "clock_timestamp()"),
    ),
    PatternRule(
        "RES023", r"\bNOCOPY\b", Severity.MEDIUM, Category.RESIDUAL,
        "NOCOPY parameter hint left in the signature",
        "Remove it — PL/pgSQL has no equivalent hint and it is a syntax error.",
        Confidence.CERTAIN,
        fix=Fix("drop NOCOPY", r"\s*\bNOCOPY\b", ""),
    ),
    PatternRule(
        "RES024", r"\bPLS_INTEGER\b|\bBINARY_INTEGER\b|\bSIMPLE_INTEGER\b",
        Severity.MEDIUM, Category.RESIDUAL,
        "Oracle-only integer type left untranslated",
        "Replace with INTEGER.",
        Confidence.CERTAIN,
        fix=Fix("Oracle int types -> INTEGER",
               r"\b(PLS_INTEGER|BINARY_INTEGER|SIMPLE_INTEGER)\b", "INTEGER"),
    ),
    PatternRule(
        "RES025", r"\bSQL%ROWCOUNT\b|\bSQL%FOUND\b|\bSQL%NOTFOUND\b",
        Severity.HIGH, Category.RESIDUAL,
        "Implicit cursor attribute (SQL%…) left untranslated",
        "Use GET DIAGNOSTICS n = ROW_COUNT after the DML, or the FOUND variable.",
        Confidence.CERTAIN,
    ),
]


# ── 2. Semantic / behavioural divergence ──────────────────────────────────────

SEMANTIC_RULES: list[PatternRule] = [
    PatternRule(
        # ''::type is the converter's own typed empty value (EMPTY_BLOB() ->
        # ''::bytea), written on purpose.
        "SEM001", r"(?:=|<>|!=)\s*''(?!::)|''\s*=", Severity.HIGH, Category.SEMANTIC,
        "Comparison against an empty string — Oracle treats '' as NULL, "
        "PostgreSQL treats it as a real zero-length string",
        "On Oracle this predicate was never true (NULL comparison). On "
        "PostgreSQL it now matches empty strings. Decide deliberately: keep "
        "= '' for the new behaviour, or use IS NULL to preserve the old one.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "SEM002", r"\bIS\s+NULL\b", Severity.LOW, Category.SEMANTIC,
        "IS NULL check — rows that Oracle stored as NULL from an empty string "
        "will be stored as '' by PostgreSQL and will no longer match",
        "Where the column can receive empty strings from the application, use "
        "(col IS NULL OR col = '') during the transition period.",
        Confidence.POSSIBLE,
    ),
    PatternRule(
        "SEM003", r"\bCURRENT_TIMESTAMP\b|\bnow\s*\(\s*\)", Severity.MEDIUM,
        Category.SEMANTIC,
        "SYSDATE mapped to transaction-start time — Oracle SYSDATE advances on "
        "every call, CURRENT_TIMESTAMP/now() is frozen for the transaction",
        "Inside loops, long transactions, or when measuring elapsed time, use "
        "clock_timestamp() instead. For row audit stamps CURRENT_TIMESTAMP is "
        "usually the better choice — confirm which you want.",
        Confidence.POSSIBLE,
    ),
    PatternRule(
        "SEM004",
        # SYSDATE converts to date_trunc('second', LOCALTIMESTAMP | clock_timestamp()::timestamp);
        # literal contents are blanked before matching, hence '[^']*'
        r"(?:\b(?:CURRENT_TIMESTAMP|clock_timestamp\(\)|now\(\))|date_trunc\('[^']*', "
        r"(?:LOCALTIMESTAMP|clock_timestamp\(\)::timestamp)\))\s*[-+]\s*\d+(?!\s*\*)"
        r"(?!\s*\w*\s*INTERVAL)",
        Severity.HIGH, Category.SEMANTIC,
        "Bare integer arithmetic on a timestamp — Oracle DATE + 1 means "
        "'plus one day', PostgreSQL raises 'operator does not exist'",
        "Use CURRENT_TIMESTAMP + INTERVAL '1 day'.",
        Confidence.CERTAIN,
        fix=Fix("timestamp +/- n -> INTERVAL",
                r"(\bCURRENT_TIMESTAMP|\bclock_timestamp\(\)|\bnow\(\)|date_trunc\('[^']*', "
                r"(?:LOCALTIMESTAMP|clock_timestamp\(\)::timestamp)\))\s*([-+])\s*(\d+)\b",
                r"\1 \2 INTERVAL '\3 day'"),
    ),
    PatternRule(
        # Bounded by ';' so the match can never span statements, and the STRICT
        # test is inline so one compliant SELECT cannot mask a defective one.
        # The span may not cross into a DML statement or a LOOP either: in
        # "FOR r IN (SELECT ...) LOOP INSERT INTO t ..." there is no ';'
        # between the cursor's SELECT and the INSERT's INTO, and the unbounded
        # form reported a missing STRICT that was never there (210 of SCOTT's
        # objects). And it only fires where the row count can actually differ:
        # a SELECT with no FROM (Oracle's "... FROM DUAL", e.g. a sequence
        # fetch in a trigger) and an aggregate without GROUP BY both return
        # exactly one row, so STRICT changes nothing (184 SCOTT objects).
        "SEM005",
        r"\bSELECT\b"
        r"(?!\s+(?:(?:COALESCE|NVL)\s*\(\s*)?(?:COUNT|SUM|MIN|MAX|AVG)\s*\((?:(?!\bGROUP\s+BY\b)[^;])*(?:;|$))"
        r"(?:(?!\b(?:INSERT|UPDATE|DELETE|MERGE|LOOP)\b)[^;])*?"
        # (a SELECT from dblink(...) reads the one result row of a CALL made
        # in another session: the autonomous-transaction wrapper)
        # (dbms_sql.describe_columns*: the compatibility pack's one-row result)
        r"\bINTO\s+(?!STRICT\b)(?=[^;]*\bFROM\b)(?![^;]*\bFROM\s+(?:dblink|dbms_sql\s*\.\s*\w+)\s*\()",
        Severity.HIGH,
        Category.SEMANTIC,
        "SELECT ... INTO without STRICT — Oracle raises NO_DATA_FOUND for zero "
        "rows and TOO_MANY_ROWS for many; PL/pgSQL silently assigns NULL and "
        "silently keeps the first row",
        "Add STRICT (SELECT ... INTO STRICT v FROM ...) to preserve Oracle's "
        "exception behaviour, and keep the matching EXCEPTION handler.",
        Confidence.LIKELY,
    ),
    PatternRule(
        # not the converter's (tableoid, ctid) IN (SELECT tableoid, ctid ...)
        # for DELETE ... ROWNUM <= n: one statement, where a ctid is stable
        "SEM006", r"(?<!tableoid, )\bctid\b", Severity.HIGH, Category.SEMANTIC,
        "ROWID mapped to ctid — ctid is NOT stable: it changes on every UPDATE "
        "and on VACUUM FULL, whereas Oracle ROWID is stable for the row's life",
        "Never persist or compare ctid across statements. Use the primary key, "
        "or add a surrogate key column if the table has none.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "SEM007", r"\bROW_NUMBER\s*\(\s*\)\s*OVER\s*\(\s*\)", Severity.CRITICAL,
        Category.SEMANTIC,
        "ROWNUM rewritten as ROW_NUMBER() OVER () — window functions are not "
        "allowed in WHERE, and this changes filter semantics",
        "For row limiting use LIMIT n. Note Oracle applied ROWNUM *before* "
        "ORDER BY while LIMIT applies after, so the rows selected may differ.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "SEM008", r"\bPOSITION\s*\([^)]*,[^)]*\)", Severity.CRITICAL,
        Category.SEMANTIC,
        "INSTR() mapped to POSITION() with comma arguments — POSITION takes "
        "POSITION(substring IN string) and the operand order is reversed",
        "Use POSITION(sub IN str), or strpos(str, sub) which keeps Oracle's "
        "argument order. INSTR with 3 or 4 arguments needs a custom function.",
        Confidence.CERTAIN,
        fix=Fix("POSITION(a,b) -> strpos(a,b)",
                r"\bPOSITION\s*\(\s*([^,()]+?)\s*,\s*([^,()]+?)\s*\)",
                r"strpos(\1, \2)"),
    ),
    PatternRule(
        "SEM009", r"\bSUBSTR(?:ING)?\s*\(\s*[^,]+,\s*-\s*\d+", Severity.HIGH,
        Category.SEMANTIC,
        "SUBSTR with a negative start position — Oracle counts back from the "
        "end of the string, PostgreSQL does not",
        "Oracle SUBSTR(s, -3) means the last 3 characters: use right(s, 3). "
        "For SUBSTR(s, -n, len) use substr(s, length(s) + 1 - n, len).",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "SEM010", r"'[^']*\b(RR|RRRR)\b[^']*'", Severity.MEDIUM, Category.SEMANTIC,
        "Oracle RR/RRRR year format mask — PostgreSQL to_char/to_date do not "
        "support RR century-rounding",
        "Replace RR/RRRR with YY/YYYY and confirm the century handling of any "
        "two-digit year data before cutover.",
        Confidence.CERTAIN,
        target="both",
        raw=True,
    ),
    PatternRule(
        # DECODE(a, s1, r1, s2, r2, d) rewritten naively becomes
        # CASE WHEN (a, s1, r1, ...) — a row constructor, not a predicate.
        "SEM019", r"\bCASE\s+WHEN\s*\([^()]*,[^()]*,[^()]*\)", Severity.CRITICAL,
        Category.SYNTAX,
        "Malformed CASE — the WHEN predicate is a comma-separated list, which "
        "parses as a row constructor and cannot be a boolean condition",
        "This is an incompletely rewritten DECODE. Expand it explicitly: "
        "CASE expr WHEN search1 THEN result1 WHEN search2 THEN result2 "
        "ELSE default END.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "SEM011", r"\bMERGE\s+INTO\b", Severity.MEDIUM, Category.SEMANTIC,
        "MERGE statement — available only from PostgreSQL 15, and its "
        "concurrency behaviour differs from Oracle's",
        "On PG 15+ keep MERGE. Below 15 use INSERT ... ON CONFLICT DO UPDATE, "
        "which is also safer under concurrency.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        # Scoped to the single RAISE statement so a compliant one elsewhere in
        # the body cannot suppress the finding.
        "SEM012", r"\bRAISE\s+EXCEPTION\b(?:(?!\bERRCODE\b)[^;])*;",
        Severity.MEDIUM, Category.SEMANTIC,
        "RAISE EXCEPTION without ERRCODE — the Oracle -20nnn error number is "
        "lost, so callers matching on SQLCODE will stop working",
        "Add USING ERRCODE = 'P0001' (or a dedicated SQLSTATE per business "
        "error) and keep a documented number-to-SQLSTATE map.",
        Confidence.LIKELY,
    ),
    PatternRule(
        "SEM013", r"\bAUTONOMOUS_TRANSACTION\b", Severity.HIGH, Category.UNSUPPORTED,
        "Autonomous transactions have no PostgreSQL equivalent",
        "Use dblink to open an independent connection, or move the "
        "commit-independently work (typically audit logging) out of the "
        "transaction path.",
        Confidence.CERTAIN,
        target="both",
        suppress_if_converted=r"\bdbm_atx_open\s*\(",
    ),
    PatternRule(
        "SEM013A", r"\bdbm_atx_open\s*\(", Severity.LOW, Category.SEMANTIC,
        "Autonomous transaction converted: the body runs in a second session "
        "through dblink (one connection per call)",
        "Install the dblink extension on the target. If the second session "
        "needs a password (managed services), create a dblink foreign server "
        "with a user mapping and set dbmigrate.atx_conn to its name "
        "(ALTER DATABASE ... SET dbmigrate.atx_conn = 'server_name'). Avoid "
        "calling it in tight loops.",
        Confidence.CERTAIN,
    ),
    PatternRule(
        "SEM014", r"\bMONTHS_BETWEEN\b|EXTRACT\s*\(\s*YEAR\s+FROM\s+AGE",
        Severity.MEDIUM, Category.SEMANTIC,
        "MONTHS_BETWEEN emulation — Oracle returns a fractional month count "
        "(31-day basis); an AGE-based rewrite truncates the fractional part",
        "If callers depend on the fraction, implement MONTHS_BETWEEN as a "
        "user-defined function rather than an inline AGE expression.",
        Confidence.LIKELY,
    ),
    PatternRule(
        "SEM015", r"\|\|", Severity.LOW, Category.SEMANTIC,
        "String concatenation — Oracle treats NULL as an empty string, "
        "PostgreSQL propagates NULL so the whole expression becomes NULL",
        "Wrap nullable operands: COALESCE(col, '') || suffix, or use "
        "concat(a, b) which ignores NULLs like Oracle does.",
        Confidence.POSSIBLE,
    ),
    PatternRule(
        "SEM016", r'"[A-Z_][A-Z0-9_]*"', Severity.MEDIUM, Category.SEMANTIC,
        "Quoted upper-case identifier — PostgreSQL folds unquoted names to "
        "lower case, so this name must now be quoted everywhere it appears",
        "Prefer unquoted lower-case identifiers throughout the target schema. "
        "Mixing quoted upper-case DDL with unquoted application SQL is the "
        "single most common post-migration failure.",
        Confidence.LIKELY,
        target="converted",
    ),
    # SEM017 (transaction control) is a structural check: whether COMMIT is
    # legal depends on the kind of routine it sits in. See
    # ConversionVerifier._check_transaction_control.
    PatternRule(
        "SEM018", r"\bTO_DATE\s*\(\s*[A-Za-z_][\w.]*\s*\)", Severity.MEDIUM,
        Category.SEMANTIC,
        "TO_DATE() with a single argument — Oracle applies NLS_DATE_FORMAT, "
        "PostgreSQL requires an explicit format string",
        "Supply the format mask explicitly: TO_DATE(col, 'YYYY-MM-DD').",
        Confidence.LIKELY,
    ),
]


# ── 3. Type fidelity ──────────────────────────────────────────────────────────

TYPE_RULES: list[PatternRule] = [
    PatternRule(
        "TYP001", r"\bNUMERIC\b(?!\s*\()", Severity.MEDIUM, Category.TYPE_FIDELITY,
        "Unconstrained NUMERIC — no precision or scale carried over",
        "Unbounded numeric is stored as a variable-length decimal and is far "
        "slower than a fixed integer type. Carry Oracle's precision across, or "
        "map NUMBER(p,0) to INTEGER/BIGINT.",
        Confidence.LIKELY,
    ),
    PatternRule(
        "TYP002", r"\bDOUBLE\s+PRECISION\b|\bREAL\b", Severity.HIGH,
        Category.TYPE_FIDELITY,
        "Oracle NUMBER mapped to a binary float type — exact decimal values "
        "become approximate and monetary sums will drift",
        "Use NUMERIC(p,s) for any value that must stay exact. Reserve "
        "REAL/DOUBLE PRECISION for BINARY_FLOAT/BINARY_DOUBLE columns.",
        Confidence.POSSIBLE,
        # the source's own BINARY_FLOAT / BINARY_DOUBLE map to exactly these
        requires_in_original=r"\A(?![\s\S]*\bBINARY_(?:FLOAT|DOUBLE)\b)",
    ),
    PatternRule(
        # not a date literal (DATE '1970-01-01'), which is a value, not a type
        "TYP003", r"\bDATE\b(?!\s*')", Severity.HIGH, Category.TYPE_FIDELITY,
        "Oracle DATE mapped to PostgreSQL DATE — Oracle DATE carries a time "
        "component to the second, PostgreSQL DATE does not, so the time is lost",
        "Map Oracle DATE to TIMESTAMP(0). Use DATE only where the source is "
        "provably midnight-only.",
        Confidence.LIKELY,
        target="converted",
    ),
    PatternRule(
        "TYP004", r"\bCHAR\s*\(\s*\d+\s*\)", Severity.MEDIUM, Category.TYPE_FIDELITY,
        "Fixed-length CHAR retained — values are blank-padded and comparison "
        "ignores trailing spaces, which differs from VARCHAR comparison",
        "Prefer VARCHAR/TEXT unless the fixed width is a genuine business rule. "
        "PostgreSQL gains no storage benefit from CHAR.",
        Confidence.LIKELY,
    ),
    PatternRule(
        "TYP005", r"\bVARCHAR\s*\(\s*\d+\s+BYTE\s*\)", Severity.HIGH,
        Category.TYPE_FIDELITY,
        "BYTE length semantics — Oracle VARCHAR2(n BYTE) limits bytes, "
        "PostgreSQL VARCHAR(n) limits characters",
        "For multi-byte data the effective limit changes. Size the PostgreSQL "
        "column in characters, or use TEXT with a CHECK constraint on "
        "octet_length().",
        Confidence.CERTAIN,
        target="both",
    ),
    PatternRule(
        "TYP006", r"\bLONG\b(?!\s+RAW)", Severity.HIGH, Category.TYPE_FIDELITY,
        "Oracle LONG column — deprecated, 2 GB limit, one per table",
        "Map to TEXT. If the source is LONG RAW, map to BYTEA.",
        Confidence.LIKELY,
        target="both",
    ),
    PatternRule(
        "TYP007", r"\bTIMESTAMP\s+WITH\s+LOCAL\s+TIME\s+ZONE\b", Severity.HIGH,
        Category.TYPE_FIDELITY,
        "TIMESTAMP WITH LOCAL TIME ZONE has no PostgreSQL equivalent",
        "Use TIMESTAMPTZ and set the session TimeZone. Note the normalisation "
        "rules differ: Oracle stores in DB time zone, PostgreSQL stores UTC.",
        Confidence.CERTAIN,
        target="both",
    ),
    PatternRule(
        "TYP008", r"\bRECORD\b", Severity.MEDIUM, Category.TYPE_FIDELITY,
        "%ROWTYPE flattened to RECORD — field types are no longer checked at "
        "compile time and RECORD is not allowed as a parameter or return type",
        "Declare the variable as table_name%ROWTYPE (valid for locals), or "
        "create a composite type mirroring the source table.",
        Confidence.LIKELY,
        # Only about a %ROWTYPE the source had. A RECORD declared for a
        # cursor-FOR loop variable — implicit in Oracle, required by
        # PL/pgSQL — flattens nothing, and was reported as if it did.
        requires_in_original=r"%ROWTYPE",
    ),
]


# ── 4. Performance risk on the target ─────────────────────────────────────────

PERF_RULES: list[PatternRule] = [
    PatternRule(
        "PRF001", r"\bCOUNT\s*\(\s*\*\s*\)", Severity.MEDIUM, Category.PERFORMANCE,
        "COUNT(*) used for an existence test — PostgreSQL has no covering "
        "index-only shortcut for this and scans the whole table",
        "Replace with an EXISTS / PERFORM 1 ... LIMIT 1 test.",
        Confidence.POSSIBLE,
    ),
    PatternRule(
        "PRF002", r"\bSELECT\s+\*\s+FROM\b", Severity.LOW, Category.PERFORMANCE,
        "SELECT * inside a routine — every added column widens the row fetched "
        "and can silently break INTO assignments",
        "Name the columns explicitly.",
        Confidence.LIKELY,
    ),
    PatternRule(
        # Match the header only (CREATE FUNCTION … AS) and require that no
        # volatility marker appears within it, so the check is per-routine.
        "PRF003",
        # A trigger function is excluded deliberately: it is always VOLATILE by
        # nature, can never appear in an index expression, and is not callable
        # from a query — so every part of this finding's rationale is moot and
        # flagging it is noise.
        r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\b"
        r"(?:(?!\b(?:IMMUTABLE|STABLE|VOLATILE)\b)(?!\bRETURNS\s+trigger\b)[\s\S])*?\bAS\b",
        Severity.MEDIUM, Category.PERFORMANCE,
        "Function has no volatility marker, so PostgreSQL assumes VOLATILE — "
        "it cannot be used in an index expression, is re-evaluated per row, "
        "and blocks parallel plans",
        "Add IMMUTABLE (pure, matches Oracle DETERMINISTIC), STABLE (reads the "
        "database but no writes), or leave VOLATILE deliberately. Add PARALLEL "
        "SAFE where applicable.",
        Confidence.LIKELY,
    ),
    PatternRule(
        "PRF004", r"\bNUMERIC\s*\(\s*\d+\s*,\s*0\s*\)", Severity.MEDIUM,
        Category.PERFORMANCE,
        "NUMBER(p,0) mapped to NUMERIC — integer keys stored as variable-length "
        "decimals are materially slower to compare, join, and index",
        "Map NUMBER(1-9,0) to INTEGER and NUMBER(10-18,0) to BIGINT.",
        Confidence.CERTAIN,
        fix=None,
    ),
    PatternRule(
        "PRF005", r"\bORDER\s+BY\b", Severity.LOW, Category.PERFORMANCE,
        "ORDER BY on text — sort order follows the database collation, which "
        "will not match Oracle's NLS_SORT",
        "Confirm the target collation. Consider COLLATE \"C\" for pure "
        "byte-order sorting, which is also substantially faster.",
        Confidence.POSSIBLE,
        requires=r"\bORDER\s+BY\s+\w*(?:name|text|desc|code|title|label)\w*\b",
    ),
]


ALL_PATTERN_RULES: list[PatternRule] = (
    RESIDUAL_RULES + SEMANTIC_RULES + TYPE_RULES + PERF_RULES
)

RULES_BY_ID: dict[str, PatternRule] = {r.rule_id: r for r in ALL_PATTERN_RULES}


# ── Verifier ──────────────────────────────────────────────────────────────────


class ConversionVerifier:
    """
    Compare an Oracle source object with its converted PostgreSQL form and
    report every way the conversion could bite in production.

    The verifier is deliberately stateless and dependency-free so it can run
    inside CI, inside the desktop UI, and inside the regression harness without
    a database connection.
    """

    #: Rules suppressed by default because they are advisory rather than
    #: defect-finding. Enable with ``ConversionVerifier(advisory=True)``.
    ADVISORY_RULES = {"SEM002", "SEM015", "PRF001", "PRF002", "PRF005", "SEM016"}

    def __init__(
        self,
        rules: Optional[Iterable[PatternRule]] = None,
        advisory: bool = False,
        min_severity: Severity = Severity.INFO,
    ) -> None:
        self.rules = list(rules) if rules is not None else list(ALL_PATTERN_RULES)
        self.advisory = advisory
        self.min_severity = min_severity

    # ── Entry point ───────────────────────────────────────────────────────

    def verify(
        self,
        original: str,
        converted: str,
        object_name: str = "",
        object_type: str = "unknown",
    ) -> VerificationReport:
        report = VerificationReport(
            object_name=object_name,
            object_type=object_type,
            original_lines=original.count("\n") + 1 if original else 0,
            converted_lines=converted.count("\n") + 1 if converted else 0,
        )

        if not converted or not converted.strip():
            report.findings.append(Finding(
                rule_id="SYN000",
                severity=Severity.CRITICAL,
                category=Category.SYNTAX,
                message="Conversion produced no output",
                remediation="The object must be converted manually.",
                object_name=object_name,
                confidence=Confidence.CERTAIN,
            ))
            return report

        masked_conv = mask_literals(converted)
        masked_orig = mask_literals(original or "")

        self._run_pattern_rules(report, original, masked_orig,
                                converted, masked_conv, object_name)
        self._check_syntax(report, converted, masked_conv, object_name)
        self._check_broken_inline_comments(report, converted, object_name)
        self._check_converter_markers(report, converted, object_name)
        self._check_structural_fidelity(report, masked_orig, masked_conv, object_name)
        self._check_routine_shape(report, converted, masked_conv,
                                  object_type, object_name)
        self._check_exception_in_loop(report, converted, masked_conv, object_name)
        self._check_row_by_row_dml(report, converted, masked_conv, object_name)
        self._check_transaction_control(report, masked_conv, object_name)

        report.findings = self._filter(report.findings)
        return report

    # ── Pass 1: declarative rules ─────────────────────────────────────────

    def _run_pattern_rules(
        self, report: VerificationReport,
        original: str, masked_orig: str,
        converted: str, masked_conv: str,
        object_name: str,
    ) -> None:
        for rule in self.rules:
            if rule.suppress_if_converted and re.search(
                    rule.suppress_if_converted, masked_conv or converted or "", rule.flags):
                continue
            targets: list[tuple[str, str]] = []
            if rule.target in ("converted", "both"):
                targets.append((converted, masked_conv))
            if rule.target in ("original", "both"):
                targets.append((original, masked_orig))

            seen_lines: set[int] = set()
            for raw, masked in targets:
                if rule.raw:
                    masked = raw          # evidence lives inside a literal
                if not masked:
                    continue
                if rule.requires and not re.search(rule.requires, masked, rule.flags):
                    continue
                if rule.requires_absent and re.search(
                        rule.requires_absent, masked, rule.flags):
                    continue
                if rule.requires_in_original and not re.search(
                        rule.requires_in_original, masked_orig or "", rule.flags):
                    continue
                for m in re.finditer(rule.pattern, masked, rule.flags):
                    ln = line_of(masked, m.start())
                    if ln in seen_lines:
                        continue          # one finding per rule per line
                    seen_lines.add(ln)
                    report.findings.append(Finding(
                        rule_id=rule.rule_id,
                        severity=rule.severity,
                        category=rule.category,
                        message=rule.message,
                        remediation=rule.remediation,
                        line=ln,
                        snippet=snippet_at(raw, m.start()),
                        object_name=object_name,
                        confidence=rule.confidence,
                        fix=rule.fix,
                    ))

    # ── Pass 2: syntax ────────────────────────────────────────────────────

    def _check_syntax(
        self, report: VerificationReport, converted: str,
        masked: str, object_name: str,
    ) -> None:
        def add(rule_id, sev, msg, fix_hint, line=0, conf=Confidence.CERTAIN):
            report.findings.append(Finding(
                rule_id=rule_id, severity=sev, category=Category.SYNTAX,
                message=msg, remediation=fix_hint, line=line,
                object_name=object_name, confidence=conf,
            ))

        # Parenthesis balance
        depth = 0
        bad_at = -1
        for i, ch in enumerate(masked):
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth < 0 and bad_at < 0:
                    bad_at = i
                    break
        if bad_at >= 0:
            add("SYN001", Severity.CRITICAL,
                "Unbalanced parentheses — a closing parenthesis has no opener",
                "Usually caused by a transform that injected text mid-expression. "
                "Re-check the generated line.",
                line_of(masked, bad_at))
        elif depth > 0:
            add("SYN002", Severity.CRITICAL,
                f"Unbalanced parentheses — {depth} opener(s) never closed",
                "Re-check the generated expression; a transform likely dropped "
                "a closing parenthesis.")

        # Dollar-quote balance
        dollar = len(re.findall(r"\$\$", masked))
        if dollar % 2 != 0:
            add("SYN003", Severity.CRITICAL,
                f"Unbalanced dollar quoting — {dollar} '$$' delimiter(s) found",
                "A PL/pgSQL body must open and close with matching $$ (or a "
                "tagged delimiter such as $func$).")

        # BEGIN / END balance
        begins = len(re.findall(r"\bBEGIN\b", masked, re.IGNORECASE))
        ends = len(re.findall(r"\bEND\b(?!\s+(?:IF|LOOP|CASE))", masked, re.IGNORECASE))
        # CASE ... END and IF ... END IF are matched by the negative lookahead;
        # bare CASE expressions still contribute an END, so allow ends >= begins.
        if begins > ends:
            add("SYN004", Severity.CRITICAL,
                f"Unbalanced block structure — {begins} BEGIN vs {ends} END",
                "Every BEGIN needs a matching END;.")

        # LANGUAGE clause on a routine with a body
        if re.search(r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\b",
                     masked, re.IGNORECASE):
            if not re.search(r"\bLANGUAGE\s+\w+", masked, re.IGNORECASE):
                add("SYN005", Severity.CRITICAL,
                    "CREATE FUNCTION/PROCEDURE without a LANGUAGE clause",
                    "Add LANGUAGE plpgsql (or LANGUAGE sql for a single "
                    "statement body).")
            if "$$" not in masked and not re.search(r"\$\w+\$", masked):
                add("SYN006", Severity.CRITICAL,
                    "Routine body is not dollar-quoted",
                    "Wrap the body in $$ ... $$ so quotes inside it do not "
                    "terminate the string.")

        # Oracle 'IS'/'AS' routine header that never became a PG body
        if re.search(r"\)\s+(?:IS|AS)\s*\n\s*(?:DECLARE\b|BEGIN\b|\w+\s+\w+\s*;)",
                     masked, re.IGNORECASE):
            m = re.search(r"\)\s+(?:IS|AS)\s*\n", masked, re.IGNORECASE)
            add("SYN007", Severity.CRITICAL,
                "Oracle routine header (') IS/AS') was not rewritten into a "
                "PostgreSQL body",
                "Expected: ) RETURNS <type> LANGUAGE plpgsql AS $$ ... $$;",
                line_of(masked, m.start()) if m else 0)

        # Declarations between the body delimiter and BEGIN without DECLARE.
        # Oracle names the declaration section implicitly after IS/AS; PL/pgSQL
        # requires the DECLARE keyword, and omitting it is a compile error.
        body = re.search(r"\$\$(.*?)\bBEGIN\b", masked, re.IGNORECASE | re.DOTALL)
        if body:
            head = body.group(1)
            if not re.search(r"\bDECLARE\b", head, re.IGNORECASE) and re.search(
                    r"^\s*\w+\s+[\w.%()\s,]+;\s*$", head, re.IGNORECASE | re.MULTILINE):
                add("SYN008", Severity.CRITICAL,
                    "Declaration section is missing the DECLARE keyword — "
                    "variables are declared between $$ and BEGIN with no DECLARE",
                    "Insert DECLARE immediately after the opening $$. Oracle "
                    "implies the declaration section after IS/AS; PL/pgSQL does "
                    "not.",
                    line_of(masked, body.start(1)))

    # ── Pass 3: transforms that broke the statement ───────────────────────

    def _check_broken_inline_comments(
        self, report: VerificationReport, converted: str, object_name: str,
    ) -> None:
        """
        A '--' comment injected into the middle of an expression comments out
        the remainder of the line — including any closing parenthesis. This is
        the classic failure mode of regex transpilers and it always produces
        code that will not compile.
        """
        for idx, raw_line in enumerate(converted.split("\n"), start=1):
            pos = raw_line.find("--")
            if pos <= 0:
                continue
            before = mask_literals(raw_line[:pos])
            # Unclosed '(' before the comment means the statement is severed.
            if before.count("(") > before.count(")"):
                report.findings.append(Finding(
                    rule_id="SYN010",
                    severity=Severity.CRITICAL,
                    category=Category.SYNTAX,
                    message="Inline comment injected inside an open expression — "
                            "everything after '--' on this line is commented out, "
                            "including the closing parenthesis",
                    remediation="Move the note to its own line above the "
                                "statement, or complete the expression first.",
                    line=idx,
                    snippet=raw_line.strip()[:90],
                    object_name=object_name,
                    confidence=Confidence.CERTAIN,
                ))

    #: Phrases a converter leaves behind when it could not finish a rewrite.
    #: Deliberately narrow — these are machine-generated shapes, not the kind
    #: of prose a developer writes in a hand-authored comment.
    MARKER_PHRASES = re.compile(
        r"(convert\s+to\b"
        r"|not\s+(?:supported\s+)?in\s+(?:PG|PostgreSQL)\b"
        r"|not\s+supported\b"
        r"|check\s+manually\b"
        r"|manual(?:ly)?\s+review\b"
        r"|review\s+(?:array|logic|manually)\b"
        r"|use\s+custom\s+function\b"
        r"|removed\s*\("
        r"|\bremoved\b\s*$"
        r"|\bTODO\b|\bFIXME\b"
        r"|^\s*WARNING:)",
        re.IGNORECASE | re.MULTILINE,
    )

    def _check_converter_markers(
        self, report: VerificationReport, converted: str, object_name: str,
    ) -> None:
        """
        Detect TODO markers the converter itself emitted. A marker is a written
        admission that the rewrite is incomplete at that point, so the object
        cannot be classified as fully converted no matter how it parses.
        """
        seen_lines: set[int] = set()
        for m in re.finditer(r"--[^\n]*|/\*.*?\*/", converted, re.DOTALL):
            text = m.group(0)
            hit = self.MARKER_PHRASES.search(text)
            if not hit:
                continue
            ln = line_of(converted, m.start())
            if ln in seen_lines:
                continue
            seen_lines.add(ln)
            report.findings.append(Finding(
                rule_id="RES026",
                severity=Severity.HIGH,
                category=Category.RESIDUAL,
                message="Converter left an unfinished-conversion marker in the "
                        "output — the rewrite is incomplete at this point",
                remediation="Complete the rewrite the marker describes, then "
                            "delete the marker. Objects carrying markers must "
                            "not be promoted as automatically converted.",
                line=ln,
                snippet=text.strip().replace("\n", " ")[:90],
                object_name=object_name,
                confidence=Confidence.LIKELY,
            ))

    # ── Pass 4: structural fidelity ───────────────────────────────────────

    #: (label, regex) pairs counted on both sides
    STRUCTURE_PROBES: list[tuple[str, str]] = [
        # $IF is conditional compilation, resolved during conversion
        ("IF branch", r"(?<![$\w])IF\b"),
        ("loop", r"\bLOOP\b"),
        ("WHEN clause", r"\bWHEN\b"),
        # INSERT INTO TABLE(subquery) adds to a nested table: an array append
        ("INSERT statement", r"\bINSERT\s+INTO\b(?!\s+TABLE\s*\()"),
        # not the FOR UPDATE [OF | WAIT n | NOWAIT | SKIP LOCKED] clause
        ("UPDATE statement", r"(?<!FOR )(?<!FOR\n)(?<!FOR\t)\bUPDATE\s+(?!OF\b|WAIT\b|NOWAIT\b|SKIP\b)\w"),
        ("DELETE statement", r"\bDELETE\s+FROM\b"),
        # a cursor declaration: not a REF CURSOR type, not CURSOR(SELECT ...)
        ("cursor", r"(?<!REF )(?<!REF\n)\bCURSOR\b(?!\s*\(\s*SELECT\b)"),
        ("RETURN statement", r"\bRETURN\b"),
    ]

    #: The Oracle header 'RETURN <type> IS' declares a return type rather than
    #: executing a return. PL/pgSQL spells that 'RETURNS <type>', which the
    #: \bRETURN\b probe does not match — so strip it before counting or every
    #: converted function reports a phantom missing RETURN.
    #: Declarations whose RETURN names a type, not a statement: a function
    #: header (FUNCTION f(p NUMBER(10,2) DEFAULT g(1)) RETURN NUMBER
    #: RESULT_CACHE IS, or RETURN NUMBER; in a package spec), a cursor
    #: (CURSOR c(p) RETURN rec IS) and a REF CURSOR type. Anchored on what
    #: precedes the RETURN: in a body, RETURN x; looks exactly like a spec's
    #: RETURN NUMBER;.
    _DECL_HEAD = re.compile(r"\b(?:FUNCTION|CURSOR)\s+[\w$#\".]+\s*|\bREF\s+CURSOR\s+", re.IGNORECASE)

    @classmethod
    def _strip_header_returns(cls, text: str) -> str:
        out, pos = [], 0
        for m in cls._DECL_HEAD.finditer(text):
            if m.start() < pos:
                continue
            i = m.end()
            if i < len(text) and text[i] == "(":          # parameters, parentheses nested
                depth = 0
                while i < len(text):
                    depth += {"(": 1, ")": -1}.get(text[i], 0)
                    i += 1
                    if depth == 0:
                        break
            r = re.match(r"\s*RETURN\b", text[i:], re.IGNORECASE)
            if r:
                out.append(text[pos:i])
                out.append(" " * (r.end()))                 # same length: lines stay put
                pos = i + r.end()
        out.append(text[pos:])
        return "".join(out)

    def _check_structural_fidelity(
        self, report: VerificationReport, masked_orig: str,
        masked_conv: str, object_name: str,
    ) -> None:
        if not masked_orig.strip():
            return
        masked_orig = self._strip_header_returns(masked_orig)
        # $IF ... $END keeps only the branch chosen for the target version;
        # the others are not lost logic, so the region is not counted.
        masked_orig = re.sub(r"(?is)\$IF\b.*?\$END\b", " ", masked_orig)
        for label, probe in self.STRUCTURE_PROBES:
            n_orig = len(re.findall(probe, masked_orig, re.IGNORECASE))
            n_conv = len(re.findall(probe, masked_conv, re.IGNORECASE))
            if n_orig and n_conv < n_orig:
                lost = n_orig - n_conv
                report.findings.append(Finding(
                    rule_id="STR001",
                    severity=Severity.HIGH,
                    category=Category.STRUCTURAL,
                    message=f"{lost} of {n_orig} {label}(s) present in the Oracle "
                            f"source are missing from the converted output",
                    remediation=f"Logic was dropped during conversion. Diff the "
                                f"two bodies and restore the missing {label}(s).",
                    object_name=object_name,
                    confidence=Confidence.LIKELY,
                ))

        # Parameter arity of the routine signature: one routine against one.
        # A package or a type is many routines on each side, and the first
        # parenthesis found is not a signature.
        if re.match(r"(?is)\s*(?:CREATE\s+(?:OR\s+REPLACE\s+)?)?(?:(?:NON)?EDITIONABLE\s+)?"
                    r"(?:PACKAGE|TYPE)\b", masked_orig):
            return
        o_params = self._param_count(masked_orig)
        c_params = self._param_count(masked_conv, object_name)
        if o_params is not None and c_params is not None and c_params != o_params:
            report.findings.append(Finding(
                rule_id="STR002",
                severity=Severity.CRITICAL,
                category=Category.STRUCTURAL,
                message=f"Signature arity changed: {o_params} parameter(s) in "
                        f"Oracle, {c_params} in the converted routine",
                remediation="Callers will fail to resolve the function. Restore "
                            "the original parameter list, including OUT params "
                            "(PostgreSQL supports OUT and INOUT).",
                object_name=object_name,
                confidence=Confidence.LIKELY,
            ))

    @staticmethod
    def _param_count(masked: str, name: str = "") -> Optional[int]:
        """Parameters of the routine in ``masked``. When the text holds several
        routines (a trigger's function, an autonomous transaction's body and
        wrapper, helper functions), the one named ``name`` is used."""
        pat = (r"\b(?:PROCEDURE|FUNCTION)\s+([\w.\"]+)\s*\((.*?)\)\s*"
               r"(?:RETURN|RETURNS|IS|AS|LANGUAGE)")
        matches = list(re.finditer(pat, masked, re.IGNORECASE | re.DOTALL))
        if not matches:
            return None
        m = matches[0]
        want = (name or "").split(".")[-1].strip('"').lower()
        if want:
            for cand in matches:
                if cand.group(1).split(".")[-1].strip('"').lower() == want:
                    m = cand
                    break
            else:
                for cand in matches:                 # flattened package name
                    if cand.group(1).split(".")[-1].strip('"').lower().endswith("__" + want):
                        m = cand
                        break
        body = m.group(2).strip()
        if not body:
            return 0
        depth, count = 0, 1
        for ch in body:
            if ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
            elif ch == "," and depth == 0:
                count += 1
        return count

    # ── Transaction control (SEM017) ──────────────────────────────────────

    _ROUTINE_HEAD = re.compile(
        r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(FUNCTION|PROCEDURE)\b", re.IGNORECASE)
    _TXN = re.compile(r"\b(?:COMMIT|ROLLBACK)\b", re.IGNORECASE)

    def _check_transaction_control(
        self, report: VerificationReport, masked: str, object_name: str,
    ) -> None:
        """SEM017: COMMIT/ROLLBACK where PostgreSQL will reject it.

        PostgreSQL allows transaction control in a PROCEDURE invoked by CALL,
        but not in a FUNCTION, and not inside a block that has an EXCEPTION
        handler. The old blanket pattern flagged every procedure - which is
        what the converter turns a committing routine into (44 of SCOTT's
        objects, all legal). Each routine in the text is judged by its kind;
        text with no routine header is judged conservatively.
        """
        heads = list(self._ROUTINE_HEAD.finditer(masked))
        segments = ([(None, 0, len(masked))] if not heads else
                    [(h.group(1).upper(), h.start(),
                      heads[i + 1].start() if i + 1 < len(heads) else len(masked))
                     for i, h in enumerate(heads)])
        for kind, start, end in segments:
            m = self._TXN.search(masked, start, end)
            if not m:
                continue
            if kind == "PROCEDURE":
                # only one that runs inside an EXCEPTION-protected block; a
                # COMMIT next to such a block (not in it) is fine
                from schema.txn_blocks import protected_txn
                inside = protected_txn(masked[start:end])
                if not inside:
                    continue
                m = re.compile(r"[\s\S]").match(masked, start + inside[0])
                msg = ("COMMIT/ROLLBACK in a procedure that has an EXCEPTION handler — "
                       "PostgreSQL cannot end a transaction inside a block with exception "
                       "handlers")
                fix = ("Move the COMMIT out of the BEGIN ... EXCEPTION block into an outer "
                       "block without handlers, or let the caller own the transaction.")
            else:
                msg = ("Transaction control inside a routine — PostgreSQL allows COMMIT only "
                       "in a PROCEDURE called by CALL, never inside a FUNCTION")
                fix = ("Convert the object to CREATE PROCEDURE, or remove the COMMIT and let "
                       "the caller own the transaction boundary.")
            report.findings.append(Finding(
                rule_id="SEM017", severity=Severity.HIGH, category=Category.SEMANTIC,
                message=msg, remediation=fix, line=line_of(masked, m.start()),
                snippet=snippet_at(masked, m.start()), object_name=object_name,
                confidence=Confidence.CERTAIN,
            ))

    # ── Pass 5: routine shape ─────────────────────────────────────────────

    def _check_routine_shape(
        self, report: VerificationReport, converted: str,
        masked: str, object_type: str, object_name: str,
    ) -> None:
        is_routine = bool(re.search(
            r"\bCREATE\s+(?:OR\s+REPLACE\s+)?(?:FUNCTION|PROCEDURE)\b",
            masked, re.IGNORECASE))

        # Trigger functions must return NEW / OLD / NULL
        if object_type == "trigger" or re.search(
                r"\bRETURNS\s+TRIGGER\b", masked, re.IGNORECASE):
            # RETURN COALESCE(NEW, OLD) is the converter's form for a trigger
            # that fires on INSERT, UPDATE and DELETE.
            if not re.search(r"\bRETURN\s+(?:NEW|OLD|NULL|COALESCE\s*\(\s*(?:NEW|OLD))\b",
                             masked, re.IGNORECASE):
                report.findings.append(Finding(
                    rule_id="TRG001",
                    severity=Severity.CRITICAL,
                    category=Category.SEMANTIC,
                    message="Trigger function never returns NEW/OLD/NULL",
                    remediation="A BEFORE row trigger must RETURN NEW to keep the "
                                "row, or RETURN NULL to skip it. An AFTER trigger "
                                "should RETURN NULL.",
                    object_name=object_name,
                    confidence=Confidence.CERTAIN,
                ))
            if re.search(r":\s*(NEW|OLD)\b", masked, re.IGNORECASE):
                report.findings.append(Finding(
                    rule_id="TRG002",
                    severity=Severity.CRITICAL,
                    category=Category.RESIDUAL,
                    message="Oracle :NEW / :OLD binding left in the trigger body",
                    remediation="PL/pgSQL uses NEW and OLD without the colon.",
                    object_name=object_name,
                    confidence=Confidence.CERTAIN,
                    fix=Fix("drop trigger colon", r":\s*(NEW|OLD)\b", r"\1"),
                ))

        # Package bodies do not survive as a single object. A package that has
        # been flattened into standalone functions is a successful conversion
        # with a caveat, not an unsupported object — distinguish the two.
        if object_type == "package" or re.search(
                r"\bPACKAGE\s+(?:BODY|SPEC)?\b", masked, re.IGNORECASE):
            still_a_package = bool(
                re.search(r"\bPACKAGE\s+BODY\b", masked, re.IGNORECASE))
            flattened = bool(re.search(
                r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\b", masked, re.IGNORECASE))

            if still_a_package or not flattened:
                report.findings.append(Finding(
                    rule_id="PKG001",
                    severity=Severity.HIGH,
                    category=Category.UNSUPPORTED,
                    message="Oracle package has no PostgreSQL equivalent",
                    remediation="Split each packaged routine into its own CREATE "
                                "FUNCTION inside a schema named after the package. "
                                "Package-level variables lose their "
                                "session-persistent state — re-implement them "
                                "with a temp table or a GUC set via set_config().",
                    object_name=object_name,
                    confidence=Confidence.CERTAIN,
                ))
            else:
                report.findings.append(Finding(
                    rule_id="PKG002",
                    severity=Severity.MEDIUM,
                    category=Category.SEMANTIC,
                    message="Package flattened into standalone functions — "
                            "package-level state and call-site names change",
                    remediation="Package variables were session-persistent on "
                                "Oracle and are not on PostgreSQL. Update every "
                                "call site from PKG.routine(...) to the "
                                "flattened function name, and confirm nothing "
                                "depended on package state surviving between "
                                "calls in a session.",
                    object_name=object_name,
                    confidence=Confidence.CERTAIN,
                ))

        # RETURNS void alongside OUT parameters: PostgreSQL derives the result
        # type from the OUT parameters and rejects the explicit void.
        sig = re.search(
            r"\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\s+[\w.]+\s*\((?P<params>[\s\S]*?)\)\s*"
            r"(?P<tail>[\s\S]{0,200})",
            masked, re.IGNORECASE)
        if sig and re.search(r"\b(?:OUT|INOUT)\s+\w", sig.group("params"), re.IGNORECASE):
            if re.search(r"\bRETURNS\s+void\b", sig.group("tail"), re.IGNORECASE):
                report.findings.append(Finding(
                    rule_id="FUN002",
                    severity=Severity.CRITICAL,
                    category=Category.SYNTAX,
                    message="RETURNS void declared alongside OUT parameters — "
                            "PostgreSQL derives the result type from the OUT "
                            "parameters and rejects this combination",
                    remediation="Omit the RETURNS clause entirely and let "
                                "PostgreSQL infer it, or declare RETURNS "
                                "record for multiple OUT parameters.",
                    object_name=object_name,
                    confidence=Confidence.CERTAIN,
                ))

        # A function that declares a return type but never returns
        # Checked per function: an object can be several (an aggregate's
        # support functions), and a LANGUAGE sql function has no RETURN.
        parts = re.split(r"(?i)(?=\bCREATE\s+(?:OR\s+REPLACE\s+)?FUNCTION\b)", masked)
        if is_routine and any(
                re.search(r"\bRETURNS\s+(?!void\b|trigger\b|event_trigger\b)\w+", p, re.IGNORECASE)
                and not re.search(r"\bLANGUAGE\s+'?sql\b", p, re.IGNORECASE)
                and not re.search(r"\bRETURN\b\s+\S", p, re.IGNORECASE)
                for p in parts if re.match(r"(?i)\s*CREATE", p)):
            report.findings.append(Finding(
                rule_id="FUN001",
                severity=Severity.CRITICAL,
                category=Category.SEMANTIC,
                message="Function declares a return type but has no RETURN "
                        "statement",
                remediation="PostgreSQL raises 'control reached end of "
                            "function without RETURN' at runtime, not at "
                            "creation time. Add the missing RETURN.",
                object_name=object_name,
                confidence=Confidence.LIKELY,
            ))

    # ── Pass 6: PostgreSQL-specific performance traps ─────────────────────

    def _check_exception_in_loop(
        self, report: VerificationReport, converted: str,
        masked: str, object_name: str,
    ) -> None:
        """
        Every PL/pgSQL block with an EXCEPTION clause establishes a subtransaction
        (an internal SAVEPOINT). Inside a hot loop that cost dominates. Oracle has
        no equivalent overhead, so code that performed acceptably on Oracle can
        collapse on PostgreSQL.
        """
        for m in re.finditer(r"\bLOOP\b", masked, re.IGNORECASE):
            end = self._matching_end_loop(masked, m.end())
            if end is None:
                continue
            body = masked[m.end():end]
            if re.search(r"\bEXCEPTION\b\s+\bWHEN\b", body, re.IGNORECASE):
                report.findings.append(Finding(
                    rule_id="PRF010",
                    severity=Severity.HIGH,
                    category=Category.PERFORMANCE,
                    message="EXCEPTION block inside a loop — PostgreSQL opens a "
                            "subtransaction per iteration, which Oracle never did",
                    remediation="Move the handler outside the loop, or replace it "
                                "with a set-based statement using ON CONFLICT. "
                                "This is one of the most common causes of a "
                                "migrated routine running orders of magnitude "
                                "slower on PostgreSQL.",
                    line=line_of(masked, m.start()),
                    snippet=snippet_at(converted, m.start()),
                    object_name=object_name,
                    confidence=Confidence.LIKELY,
                ))
                break

    @staticmethod
    def _matching_end_loop(masked: str, start: int) -> Optional[int]:
        depth = 1
        for m in re.finditer(r"\bLOOP\b|\bEND\s+LOOP\b", masked[start:], re.IGNORECASE):
            if m.group(0).upper().startswith("END"):
                depth -= 1
                if depth == 0:
                    return start + m.start()
            else:
                depth += 1
        return None

    def _check_row_by_row_dml(
        self, report: VerificationReport, converted: str,
        masked: str, object_name: str,
    ) -> None:
        """Cursor loop whose body is a single DML — a set-based rewrite wins."""
        for m in re.finditer(r"\bFOR\s+\w+\s+IN\b", masked, re.IGNORECASE):
            # Skip past this FOR's own LOOP keyword — _matching_end_loop expects
            # to start inside an already-open loop body.
            opener = re.compile(r"\bLOOP\b", re.IGNORECASE).search(masked, m.end())
            if opener is None:
                continue
            end = self._matching_end_loop(masked, opener.end())
            if end is None:
                continue
            body = masked[opener.end():end]
            dml = len(re.findall(
                r"\b(INSERT\s+INTO|UPDATE\s+\w|DELETE\s+FROM)\b", body, re.IGNORECASE))
            branches = len(re.findall(r"\bIF\b", body, re.IGNORECASE))
            if dml and branches == 0:
                report.findings.append(Finding(
                    rule_id="PRF011",
                    severity=Severity.MEDIUM,
                    category=Category.PERFORMANCE,
                    message="Row-by-row DML inside a cursor loop with no "
                            "conditional logic",
                    remediation="Rewrite as a single set-based statement "
                                "(INSERT ... SELECT, or UPDATE ... FROM). "
                                "PostgreSQL executes this far faster than the "
                                "per-row loop and holds fewer locks.",
                    line=line_of(masked, m.start()),
                    snippet=snippet_at(converted, m.start()),
                    object_name=object_name,
                    confidence=Confidence.LIKELY,
                ))
                break

    # ── Filtering ─────────────────────────────────────────────────────────

    def _filter(self, findings: list[Finding]) -> list[Finding]:
        out = []
        for f in findings:
            if not self.advisory and f.rule_id in self.ADVISORY_RULES:
                continue
            if f.severity.rank > self.min_severity.rank:
                continue
            out.append(f)
        return out


# ── Automatic remediation ─────────────────────────────────────────────────────


@dataclass
class RemediationResult:
    original: str
    remediated: str
    applied: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)

    @property
    def changed(self) -> bool:
        return self.original != self.remediated


class Remediator:
    """
    Apply the deterministic fixes attached to findings.

    Only fixes marked ``auto_fixable`` are applied, and each is applied at most
    once per run. The caller is expected to re-verify afterwards — the verifier
    is the arbiter of whether a fix actually landed.
    """

    def apply(self, converted: str, findings: list[Finding]) -> RemediationResult:
        result = RemediationResult(original=converted, remediated=converted)
        seen: set[str] = set()

        for f in findings:
            if not f.auto_fixable:
                if f.rule_id not in seen:
                    result.skipped.append(f"{f.rule_id}: {f.remediation}")
                    seen.add(f.rule_id)
                continue
            key = f"{f.rule_id}:{f.fix.pattern}"
            if key in seen:
                continue
            seen.add(key)

            new_text, n = re.subn(
                f.fix.pattern, f.fix.replacement, result.remediated, flags=f.fix.flags)
            if n:
                result.remediated = new_text
                result.applied.append(f"{f.rule_id}: {f.fix.description} ({n}x)")

        return result

    def apply_and_reverify(
        self, original: str, converted: str, findings: list[Finding],
        verifier: Optional[ConversionVerifier] = None,
        object_name: str = "", object_type: str = "unknown",
    ) -> tuple[RemediationResult, VerificationReport]:
        """Fix, then re-run verification so the caller sees the net effect."""
        res = self.apply(converted, findings)
        v = verifier or ConversionVerifier()
        report = v.verify(original, res.remediated,
                          object_name=object_name, object_type=object_type)
        return res, report


# ── Batch verification ────────────────────────────────────────────────────────


@dataclass
class BatchReport:
    reports: list[VerificationReport] = field(default_factory=list)

    @property
    def total(self) -> int:
        return len(self.reports)

    def count_by_outcome(self) -> dict[str, int]:
        counts: dict[str, int] = {o.value: 0 for o in Outcome}
        for r in self.reports:
            counts[r.outcome.value] += 1
        return counts

    @property
    def automation_rate(self) -> float:
        """Share of objects that need no human review, as a percentage."""
        if not self.reports:
            return 0.0
        clean = sum(1 for r in self.reports if r.passed)
        return round(clean / len(self.reports) * 100, 1)

    @property
    def all_findings(self) -> list[Finding]:
        return [f for r in self.reports for f in r.findings]

    def top_rules(self, n: int = 10) -> list[tuple[str, int]]:
        tally: dict[str, int] = {}
        for f in self.all_findings:
            tally[f.rule_id] = tally.get(f.rule_id, 0) + 1
        return sorted(tally.items(), key=lambda kv: -kv[1])[:n]

    def summary(self) -> str:
        counts = self.count_by_outcome()
        lines = [
            "Conversion verification — batch summary",
            f"  objects verified : {self.total}",
            f"  automation rate  : {self.automation_rate}%",
            "",
            "  outcome breakdown:",
        ]
        for outcome, n in counts.items():
            if n:
                lines.append(f"    {outcome:26} {n}")
        if self.all_findings:
            lines.append("")
            lines.append("  most frequent findings:")
            for rule_id, n in self.top_rules(5):
                rule = RULES_BY_ID.get(rule_id)
                label = rule.message[:60] if rule else rule_id
                lines.append(f"    {rule_id} x{n:<4} {label}")
        return "\n".join(lines)

    def to_dict(self) -> dict:
        return {
            "total": self.total,
            "automation_rate": self.automation_rate,
            "outcomes": self.count_by_outcome(),
            "top_rules": [{"rule_id": r, "count": n} for r, n in self.top_rules()],
            "objects": [r.to_dict() for r in self.reports],
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)


class BatchConversionVerifier:
    """Verify many (original, converted) pairs and aggregate the result."""

    def __init__(self, verifier: Optional[ConversionVerifier] = None) -> None:
        self.verifier = verifier or ConversionVerifier()

    def verify_pairs(
        self, pairs: Iterable[tuple[str, str, str, str]],
    ) -> BatchReport:
        """
        ``pairs`` yields ``(original, converted, object_name, object_type)``.
        """
        batch = BatchReport()
        for original, converted, name, obj_type in pairs:
            batch.reports.append(
                self.verifier.verify(original, converted,
                                     object_name=name, object_type=obj_type))
        return batch

    def verify_transpile_results(self, results: Iterable) -> BatchReport:
        """Verify a list of :class:`schema.transpiler.TranspileResult`."""
        return self.verify_pairs(
            (r.original, r.converted, r.object_name, r.object_type)
            for r in results
        )
