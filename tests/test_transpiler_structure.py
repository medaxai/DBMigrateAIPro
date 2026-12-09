"""
Structural gate on transpiler output.

The existing transpiler tests assert on fragments — "this warning fired", "that
function name got swapped". None of them checked that what comes out is a
routine PostgreSQL can actually parse, so for a long time every PL/SQL fixture
converted to a body that opened ``AS $$`` and never closed it (or closed one it
never opened) while the suite stayed green.

These tests assert the *envelope*: argument list, RETURNS, LANGUAGE, and a
balanced dollar-quoted body. They deliberately say nothing about how well the
body was converted — unconvertible constructs are the honest 5%, and those are
covered by warnings, not by silence.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from schema.transpiler import PLSQLTranspiler

FIXTURES = sorted((Path(__file__).parent / "fixtures" / "oracle" / "plsql").glob("*.sql"))

ROUTINE_HEADER = re.compile(
    r"CREATE\s+OR\s+REPLACE\s+FUNCTION\s+(\w+)\s*\(", re.IGNORECASE
)


def _convert(path: Path) -> str:
    return PLSQLTranspiler().transpile(path.read_text(encoding="utf-8")).converted


@pytest.fixture(scope="module")
def transpiler() -> PLSQLTranspiler:
    return PLSQLTranspiler()


def test_fixtures_exist():
    # A silent empty glob would make every parametrized test below vacuous.
    assert FIXTURES, "no PL/SQL fixtures found — the structural gate would be a no-op"


@pytest.mark.parametrize("path", FIXTURES, ids=lambda p: p.stem)
class TestRoutineEnvelope:
    def test_dollar_quotes_are_balanced(self, path):
        """An odd count means the body is left hanging open — PG can't parse it."""
        converted = _convert(path)
        assert converted.count("$$") % 2 == 0, (
            f"unbalanced dollar-quoting in {path.name}:\n{converted}"
        )

    def test_body_is_opened_and_closed(self, path):
        converted = _convert(path)
        assert re.search(r"AS\s+\$\$", converted), f"body never opened in {path.name}"
        # Either spacing is valid PostgreSQL; assert the body is terminated,
        # not how it is punctuated.
        assert re.search(r"\$\$\s*;\s*$", converted), f"body never closed in {path.name}"

    def test_declares_plpgsql(self, path):
        converted = _convert(path)
        assert re.search(r"LANGUAGE\s+plpgsql", converted, re.IGNORECASE), (
            f"no LANGUAGE plpgsql in {path.name}:\n{converted}"
        )

    def test_has_argument_list(self, path):
        """PostgreSQL requires "()" even when Oracle omitted it entirely."""
        converted = _convert(path)
        assert ROUTINE_HEADER.search(converted), (
            f"routine header has no argument list in {path.name}:\n{converted}"
        )

    def test_returns_clause_present(self, path):
        converted = _convert(path)
        assert re.search(r"\n\s*RETURNS\s+\S+", converted, re.IGNORECASE), (
            f"no RETURNS clause in {path.name}:\n{converted}"
        )

    def test_no_oracle_is_as_left_in_header(self, path):
        """A leftover Oracle "IS" between the signature and the body is the tell
        that the header rewrite fell through entirely."""
        converted = _convert(path)
        header = converted.split("AS $$", 1)[0]
        assert not re.search(r"\)\s+IS\b", header, re.IGNORECASE), (
            f"unconverted Oracle IS in the header of {path.name}:\n{header}"
        )


class TestParameterlessRoutines:
    """Oracle allows a routine with no argument list at all; PostgreSQL doesn't.

    This shape used to fall through every header regex, because each one
    required a literal "(...)".
    """

    def test_parameterless_procedure(self, transpiler):
        result = transpiler.transpile(
            "CREATE OR REPLACE PROCEDURE do_nothing IS\nBEGIN\n  NULL;\nEND;"
        )
        converted = result.converted
        assert "CREATE OR REPLACE FUNCTION do_nothing()" in converted
        assert "RETURNS void" in converted
        assert re.search(r"LANGUAGE\s+plpgsql", converted, re.IGNORECASE)
        assert converted.count("$$") == 2

    def test_parameterless_function_keeps_return_type(self, transpiler):
        result = transpiler.transpile(
            "CREATE OR REPLACE FUNCTION emp_count RETURN NUMBER IS\n"
            "BEGIN\n  RETURN 1;\nEND;"
        )
        converted = result.converted
        assert "CREATE OR REPLACE FUNCTION emp_count()" in converted
        assert "RETURNS NUMERIC" in converted
        assert converted.count("$$") == 2

    def test_procedure_with_parameters_still_works(self, transpiler):
        """Guard against fixing the parameterless case by breaking the normal one."""
        result = transpiler.transpile(
            "CREATE OR REPLACE PROCEDURE greet(p_name VARCHAR2) IS\n"
            "BEGIN\n  NULL;\nEND;"
        )
        converted = result.converted
        assert "CREATE OR REPLACE FUNCTION greet(p_name VARCHAR)" in converted
        assert "RETURNS void" in converted
        assert converted.count("$$") == 2


class TestPipelined:
    def test_pipelined_becomes_setof_and_return_next(self, transpiler):
        result = transpiler.transpile(
            "CREATE OR REPLACE FUNCTION names RETURN sys.odcivarchar2list PIPELINED IS\n"
            "BEGIN\n  PIPE ROW('a');\n  RETURN;\nEND;"
        )
        converted = result.converted
        # The Oracle collection type is not a PG type — map to its element type.
        assert "RETURNS SETOF TEXT" in converted
        assert "PIPELINED" not in converted
        # The body rewrite must survive the header consuming the keyword.
        assert "RETURN NEXT 'a';" in converted
        assert "PIPE ROW" not in converted
        assert any("PIPELINED" in w for w in result.warnings)
        assert converted.count("$$") == 2


class TestCollectionTypesAreNotSilent:
    def test_table_of_warns(self, transpiler):
        result = transpiler.transpile(
            "CREATE OR REPLACE PROCEDURE load IS\n"
            "  TYPE id_array IS TABLE OF NUMBER;\n"
            "  v_ids id_array;\n"
            "BEGIN\n  NULL;\nEND;"
        )
        joined = " ".join(result.warnings)
        assert "IS TABLE OF" in joined and "[]" in joined, (
            "collection types must not convert silently — they don't convert at all"
        )
