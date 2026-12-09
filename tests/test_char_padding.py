"""CHAR(n) blank padding in string functions (catalog SEM-21).

Oracle keeps a CHAR value's padding: CHAR(5) 'A1' is 'A1   ', LENGTH 5.
PostgreSQL stores the padding too but drops it whenever character(n)
becomes text, so length() says 2 and substr(c, 3) is ''. The converter
writes LENGTH as ora_length and the compatibility pack gives the other
string functions a character(n) overload that keeps the padding.
Expected values below were measured on Oracle 19c (table with
code CHAR(5) = 'A1', name VARCHAR2(10) = 'A1').
"""

import os

import pytest

from schema.transpiler import PLSQLTranspiler


def conv(src):
    return PLSQLTranspiler().transpile(src).converted


def test_length_becomes_ora_length():
    out = conv("FUNCTION f(c CHAR) RETURN NUMBER IS BEGIN RETURN LENGTH(c) + length(c); END;")
    assert "RETURN ora_length(c) + ora_length(c);" in out
    # not a qualified name or another function that ends in LENGTH
    out = conv("FUNCTION f(c CLOB) RETURN NUMBER IS BEGIN RETURN DBMS_LOB.GETLENGTH(c) + x.LENGTH(c); END;")
    assert "ora_length" not in out


def test_query_and_check_constraint():
    q = PLSQLTranspiler().convert_query("SELECT code FROM t WHERE LENGTH(code) = 5").converted
    assert "ora_length(code) = 5" in q
    from schema.metadata_migrator import MetadataMigrator
    m = MetadataMigrator.__new__(MetadataMigrator)
    m.tgt_db = "postgres"
    assert "oracle_compat.ora_length(code) = 5" in m._translate_condition("LENGTH(code) = 5")


def test_index_on_char_column_binds_the_char_version():
    from schema.metadata_migrator import MetadataMigrator
    m = MetadataMigrator.__new__(MetadataMigrator)
    m.tgt_db = "postgres"
    m._tgt_name = lambda n: n.lower()
    m._immutable = lambda e: e
    assert m._index_expr('SUBSTR("CODE",1,3)', {"CODE"}) == '(oracle_compat.substr("code",1,3))'
    assert m._index_expr('LENGTH("CODE")', {"CODE"}) == '(oracle_compat.ora_length("code"))'
    # a VARCHAR2 column keeps PostgreSQL's own function
    assert m._index_expr('SUBSTR("NAME",1,3)', {"CODE"}) == '(substr("name",1,3))'
    assert m._index_expr('UPPER("CODE")', {"CODE"}) == '(UPPER("code"))'


# ── on PostgreSQL (live) ────────────────────────────────────────────────────

DSN = os.environ.get("DBMIGRATE_PG_TEST_DSN")

# (Oracle expression, Oracle 19c's result)
ORACLE = [
    ("LENGTH(code)", 5),
    ("SUBSTR(code,3)", "   "),
    ("SUBSTR(code,2,3)", "1  "),
    ("INSTR(code,' ')", 3),
    ("INSTR(code,' ',1,2)", 4),
    ("REPLACE(code,' ','_')", "A1___"),
    ("REPLACE(code,' ')", "A1"),
    ("RPAD(code,7,'*')", "A1   **"),
    ("LPAD(code,7,'*')", "**A1   "),
    ("LTRIM(code,'A')", "1   "),
    ("RTRIM(code,'x')", "A1   "),
    ("TRANSLATE(code,' ','.')", "A1..."),
    ("INITCAP(code)", "A1   "),
    ("REGEXP_REPLACE(code,' ','_')", "A1___"),
    ("'[' || code || ']'", "[A1   ]"),
    ("TRIM(code)", "A1"),
    ("LENGTH(TRIM(code))", 2),
    ("LENGTH(CAST('   ' AS CHAR(3)))", 3),
    ("CASE WHEN SUBSTR(code,1,4) = 'A1' THEN 'Y' ELSE 'N' END", "N"),
    ("CASE WHEN code = 'A1' THEN 'Y' ELSE 'N' END", "Y"),
    ("LENGTH(name)", 2),
    ("SUBSTR(name,2)", "1"),
    ("LENGTH('')", None),
    ("LENGTH(12.5)", 4),
]


