"""
Tests for advanced PL/SQL constructs in the transpiler:
BULK COLLECT, FORALL, PIPELINED, %ROWTYPE, PRAGMA AUTONOMOUS_TRANSACTION.
"""
from pathlib import Path

import pytest

from schema.transpiler import PLSQLTranspiler

FIX = Path(__file__).parent / "fixtures" / "oracle" / "plsql"


def _t() -> PLSQLTranspiler:
    return PLSQLTranspiler()


def _read(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


# ── BULK COLLECT INTO ────────────────────────────────────────────────────────

class TestBulkCollect:
    def test_converted_to_array_query(self):
        """BULK COLLECT INTO is converted, not just warned about."""
        r = _t().transpile(_read("bulk_collect.sql"))
        assert "BULK COLLECT" not in r.converted.upper()
        assert "v_ids := ARRAY(SELECT employee_id FROM employees);" in r.converted

    def test_local_collection_type_becomes_array(self):
        r = _t().transpile(_read("bulk_collect.sql"))
        assert "v_ids NUMERIC[];" in r.converted
        assert "IS TABLE OF" not in r.converted.upper()


# ── FORALL ───────────────────────────────────────────────────────────────────

class TestForall:
    def test_forall_is_gone(self):
        r = _t().transpile(_read("bulk_collect.sql"))
        assert "FORALL" not in r.converted.upper()

    def test_body_after_forall_is_preserved(self):
        """The previous bug mangled .COUNT and dropped the UPDATE body."""
        r = _t().transpile(_read("bulk_collect.sql"))
        # The body of the FORALL (the UPDATE) must still appear in the output
        assert "UPDATE employees" in r.converted
        # And there should be no leftover '.COUNT' floating in the output
        assert ".COUNT" not in r.converted
        # FORALL becomes a FOR loop over the same range, element access v[i]
        assert "FOR i IN 1 .. coalesce(cardinality(v_ids), 0) LOOP" in r.converted
        assert "v_ids[i]" in r.converted and "END LOOP;" in r.converted


# ── PIPELINED + PIPE ROW ─────────────────────────────────────────────────────

class TestPipelined:
    def test_warning_emitted(self):
        r = _t().transpile(_read("pipelined_function.sql"))
        assert any("PIPELINED" in w.upper() for w in r.warnings)

    def test_pipelined_keyword_rewritten_to_setof(self):
        r = _t().transpile(_read("pipelined_function.sql"))
        # The PIPELINED keyword must not appear as a standalone token
        # (the function name 'emp_names_pipelined' is fine)
        import re
        assert not re.search(r"\bPIPELINED\b", r.converted, re.IGNORECASE)
        assert "SETOF" in r.converted.upper()

    def test_pipe_row_rewritten_to_return_next(self):
        r = _t().transpile(_read("pipelined_function.sql"))
        # PIPE ROW(rec.first_name) → RETURN NEXT rec.first_name;
        assert "PIPE ROW" not in r.converted.upper()
        assert "RETURN NEXT" in r.converted.upper()
        assert "rec.first_name" in r.converted


# ── %ROWTYPE ─────────────────────────────────────────────────────────────────

class TestRowtype:
    def test_rowtype_parameter_becomes_the_table_row_type(self):
        """CREATE FUNCTION rejects %ROWTYPE in its signature (verified on
        PostgreSQL 17); the table's own row type is the exact equivalent and
        keeps every field typed — RECORD did not."""
        r = _t().transpile(_read("rowtype_param.sql"))
        assert "update_emp(p_emp employees)" in r.converted
        assert "%ROWTYPE" not in r.converted.upper()
        assert "RECORD" not in r.converted.upper()

    def test_local_rowtype_is_kept(self):
        r = _t().transpile("CREATE OR REPLACE PROCEDURE p IS r employees%ROWTYPE; BEGIN NULL; END;")
        assert "r employees%ROWTYPE;" in r.converted

    def test_cursor_rowtype_becomes_record(self):
        r = _t().transpile("CREATE OR REPLACE PROCEDURE p IS CURSOR c IS SELECT 1 x FROM dual; "
                           "r c%ROWTYPE; BEGIN NULL; END;")
        assert "r RECORD;" in r.converted

    def test_record_insert_uses_row_expansion(self):
        r = _t().transpile("CREATE OR REPLACE PROCEDURE p (x IN employees%ROWTYPE) IS BEGIN "
                           "INSERT INTO employees VALUES x; END;")
        assert "INSERT INTO employees VALUES (x.*);" in r.converted


# ── PRAGMA AUTONOMOUS_TRANSACTION ────────────────────────────────────────────

class TestAutonomousTransaction:
    def test_pragma_stripped(self):
        r = _t().transpile(_read("autonomous_transaction.sql"))
        # The PRAGMA must be removed from executable code; comments are OK
        non_comment = "\n".join(
            ln for ln in r.converted.splitlines()
            if not ln.lstrip().startswith("--")
        )
        assert "PRAGMA" not in non_comment.upper()

    def test_warning_with_dblink_suggestion(self):
        r = _t().transpile(_read("autonomous_transaction.sql"))
        joined = " ".join(r.warnings).lower()
        assert "autonomous" in joined
        # Suggestion must point at dblink (or separate connection)
        assert "dblink" in joined or "separate connection" in joined

    def test_commit_inside_warned_about_procedure(self):
        """Procedure with COMMIT must surface PG procedure-vs-function caveat."""
        r = _t().transpile(_read("autonomous_transaction.sql"))
        joined = " ".join(r.warnings).lower()
        assert "procedure" in joined and ("commit" in joined or "rollback" in joined)
