"""
Tests for the source-to-target conversion verifier.

Coverage is organised as:
  1. Taxonomy and report modelling
  2. Lexical helpers (masking, line mapping)
  3. Rule families — residual / semantic / type / performance
  4. False-positive suppression (the property that makes the tool usable)
  5. Syntax and structural analysis
  6. Automatic remediation
  7. Batch verification
  8. Negative, malformed, and adversarial input
  9. Integration with the real transpiler
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import json

import pytest

from schema.conversion_verifier import (
    ALL_PATTERN_RULES,
    BatchConversionVerifier,
    BatchReport,
    Category,
    Confidence,
    ConversionVerifier,
    Finding,
    Fix,
    Outcome,
    RULES_BY_ID,
    Remediator,
    Severity,
    VerificationReport,
    line_of,
    mask_literals,
    snippet_at,
)
from schema.transpiler import PLSQLTranspiler


def _v(**kw) -> ConversionVerifier:
    return ConversionVerifier(**kw)


def _rules_fired(report: VerificationReport) -> set[str]:
    return {f.rule_id for f in report.findings}


# A minimal, correct PL/pgSQL routine used as the "clean" control.
CLEAN_PG = """CREATE OR REPLACE FUNCTION get_bonus(p_id bigint)
RETURNS numeric(10,2)
LANGUAGE plpgsql
STABLE
AS $$
DECLARE
  v_sal numeric(10,2);
BEGIN
  SELECT salary INTO STRICT v_sal FROM emp WHERE id = p_id;
  IF v_sal > 1000 THEN
    RETURN v_sal * 0.1;
  END IF;
  RETURN 0;
END;
$$;
"""

CLEAN_ORACLE = """CREATE OR REPLACE FUNCTION get_bonus(p_id NUMBER) RETURN NUMBER IS
  v_sal NUMBER(10,2);
BEGIN
  SELECT salary INTO v_sal FROM emp WHERE id = p_id;
  IF v_sal > 1000 THEN
    RETURN v_sal * 0.1;
  END IF;
  RETURN 0;