@pytest.fixture
def pg():
    psycopg2 = pytest.importorskip("psycopg2")
    from tests.live_compat import install_compat
    c = psycopg2.connect(DSN)
    compat = install_compat(c)
    cur = c.cursor()
    cur.execute(f"SET search_path TO public, {compat}")
    cur.execute("CREATE TEMP TABLE zz_char_t (code char(5), name varchar(10)); "
                "INSERT INTO zz_char_t VALUES ('A1', 'A1')")
    yield cur
    c.rollback()
    c.close()


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
@pytest.mark.parametrize("expr,want", ORACLE)
def test_queries_match_oracle(pg, expr, want):
    sql = PLSQLTranspiler().convert_query(f"SELECT {expr} FROM zz_char_t").converted
    pg.execute(sql)
    got = pg.fetchone()[0]
    assert (int(got) if isinstance(want, int) and got is not None else got) == want, sql


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_plsql_char_variable(pg):
    src = ("FUNCTION zz_char_f(p CHAR) RETURN VARCHAR2 IS v CHAR(6) := 'AB'; BEGIN "
           "RETURN LENGTH(v) || ':' || LENGTH(p) || ':' || SUBSTR(v, 2) || ':' || INSTR(p, ' '); END;")
    pg.execute(conv(src))
    pg.execute("SELECT zz_char_f(code) FROM zz_char_t")
    assert pg.fetchone()[0] == "6:5:B    :3"


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_char_index_still_used(pg):
    """An index on SUBSTR(char_col, ...) created the way the migrator writes
    it serves the converted query."""
    pg.execute("CREATE TEMP TABLE zz_char_i AS SELECT lpad(g::text, 6, '0')::char(8) AS code "
               "FROM generate_series(1, 20000) g")
    pg.execute("CREATE INDEX ON zz_char_i ((oracle_compat.substr(code, 1, 4)))")
    pg.execute("ANALYZE zz_char_i")
    q = PLSQLTranspiler().convert_query("SELECT count(*) FROM zz_char_i WHERE SUBSTR(code, 1, 4) = '0001'").converted
    pg.execute("EXPLAIN " + q)
    plan = "\n".join(r[0] for r in pg.fetchall())
    assert "Index" in plan, plan
    pg.execute(q)
    assert pg.fetchone()[0] == 100


# ── REGEXP_REPLACE replaces every match in Oracle ───────────────────────────

@pytest.mark.parametrize("src,want", [
    ("REGEXP_REPLACE(s, 'a', 'b')", "regexp_replace(s, 'a', 'b', 'g')"),
    ("REGEXP_REPLACE(s, 'a')", "regexp_replace(s, 'a', '', 'g')"),
    ("REGEXP_REPLACE(s, 'a', 'b', 2)", "regexp_replace(s, 'a', 'b', 2, 0)"),
    ("REGEXP_REPLACE(s, 'a', 'b', 1, 2)", "regexp_replace(s, 'a', 'b', 1, 2)"),
    ("REGEXP_REPLACE(s, 'a', 'b', 1, 0, 'i')", "regexp_replace(s, 'a', 'b', 1, 0, 'i')"),
    ("REGEXP_REPLACE(s, '^a', 'b', 1, 0, 'im')", "regexp_replace(s, '^a', 'b', 1, 0, 'in')"),
])
def test_regexp_replace_rewrite(src, want):
    assert PLSQLTranspiler().convert_query(f"SELECT {src} FROM t").converted == f"SELECT {want} FROM t"


# (expression, Oracle 19c's result)
ORACLE_REGEXP = [
    ("REGEXP_REPLACE('aaa','a','b')", "bbb"),
    ("REGEXP_REPLACE('aaa','a','b',2)", "abb"),
    ("REGEXP_REPLACE('aaa','a','b',1,2)", "aba"),
    ("REGEXP_REPLACE('aAa','a','b',1,0,'i')", "bbb"),
    ("REGEXP_REPLACE('aAa','a','b',1,1,'i')", "bAa"),
    ("REGEXP_REPLACE('abc','b')", "ac"),
]


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
@pytest.mark.parametrize("expr,want", ORACLE_REGEXP)
def test_regexp_replace_matches_oracle(pg, expr, want):
    pg.execute(PLSQLTranspiler().convert_query(f"SELECT {expr}").converted)
    assert pg.fetchone()[0] == want


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_varchar_and_text_keep_postgres_functions(pg):
    """The CHAR overloads never catch a varchar/text argument (its own
    trailing blanks are data) and ora_str_i stays unambiguous."""
    pg.execute("CREATE TEMP TABLE zz_vt (v varchar(10), x text); INSERT INTO zz_vt VALUES ('ab  ', 'ab  ')")
    pg.execute("SELECT ora_str_i(v), ora_str_i(x), ora_str_i('lit'), replace(v, 'a'), replace(x, 'a'), "
               "ora_length(v), substr(v, 3), rpad(v, 6, '*') FROM zz_vt")
    assert pg.fetchone() == ("ab  ", "ab  ", "lit", "b  ", "b  ", 4, "  ", "ab  **")


# ── CHAR = VARCHAR2 compares without blank-padding in Oracle ───────────────

