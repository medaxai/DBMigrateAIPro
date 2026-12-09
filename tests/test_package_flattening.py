"""
Tests for Oracle package flattening.

A package has no PostgreSQL counterpart, so it must be split into one function
per routine. The risky parts are the ones that silently break a working system:
the flattened names, the rewritten call sites, and the loss of package state.
"""
import sys, os
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import re

import pytest

from schema.conversion_verifier import ConversionVerifier, Outcome
from schema.package_converter import PackageConverter
from schema.transpiler import PLSQLTranspiler


PACKAGE_BODY = """CREATE OR REPLACE PACKAGE BODY hr_admin IS

  PROCEDURE log_action (p_action IN VARCHAR2) IS
  BEGIN
    INSERT INTO hr_audit (action, logged_at) VALUES (p_action, SYSDATE);
  END log_action;

  FUNCTION headcount (p_dept_id IN NUMBER) RETURN NUMBER IS
    v_n NUMBER;
  BEGIN
    SELECT COUNT(*) INTO v_n FROM employees WHERE department_id = p_dept_id;
    log_action('headcount');
    RETURN v_n;
  END headcount;

END hr_admin;
"""


def _convert(src: str = PACKAGE_BODY):
    return PLSQLTranspiler().transpile(src)


def _rules(src: str = PACKAGE_BODY) -> set[str]:
    r = _convert(src)
    rep = ConversionVerifier().verify(r.original, r.converted,
                                      r.object_name, r.object_type)
    return {f.rule_id for f in rep.findings}


class TestFlattening:

    def test_package_is_detected(self):
        assert _convert().object_type == "package"

    def test_each_routine_becomes_its_own_function(self):
        converted = _convert().converted
        headers = re.findall(r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+([\w.]+)",
                             converted, re.IGNORECASE)
        assert len(headers) == 2

    def test_function_names_are_prefixed_with_the_package(self):
        converted = _convert().converted.lower()
        assert "hr_admin__log_action" in converted
        assert "hr_admin__headcount" in converted

    def test_no_package_keyword_survives(self):
        assert "PACKAGE BODY" not in _convert().converted.upper()

    def test_flattened_body_is_dollar_quoted(self):
        assert _convert().converted.count("$$") == 4      # two functions

    def test_routines_declare_a_language(self):
        assert _convert().converted.lower().count("language plpgsql") == 2

    def test_declaration_section_gets_declare(self):
        # headcount declares v_n, so its body needs an explicit DECLARE
        assert "DECLARE" in _convert().converted.upper()


class TestCallSiteRewriting:
    """
    An intra-package call that keeps its Oracle name compiles on PostgreSQL but
    fails at runtime with 'function does not exist'. This is the defect most
    likely to reach production unnoticed.
    """

    def test_intra_package_call_is_rewritten(self):
        converted = _convert().converted.lower()
        assert "hr_admin__log_action('headcount')" in converted

    def test_no_bare_oracle_call_remains(self):
        body = _convert().converted.lower()
        # every log_action( occurrence must be the qualified, flattened name
        for m in re.finditer(r"[\w.]*log_action\s*\(", body):
            assert "hr_admin__log_action" in m.group(0)

    def test_create_header_is_not_double_qualified(self):
        assert "public.public." not in _convert().converted.lower()

    def test_header_name_is_not_mangled_by_the_rewrite(self):
        headers = re.findall(r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+([\w.]+)\s*\(",
                             _convert().converted, re.IGNORECASE)
        assert sorted(h.lower() for h in headers) == [
            "public.hr_admin__headcount", "public.hr_admin__log_action"]


class TestVerdict:

    def test_flattened_package_is_not_reported_unsupported(self):
        r = _convert()
        rep = ConversionVerifier().verify(r.original, r.converted,
                                          r.object_name, r.object_type)
        assert rep.outcome is not Outcome.UNSUPPORTED
        assert "PKG001" not in {f.rule_id for f in rep.findings}

    def test_flattened_package_warns_about_lost_state(self):
        assert "PKG002" in _rules()

    def test_unflattened_package_is_still_unsupported(self):
        """A package the converter cannot split must not be waved through."""
        rep = ConversionVerifier().verify(
            "", "CREATE OR REPLACE PACKAGE BODY p IS BEGIN NULL; END;",
            object_type="package")
        assert rep.outcome is Outcome.UNSUPPORTED

    def test_conversion_emits_a_state_and_call_site_warning(self):
        text = " ".join(_convert().warnings).lower()
        assert "call site" in text
        assert "state" in text


class TestPublicPrivateNaming:

    def test_without_a_spec_every_routine_is_treated_as_public(self):
        """
        Marking everything private would prefix every name with an underscore
        and break call sites that a SPEC would have shown to be public.
        """
        converted = _convert().converted.lower()
        assert "_hr_admin__" not in converted

    def test_with_a_spec_private_routines_are_underscored(self):
        spec = ("CREATE OR REPLACE PACKAGE hr_admin IS\n"
                "  FUNCTION headcount (p_dept_id IN NUMBER) RETURN NUMBER;\n"
                "END hr_admin;\n")
        result = PackageConverter().convert("hr_admin", spec, PACKAGE_BODY)
        assert "_hr_admin__log_action" in result.pg_sql.lower()   # private
        assert re.search(r"(?<!_)hr_admin__headcount",
                         result.pg_sql.lower())                   # public


class TestRobustness:

    def test_empty_package_body_does_not_crash(self):
        r = _convert("CREATE OR REPLACE PACKAGE BODY empty_pkg IS END empty_pkg;")
        assert isinstance(r.converted, str)

    def test_package_with_no_routines_falls_back_without_raising(self):
        r = _convert("CREATE OR REPLACE PACKAGE BODY p IS BEGIN NULL; END p;")
        assert isinstance(r.converted, str)
        assert r.warnings

    def test_package_spec_only_does_not_crash(self):
        r = _convert("CREATE OR REPLACE PACKAGE hr IS\n"
                     "  PROCEDURE p(a IN NUMBER);\nEND hr;")
        assert isinstance(r.converted, str)

    def test_flattening_is_deterministic(self):
        assert _convert().converted == _convert().converted

    def test_original_source_is_preserved_on_the_result(self):
        assert _convert().original.strip() == PACKAGE_BODY.strip()