END get_bonus;
"""


# ── 1. Taxonomy and report modelling ──────────────────────────────────────────

class TestTaxonomy:

    def test_severity_ranks_worst_first(self):
        assert Severity.CRITICAL.rank < Severity.HIGH.rank
        assert Severity.HIGH.rank < Severity.MEDIUM.rank
        assert Severity.MEDIUM.rank < Severity.LOW.rank
        assert Severity.LOW.rank < Severity.INFO.rank

    def test_every_rule_has_a_unique_id(self):
        ids = [r.rule_id for r in ALL_PATTERN_RULES]
        assert len(ids) == len(set(ids)), "duplicate rule ids"

    def test_every_rule_carries_a_remediation(self):
        for rule in ALL_PATTERN_RULES:
            assert rule.remediation.strip(), f"{rule.rule_id} has no remediation"
            assert rule.message.strip(), f"{rule.rule_id} has no message"

    def test_every_rule_pattern_compiles(self):
        import re
        for rule in ALL_PATTERN_RULES:
            re.compile(rule.pattern)          # raises on a bad pattern

    def test_every_fix_pattern_compiles(self):
        import re
        for rule in ALL_PATTERN_RULES:
            if rule.fix:
                re.compile(rule.fix.pattern)

    def test_rules_by_id_index_is_complete(self):
        assert len(RULES_BY_ID) == len(ALL_PATTERN_RULES)


class TestReportModel:

    def test_empty_report_is_clean_and_passes(self):
        r = VerificationReport(object_name="x", object_type="function")
        assert r.outcome is Outcome.CLEAN
        assert r.passed
        assert not r.requires_manual_intervention

    def _finding(self, sev, cat, rule_id="X001"):
        return Finding(rule_id=rule_id, severity=sev, category=cat,
                       message="m", remediation="r")

    def test_medium_finding_is_converted_with_changes(self):
        r = VerificationReport()
        r.findings.append(self._finding(Severity.MEDIUM, Category.SEMANTIC))
        assert r.outcome is Outcome.CONVERTED_WITH_CHANGES
        assert r.passed

    def test_high_finding_requires_review(self):
        r = VerificationReport()
        r.findings.append(self._finding(Severity.HIGH, Category.SEMANTIC))
        assert r.outcome is Outcome.NEEDS_REVIEW
        assert not r.passed
        assert r.requires_manual_intervention

    def test_residual_finding_marks_partial(self):
        r = VerificationReport()
        r.findings.append(self._finding(Severity.HIGH, Category.RESIDUAL))
        assert r.outcome is Outcome.PARTIAL

    def test_unsupported_outranks_residual(self):
        r = VerificationReport()
        r.findings.append(self._finding(Severity.HIGH, Category.RESIDUAL))
        r.findings.append(self._finding(Severity.HIGH, Category.UNSUPPORTED))
        assert r.outcome is Outcome.UNSUPPORTED

    def test_critical_syntax_fails_the_object(self):
        r = VerificationReport()
        r.findings.append(self._finding(Severity.HIGH, Category.RESIDUAL))
        r.findings.append(self._finding(Severity.CRITICAL, Category.SYNTAX))
        assert r.outcome is Outcome.FAILED

    def test_unsupported_outranks_a_syntax_failure(self):
        """
        Broken output from a construct PostgreSQL cannot express is a symptom,
        not the diagnosis — the engineer needs to be told it is unsupported.
        """
        r = VerificationReport()
        r.findings.append(self._finding(Severity.CRITICAL, Category.SYNTAX))
        r.findings.append(self._finding(Severity.HIGH, Category.UNSUPPORTED))
        assert r.outcome is Outcome.UNSUPPORTED

    def test_findings_sort_worst_first_then_by_line(self):
        r = VerificationReport()
        r.findings = [
            Finding("A", Severity.LOW, Category.SEMANTIC, "m", "r", line=1),
            Finding("B", Severity.CRITICAL, Category.SYNTAX, "m", "r", line=9),
            Finding("C", Severity.CRITICAL, Category.SYNTAX, "m", "r", line=2),
        ]
        assert [f.rule_id for f in r.sorted_findings()] == ["C", "B", "A"]

    def test_auto_fixable_requires_a_fix(self):
        plain = Finding("A", Severity.LOW, Category.SEMANTIC, "m", "r")
        fixed = Finding("B", Severity.LOW, Category.SEMANTIC, "m", "r",
                        fix=Fix("d", "a", "b"))
        assert not plain.auto_fixable
        assert fixed.auto_fixable

    def test_to_json_round_trips(self):
        rep = _v().verify(CLEAN_ORACLE, "CREATE FUNCTION f() RETURNS int AS $$ "
                                        "BEGIN RETURN NVL(1,2); END; $$ LANGUAGE plpgsql;")
        data = json.loads(rep.to_json())
        assert data["object_type"] == "unknown"
        assert isinstance(data["findings"], list)
        assert data["counts"]["total"] == len(rep.findings)

    def test_summary_is_printable_text(self):
        rep = _v().verify(CLEAN_ORACLE, CLEAN_PG, "get_bonus", "function")
        out = rep.summary()
        assert "get_bonus" in out
        assert "outcome" in out


# ── 2. Lexical helpers ────────────────────────────────────────────────────────

class TestMasking:

    def test_string_contents_are_blanked(self):
        masked = mask_literals("v := 'SYSDATE';")
        assert "SYSDATE" not in masked

    def test_masking_preserves_length(self):
        src = "a := 'hello world'; -- SYSDATE\n/* NVL( */ b := 1;"
        assert len(mask_literals(src)) == len(src)

    def test_masking_preserves_newlines(self):
        src = "a := 'one\ntwo';\nb := 2;"
        assert mask_literals(src).count("\n") == src.count("\n")

    def test_line_comment_is_blanked(self):
        assert "NVL" not in mask_literals("x := 1; -- NVL is here")

    def test_block_comment_is_blanked(self):
        assert "NVL" not in mask_literals("x := 1; /* NVL\nspans lines */ y := 2;")

    def test_doubled_quote_escape_does_not_end_the_literal(self):
        # 'it''s SYSDATE' is ONE literal — SYSDATE must stay masked.
        assert "SYSDATE" not in mask_literals("v := 'it''s SYSDATE';")

    def test_quoted_identifiers_are_preserved(self):
        # Identifiers carry meaning for the case-folding rule, so keep them.
        assert '"EMP_ID"' in mask_literals('SELECT "EMP_ID" FROM t;')

    def test_unterminated_string_does_not_hang_or_crash(self):
        out = mask_literals("v := 'never closed")
        assert len(out) == len("v := 'never closed")

    def test_unterminated_block_comment_does_not_hang(self):
        out = mask_literals("x := 1; /* never closed")
        assert len(out) == len("x := 1; /* never closed")

    def test_code_outside_literals_survives(self):
        masked = mask_literals("SELECT NVL(a,b) FROM t; -- note")
        assert "NVL(a,b)" in masked


class TestLineMapping:

    def test_line_of_is_one_based(self):
        assert line_of("abc", 0) == 1

    def test_line_of_counts_newlines(self):
        src = "l1\nl2\nl3"
        assert line_of(src, src.index("l3")) == 3

    def test_snippet_returns_the_whole_line_trimmed(self):
        src = "a\n   SELECT NVL(x, y);   \nb"
        assert snippet_at(src, src.index("NVL")) == "SELECT NVL(x, y);"

    def test_snippet_is_width_bounded(self):
        assert len(snippet_at("x" * 500, 10, width=40)) == 40

    def test_reported_line_matches_the_real_source_line(self):
        converted = "line1\nline2\nv := SYSDATE;\nline4"
        rep = _v().verify("", converted)
        res = [f for f in rep.findings if f.rule_id == "RES003"]
        assert res and res[0].line == 3


# ── 3. Rule families ──────────────────────────────────────────────────────────

class TestResidualOracleRules:
    """Oracle constructs that must never survive into 'converted' output."""

    @pytest.mark.parametrize("rule_id,snippet", [
        ("RES001", "v_name VARCHAR2(100);"),
        ("RES002", "x := NVL(a, b);"),
        ("RES003", "v := SYSDATE;"),
        ("RES004", "SELECT 1 FROM DUAL;"),
        ("RES005", "SELECT DECODE(s, 'A', 1, 0) FROM t;"),
        ("RES006", "SELECT * FROM emp CONNECT BY PRIOR id = mgr;"),
        ("RES007", "WHERE a.id = b.id (+);"),
        ("RES008", "SELECT a FROM t1 MINUS SELECT a FROM t2;"),
        ("RES009", "x := NVL2(a, b, c);"),
        ("RES010", "DBMS_OUTPUT.PUT_LINE('x');"),
        ("RES011", "c := UTL_TCP.OPEN_CONNECTION('h', 25);"),
        ("RES012", "EXECUTE IMMEDIATE v_sql;"),
        ("RES013", "RAISE_APPLICATION_ERROR(-20001, 'bad');"),
        ("RES014", "PRAGMA AUTONOMOUS_TRANSACTION;"),
        ("RES015", "CREATE FUNCTION f(p emp%ROWTYPE) RETURNS int"),
        ("RES016", "v_n NUMBER(10);"),
        ("RES017", "SELECT id BULK COLLECT INTO arr FROM t;"),
        ("RES018", "FORALL i IN 1..10 INSERT INTO t VALUES (i);"),
        ("RES019", "GOTO done;"),
        ("RES020", "PIPE ROW(v_rec);"),
        ("RES021", "START WITH mgr IS NULL"),
        ("RES022", "v := SYSTIMESTAMP;"),
        ("RES023", "PROCEDURE p(x IN OUT NOCOPY t)"),
        ("RES024", "v_i PLS_INTEGER;"),
        ("RES025", "IF SQL%ROWCOUNT > 0 THEN"),
    ])
    def test_residual_rule_fires(self, rule_id, snippet):
        rep = _v().verify("", snippet)
        assert rule_id in _rules_fired(rep), \
            f"{rule_id} did not fire on: {snippet}"

    def test_residual_finding_makes_the_object_partial(self):
        rep = _v().verify("", "x := NVL(a, b);")
        assert rep.outcome is Outcome.PARTIAL
        assert rep.requires_manual_intervention

    def test_clean_output_fires_no_residual_rules(self):
        rep = _v().verify(CLEAN_ORACLE, CLEAN_PG)
        assert not rep.by_category(Category.RESIDUAL)


class TestSemanticRules:

    def test_empty_string_comparison_flagged(self):
        rep = _v().verify("", "IF v_name = '' THEN RETURN 1; END IF;")
        assert "SEM001" in _rules_fired(rep)

    def test_timestamp_plus_integer_flagged(self):
        rep = _v().verify("", "v_when := CURRENT_TIMESTAMP + 1;")
        assert "SEM004" in _rules_fired(rep)

    def test_timestamp_plus_interval_not_flagged(self):
        rep = _v().verify("", "v_when := CURRENT_TIMESTAMP + INTERVAL '1 day';")
        assert "SEM004" not in _rules_fired(rep)

    def test_select_into_without_strict_flagged(self):
        rep = _v().verify("", "SELECT a INTO v FROM t WHERE id = 1;")
        assert "SEM005" in _rules_fired(rep)

    def test_select_into_strict_not_flagged(self):
        rep = _v().verify("", "SELECT a INTO STRICT v FROM t WHERE id = 1;")
        assert "SEM005" not in _rules_fired(rep)

    def test_one_strict_select_does_not_mask_a_defective_one(self):
        """Rule scoping regression: per-statement, not per-document."""
        src = ("SELECT a INTO STRICT v1 FROM t WHERE id = 1;\n"
               "SELECT b INTO v2 FROM t WHERE id = 2;")
        rep = _v().verify("", src)
        sem005 = [f for f in rep.findings if f.rule_id == "SEM005"]
        assert len(sem005) == 1
        assert sem005[0].line == 2

    def test_ctid_flagged_as_unstable(self):
        rep = _v().verify("", "SELECT ctid FROM emp;")
        assert "SEM006" in _rules_fired(rep)

    def test_rownum_as_window_function_is_critical(self):
        rep = _v().verify("", "WHERE ROW_NUMBER() OVER () <= 10")
        f = [x for x in rep.findings if x.rule_id == "SEM007"]
        assert f and f[0].severity is Severity.CRITICAL

    def test_position_with_comma_args_flagged(self):
        rep = _v().verify("", "v := POSITION(v_txt, 'act');")
        assert "SEM008" in _rules_fired(rep)

    def test_position_with_in_syntax_not_flagged(self):
        rep = _v().verify("", "v := POSITION('act' IN v_txt);")
        assert "SEM008" not in _rules_fired(rep)

    def test_negative_substr_flagged_for_both_spellings(self):
        assert "SEM009" in _rules_fired(_v().verify("", "v := SUBSTR(s, -3);"))
        assert "SEM009" in _rules_fired(_v().verify("", "v := SUBSTRING(s, -3);"))

    def test_rr_date_mask_flagged(self):
        rep = _v().verify("", "v := TO_DATE(x, 'DD-MON-RR');")
        assert "SEM010" in _rules_fired(rep)

    def test_raise_without_errcode_flagged(self):
        rep = _v().verify("", "RAISE EXCEPTION 'boom';")
        assert "SEM012" in _rules_fired(rep)

    def test_raise_with_errcode_not_flagged(self):
        rep = _v().verify("", "RAISE EXCEPTION 'boom' USING ERRCODE = 'P0001';")
        assert "SEM012" not in _rules_fired(rep)

    def test_compliant_raise_does_not_mask_a_defective_one(self):
        src = ("RAISE EXCEPTION 'ok' USING ERRCODE = 'P0001';\n"
               "RAISE EXCEPTION 'bad';")
        rep = _v().verify("", src)
        hits = [f for f in rep.findings if f.rule_id == "SEM012"]
        assert len(hits) == 1 and hits[0].line == 2

    def test_malformed_case_from_decode_is_critical(self):
        rep = _v().verify("", "CASE WHEN (status, 'A', 'Active', 'Other')")
        f = [x for x in rep.findings if x.rule_id == "SEM019"]
        assert f and f[0].severity is Severity.CRITICAL

    def test_commit_inside_routine_flagged(self):
        rep = _v().verify("", "BEGIN COMMIT; END;")
        assert "SEM017" in _rules_fired(rep)

    def test_single_argument_to_date_flagged(self):
        rep = _v().verify("", "v := TO_DATE(col_a);")
        assert "SEM018" in _rules_fired(rep)


class TestTypeFidelityRules:

    def test_unconstrained_numeric_flagged(self):
        rep = _v().verify("", "v_amount NUMERIC;")
        assert "TYP001" in _rules_fired(rep)

    def test_constrained_numeric_not_flagged(self):
        rep = _v().verify("", "v_amount NUMERIC(10,2);")
        assert "TYP001" not in _rules_fired(rep)

    def test_date_target_type_flagged_for_time_loss(self):
        rep = _v().verify("", "hired DATE;")
        assert "TYP003" in _rules_fired(rep)

    def test_byte_semantics_flagged(self):
        rep = _v().verify("", "name VARCHAR(50 BYTE);")
        assert "TYP005" in _rules_fired(rep)

    def test_timestamp_with_local_time_zone_flagged(self):
        rep = _v().verify("", "ts TIMESTAMP WITH LOCAL TIME ZONE;")
        assert "TYP007" in _rules_fired(rep)

    def test_integer_keys_as_numeric_flagged_for_performance(self):
        rep = _v().verify("", "id NUMERIC(10,0);")
        assert "PRF004" in _rules_fired(rep)


class TestPerformanceRules:

    def test_missing_volatility_marker_flagged(self):
        src = "CREATE FUNCTION f(x int) RETURNS int LANGUAGE plpgsql AS $$ " \
              "BEGIN RETURN x; END; $$;"
        assert "PRF003" in _rules_fired(_v().verify("", src))

    def test_declared_volatility_not_flagged(self):
        src = "CREATE FUNCTION f(x int) RETURNS int LANGUAGE plpgsql IMMUTABLE " \
              "AS $$ BEGIN RETURN x; END; $$;"
        assert "PRF003" not in _rules_fired(_v().verify("", src))

    def test_exception_block_inside_loop_flagged(self):
        src = """
        FOR r IN SELECT id FROM t LOOP
          BEGIN
            INSERT INTO t2 VALUES (r.id);
          EXCEPTION WHEN unique_violation THEN NULL;
          END;
        END LOOP;
        """
        assert "PRF010" in _rules_fired(_v().verify("", src))

    def test_exception_block_outside_loop_not_flagged(self):
        src = """
        BEGIN
          FOR r IN SELECT id FROM t LOOP
            INSERT INTO t2 VALUES (r.id);
          END LOOP;
        EXCEPTION WHEN unique_violation THEN NULL;
        END;
        """
        assert "PRF010" not in _rules_fired(_v().verify("", src))

    def test_row_by_row_dml_flagged(self):
        src = """
        FOR r IN SELECT id FROM src LOOP
          INSERT INTO dst (id) VALUES (r.id);
        END LOOP;
        """
        assert "PRF011" in _rules_fired(_v().verify("", src))

    def test_conditional_loop_body_not_flagged_as_row_by_row(self):
        src = """
        FOR r IN SELECT id FROM src LOOP
          IF r.id > 0 THEN
            INSERT INTO dst (id) VALUES (r.id);
          END IF;
        END LOOP;
        """
        assert "PRF011" not in _rules_fired(_v().verify("", src))


# ── 4. False-positive suppression ─────────────────────────────────────────────

class TestFalsePositiveSuppression:
    """
    The masker exists so that rules fire on code, never on prose. These are the
    tests that keep the report trustworthy.
    """

    def test_oracle_keyword_inside_a_string_literal_is_ignored(self):
        rep = _v().verify("", "RAISE NOTICE '%', 'call NVL and SYSDATE here';")
        fired = _rules_fired(rep)
        assert "RES002" not in fired and "RES003" not in fired

    def test_oracle_keyword_inside_a_line_comment_is_ignored(self):
        rep = _v().verify("", "x := 1; -- was NVL(a,b) with SYSDATE")
        fired = _rules_fired(rep)
        assert "RES002" not in fired and "RES003" not in fired

    def test_oracle_keyword_inside_a_block_comment_is_ignored(self):
        rep = _v().verify("", "/* legacy used VARCHAR2 and DECODE */ x := 1;")
        fired = _rules_fired(rep)
        assert "RES001" not in fired and "RES005" not in fired

    def test_clean_conversion_produces_no_findings_at_all(self):
        rep = _v().verify(CLEAN_ORACLE, CLEAN_PG, "get_bonus", "function")
        assert rep.findings == []
        assert rep.outcome is Outcome.CLEAN
        assert rep.passed

    def test_advisory_rules_are_off_by_default(self):
        rep = _v().verify("", "v := a || b;")
        assert "SEM015" not in _rules_fired(rep)

    def test_advisory_rules_can_be_enabled(self):
        rep = _v(advisory=True).verify("", "v := a || b;")
        assert "SEM015" in _rules_fired(rep)

    def test_min_severity_filters_lower_severities(self):
        src = "v_amount NUMERIC; x := NVL(a,b);"
        strict = _v(min_severity=Severity.HIGH).verify("", src)
        assert all(f.severity.rank <= Severity.HIGH.rank for f in strict.findings)
        assert "TYP001" not in _rules_fired(strict)   # MEDIUM, filtered out
        assert "RES002" in _rules_fired(strict)       # CRITICAL, kept

    def test_one_finding_per_rule_per_line(self):
        rep = _v().verify("", "x := NVL(a, NVL(b, c));")
        assert len([f for f in rep.findings if f.rule_id == "RES002"]) == 1

    def test_custom_rule_set_is_honoured(self):
        only = [RULES_BY_ID["RES002"]]
        rep = ConversionVerifier(rules=only).verify("", "v := NVL(a,b) + 0; d DATE;")
        assert "RES002" in _rules_fired(rep)
        assert "TYP003" not in _rules_fired(rep)


# ── 5. Syntax and structural analysis ─────────────────────────────────────────

class TestSyntaxChecks:

    def test_extra_closing_paren_is_critical(self):
        rep = _v().verify("", "SELECT foo(a));")
        assert "SYN001" in _rules_fired(rep)

    def test_unclosed_paren_is_critical(self):
        rep = _v().verify("", "SELECT foo((a);")
        assert "SYN002" in _rules_fired(rep)

    def test_paren_inside_string_does_not_unbalance(self):
        rep = _v().verify("", "RAISE NOTICE '%', 'smile :-)';")
        fired = _rules_fired(rep)
        assert "SYN001" not in fired and "SYN002" not in fired

    def test_odd_dollar_quote_count_flagged(self):
        rep = _v().verify("", "CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql "
                              "AS $$ BEGIN RETURN 1; END;")
        assert "SYN003" in _rules_fired(rep)

    def test_unbalanced_begin_end_flagged(self):
        rep = _v().verify("", "BEGIN BEGIN NULL; END;")
        assert "SYN004" in _rules_fired(rep)

    def test_if_end_if_does_not_count_as_a_block_end(self):
        src = "$$ DECLARE x int; BEGIN IF true THEN x := 1; END IF; END; $$"
        assert "SYN004" not in _rules_fired(_v().verify("", src))

    def test_missing_language_clause_flagged(self):
        rep = _v().verify("", "CREATE FUNCTION f() RETURNS int AS $$ "
                              "BEGIN RETURN 1; END; $$;")
        assert "SYN005" in _rules_fired(rep)

    def test_unrewritten_oracle_header_flagged(self):
        rep = _v().verify("", "CREATE FUNCTION f(a NUMBER) IS\nBEGIN\nNULL;\nEND;")
        assert "SYN007" in _rules_fired(rep)

    def test_missing_declare_keyword_flagged(self):
        src = ("CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $$\n"
               "  v_x integer;\n"
               "BEGIN\n  RETURN v_x;\nEND;\n$$;")
        assert "SYN008" in _rules_fired(_v().verify("", src))

    def test_present_declare_keyword_not_flagged(self):
        src = ("CREATE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $$\n"
               "DECLARE\n  v_x integer;\n"
               "BEGIN\n  RETURN v_x;\nEND;\n$$;")
        assert "SYN008" not in _rules_fired(_v().verify("", src))

    def test_inline_comment_severing_an_expression_flagged(self):
        src = "v := foo(a, -- note about b\n  b);"
        assert "SYN010" in _rules_fired(_v().verify("", src))

    def test_trailing_comment_on_a_complete_line_not_flagged(self):
        src = "v := foo(a, b); -- a perfectly ordinary note\n"
        assert "SYN010" not in _rules_fired(_v().verify("", src))

    def test_empty_conversion_fails(self):
        rep = _v().verify(CLEAN_ORACLE, "")
        assert rep.outcome is Outcome.FAILED
        assert "SYN000" in _rules_fired(rep)

    def test_whitespace_only_conversion_fails(self):
        rep = _v().verify(CLEAN_ORACLE, "   \n\t  ")
        assert rep.outcome is Outcome.FAILED


class TestConverterMarkers:

    @pytest.mark.parametrize("marker", [
        "-- DECODE: convert to CASE WHEN",
        "-- %ISOPEN not supported in PG, check manually",
        "-- NEXT_DAY not in PG: use custom function",
        "-- PRAGMA AUTONOMOUS_TRANSACTION removed",
        "-- TODO: finish this",
        "/* FIXME rewrite */",
    ])
    def test_marker_comment_flagged(self, marker):
        rep = _v().verify("", f"x := 1; {marker}\n")
        assert "RES026" in _rules_fired(rep)

    def test_marker_forces_partial_outcome(self):
        rep = _v().verify("", "x := 1; -- TODO: finish this\n")
        assert rep.outcome is Outcome.PARTIAL

    def test_ordinary_comment_is_not_a_marker(self):
        rep = _v().verify("", "x := 1; -- increments the running total\n")
        assert "RES026" not in _rules_fired(rep)


class TestStructuralFidelity:

    def test_dropped_if_branch_detected(self):
        original = ("PROCEDURE p IS BEGIN IF a THEN x(); END IF; "
                    "IF b THEN y(); END IF; END;")
        converted = "BEGIN IF a THEN x(); END IF; END;"
        rep = _v().verify(original, converted)
        assert "STR001" in _rules_fired(rep)

    def test_dropped_dml_detected(self):
        original = "BEGIN INSERT INTO t VALUES (1); INSERT INTO t VALUES (2); END;"
        converted = "BEGIN INSERT INTO t VALUES (1); END;"
        msgs = [f.message for f in _v().verify(original, converted).findings
                if f.rule_id == "STR001"]
        assert any("INSERT statement" in m for m in msgs)

    def test_preserved_structure_not_flagged(self):
        rep = _v().verify(CLEAN_ORACLE, CLEAN_PG)
        assert "STR001" not in _rules_fired(rep)

    def test_oracle_return_type_header_is_not_counted_as_a_return(self):
        """
        Regression: 'RETURN NUMBER IS' declares a type, 'RETURNS numeric' is its
        PL/pgSQL spelling. Counting the header would report a phantom loss.
        """
        rep = _v().verify(CLEAN_ORACLE, CLEAN_PG)
        msgs = [f.message for f in rep.findings if f.rule_id == "STR001"]
        assert not any("RETURN statement" in m for m in msgs)

    def test_parameter_arity_change_is_critical(self):
        original = "PROCEDURE p(a NUMBER, b NUMBER, c NUMBER) IS BEGIN NULL; END;"
        converted = ("CREATE FUNCTION p(a numeric, b numeric) RETURNS void "
                     "LANGUAGE plpgsql AS $$ BEGIN NULL; END; $$;")
        rep = _v().verify(original, converted)
        f = [x for x in rep.findings if x.rule_id == "STR002"]
        assert f and f[0].severity is Severity.CRITICAL

    def test_matching_arity_not_flagged(self):
        original = "PROCEDURE p(a NUMBER, b NUMBER) IS BEGIN NULL; END;"
        converted = ("CREATE FUNCTION p(a numeric, b numeric) RETURNS void "
                     "LANGUAGE plpgsql AS $$ BEGIN NULL; END; $$;")
        assert "STR002" not in _rules_fired(_v().verify(original, converted))

    def test_nested_parens_in_params_do_not_break_arity(self):
        original = "PROCEDURE p(a NUMBER(10,2), b VARCHAR2(50)) IS BEGIN NULL; END;"
        converted = ("CREATE FUNCTION p(a numeric(10,2), b varchar(50)) RETURNS void "
                     "LANGUAGE plpgsql AS $$ BEGIN NULL; END; $$;")
        assert "STR002" not in _rules_fired(_v().verify(original, converted))

    def test_no_original_means_no_structural_findings(self):
        rep = _v().verify("", "BEGIN NULL; END;")
        assert "STR001" not in _rules_fired(rep)


class TestRoutineShape:

    def test_trigger_without_return_is_critical(self):
        src = ("CREATE FUNCTION trg() RETURNS TRIGGER LANGUAGE plpgsql AS $$ "
               "BEGIN NEW.x := 1; END; $$;")
        rep = _v().verify("", src, object_type="trigger")
        assert "TRG001" in _rules_fired(rep)

    def test_trigger_with_return_new_not_flagged(self):
        src = ("CREATE FUNCTION trg() RETURNS TRIGGER LANGUAGE plpgsql AS $$ "
               "BEGIN NEW.x := 1; RETURN NEW; END; $$;")
        assert "TRG001" not in _rules_fired(_v().verify("", src, object_type="trigger"))

    def test_oracle_colon_binding_flagged(self):
        src = ("CREATE FUNCTION trg() RETURNS TRIGGER LANGUAGE plpgsql AS $$ "
               "BEGIN :NEW.x := 1; RETURN NEW; END; $$;")
        assert "TRG002" in _rules_fired(_v().verify("", src, object_type="trigger"))

    def test_package_is_reported_unsupported(self):
        rep = _v().verify("", "CREATE PACKAGE BODY hr IS BEGIN NULL; END;",
                          object_type="package")
        assert "PKG001" in _rules_fired(rep)
        assert rep.outcome is Outcome.UNSUPPORTED

    def test_function_with_return_type_but_no_return_flagged(self):
        src = ("CREATE FUNCTION f() RETURNS integer LANGUAGE plpgsql AS $$ "
               "BEGIN PERFORM 1; END; $$;")
        assert "FUN001" in _rules_fired(_v().verify("", src))

    def test_void_function_without_return_not_flagged(self):
        src = ("CREATE FUNCTION f() RETURNS void LANGUAGE plpgsql AS $$ "
               "BEGIN PERFORM 1; END; $$;")
        assert "FUN001" not in _rules_fired(_v().verify("", src))


# ── 6. Automatic remediation ──────────────────────────────────────────────────

class TestRemediation:

    def test_auto_fix_is_applied(self):
        src = "x := NVL(a, b);"
        rep = _v().verify("", src)
        res = Remediator().apply(src, rep.findings)
        assert "COALESCE(a, b)" in res.remediated
        assert res.changed

    def test_applied_fixes_are_reported(self):
        src = "x := NVL(a, b);"
        res = Remediator().apply(src, _v().verify("", src).findings)
        assert any("RES002" in a for a in res.applied)

    def test_unfixable_findings_are_reported_as_skipped(self):
        src = "SELECT * FROM emp CONNECT BY PRIOR id = mgr;"
        res = Remediator().apply(src, _v().verify("", src).findings)
        assert any("RES006" in s for s in res.skipped)

    def test_remediation_clears_the_finding(self):
        src = "v_name VARCHAR2(100);"
        rep = _v().verify("", src)
        res, rep2 = Remediator().apply_and_reverify("", src, rep.findings)
        assert "RES001" in _rules_fired(rep)
        assert "RES001" not in _rules_fired(rep2)

    def test_remediation_is_idempotent(self):
        src = "x := NVL(a, b); v VARCHAR2(10);"
        r = Remediator()
        first = r.apply(src, _v().verify("", src).findings)
        second = r.apply(first.remediated,
                         _v().verify("", first.remediated).findings)
        third = r.apply(second.remediated,
                        _v().verify("", second.remediated).findings)
        assert second.remediated == third.remediated

    def test_remediation_reduces_severity(self):
        src = "v_name VARCHAR2(100); x := NVL(a, b); EXECUTE IMMEDIATE s;"
        rep = _v().verify("", src)
        _, rep2 = Remediator().apply_and_reverify("", src, rep.findings)
        assert len(rep2.findings) < len(rep.findings)

    def test_no_findings_leaves_source_untouched(self):
        res = Remediator().apply(CLEAN_PG, [])
        assert res.remediated == CLEAN_PG
        assert not res.changed

    def test_multiple_distinct_fixes_apply_together(self):
        src = "v VARCHAR2(10); x := NVL(a,b); y := SYSDATE; EXECUTE IMMEDIATE s;"
        res = Remediator().apply(src, _v().verify("", src).findings)
        assert "VARCHAR2" not in res.remediated
        assert "NVL(" not in res.remediated
        assert "SYSDATE" not in res.remediated
        assert "EXECUTE IMMEDIATE" not in res.remediated

    def test_position_fix_preserves_argument_order(self):
        src = "v := POSITION(haystack, needle);"
        res = Remediator().apply(src, _v().verify("", src).findings)
        assert "strpos(haystack, needle)" in res.remediated

    def test_timestamp_interval_fix(self):
        src = "v := CURRENT_TIMESTAMP + 7;"
        res = Remediator().apply(src, _v().verify("", src).findings)
        assert "INTERVAL '7 day'" in res.remediated

    def test_trigger_colon_fix(self):
        src = ("CREATE FUNCTION t() RETURNS TRIGGER LANGUAGE plpgsql AS $$ "
               "BEGIN :NEW.x := 1; RETURN NEW; END; $$;")
        res = Remediator().apply(src, _v().verify("", src, object_type="trigger").findings)
        assert ":NEW" not in res.remediated
        assert "NEW.x" in res.remediated


# ── 7. Batch verification ─────────────────────────────────────────────────────

class TestBatchVerification:

    def _pairs(self):
        return [
            (CLEAN_ORACLE, CLEAN_PG, "good", "function"),
            ("", "x := NVL(a,b);", "residual", "block"),
            (CLEAN_ORACLE, "", "empty", "function"),
        ]

    def test_batch_verifies_every_pair(self):
        batch = BatchConversionVerifier().verify_pairs(self._pairs())
        assert batch.total == 3

    def test_outcome_breakdown(self):
        counts = BatchConversionVerifier().verify_pairs(self._pairs()).count_by_outcome()
        assert counts[Outcome.CLEAN.value] == 1
        assert counts[Outcome.PARTIAL.value] == 1
        assert counts[Outcome.FAILED.value] == 1

    def test_automation_rate(self):
        batch = BatchConversionVerifier().verify_pairs(self._pairs())
        assert batch.automation_rate == pytest.approx(33.3, abs=0.1)

    def test_empty_batch_reports_zero_rate_without_dividing_by_zero(self):
        assert BatchReport().automation_rate == 0.0

    def test_top_rules_ranks_by_frequency(self):
        pairs = [("", "x := NVL(a,b);", f"o{i}", "block") for i in range(3)]
        pairs.append(("", "d DATE;", "o9", "block"))
        batch = BatchConversionVerifier().verify_pairs(pairs)
        assert batch.top_rules(1)[0] == ("RES002", 3)

    def test_batch_json_is_serialisable(self):
        batch = BatchConversionVerifier().verify_pairs(self._pairs())
        data = json.loads(batch.to_json())
        assert data["total"] == 3
        assert len(data["objects"]) == 3

    def test_batch_summary_is_printable(self):
        out = BatchConversionVerifier().verify_pairs(self._pairs()).summary()
        assert "automation rate" in out

    def test_verify_transpile_results_integrates_with_the_transpiler(self):
        results = PLSQLTranspiler().transpile(
            "CREATE OR REPLACE PROCEDURE p IS BEGIN NULL; END;")
        batch = BatchConversionVerifier().verify_transpile_results([results])
        assert batch.total == 1


# ── 8. Negative, malformed and adversarial input ──────────────────────────────

class TestNegativeInput:

    def test_both_sides_empty(self):
        rep = _v().verify("", "")
        assert rep.outcome is Outcome.FAILED

    def test_no_original_still_verifies_the_target(self):
        rep = _v().verify("", "x := NVL(a,b);")
        assert "RES002" in _rules_fired(rep)

    def test_binary_garbage_does_not_crash(self):
        rep = _v().verify("", "\x00\x01\x02 \xff garbage")
        assert isinstance(rep.findings, list)

    def test_unicode_identifiers_are_handled(self):
        rep = _v().verify("", "v_ñame VARCHAR(10); v_日本 integer;")
        assert isinstance(rep.findings, list)

    def test_very_long_single_line_completes(self):
        src = "x := " + " || ".join(f"col_{i}" for i in range(5000)) + ";"
        rep = _v().verify("", src)
        assert isinstance(rep.findings, list)

    def test_deeply_nested_parens_do_not_recurse(self):
        src = "x := " + "(" * 400 + "1" + ")" * 400 + ";"
        rep = _v().verify("", src)
        fired = _rules_fired(rep)
        assert "SYN001" not in fired and "SYN002" not in fired

    def test_unterminated_loop_does_not_hang(self):
        rep = _v().verify("", "FOR r IN SELECT 1 LOOP INSERT INTO t VALUES (1);")
        assert isinstance(rep.findings, list)

    def test_many_objects_in_one_body_completes(self):
        src = "\n".join(f"x{i} := NVL(a,b);" for i in range(2000))
        rep = _v().verify("", src)
        assert len([f for f in rep.findings if f.rule_id == "RES002"]) == 2000

    def test_null_bytes_in_string_literal(self):
        rep = _v().verify("", "v := 'has\x00null';")
        assert isinstance(rep.findings, list)

    def test_crlf_line_endings_report_correct_lines(self):
        converted = "line1\r\nv := SYSDATE;\r\nline3"
        rep = _v().verify("", converted)
        res = [f for f in rep.findings if f.rule_id == "RES003"]
        assert res and res[0].line == 2

    def test_verifier_is_reusable_across_calls(self):
        v = _v()
        first = v.verify("", "x := NVL(a,b);")
        second = v.verify("", CLEAN_PG)
        assert "RES002" in _rules_fired(first)
        assert second.findings == []

    def test_verify_does_not_mutate_its_inputs(self):
        original, converted = CLEAN_ORACLE, "x := NVL(a,b);"
        _v().verify(original, converted)
        assert original == CLEAN_ORACLE
        assert converted == "x := NVL(a,b);"


# ── 9. End-to-end integration with the real transpiler ────────────────────────

class TestTranspilerIntegration:
    """
    These run the shipping transpiler and assert the verifier's judgement of its
    output. They are the contract between the two components.
    """

    def _convert_and_verify(self, oracle: str):
        r = PLSQLTranspiler().transpile(oracle)
        return r, _v().verify(r.original, r.converted, r.object_name, r.object_type)

    def test_trivial_procedure_round_trip(self):
        _, rep = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p IS BEGIN NULL; END;")
        assert isinstance(rep.outcome, Outcome)

    def test_date_arithmetic_defect_is_caught(self):
        """CURRENT_TIMESTAMP + 1 is a runtime error on PostgreSQL."""
        _, rep = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p IS v DATE; BEGIN v := SYSDATE + 1; END;")
        assert "SEM004" in _rules_fired(rep)

    def test_declaration_section_gets_a_declare_keyword(self):
        """Regression guard: Oracle implies DECLARE after IS, PL/pgSQL needs it."""
        conv, rep = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p(a NUMBER) IS\n  v NUMBER;\n"
            "BEGIN\n  v := 1;\nEND p;")
        assert "DECLARE" in conv.converted.upper()
        assert "SYN008" not in _rules_fired(rep)

    def test_parameterless_routine_converts_with_a_valid_body(self):
        """
        Regression guard: the header rewrite once required a parameter list, so
        a parameterless routine emitted a closing $$ with no opener.
        """
        conv, rep = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p IS v NUMBER; BEGIN v := 1; END;")
        assert conv.converted.count("$$") == 2
        fired = _rules_fired(rep)
        assert "SYN003" not in fired      # dollar quoting balanced
        assert "SYN005" not in fired      # LANGUAGE clause present
        assert rep.outcome is not Outcome.FAILED

    def test_out_parameter_mode_moves_before_the_name(self):
        """Oracle writes 'name OUT type'; PostgreSQL writes 'OUT name type'."""
        conv, _ = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p(p_in IN NUMBER, p_out OUT NUMBER) IS "
            "BEGIN p_out := p_in; END p;")
        assert "OUT p_out" in conv.converted

    def test_out_parameters_suppress_returns_void(self):
        """PostgreSQL derives the result type from OUT params and rejects void."""
        conv, rep = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p(p_out OUT NUMBER) IS "
            "BEGIN p_out := 1; END p;")
        assert "RETURNS void" not in conv.converted
        assert "FUN002" not in _rules_fired(rep)

    def test_deterministic_maps_to_immutable(self):
        conv, _ = self._convert_and_verify(
            "CREATE OR REPLACE FUNCTION f(a NUMBER) RETURN NUMBER DETERMINISTIC IS "
            "BEGIN RETURN a; END f;")
        assert "IMMUTABLE" in conv.converted

    def test_instr_becomes_strpos_with_the_same_argument_order(self):
        """
        Regression guard: INSTR was mapped to POSITION with comma arguments,
        which is both a syntax error and a reversal of the operands.
        """
        conv, rep = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p(a NUMBER) IS v NUMBER; "
            "BEGIN v := INSTR('abc', 'b'); END p;")
        assert "strpos('abc', 'b')" in conv.converted
        assert "SEM008" not in _rules_fired(rep)

    def test_decode_expands_to_a_valid_case_expression(self):
        """Regression guard: DECODE produced a CASE with a row-constructor."""
        conv, rep = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p(a NUMBER) IS v VARCHAR2(10); "
            "BEGIN v := DECODE(s,'A','x','y'); END p;")
        assert "CASE s WHEN 'A' THEN 'x' ELSE 'y' END" in conv.converted
        fired = _rules_fired(rep)
        assert "SEM019" not in fired and "RES026" not in fired

    def test_rownum_row_cap_becomes_limit(self):
        """Regression guard: ROWNUM became a window function inside WHERE."""
        conv, rep = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p(a NUMBER) IS v NUMBER; "
            "BEGIN SELECT id INTO v FROM t WHERE ROWNUM = 1; END p;")
        assert "LIMIT 1" in conv.converted
        assert "ROWNUM" not in conv.converted.upper()
        assert "SEM007" not in _rules_fired(rep)

    def test_decode_with_null_search_value_is_warned_about(self):
        """CASE cannot match NULL by equality the way DECODE does."""
        conv, _ = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p(a NUMBER) IS v VARCHAR2(10); "
            "BEGIN v := DECODE(s, NULL, 'empty', 'set'); END p;")
        assert any("NULL" in w for w in conv.warnings)

    def test_multi_argument_instr_is_flagged_not_silently_wrong(self):
        conv, _ = self._convert_and_verify(
            "CREATE OR REPLACE PROCEDURE p(a NUMBER) IS v NUMBER; "
            "BEGIN v := INSTR('abc', 'b', 2, 1); END p;")
        assert any("INSTR" in w for w in conv.warnings)

    def test_package_init_section_is_flattened(self):
        """A body with only an initialization section (BEGIN ... END pkg) is
        flattened to the package's init function (run once per session by
        the package's routines) — a converted package with a caveat (PKG002),
        not an unsupported one."""
        conv, rep = self._convert_and_verify(
            "CREATE OR REPLACE PACKAGE BODY hr_pkg IS BEGIN NULL; END hr_pkg;")
        assert "hr_pkg__pkg_init()" in conv.converted
        assert "PKG002" in _rules_fired(rep) and "PKG001" not in _rules_fired(rep)

    def test_every_transpiled_object_gets_a_verdict(self):
        sources = [
            "CREATE OR REPLACE PROCEDURE a IS BEGIN NULL; END;",
            "CREATE OR REPLACE FUNCTION b RETURN NUMBER IS BEGIN RETURN 1; END;",
            "CREATE OR REPLACE PACKAGE BODY c IS BEGIN NULL; END;",
        ]
        results = [PLSQLTranspiler().transpile(s) for s in sources]
        batch = BatchConversionVerifier().verify_transpile_results(results)
        assert batch.total == 3
        assert all(isinstance(r.outcome, Outcome) for r in batch.reports)
        assert 0.0 <= batch.automation_rate <= 100.0


class TestFalsePositivesFoundOnScott:
    """Both rules fired on legal code across most of SCOTT (2026-11-13)."""

    def test_cursor_loop_insert_is_not_a_select_into(self):
        src = ("FOR r IN (SELECT a, b FROM t WHERE x = 1) LOOP\n"
               "  INSERT INTO log_t (a, b) VALUES (r.a, r.b);\nEND LOOP;")
        assert "SEM005" not in _rules_fired(_v().verify("", src))

    def test_select_into_inside_a_loop_body_is_still_flagged(self):
        src = ("FOR r IN (SELECT id FROM t) LOOP\n"
               "  SELECT name INTO v FROM u WHERE u.id = r.id;\nEND LOOP;")
        hits = [f for f in _v().verify("", src).findings if f.rule_id == "SEM005"]
        assert len(hits) == 1 and hits[0].line == 2

    def test_commit_in_a_plain_procedure_is_legal(self):
        src = ("CREATE OR REPLACE PROCEDURE p() LANGUAGE plpgsql AS $$\n"
               "BEGIN UPDATE t SET a = 1; COMMIT; END $$;")
        assert "SEM017" not in _rules_fired(_v().verify("", src))

    def test_commit_in_a_procedure_with_an_exception_handler_is_flagged(self):
        src = ("CREATE OR REPLACE PROCEDURE p() LANGUAGE plpgsql AS $$\n"
               "BEGIN UPDATE t SET a = 1; COMMIT;\n"
               "EXCEPTION WHEN others THEN RAISE; END $$;")
        f = [x for x in _v().verify("", src).findings if x.rule_id == "SEM017"]
        assert f and "EXCEPTION handler" in f[0].message

    def test_commit_in_a_function_is_flagged_even_next_to_a_procedure(self):
        src = ("CREATE OR REPLACE PROCEDURE p() LANGUAGE plpgsql AS $$ BEGIN COMMIT; END $$;\n"
               "CREATE OR REPLACE FUNCTION f() RETURNS int LANGUAGE plpgsql AS $$\n"
               "BEGIN COMMIT; RETURN 1; END $$;")
        f = [x for x in _v().verify("", src).findings if x.rule_id == "SEM017"]
        assert len(f) == 1 and "FUNCTION" in f[0].message and f[0].line == 3

    def test_single_row_selects_need_no_strict(self):
        for src in ["SELECT nextval('s') INTO new.id;",                 # FROM DUAL removed
                    "SELECT COUNT(*) INTO v FROM t WHERE a = 1;",       # aggregate, no GROUP BY
                    "SELECT max(sal), min(sal) INTO v1, v2 FROM emp;"]:
            assert "SEM005" not in _rules_fired(_v().verify("", src)), src

    def test_grouped_aggregate_into_is_still_flagged(self):
        src = "SELECT COUNT(*) INTO v FROM t GROUP BY dept;"
        assert "SEM005" in _rules_fired(_v().verify("", src))


# ── false positives found on BANKCORE through ai-convert (2026-12-07) ──────

@pytest.mark.parametrize("rule,converted", [
    ("RES011", "l_req utl_http.req; l_req := UTL_HTTP.BEGIN_REQUEST(u); PERFORM UTL_SMTP.QUIT(c);"),
    ("RES010", "PERFORM DBMS_PIPE.SEND_MESSAGE('p'); PERFORM dbms_aqadm.start_queue('q');"),
    ("RES015", "DECLARE l_acc account%ROWTYPE; BEGIN NULL; END;"),
    ("SEM001", "UPDATE customer_document SET content = ''::bytea WHERE id = 1;"),
    ("SEM005", "SELECT p_value_r INTO p_value FROM dblink(_c, 'CALL p()') AS r(p_value_r numeric);"),
])
def test_rules_quiet_on_correct_conversions(rule, converted):
    assert rule not in _rules_fired(ConversionVerifier().verify("", converted))


def test_still_fires_where_it_should():
    assert "RES010" in _rules_fired(ConversionVerifier().verify("", "RETURN DBMS_DB_VERSION.VERSION;"))
    assert "SEM001" in _rules_fired(ConversionVerifier().verify("", "IF v = '' THEN NULL; END IF;"))


def test_trigger_returning_coalesce_new_old_is_fine():
    conv = ("CREATE FUNCTION t() RETURNS TRIGGER LANGUAGE plpgsql AS $$ BEGIN "
            "RETURN COALESCE(NEW, OLD); END; $$;")
    assert "TRG001" not in _rules_fired(ConversionVerifier().verify("", conv, "T", "trigger"))


def test_fun001_per_function_and_sql_functions():
    agg = ("CREATE FUNCTION s(a int, b int) RETURNS int LANGUAGE sql AS $$ SELECT a + b $$;\n"
           "CREATE AGGREGATE x(int) (SFUNC = s, STYPE = int);")
    assert "FUN001" not in _rules_fired(ConversionVerifier().verify("", agg))
    two = ("CREATE FUNCTION a() RETURNS int LANGUAGE plpgsql AS $$ BEGIN RETURN 1; END; $$;\n"
           "CREATE FUNCTION b() RETURNS int LANGUAGE plpgsql AS $$ BEGIN NULL; END; $$;")
    assert "FUN001" in _rules_fired(ConversionVerifier().verify("", two))


@pytest.mark.parametrize("oracle", [
    "FUNCTION f(p NUMBER) RETURN NUMBER RESULT_CACHE IS BEGIN RETURN p; END;",
    "FUNCTION f(p NUMBER(10,2) DEFAULT 1) RETURN NUMBER DETERMINISTIC IS BEGIN RETURN p; END;",
])
def test_header_return_with_clauses_is_not_a_statement(oracle):
    conv = "CREATE FUNCTION f(p numeric) RETURNS numeric LANGUAGE plpgsql AS $$ BEGIN RETURN p; END; $$;"
    assert "STR001" not in _rules_fired(ConversionVerifier().verify(oracle, conv))


@pytest.mark.parametrize("rule,oracle,converted", [
    ("TYP002", "l_risk BINARY_FLOAT := 0;", "l_risk REAL := 0;"),
    ("TYP003", "", "SELECT (DATE '1970-01-01')::TIMESTAMP"),
    ("RES005", "", "x := encode(decode(replace(gen_random_uuid()::text, '-', ''), 'hex'), 'hex');"),
    ("SEM005", "", "SELECT COALESCE(SUM(b.closing), 0) - r.ledger INTO l_diff FROM gl_balance b;"),
    ("SEM005", "", "SELECT col_cnt, desc_t INTO l_n, l_c FROM dbms_sql.describe_columns2(l_cur);"),
])
def test_more_correct_conversions_stay_quiet(rule, oracle, converted):
    assert rule not in _rules_fired(ConversionVerifier().verify(oracle, converted))


def test_type_and_decode_rules_still_fire():
    assert "TYP002" in _rules_fired(ConversionVerifier().verify("v NUMBER;", "v DOUBLE PRECISION;"))
    assert "TYP003" in _rules_fired(ConversionVerifier().verify("", "v DATE;"))
    assert "RES005" in _rules_fired(ConversionVerifier().verify("", "x := DECODE(a, 1, 'one', 'other');"))
    assert "SEM005" in _rules_fired(ConversionVerifier().verify("", "SELECT a INTO v FROM t WHERE id = 1;"))


@pytest.mark.parametrize("oracle,converted", [
    ("SELECT * FROM t WHERE id = 1 FOR UPDATE OF t.c; UPDATE t SET c = 1;",
     "SELECT * FROM t WHERE id = 1 FOR UPDATE; UPDATE t SET c = 1;"),
    ("TYPE rc IS REF CURSOR RETURN t%ROWTYPE; OPEN c FOR SELECT CURSOR(SELECT 1 FROM dual) FROM t;",
     "c REFCURSOR;"),
    ("INSERT INTO TABLE (SELECT tags FROM p WHERE id = 1) VALUES ('x');",
     "UPDATE p SET tags = array_append(tags, 'x') WHERE id = 1;"),
    ("BEGIN $IF DBMS_DB_VERSION.VERSION >= 19 $THEN RETURN 'a'; $END END;", "BEGIN RETURN 'a'; END;"),
])
def test_structure_probes_ignore_clauses_that_are_not_statements(oracle, converted):
    assert "STR001" not in _rules_fired(ConversionVerifier().verify(oracle, converted))


def test_lost_update_is_still_reported():
    assert "STR001" in _rules_fired(ConversionVerifier().verify(
        "UPDATE t SET a = 1; UPDATE t SET b = 2;", "UPDATE t SET a = 1;"))
