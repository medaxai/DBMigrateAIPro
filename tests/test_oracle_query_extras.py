"""LNNVL, KEEP (DENSE_RANK FIRST/LAST), SAMPLE and flashback queries.

The KEEP rewrite was checked live on PostgreSQL 17 against Oracle's result on
a table with tied keys, NULL values and a NULL key (MAX/MIN, FIRST/LAST,
ASC/DESC); LNNVL on TRUE/FALSE/NULL rows; SAMPLE with SEED and an alias.
"""
import re

from loguru import logger

from schema.transpiler import PLSQLTranspiler

logger.remove()


def _body(sql: str):
    r = PLSQLTranspiler().transpile(f"CREATE OR REPLACE PROCEDURE p IS n NUMBER; BEGIN {sql} END;")
    return r.converted, r.warnings


def test_lnnvl_is_not_coalesce_false():
    out, _ = _body("SELECT COUNT(*) INTO n FROM emp WHERE LNNVL(sal > 10) AND id = 1;")
    assert "(NOT COALESCE((sal > 10), false)) AND id = 1" in out
    assert "LNNVL" not in out


def test_keep_dense_rank_first_max():
    out, _ = _body("SELECT MAX(sal) KEEP (DENSE_RANK FIRST ORDER BY hired) INTO n FROM emp;")
    assert "(array_agg(sal ORDER BY hired, sal DESC NULLS LAST))[1]" in out


def test_keep_dense_rank_last_reverses_keys_with_oracle_null_order():
    out, _ = _body("SELECT MIN(sal) KEEP (DENSE_RANK LAST ORDER BY dept, hired DESC) INTO n FROM emp;")
    assert ("(array_agg(sal ORDER BY dept DESC NULLS FIRST, hired ASC NULLS LAST, "
            "sal ASC NULLS LAST))[1]") in out


def test_keep_with_sum_uses_the_compat_aggregate():
    out, warnings = _body("SELECT SUM(sal) KEEP (DENSE_RANK FIRST ORDER BY hired) INTO n FROM emp;")
    assert "ora_keep_sum((sal)::numeric, ora_sortkey(hired), false)" in out and "KEEP" not in out
    assert any("KEEP (DENSE_RANK" in w for w in warnings)


def test_sample_becomes_tablesample_with_alias_first():
    out, _ = _body("SELECT COUNT(*) INTO n FROM emp SAMPLE (10) SEED (7) e WHERE e.id > 0;")
    assert re.search(r"FROM emp\s+e TABLESAMPLE BERNOULLI \(10\) REPEATABLE \(7\) WHERE", out)
    out, _ = _body("SELECT COUNT(*) INTO n FROM emp SAMPLE BLOCK (5) WHERE id > 0;")
    assert "TABLESAMPLE SYSTEM (5) WHERE" in out


def test_flashback_query_is_reported():
    _, warnings = _body("SELECT COUNT(*) INTO n FROM emp AS OF TIMESTAMP SYSDATE - 1;")
    assert any("Flashback" in w for w in warnings)