# (condition, Oracle 19c) on c CHAR(5) = 'A1', v VARCHAR2 = 'A1', vp VARCHAR2 = 'A1   ', n CHAR(5) = 'A1'
ORACLE_CMP = [
    ("c = v", False), ("v = c", False), ("c = vp", True), ("c <> v", True), ("c != v", True),
    ("c = 'A1'", True), ("c = 'A1   '", True), ("c IN (v, 'X')", False), ("c IN ('A1', 'X')", True),
    ("c = CAST('A1' AS VARCHAR2(5))", False), ("c = SUBSTR(vp, 1, 2)", False), ("c = TRIM(c)", False),
    ("c = RTRIM(vp)", False), ("c = n", True), ("c > v", True), ("c < v", False), ("c >= v", True),
    ("c BETWEEN v AND 'Z'", True), ("c LIKE 'A1'", False), ("c LIKE v", False), ("c = UPPER(v)", False),
    ("c = NVL(v, 'x')", False),
]


@pytest.fixture
def pg_cmp(pg):
    pg.execute("CREATE TEMP TABLE zz_cmp (c char(5), v varchar(10), vp varchar(10), n char(5)); "
               "INSERT INTO zz_cmp VALUES ('A1', 'A1', 'A1   ', 'A1')")
    return pg


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
@pytest.mark.parametrize("cond,want", ORACLE_CMP)
def test_char_varchar_comparison_matches_oracle(pg_cmp, cond, want):
    sql = PLSQLTranspiler().convert_query(f"SELECT CASE WHEN {cond} THEN 1 ELSE 0 END FROM zz_cmp").converted
    pg_cmp.execute(sql)
    assert pg_cmp.fetchone()[0] == int(want), sql


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_other_comparisons_resolve_as_before(pg_cmp):
    """Only character-vs-varchar/text pairs take the new operators."""
    pg_cmp.execute("SELECT v = 'A1', v = 'A1'::text, 'A1'::text = v, vp = v, c = n, c = 'A1   ', "
                   "c::text = v, v = 'A1   '::varchar, NULL::bpchar = v FROM zz_cmp")
    assert pg_cmp.fetchone() == (True, True, True, False, True, True, True, False, None)


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_plsql_char_and_varchar2_variables(pg):
    src = ("FUNCTION zz_cmp_f RETURN VARCHAR2 IS vc CHAR(5) := 'A1'; vv VARCHAR2(5) := 'A1'; r VARCHAR2(10); BEGIN "
           "IF vc = vv THEN r := 'T'; ELSE r := 'F'; END IF; "
           "IF vc = 'A1' THEN r := r || 'T'; ELSE r := r || 'F'; END IF; "
           "IF vv = vc THEN r := r || 'T'; ELSE r := r || 'F'; END IF; RETURN r; END;")
    pg.execute(conv(src))
    pg.execute("SELECT zz_cmp_f()")
    assert pg.fetchone()[0] == "FTF"                        # measured on Oracle 19c


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_char_compare_keeps_index_and_hash_join(pg):
    pg.execute("CREATE TEMP TABLE zz_big AS SELECT lpad(g::text, 6)::char(8) AS c, lpad(g::text, 6)::varchar(8) AS v "
               "FROM generate_series(1, 50000) g")
    pg.execute("CREATE INDEX ON zz_big (c)")
    pg.execute("ANALYZE zz_big")
    for typ in ("varchar", "text"):
        pg.execute(f"PREPARE zz_p_{typ}({typ}) AS SELECT count(*) FROM zz_big WHERE c = $1")
        pg.execute(f"EXPLAIN EXECUTE zz_p_{typ}('  1234')")
        plan = "\n".join(r[0] for r in pg.fetchall())
        assert "Index" in plan, plan
        pg.execute(f"EXECUTE zz_p_{typ}('  1234')")
        assert pg.fetchone()[0] == 0                         # padded value is '  1234  '
        pg.execute(f"EXECUTE zz_p_{typ}('  1234  ')")
        assert pg.fetchone()[0] == 1
    pg.execute("EXPLAIN SELECT count(*) FROM zz_big a JOIN zz_big b ON a.c = b.v")
    assert "Hash Join" in "\n".join(r[0] for r in pg.fetchall())


@pytest.mark.skipif(not DSN, reason="DBMIGRATE_PG_TEST_DSN not set")
def test_varchar_lookups_keep_their_index(pg):
    pg.execute("CREATE TEMP TABLE zz_vi AS SELECT g::text::varchar(10) AS v FROM generate_series(1, 50000) g")
    pg.execute("CREATE INDEX ON zz_vi (v)")
    pg.execute("ANALYZE zz_vi")
    for where in ("v = '123'", "v IN ('123', '456')", "v = '123'::text", "v = '123'::varchar"):
        pg.execute(f"EXPLAIN SELECT * FROM zz_vi WHERE {where}")
        plan = "\n".join(r[0] for r in pg.fetchall())
        assert "Index" in plan and "ora_char" not in plan, (where, plan)
