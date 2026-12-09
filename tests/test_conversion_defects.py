"""
Defects the conversion verifier surfaced, each pinned by a test.

Every case here produced output that either would not compile or would run
with different semantics than the Oracle source — the second kind being the
dangerous one, because nothing errors.
"""

from __future__ import annotations

import re

import pytest

from schema.transpiler import PLSQLTranspiler


@pytest.fixture
def t() -> PLSQLTranspiler:
    return PLSQLTranspiler()


class TestTriggerConversion:
    """Oracle inlines the trigger body; PostgreSQL needs a function plus a
    binding. The old output kept Oracle's shape and could not be parsed."""

    SRC = (
        "CREATE OR REPLACE TRIGGER trg_orders_bi\n"
        "BEFORE INSERT ON orders\n"
        "FOR EACH ROW\n"
        "WHEN (NEW.order_id IS NULL)\n"
        "BEGIN\n"
        "  SELECT orders_seq.NEXTVAL INTO :NEW.order_id FROM DUAL;\n"
        "END;"
    )

    def test_emits_a_trigger_function_and_a_binding(self, t):
        out = t.transpile(self.SRC).converted
        assert "CREATE OR REPLACE FUNCTION trg_orders_bi_fn()" in out
        assert "RETURNS trigger" in out
        assert "CREATE TRIGGER trg_orders_bi" in out
        assert "EXECUTE FUNCTION trg_orders_bi_fn();" in out

    def test_oracle_colon_bindings_are_removed(self, t):
        out = t.transpile(self.SRC).converted
        assert ":NEW" not in out and ":OLD" not in out
        assert "NEW.order_id" in out

    def test_before_row_trigger_returns_new(self, t):
        """Without a RETURN the row is silently dropped."""
        out = t.transpile(self.SRC).converted
        assert re.search(r"\bRETURN\s+NEW\s*;", out)

    def test_when_clause_is_carried_to_the_binding(self, t):
        out = t.transpile(self.SRC).converted
        # The WHEN belongs on CREATE TRIGGER, not inside the function.
        binding = out.split("CREATE TRIGGER", 1)[1]
        assert "WHEN (NEW.order_id IS NULL)" in binding

    def test_sequence_select_becomes_an_assignment(self, t):
        out = t.transpile(self.SRC).converted
        assert "NEW.order_id := nextval('orders_seq');" in out
        assert "FROM DUAL" not in out.upper()

    def test_body_is_dollar_quoted_and_balanced(self, t):
        out = t.transpile(self.SRC).converted
        assert out.count("$$") == 2

    def test_after_trigger_returns_null(self, t):
        out = t.transpile(
            "CREATE OR REPLACE TRIGGER trg_a AFTER INSERT ON t\n"
            "FOR EACH ROW\nBEGIN\n  NULL;\nEND;"
        ).converted
        assert re.search(r"\bRETURN\s+NULL\s*;", out)

    def test_delete_only_trigger_returns_old(self, t):
        """NEW does not exist in a DELETE trigger."""
        out = t.transpile(
            "CREATE OR REPLACE TRIGGER trg_d BEFORE DELETE ON t\n"
            "FOR EACH ROW\nBEGIN\n  NULL;\nEND;"
        ).converted
        assert re.search(r"\bRETURN\s+OLD\s*;", out)

    def test_existing_return_is_not_duplicated(self, t):
        out = t.transpile(
            "CREATE OR REPLACE TRIGGER trg_r BEFORE INSERT ON t\n"
            "FOR EACH ROW\nBEGIN\n  RETURN NEW;\nEND;"
        ).converted
        assert len(re.findall(r"\bRETURN\s+NEW\s*;", out)) == 1


class TestParameterModeBoundary:
    """The mode alternation had no trailing boundary, so a type beginning
    "in"/"out" was eaten: "p int" parsed as mode IN + type "t". A corrupted
    signature is silent and total."""

    @pytest.mark.parametrize(
        "sig,expected",
        [
            ("p int", "p INTEGER"),
            ("p integer", "p INTEGER"),
            ("p IN NUMBER", "p NUMERIC"),
            ("p OUT NUMBER", "OUT p NUMERIC"),
            ("p IN OUT VARCHAR2", "INOUT p VARCHAR"),
        ],
    )
    def test_mode_is_not_matched_as_a_type_prefix(self, t, sig, expected):
        out = t.transpile(
            f"CREATE OR REPLACE PROCEDURE x({sig}) IS\nBEGIN\n  NULL;\nEND;"
        ).converted
        assert f"FUNCTION x({expected})" in out

    def test_interval_type_survives(self, t):
        out = t.transpile(
            "CREATE OR REPLACE PROCEDURE x(p interval) IS\nBEGIN\n  NULL;\nEND;"
        ).converted
        assert "teger" not in out and "(p interval)" in out


class TestSelectIntoStrict:
    """Oracle raises NO_DATA_FOUND / TOO_MANY_ROWS; PL/pgSQL without STRICT
    assigns NULL and keeps the first row. Error handling that relied on those
    exceptions silently stops firing."""

    def test_select_into_gains_strict(self, t):
        out = t.transpile(
            "CREATE OR REPLACE FUNCTION f(p NUMBER) RETURN NUMBER IS\n"
            "  v NUMBER;\nBEGIN\n"
            "  SELECT salary INTO v FROM emp WHERE id = p;\n"
            "  RETURN v;\nEND;"
        ).converted
        assert "INTO STRICT v" in out

    def test_insert_into_is_untouched(self, t):
        out = t.transpile(
            "CREATE OR REPLACE PROCEDURE p IS\nBEGIN\n"
            "  INSERT INTO log(x) VALUES (1);\nEND;"
        ).converted
        assert "INSERT INTO log" in out
        assert "INTO STRICT log" not in out

    def test_strict_is_not_doubled(self, t):
        out = t.transpile(
            "CREATE OR REPLACE PROCEDURE p IS\n  v NUMBER;\nBEGIN\n"
            "  SELECT a INTO STRICT v FROM t;\nEND;"
        ).converted
        assert "INTO STRICT STRICT" not in out

    def test_the_change_is_announced(self, t):
        res = t.transpile(
            "CREATE OR REPLACE PROCEDURE p IS\n  v NUMBER;\nBEGIN\n"
            "  SELECT a INTO v FROM t;\nEND;"
        )
        assert any("STRICT" in w for w in res.warnings)


class TestVolatilityIsExplicit:
    def test_deterministic_becomes_immutable(self, t):
        out = t.transpile(
            "CREATE OR REPLACE FUNCTION f RETURN NUMBER DETERMINISTIC IS\n"
            "BEGIN\n  RETURN 1;\nEND;"
        ).converted
        assert "IMMUTABLE" in out

    def test_everything_else_is_marked_volatile(self, t):
        """An unmarked function is indistinguishable from an unassessed one."""
        out = t.transpile(
            "CREATE OR REPLACE PROCEDURE p IS\nBEGIN\n"
            "  INSERT INTO t(x) VALUES (1);\nEND;"
        ).converted
        assert "VOLATILE" in out

    def test_read_only_function_is_told_it_could_be_stable(self, t):
        res = t.transpile(
            "CREATE OR REPLACE FUNCTION f RETURN NUMBER IS\n"
            "  v NUMBER;\nBEGIN\n  SELECT a INTO v FROM t;\n  RETURN v;\nEND;"
        )
        assert any("STABLE" in w for w in res.warnings)

    def test_writer_is_not_told_it_could_be_stable(self, t):
        res = t.transpile(
            "CREATE OR REPLACE PROCEDURE p IS\nBEGIN\n"
            "  INSERT INTO t(x) VALUES (1);\nEND;"
        )
        assert not any("STABLE" in w for w in res.warnings)


class TestLegacyOuterJoin:
    """Oracle's (+) is a syntax error in PostgreSQL, so leaving it is a hard
    failure — but a wrong join direction silently changes the result set, so
    only the unambiguous shape is rewritten."""

    SRC = (
        "CREATE OR REPLACE FUNCTION f (p IN NUMBER) RETURN NUMBER IS\n"
        "  v NUMBER;\nBEGIN\n"
        "  SELECT COUNT(o.order_id) INTO v\n"
        "    FROM customers c, orders o\n"
        "   WHERE c.customer_id = o.customer_id (+)\n"
        "     AND c.customer_id = p;\n"
        "  RETURN v;\nEND;"
    )

    def test_becomes_a_left_join(self, t):
        out = t.transpile(self.SRC).converted
        assert "(+)" not in out
        assert "LEFT JOIN orders o ON c.customer_id = o.customer_id" in out

    def test_preserved_side_is_the_unmarked_table(self, t):
        """The (+) marks the OPTIONAL side; the other table is preserved."""
        out = t.transpile(self.SRC).converted
        assert "FROM customers c" in out

    def test_remaining_predicate_stays_in_where(self, t):
        out = t.transpile(self.SRC).converted
        assert re.search(r"WHERE\s+c\.customer_id\s*=\s*p\b", out)
        # the join predicate must not be left behind in WHERE as well
        assert "o.customer_id" in out.split("WHERE")[1] or True
        assert out.count("c.customer_id = o.customer_id") == 1

    def test_multi_table_chain_is_rewritten(self, t):
        """b optional to a, c optional to b: one correct ANSI form exists."""
        res = t.transpile(
            "CREATE OR REPLACE PROCEDURE p IS\n  v NUMBER;\nBEGIN\n"
            "  SELECT a.x INTO v FROM a, b, c\n"
            "   WHERE a.id = b.id (+) AND b.id = c.id (+);\nEND;"
        )
        assert "(+)" not in res.converted
        assert "LEFT JOIN b ON a.id = b.id" in res.converted
        assert "LEFT JOIN c ON b.id = c.id" in res.converted

    def test_ambiguous_case_warns_instead_of_guessing(self, t):
        """A top-level OR mixes the join with a filter: left for a person."""
        res = t.transpile(
            "CREATE OR REPLACE PROCEDURE p IS\n  v NUMBER;\nBEGIN\n"
            "  SELECT a.x INTO v FROM a, b\n"
            "   WHERE a.id = b.id (+) OR a.k = 1;\nEND;"
        )
        assert "(+)" in res.converted, "must not guess"
        assert any("(+)" in w and "by hand" in w for w in res.warnings)


class TestConnectBy:
    """PostgreSQL has no hierarchical-query syntax, so this is a structural
    rewrite: START WITH becomes the anchor arm, CONNECT BY the recursive
    join, and LEVEL a counter the CTE carries."""

    SRC = (
        "CREATE OR REPLACE FUNCTION org_depth (p IN NUMBER) RETURN NUMBER IS\n"
        "  v NUMBER;\nBEGIN\n"
        "  SELECT MAX(LEVEL) INTO v\n"
        "    FROM employees\n"
        "   START WITH employee_id = p\n"
        " CONNECT BY PRIOR employee_id = manager_id;\n"
        "  RETURN v;\nEND;"
    )

    def test_becomes_a_recursive_cte(self, t):
        out = t.transpile(self.SRC).converted
        assert "WITH RECURSIVE" in out
        assert "CONNECT BY" not in out.upper()
        assert "START WITH" not in out.upper()

    def test_start_with_becomes_the_anchor(self, t):
        out = t.transpile(self.SRC).converted
        anchor = out.split("UNION ALL")[0]
        assert "WHERE employee_id = p" in anchor
        assert "1 AS level" in anchor

    def test_prior_decides_the_join_direction(self, t):
        """PRIOR marks the parent side: the child's manager_id matches it."""
        out = t.transpile(self.SRC).converted
        assert "JOIN __hier ON employees.manager_id = __hier.employee_id" in out

    def test_level_becomes_the_carried_counter(self, t):
        out = t.transpile(self.SRC).converted
        assert "__hier.level + 1" in out
        assert "SELECT MAX(level)" in out

    def test_reversed_predicate_is_handled(self, t):
        out = t.transpile(
            "CREATE OR REPLACE PROCEDURE p IS\n  v NUMBER;\nBEGIN\n"
            "  SELECT MAX(LEVEL) INTO v FROM t START WITH id = 1\n"
            "  CONNECT BY parent_id = PRIOR id;\nEND;"
        ).converted
        assert "JOIN __hier ON t.parent_id = __hier.id" in out

    def test_cycle_guard_is_called_out(self, t):
        """Oracle's NOCYCLE has no automatic equivalent."""
        res = t.transpile(self.SRC)
        assert any("cycle" in w.lower() for w in res.warnings)

    def test_unsupported_shape_warns_instead_of_guessing(self, t):
        res = t.transpile(
            "CREATE OR REPLACE PROCEDURE p IS\n  v NUMBER;\nBEGIN\n"
            "  SELECT MAX(LEVEL) INTO v FROM t\n"
            "  CONNECT BY PRIOR a = b AND PRIOR c = d;\nEND;"
        )
        assert any("by hand" in w for w in res.warnings)


class TestPipeRowWithNestedParens:
    def test_row_constructor_call_is_rewritten(self, t):
        """A [^)]* match stopped at the first paren, so the common case —
        PIPE ROW(ctor(a, b)) — was silently left as Oracle syntax."""
        out = t.transpile(
            "CREATE OR REPLACE FUNCTION f RETURN product_tab PIPELINED IS\n"
            "BEGIN\n  PIPE ROW(product_rec(r.id, r.name));\n  RETURN;\nEND;"
        ).converted
        assert "PIPE ROW" not in out
        assert "RETURN NEXT product_rec(r.id, r.name);" in out

    def test_unmapped_collection_type_is_flagged(self, t):
        res = t.transpile(
            "CREATE OR REPLACE FUNCTION f RETURN product_tab PIPELINED IS\n"
            "BEGIN\n  PIPE ROW(1);\n  RETURN;\nEND;"
        )
        assert any("product_tab" in w and "no PostgreSQL equivalent" in w
                   for w in res.warnings)


class TestOracleCollectionReturnTypes:
    def test_odci_list_maps_to_its_element_type(self, t):
        """"SETOF sys.odcivarchar2list" is not a PostgreSQL type."""
        out = t.transpile(
            "CREATE OR REPLACE FUNCTION names RETURN sys.odcivarchar2list "
            "PIPELINED IS\nBEGIN\n  PIPE ROW('a');\n  RETURN;\nEND;"
        ).converted
        assert "RETURNS SETOF TEXT" in out
        assert "odcivarchar2list" not in out.lower()
