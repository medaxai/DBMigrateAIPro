"""Executable catalog of Oracle → PostgreSQL conversion issues.

Every known incompatibility — collected from the AWS SCT action-code index,
the ora2pg PL/SQL assessment scores, the PostgreSQL wiki, Cybertec, Google
Cloud and AWS guides, and failures measured on real schemas — is one entry
with a runnable Oracle snippet. ``scripts/catalog_check.py`` converts each
snippet, compiles it on PostgreSQL and records the measured status, then
renders ``docs/conversion/ISSUE_CATALOG.md``. ``tests/test_issue_catalog.py``
re-checks the expectations on every commit, and the copilot knowledge base
ingests the same entries.

Entry fields
    id        stable key (area prefix + number)
    area      grouping for the document
    title     the issue in a few words
    oracle    Oracle source: a routine BODY (wrapped in a procedure) unless
              ``kind`` says otherwise
    kind      "body" (default) | "routine" (full CREATE ... text) | "type"
    expect    substrings the conversion must contain (empty = compile only)
    reject    substrings it must not contain
    postgres  the PostgreSQL mapping, in words
    sources   where the issue is documented
    redesign  True when no faithful automatic mapping exists (design work)
"""
from __future__ import annotations

SOURCES = {
    "aws-sct": "AWS SCT action code index — Oracle to Aurora PostgreSQL playbook "
               "(docs.aws.amazon.com/dms/latest/oracle-to-aurora-postgresql-migration-playbook)",
    "ora2pg": "ora2pg PL/SQL conversion docs and PLSQL.pm %UNCOVERED_SCORE (ora2pg.darold.net)",
    "pgwiki": "PostgreSQL wiki — Oracle to Postgres Conversion (wiki.postgresql.org)",
    "cybertec": "Cybertec — Oracle to PostgreSQL migration guides (cybertec-postgresql.com)",
    "google": "Google Cloud — Oracle to Cloud SQL/AlloyDB PostgreSQL developer guides",
    "aws-udt": "AWS playbook — Oracle and PostgreSQL user-defined types",
    "pg-docs": "PostgreSQL documentation (PL/pgSQL, porting from Oracle PL/SQL)",
    "measured": "measured on a real customer-like schema (SCOTT: 566 objects) with scripts/code_bench.py",
    "oracle-adb": "Oracle Autonomous Database docs — LogMiner restrictions, GoldenGate capture "
                  "prerequisites, connecting Python with a wallet (docs.oracle.com/en/cloud/paas/autonomous-database)",
    "oracle-23ai": "Oracle AI Database 23ai/26ai docs — native JSON, VECTOR, BOOLEAN, MAX_COLUMNS",
    "aws-blog": "AWS Database Blog — converting NUMBER and SYSDATE, unique constraints with NULLs",
    "python-oracledb": "python-oracledb docs — Thin mode, mTLS wallets (python-oracledb.readthedocs.io)",
    "list-250": "250-item Oracle to PostgreSQL failure-pattern list reviewed 2026-11-17 "
                "(schema, PL/SQL, built-ins, security, CDC, performance)",
    "web-2026-11": "web sweep 2026-11-17: Cybertec, AWS, Google, PostgreSQL docs and mailing lists, "
                   "ora2pg release notes, Oracle docs",
    "web-2026-12": "web sweep 2026-12-04: AWS DMS playbook and blogs, Microsoft and Google migration guides, "
                   "Red Gate, PostgreSQL docs and mailing lists (pgsql-performance, -general, -jdbc); every "
                   "difference re-measured on Oracle 19c and PostgreSQL 17",
}

#: Authoritative documentation per area: Oracle AI Database 26ai (the user's
#: reference set) and PostgreSQL. Cited by the document and the knowledge
#: base so every answer points at the official source.
_ORA = "https://docs.oracle.com/en/database/oracle/oracle-database/26"
_PG = "https://www.postgresql.org/docs/current"
DOCS = {
    "lnpls": ("Oracle PL/SQL Language Reference 26ai", f"{_ORA}/lnpls/index.html"),
    "sqlrf": ("Oracle SQL Language Reference 26ai", f"{_ORA}/sqlrf/index.html"),
    "arpls": ("Oracle PL/SQL Packages and Types Reference 26ai", f"{_ORA}/arpls/index.html"),
    "nlspg": ("Oracle Globalization Support Guide 26ai", f"{_ORA}/nlspg/index.html"),
    "pg-plpgsql": ("PostgreSQL PL/pgSQL", f"{_PG}/plpgsql.html"),
    "pg-porting": ("PostgreSQL: Porting from Oracle PL/SQL", f"{_PG}/plpgsql-porting.html"),
    "pg-functions": ("PostgreSQL Functions and Operators", f"{_PG}/functions.html"),
    "pg-datatypes": ("PostgreSQL Data Types", f"{_PG}/datatype.html"),
    "pg-sql": ("PostgreSQL SQL Commands", f"{_PG}/sql-commands.html"),
    "pg-triggers": ("PostgreSQL Triggers", f"{_PG}/triggers.html"),
    "adb-logminer": ("Autonomous Database: Oracle LogMiner",
                     "https://docs.oracle.com/en/cloud/paas/autonomous-database/serverless/adbsb/autonomous-logminer.html"),
    "adb-python": ("Autonomous Database: Connect Python Applications with a Wallet (mTLS)",
                   "https://docs.oracle.com/en/cloud/paas/autonomous-database/serverless/adbsb/connecting-python-mtls.html"),
    "pg-indexes-unique": ("PostgreSQL Unique Indexes (NULLS NOT DISTINCT)", f"{_PG}/indexes-unique.html"),
    "pg-planner-stats": ("PostgreSQL: Statistics Used by the Planner", f"{_PG}/planner-stats.html"),
    "pg-collation": ("PostgreSQL Collation Support", f"{_PG}/collation.html"),
    "pgjdbc-cursor": ("PgJDBC: Getting results based on a cursor",
                      "https://jdbc.postgresql.org/documentation/query/#getting-results-based-on-a-cursor"),
}
AREA_DOCS = {
    "Data types": ["sqlrf", "pg-datatypes"],
    "Built-in functions": ["sqlrf", "pg-functions"],
    "SQL syntax": ["sqlrf", "pg-sql"],
    "Joins & hierarchical queries": ["sqlrf", "pg-sql"],
    "PL/SQL statements": ["lnpls", "pg-plpgsql", "pg-porting"],
    "Cursors": ["lnpls", "pg-plpgsql"],
    "Exceptions & errors": ["lnpls", "pg-plpgsql"],
    "Collections & object types": ["lnpls", "pg-plpgsql", "pg-datatypes"],
    "Transactions": ["lnpls", "pg-plpgsql"],
    "Triggers": ["lnpls", "pg-triggers"],
    "Tables, indexes & DDL": ["sqlrf", "pg-sql"],
    "Packages & routines": ["lnpls", "pg-porting"],
    "Oracle-supplied packages": ["arpls", "pg-functions"],
    "Behaviour differences": ["sqlrf", "nlspg", "pg-porting"],
    "Autonomous Database": ["adb-logminer", "adb-python"],
    "Data load": ["sqlrf", "pg-datatypes"],
    "Security & administration": ["sqlrf", "pg-sql"],
    "Performance after cutover": ["pg-planner-stats", "pg-plpgsql"],
    "Application layer": ["pgjdbc-cursor", "pg-sql"],
}


def entry_docs(entry: dict) -> list:
    """[(title, url)] — the official references for an entry's area."""
    return [DOCS[k] for k in AREA_DOCS.get(entry.get("area", ""), [])]


# A small fixture every snippet may use; the checker creates it first.
FIXTURE_SQL = """
CREATE TABLE emp  (id numeric PRIMARY KEY, name varchar(100), dept numeric, sal numeric,
                   hired timestamp, mgr numeric, email varchar(200), status char(1));
CREATE TABLE dept (id numeric PRIMARY KEY, name varchar(100), loc numeric);
CREATE TABLE loc  (id numeric PRIMARY KEY, city varchar(100), kind varchar(10));
CREATE TABLE audit_log (id numeric, msg text, at timestamp);
CREATE SEQUENCE emp_seq;
CREATE SEQUENCE seq_audit;
"""

FIXTURE_TYPES = {
    "T_EMP_OBJ": {"TYPE": "TYPE T_EMP_OBJ AS OBJECT (id NUMBER, name VARCHAR2(100), sal NUMBER)"},
    "T_EMP_TAB": {"TYPE": "TYPE T_EMP_TAB AS TABLE OF T_EMP_OBJ"},
    "T_NUM_TAB": {"TYPE": "TYPE T_NUM_TAB AS TABLE OF NUMBER"},
}


def _e(id, area, title, oracle, postgres, sources, expect=(), reject=(), kind="body", redesign=False):
    return dict(id=id, area=area, title=title, oracle=oracle.strip("\n"), postgres=postgres,
                sources=list(sources), expect=list(expect), reject=list(reject), kind=kind,
                redesign=redesign)


A_TYPES, A_FUNC, A_SQL, A_JOIN, A_PLSQL, A_CUR, A_EXC, A_COLL, A_TXN, A_TRG, A_DDL, A_PKG, A_DBMS, A_SEM = (
    "Data types", "Built-in functions", "SQL syntax", "Joins & hierarchical queries",
    "PL/SQL statements", "Cursors", "Exceptions & errors", "Collections & object types",
    "Transactions", "Triggers", "Tables, indexes & DDL", "Packages & routines",
    "Oracle-supplied packages", "Behaviour differences")
A_ADB, A_LOAD = "Autonomous Database", "Data load"
A_SECU = "Security & administration"
A_PERF, A_APP = "Performance after cutover", "Application layer"

CATALOG = [
    # ── Data types ──────────────────────────────────────────────────────────
    _e("TYP-01", A_TYPES, "NUMBER / NUMBER(p,s) variables", "v NUMBER(10,2); BEGIN v := 1.5;",
       "numeric(p,s); integers may be integer/bigint for speed", ["aws-sct", "pgwiki"], ["NUMERIC(10,2)"]),
    _e("TYP-02", A_TYPES, "VARCHAR2 / NVARCHAR2", "v VARCHAR2(30 CHAR); BEGIN v := 'x';",
       "varchar(n) (PostgreSQL lengths are in characters)", ["aws-sct", "pgwiki"], ["VARCHAR(30)"]),
    _e("TYP-03", A_TYPES, "DATE carries a time of day", "v DATE; BEGIN v := SYSDATE;",
       "timestamp(0) — Oracle DATE has hours/minutes/seconds", ["pgwiki", "aws-sct"], ["TIMESTAMP"]),
    _e("TYP-04", A_TYPES, "PLS_INTEGER / BINARY_INTEGER", "v PLS_INTEGER := 0; BEGIN v := v + 1;",
       "integer", ["ora2pg"], ["INTEGER"]),
    _e("TYP-05", A_TYPES, "BOOLEAN variables", "v BOOLEAN := TRUE; BEGIN IF v THEN NULL; END IF;",
       "boolean (identical in PL/pgSQL)", ["pg-docs"]),
    _e("TYP-06", A_TYPES, "CLOB / BLOB variables", "c CLOB; b BLOB; BEGIN c := 'x';",
       "text / bytea", ["pgwiki", "aws-sct"], ["TEXT", "BYTEA"]),
    _e("TYP-07", A_TYPES, "%TYPE anchored declarations", "v emp.sal%TYPE; BEGIN v := 1;",
       "%TYPE works the same in PL/pgSQL", ["pg-docs"], ["emp.sal%TYPE"]),
    _e("TYP-08", A_TYPES, "%ROWTYPE records", "r emp%ROWTYPE; BEGIN SELECT * INTO r FROM emp WHERE id = 1;",
       "%ROWTYPE works the same", ["pg-docs"], ["emp%ROWTYPE"]),
    _e("TYP-09", A_TYPES, "RAW(n)", "v RAW(16); BEGIN NULL;", "bytea (no length)", ["aws-sct", "measured"],
       ["BYTEA"], ["BYTEA("]),
    _e("TYP-10", A_TYPES, "BINARY_FLOAT / BINARY_DOUBLE", "a BINARY_FLOAT; b BINARY_DOUBLE; BEGIN NULL;",
       "real / double precision", ["pgwiki"], ["REAL", "DOUBLE PRECISION"]),
    _e("TYP-11", A_TYPES, "ROWID / UROWID", "v ROWID; BEGIN SELECT ROWID INTO v FROM emp WHERE id = 1;",
       "no stable row address: ROWID used on one table with a single-column primary key becomes that key "
       "(a ctid changes on every UPDATE); otherwise ctid", ["aws-sct", "ora2pg"], redesign=True),
    _e("TYP-12", A_TYPES, "XMLTYPE", "x XMLTYPE; BEGIN x := XMLTYPE('<a/>');", "xml type + xpath()",
       ["aws-sct", "ora2pg"], redesign=True),
    _e("TYP-13", A_TYPES, "INTERVAL DAY TO SECOND", "v INTERVAL DAY TO SECOND; BEGIN v := NUMTODSINTERVAL(1, 'DAY');",
       "interval; NUMTODSINTERVAL(n,'DAY') → n * interval '1 day'", ["pgwiki"]),
    _e("TYP-14", A_TYPES, "TIMESTAMP WITH TIME ZONE keeps the zone", "v TIMESTAMP WITH TIME ZONE; BEGIN v := SYSTIMESTAMP;",
       "timestamptz stores UTC and converts on display; keep the zone in its own column if needed",
       ["pgwiki"]),

    # ── Built-in functions ──────────────────────────────────────────────────
    _e("FN-01", A_FUNC, "NVL", "v VARCHAR2(10); BEGIN v := NVL(v, 'x');", "coalesce(a, b)",
       ["pgwiki", "ora2pg"], reject=["NVL("]),
    _e("FN-02", A_FUNC, "NVL2", "v VARCHAR2(10); BEGIN v := NVL2(v, 'y', 'n');",
       "CASE WHEN a IS NOT NULL THEN b ELSE c END", ["pgwiki"], reject=["NVL2("]),
    _e("FN-03", A_FUNC, "DECODE", "v NUMBER; BEGIN v := DECODE(v, 1, 10, 2, 20, 0);",
       "CASE — note DECODE matches NULL = NULL, CASE x WHEN NULL never does", ["pgwiki", "ora2pg"],
       ["CASE"], ["DECODE("]),
    _e("FN-04", A_FUNC, "SYSDATE / SYSTIMESTAMP", "v DATE; BEGIN v := SYSDATE;",
       "clock_timestamp()/now() (transaction start vs statement)", ["pgwiki"], reject=["SYSDATE"]),
    _e("FN-05", A_FUNC, "ADD_MONTHS", "v DATE; BEGIN v := ADD_MONTHS(SYSDATE, 3);", "date + interval 'n months'",
       ["ora2pg"], reject=["ADD_MONTHS("]),
    _e("FN-06", A_FUNC, "MONTHS_BETWEEN", "v NUMBER; BEGIN v := MONTHS_BETWEEN(SYSDATE, SYSDATE - 40);",
       "oracle_months_between() from the compatibility pack — Oracle's fractional result",
       ["ora2pg", "measured"], ["oracle_months_between("], ["MONTHS_BETWEEN("]),
    _e("FN-07", A_FUNC, "LAST_DAY", "v DATE; BEGIN v := LAST_DAY(SYSDATE);",
       "date_trunc('month', d) + interval '1 month - 1 day'", ["ora2pg"], reject=["LAST_DAY("]),
    _e("FN-08", A_FUNC, "TRUNC(date)", "v DATE; BEGIN v := TRUNC(SYSDATE);", "date_trunc('day', d)",
       ["ora2pg"]),
    _e("FN-09", A_FUNC, "TO_DATE / TO_CHAR format models", "v DATE; BEGIN v := TO_DATE('2024-01-31', 'YYYY-MM-DD');",
       "to_date/to_timestamp; most format models match, 'J' and 'SSSSS' differ", ["ora2pg"]),
    _e("FN-10", A_FUNC, "INSTR with start/occurrence", "v NUMBER; BEGIN v := INSTR('a,b,c', ',', 1, 2);",
       "strpos() for 2 args; a helper for start/occurrence", ["ora2pg"], reject=["INSTR("]),
    _e("FN-11", A_FUNC, "SUBSTR with negative start", "v VARCHAR2(10); BEGIN v := SUBSTR('abcdef', -2);",
       "right(s, n) — PostgreSQL substr counts from the start only", ["pgwiki"]),
    _e("FN-12", A_FUNC, "LISTAGG", "v VARCHAR2(4000); BEGIN SELECT LISTAGG(name, ',') WITHIN GROUP (ORDER BY name) INTO v FROM emp;",
       "string_agg(x, ',' ORDER BY x)", ["aws-sct"], reject=["LISTAGG"]),
    _e("FN-13", A_FUNC, "SYS_GUID", "v RAW(16); BEGIN v := SYS_GUID();", "gen_random_uuid()",
       ["ora2pg"], reject=["SYS_GUID"]),
    _e("FN-14", A_FUNC, "REGEXP_LIKE", "v NUMBER; BEGIN IF REGEXP_LIKE('abc', '^a') THEN v := 1; END IF;",
       "s ~ pattern", ["ora2pg"]),
    _e("FN-15", A_FUNC, "REGEXP_SUBSTR / REGEXP_INSTR / REGEXP_COUNT",
       "v VARCHAR2(10); BEGIN v := REGEXP_SUBSTR('a1b2', '[0-9]');",
       "substring(s from pattern) / regexp_matches / regexp_count (PG15+)", ["ora2pg"]),
    _e("FN-16", A_FUNC, "GREATEST / LEAST with NULL", "v NUMBER; BEGIN v := GREATEST(1, NULL, 3);",
       "ora_greatest / ora_least (compatibility pack): NULL when any argument is NULL, as in Oracle — "
       "PostgreSQL's own GREATEST/LEAST ignore NULLs", ["aws-sct", "measured"], ["ora_greatest(1, NULL, 3)"]),
    _e("FN-17", A_FUNC, "TO_NUMBER", "v NUMBER; BEGIN v := TO_NUMBER('42');", "cast or to_number(s, fmt)",
       ["ora2pg"]),
    _e("FN-18", A_FUNC, "USER / SYS_CONTEXT('USERENV', ...)", "v VARCHAR2(30); BEGIN v := USER;",
       "current_user; SYS_CONTEXT → current_setting()/inet_client_addr()", ["ora2pg"]),
    _e("FN-19", A_FUNC, "NUMTODSINTERVAL / NUMTOYMINTERVAL",
       "v DATE; BEGIN v := SYSDATE + NUMTODSINTERVAL(2, 'HOUR');", "n * interval '1 hour'", ["pgwiki"]),
    _e("FN-20", A_FUNC, "EMPTY_CLOB() / EMPTY_BLOB()", "c CLOB; BEGIN c := EMPTY_CLOB();",
       "'' / ''::bytea", ["ora2pg", "measured"]),

    # ── SQL syntax ──────────────────────────────────────────────────────────
    _e("SQL-01", A_SQL, "FROM DUAL", "v NUMBER; BEGIN SELECT 1 INTO v FROM DUAL;", "SELECT without FROM",
       ["pgwiki"], reject=["DUAL"]),
    _e("SQL-02", A_SQL, "ROWNUM limit", "v NUMBER; BEGIN SELECT id INTO v FROM emp WHERE ROWNUM = 1;",
       "LIMIT n (ROWNUM is assigned before ORDER BY)", ["pgwiki", "ora2pg"], reject=["ROWNUM"]),
    _e("SQL-03", A_SQL, "seq.NEXTVAL / CURRVAL", "v NUMBER; BEGIN v := emp_seq.NEXTVAL;",
       "nextval('seq') / currval('seq')", ["pgwiki"], ["nextval('emp_seq')"]),
    _e("SQL-04", A_SQL, "MINUS", "v NUMBER; BEGIN SELECT COUNT(*) INTO v FROM (SELECT id FROM emp MINUS SELECT id FROM dept);",
       "EXCEPT", ["pgwiki"], reject=["MINUS"]),
    _e("SQL-05", A_SQL, "MERGE INTO", """BEGIN
  MERGE INTO dept d USING (SELECT 1 id, 'x' name FROM DUAL) s ON (d.id = s.id)
  WHEN MATCHED THEN UPDATE SET d.name = s.name
  WHEN NOT MATCHED THEN INSERT (id, name) VALUES (s.id, s.name);""",
       "MERGE (PostgreSQL 15+) or INSERT ... ON CONFLICT", ["aws-sct", "ora2pg"]),
    _e("SQL-06", A_SQL, "Subquery in FROM without alias", "v NUMBER; BEGIN SELECT COUNT(*) INTO v FROM (SELECT id FROM emp);",
       "PostgreSQL < 16 requires an alias", ["pgwiki"]),
    _e("SQL-07", A_SQL, "q'[...]' alternative quoting", "v VARCHAR2(20); BEGIN v := q'[it's]';",
       "standard '' quoting or $$...$$", ["ora2pg"], reject=["q'["]),
    _e("SQL-08", A_SQL, "Optimizer hints /*+ ... */", "v NUMBER; BEGIN SELECT /*+ INDEX(e) */ COUNT(*) INTO v FROM emp e;",
       "comments, ignored (pg_hint_plan if needed)", ["aws-sct"]),
    _e("SQL-09", A_SQL, "Database links  obj@link", "v NUMBER; BEGIN SELECT COUNT(*) INTO v FROM emp@remote_db;",
       "foreign tables via oracle_fdw/postgres_fdw in a schema per link", ["aws-sct", "measured"],
       ["remote_db.emp"], ["@"]),
    _e("SQL-10", A_SQL, "Synonyms (private and PUBLIC, chains, over database links)", "BEGIN NULL; -- CREATE SYNONYM ord FOR orders",
       "a table/view synonym becomes a view of the same name (writable, WITH security_invoker; PUBLIC ones in "
       "schema public, after the schema's own names); sequence/routine/package synonyms are replaced in "
       "converted code by the object they name", ["aws-sct", "measured"]),
    _e("SQL-11", A_SQL, "PIVOT / UNPIVOT", """v NUMBER; BEGIN
  SELECT COUNT(*) INTO v FROM (SELECT * FROM (SELECT name, loc, id FROM dept) PIVOT (SUM(id) AS s FOR loc IN (1 AS a, 2 AS b)));
  SELECT COUNT(*) INTO v FROM (SELECT id, k, val FROM dept UNPIVOT (val FOR k IN (id AS 'ID', loc AS 'LOC')));""",
       "PIVOT: aggregate(...) FILTER (WHERE col = value) grouped by the source's other columns (the source "
       "must be a subquery naming its columns; a bare table is explained, not guessed); UNPIVOT: CROSS JOIN "
       "LATERAL (VALUES ...), NULLs dropped unless INCLUDE NULLS", ["aws-sct", "measured"],
       ["FILTER (WHERE loc = 1) AS a_s", "CROSS JOIN LATERAL (VALUES ('ID', __s.id), ('LOC', __s.loc))"],
       ["PIVOT"]),
    _e("SQL-12", A_SQL, "MODEL clause", "BEGIN NULL; -- SELECT ... MODEL DIMENSION BY ...",
       "window functions / recursive CTE", ["aws-sct"], redesign=True),
    _e("SQL-13", A_SQL, "FOR UPDATE WAIT n / SKIP LOCKED", "r emp%ROWTYPE; BEGIN SELECT * INTO r FROM emp WHERE id = 1 FOR UPDATE SKIP LOCKED;",
       "FOR UPDATE SKIP LOCKED / NOWAIT; WAIT n → lock_timeout", ["aws-sct"]),
    _e("SQL-14", A_SQL, "INSERT ALL / INSERT FIRST (multi-table insert)", """BEGIN
  INSERT FIRST WHEN id > 10 THEN INTO dept (id) VALUES (id) ELSE INTO dept (id, name) VALUES (id, 'x')
  SELECT id FROM emp;""",
       "one statement of data-modifying CTEs: the source query runs once; FIRST adds "
       "'(earlier condition) IS NOT TRUE' to each later branch; ELSE when no WHEN is true",
       ["aws-sct", "measured"], ["WITH __src AS (SELECT id FROM emp)", "(id > 10) IS NOT TRUE"],
       ["INSERT FIRST", "INSERT ALL"]),
    _e("SQL-15", A_SQL, "DML error logging (LOG ERRORS)",
       "BEGIN INSERT INTO dept (id) SELECT id FROM emp LOG ERRORS INTO err$_dept ('t1') REJECT LIMIT 5;",
       "row-by-row loop, each row in a sub-block: failing rows go to the error table with ORA_ERR_NUMBER$ / "
       "MESG$ / ROWID$ / OPTYP$ / TAG$ and their values; past REJECT LIMIT the statement is undone and the "
       "row's error raised", ["aws-sct", "measured"], ["FOR __le_r IN SELECT * FROM (SELECT id FROM emp)",
                                                      "IF __le_n > 5 THEN"], ["LOG ERRORS INTO STRICT", "REJECT LIMIT"]),
    _e("SQL-16", A_SQL, "GROUPING SETS / CUBE / ROLLUP", "v NUMBER; BEGIN SELECT COUNT(*) INTO v FROM (SELECT dept, SUM(sal) FROM emp GROUP BY ROLLUP(dept)) x;",
       "supported natively", ["aws-sct"]),

    # ── Joins & hierarchical queries ────────────────────────────────────────
    _e("JOIN-01", A_JOIN, "(+) outer join, two tables", "v NUMBER; BEGIN SELECT COUNT(*) INTO v FROM emp e, dept d WHERE e.dept = d.id(+);",
       "LEFT JOIN", ["pgwiki", "ora2pg", "aws-sct"], ["LEFT JOIN dept d ON e.dept = d.id"], ["(+)"]),
    _e("JOIN-02", A_JOIN, "(+) outer join chain over 3+ tables",
       "v NUMBER; BEGIN SELECT COUNT(*) INTO v FROM emp e, dept d, loc l WHERE e.dept = d.id(+) AND d.loc = l.id(+) AND l.kind(+) = 'HQ';",
       "LEFT JOINs ordered by dependency; constant filters on the optional side go in ON",
       ["ora2pg", "measured"], ["LEFT JOIN loc l ON d.loc = l.id AND l.kind = 'HQ'"], ["(+)"]),
    _e("JOIN-03", A_JOIN, "CONNECT BY hierarchy", """v NUMBER; BEGIN
  SELECT MAX(LEVEL) INTO v FROM emp START WITH mgr IS NULL CONNECT BY PRIOR id = mgr;""",
       "WITH RECURSIVE (LEVEL carried as a counter; add a cycle guard)", ["pgwiki", "ora2pg", "aws-sct"],
       ["WITH RECURSIVE"], ["CONNECT BY"]),
    _e("JOIN-04", A_JOIN, "CONNECT BY string split idiom", """BEGIN
  FOR r IN (SELECT REGEXP_SUBSTR('a,b,c', '[^,]+', 1, LEVEL) tok FROM DUAL
            CONNECT BY REGEXP_SUBSTR('a,b,c', '[^,]+', 1, LEVEL) IS NOT NULL) LOOP NULL; END LOOP;""",
       "LATERAL regexp_matches(s, pattern, 'g')", ["measured"], ["regexp_matches("], ["CONNECT BY"]),
    _e("JOIN-05", A_JOIN, "CONNECT BY LEVEL row generator", """v NUMBER; BEGIN
  SELECT COUNT(*) INTO v FROM (SELECT LEVEL n FROM DUAL CONNECT BY LEVEL <= 5);""",
       "generate_series(1, n)", ["pgwiki"], ["generate_series(1, 5)"], ["CONNECT BY"]),
    _e("JOIN-06", A_JOIN, "SYS_CONNECT_BY_PATH / CONNECT_BY_ROOT / CONNECT_BY_ISLEAF", """BEGIN
  FOR r IN (SELECT SYS_CONNECT_BY_PATH(name, '/') p, CONNECT_BY_ROOT name top, CONNECT_BY_ISLEAF leaf
              FROM emp START WITH mgr IS NULL CONNECT BY PRIOR id = mgr) LOOP NULL; END LOOP;""",
       "columns carried by the recursive CTE: path built with concat() (NULL adds an empty segment, "
       "as in Oracle), root copied down, leaf = no child row", ["ora2pg", "measured"],
       ["__sys_path1", "__root1", "THEN 0 ELSE 1 END"],
       ["SYS_CONNECT_BY_PATH", "CONNECT_BY_ROOT", "CONNECT_BY_ISLEAF"]),

    # ── PL/SQL statements ───────────────────────────────────────────────────
    _e("PLS-01", A_PLSQL, "SELECT INTO must raise NO_DATA_FOUND / TOO_MANY_ROWS",
       "v NUMBER; BEGIN SELECT id INTO v FROM emp WHERE name = 'x';",
       "SELECT ... INTO STRICT", ["pgwiki", "pg-docs"], ["INTO STRICT v"]),
    _e("PLS-02", A_PLSQL, "INSERT after a cursor-FOR loop SELECT", """BEGIN
  FOR r IN (SELECT id FROM emp) LOOP INSERT INTO audit_log (id) VALUES (r.id); END LOOP;""",
       "INSERT INTO unchanged (no STRICT)", ["measured"], reject=["INTO STRICT audit_log"]),
    _e("PLS-03", A_PLSQL, "Implicit cursor-FOR loop record", "BEGIN FOR r IN (SELECT id FROM emp) LOOP NULL; END LOOP;",
       "declare r RECORD", ["measured"], ["r RECORD"]),
    _e("PLS-04", A_PLSQL, "EXECUTE IMMEDIATE ... INTO ... USING",
       "v NUMBER; BEGIN EXECUTE IMMEDIATE 'SELECT COUNT(*) FROM emp WHERE dept = :1' INTO v USING 10;",
       "EXECUTE ... INTO ... USING with $1 placeholders", ["aws-sct", "ora2pg"], reject=["IMMEDIATE"]),
    _e("PLS-05", A_PLSQL, "Bare procedure call statement", "BEGIN other_proc(1);",
       "PERFORM other_proc(1) (procedures convert to void functions)", ["measured"], ["PERFORM other_proc(1);"]),
    _e("PLS-06", A_PLSQL, "GOTO to end of loop", """BEGIN
  FOR i IN 1..3 LOOP IF i = 2 THEN GOTO next_i; END IF; <<next_i>> NULL; END LOOP;""",
       "CONTINUE; other GOTOs need restructuring", ["aws-sct", "ora2pg"], reject=["GOTO"]),
    _e("PLS-07", A_PLSQL, "Trailing comment after END",
       "CREATE OR REPLACE PROCEDURE probe IS BEGIN NULL;\nEND;\n/* exec probe; */", "dropped",
       ["measured"], reject=["*/;"], kind="routine"),
    _e("PLS-08", A_PLSQL, "Named END label  END proc_name;",
       "CREATE OR REPLACE PROCEDURE probe IS BEGIN NULL; END probe;", "END;", ["pg-docs"], kind="routine"),
    _e("PLS-09", A_PLSQL, "Conditional compilation $IF / $$PLSQL_UNIT",
       "v VARCHAR2(30); BEGIN $IF DBMS_DB_VERSION.VER_LE_11 $THEN v := 'old'; $ELSE v := $$PLSQL_UNIT; $END",
       "no preprocessor in PL/pgSQL: resolved at conversion as Oracle resolves it at compile time "
       "(source version, $$PLSQL_UNIT/LINE, the unit's PLSQL_CCFLAGS); only the branch that compiled is kept",
       ["aws-sct", "measured"], ["v := 'PROBE_PLS_09';"], ["$IF", "$END", "'old'"]),
    _e("PLS-10", A_PLSQL, "RETURNING ... INTO", "v NUMBER; BEGIN INSERT INTO dept (id) VALUES (5) RETURNING id INTO v;",
       "identical", ["pg-docs"]),
    _e("PLS-11", A_PLSQL, "SQL%ROWCOUNT", "v NUMBER; BEGIN UPDATE emp SET sal = sal; v := SQL%ROWCOUNT;",
       "GET DIAGNOSTICS v = ROW_COUNT", ["aws-sct", "ora2pg"], ["GET DIAGNOSTICS"]),
    _e("PLS-12", A_PLSQL, "SQL%FOUND / %NOTFOUND", "BEGIN UPDATE emp SET sal = sal WHERE id = 0; IF SQL%NOTFOUND THEN NULL; END IF;",
       "FOUND / NOT FOUND", ["aws-sct"], reject=["%NOTFOUND"]),
    _e("PLS-13", A_PLSQL, "Anonymous bind variables :x in static SQL", "v NUMBER; BEGIN SELECT COUNT(*) INTO v FROM emp WHERE dept = :p_dept;",
       "use the parameter name directly", ["aws-sct", "measured"]),

    # ── Cursors ─────────────────────────────────────────────────────────────
    _e("CUR-01", A_CUR, "Explicit cursor declaration", "CURSOR c1 IS SELECT id FROM emp; BEGIN NULL;",
       "c1 CURSOR IS/FOR ... (name first)", ["measured", "pg-docs"], ["c1 CURSOR IS"]),
    _e("CUR-02", A_CUR, "Parameterised cursor with defaults", "CURSOR c1 (p IN NUMBER DEFAULT 1) IS SELECT id FROM emp WHERE dept = p; BEGIN NULL;",
       "c1 CURSOR (p numeric) FOR ... (no defaults)", ["aws-sct"], ["c1 CURSOR (p NUMERIC) IS"]),
    _e("CUR-03", A_CUR, "OPEN/FETCH/CLOSE loop", """CURSOR c1 IS SELECT id FROM emp; v NUMBER; BEGIN
  OPEN c1; LOOP FETCH c1 INTO v; EXIT WHEN c1%NOTFOUND; END LOOP; CLOSE c1;""",
       "identical, %NOTFOUND → NOT FOUND", ["pg-docs"]),
    _e("CUR-04", A_CUR, "SYS_REFCURSOR OUT parameter",
       "CREATE OR REPLACE PROCEDURE probe (p OUT SYS_REFCURSOR) IS BEGIN OPEN p FOR SELECT id FROM emp; END;",
       "refcursor parameter / RETURNS refcursor", ["aws-sct"], kind="routine"),
    _e("CUR-05", A_CUR, "TYPE ... IS REF CURSOR", "TYPE rc IS REF CURSOR; c rc; BEGIN OPEN c FOR SELECT id FROM emp;",
       "refcursor", ["aws-sct"]),
    _e("CUR-06", A_CUR, "%ISOPEN", "CURSOR c1 IS SELECT id FROM emp; BEGIN IF c1%ISOPEN THEN CLOSE c1; END IF;",
       "track open state in a variable", ["aws-sct", "ora2pg"]),
    _e("CUR-07", A_CUR, "%ROWCOUNT on an explicit cursor", "CURSOR c1 IS SELECT id FROM emp; n NUMBER; BEGIN OPEN c1; n := c1%ROWCOUNT; CLOSE c1;",
       "count fetched rows in a variable", ["aws-sct", "ora2pg"]),

    # ── Exceptions & errors ─────────────────────────────────────────────────
    _e("EXC-01", A_EXC, "NO_DATA_FOUND / TOO_MANY_ROWS handlers", """v NUMBER; BEGIN
  SELECT id INTO v FROM emp WHERE id = 0;
EXCEPTION WHEN NO_DATA_FOUND THEN v := 0; WHEN TOO_MANY_ROWS THEN v := -1;""",
       "same names in PL/pgSQL (requires INTO STRICT)", ["pg-docs"], ["NO_DATA_FOUND"]),
    _e("EXC-02", A_EXC, "DUP_VAL_ON_INDEX", "BEGIN INSERT INTO dept (id) VALUES (1); EXCEPTION WHEN DUP_VAL_ON_INDEX THEN NULL;",
       "unique_violation", ["aws-sct"], ["unique_violation"]),
    _e("EXC-03", A_EXC, "RAISE_APPLICATION_ERROR", "BEGIN RAISE_APPLICATION_ERROR(-20001, 'bad');",
       "RAISE EXCEPTION '...' USING ERRCODE", ["pgwiki", "ora2pg"], ["RAISE EXCEPTION"]),
    _e("EXC-04", A_EXC, "User-defined exceptions", """e_bad EXCEPTION; BEGIN RAISE e_bad;
EXCEPTION WHEN e_bad THEN NULL;""", "RAISE EXCEPTION with a custom SQLSTATE", ["aws-sct"]),
    _e("EXC-05", A_EXC, "PRAGMA EXCEPTION_INIT", "e_fk EXCEPTION; PRAGMA EXCEPTION_INIT(e_fk, -2292); BEGIN NULL;",
       "map ORA- code to a SQLSTATE condition (foreign_key_violation)", ["aws-sct", "ora2pg"]),
    _e("EXC-06", A_EXC, "SQLCODE / SQLERRM", "v VARCHAR2(200); BEGIN NULL; EXCEPTION WHEN OTHERS THEN v := SQLCODE || SQLERRM;",
       "SQLSTATE / SQLERRM (SQLCODE is text in PG)", ["aws-sct", "ora2pg"]),
    _e("EXC-07", A_EXC, "WHEN OTHERS THEN NULL (swallowed errors)", "BEGIN DELETE FROM emp; EXCEPTION WHEN OTHERS THEN NULL;",
       "same syntax; flag for review — it hides failures", ["ora2pg"]),
    _e("EXC-08", A_EXC, "DBMS_UTILITY.FORMAT_ERROR_BACKTRACE", "v VARCHAR2(4000); BEGIN NULL; EXCEPTION WHEN OTHERS THEN v := DBMS_UTILITY.FORMAT_ERROR_BACKTRACE;",
       "GET STACKED DIAGNOSTICS ... PG_EXCEPTION_CONTEXT", ["measured"]),

    # ── Collections & object types ──────────────────────────────────────────
    _e("COL-01", A_COLL, "Schema OBJECT type", "TYPE T_EMP_OBJ AS OBJECT (id NUMBER, name VARCHAR2(100) NULL)",
       "composite type", ["aws-udt", "aws-sct", "measured"], ["CREATE TYPE"], kind="type"),
    _e("COL-02", A_COLL, "Schema TABLE OF / VARRAY type", "TYPE T_NUM_TAB AS TABLE OF NUMBER",
       "domain over an array", ["aws-udt", "measured"], ["CREATE DOMAIN"], kind="type"),
    _e("COL-03", A_COLL, "Function returning a collection (TABLE(fn()) callers)", """
CREATE OR REPLACE FUNCTION probe RETURN T_EMP_TAB AS v T_EMP_TAB; BEGIN
  SELECT T_EMP_OBJ(id, name, sal) BULK COLLECT INTO v FROM emp; RETURN v; END;""",
       "RETURNS SETOF element; callers use fn() as a table", ["aws-sct", "measured"],
       ["RETURNS SETOF t_emp_obj", "RETURN QUERY"], kind="routine"),
    _e("COL-04", A_COLL, "BULK COLLECT INTO", "v T_NUM_TAB; BEGIN SELECT id BULK COLLECT INTO v FROM emp;",
       "v := ARRAY(SELECT ...)", ["aws-sct", "ora2pg"], ["ARRAY(SELECT id FROM emp)"], ["BULK COLLECT"]),
    _e("COL-05", A_COLL, "FORALL", """v T_NUM_TAB; BEGIN SELECT id BULK COLLECT INTO v FROM emp;
  FORALL i IN 1 .. v.COUNT UPDATE emp SET sal = sal WHERE id = v(i);""",
       "FOR i IN ... LOOP <dml>; END LOOP", ["aws-sct", "ora2pg"], ["END LOOP"], ["FORALL"]),
    _e("COL-06", A_COLL, "Collection methods COUNT/EXTEND/DELETE/EXISTS",
       "v T_NUM_TAB := T_NUM_TAB(); n NUMBER; BEGIN v.EXTEND; v(1) := 5; n := v.COUNT; v.DELETE;",
       "cardinality(), ||, array_fill, '{}'", ["aws-sct"], ["cardinality(v)", "v[1] := 5"]),
    _e("COL-07", A_COLL, "Local TABLE OF ... INDEX BY PLS_INTEGER",
       "TYPE t_ids IS TABLE OF NUMBER INDEX BY PLS_INTEGER; v t_ids; BEGIN v(1) := 1;",
       "array of the element type", ["aws-sct", "ora2pg"], ["NUMERIC[]"]),
    _e("COL-08", A_COLL, "Associative array INDEX BY VARCHAR2",
       "TYPE t_map IS TABLE OF NUMBER INDEX BY VARCHAR2(30); m t_map; BEGIN m('a') := 1;",
       "jsonb object: element read/assign, FIRST/NEXT/LAST/PRIOR in binary key order, EXISTS/COUNT/DELETE",
       ["aws-sct", "aws-udt", "measured"], ["m jsonb", "jsonb_set("]),
    _e("COL-09", A_COLL, "Local RECORD type", "TYPE r_t IS RECORD (a NUMBER, b VARCHAR2(10)); r r_t; BEGIN r.a := 1;",
       "a schema-level composite type, or RECORD", ["aws-sct", "ora2pg"]),
    _e("COL-10", A_COLL, "Object type methods (TYPE BODY)", "BEGIN NULL; -- MEMBER FUNCTION ...",
       "<type>__<method> functions: MEMBER takes self first (attributes read through self), a MEMBER "
       "PROCEDURE returns the changed object (SELF is IN OUT), STATIC takes its own arguments; v.m(...) / "
       "T.m(...) calls rewritten", ["aws-sct", "measured"]),
    _e("COL-11", A_COLL, "Nested table columns", "BEGIN NULL; -- CREATE TABLE t (c t_num_tab) NESTED TABLE c STORE AS ...",
       "array column or a child table", ["aws-sct", "aws-udt"], redesign=True),
    _e("COL-12", A_COLL, "PIPELINED / PIPE ROW", """
CREATE OR REPLACE FUNCTION probe RETURN T_NUM_TAB PIPELINED AS BEGIN
  FOR r IN (SELECT id FROM emp) LOOP PIPE ROW(r.id); END LOOP; RETURN; END;""",
       "RETURNS SETOF + RETURN NEXT", ["ora2pg", "aws-sct"], ["RETURN NEXT"], kind="routine"),

    # ── Transactions ────────────────────────────────────────────────────────
    _e("TXN-01", A_TXN, "COMMIT / ROLLBACK inside routines", "BEGIN UPDATE emp SET sal = sal; COMMIT;",
       "PROCEDURE (and every procedure calling it), invoked with CALL; search_path set in the body",
       ["aws-sct", "ora2pg", "pgwiki", "measured"], ["CREATE OR REPLACE PROCEDURE"]),
    _e("TXN-02", A_TXN, "PRAGMA AUTONOMOUS_TRANSACTION", "PRAGMA AUTONOMOUS_TRANSACTION; BEGIN INSERT INTO audit_log (msg) VALUES ('x'); COMMIT;",
       "body as <name>_atx run in a second session through dblink by a wrapper with the original "
       "name and parameters; commits on its own and survives the caller's rollback",
       ["aws-sct", "google", "ora2pg"], ["dblink_exec", "_atx", "dbm_atx_open()"]),
    _e("TXN-03", A_TXN, "SAVEPOINT / ROLLBACK TO in routines", """n NUMBER; BEGIN
  SAVEPOINT a; UPDATE emp SET sal = sal * 2; SELECT SUM(sal) INTO n FROM emp;
  IF n > 1000 THEN ROLLBACK TO a; END IF;""",
       "a sub-block that raises a private SQLSTATE to undo its work (PL/pgSQL's implicit savepoint); "
       "converted when nothing in the region runs after the rollback, otherwise reported",
       ["aws-sct", "ora2pg", "measured"], ["EXCEPTION WHEN SQLSTATE 'P0S01' THEN NULL;"], ["ROLLBACK TO", "SAVEPOINT a"]),
    _e("TXN-04", A_TXN, "SET TRANSACTION ISOLATION LEVEL", "BEGIN SET TRANSACTION ISOLATION LEVEL SERIALIZABLE;",
       "same, but only as the transaction's first statement", ["aws-sct"]),

    # ── Triggers ────────────────────────────────────────────────────────────
    _e("TRG-01", A_TRG, "Row trigger with :NEW/:OLD", "BEGIN NULL; -- see trigger converter",
       "trigger function + CREATE TRIGGER; :NEW → NEW", ["aws-sct", "pgwiki", "measured"]),
    _e("TRG-02", A_TRG, "SELECT seq.NEXTVAL INTO :NEW.col FROM DUAL", "BEGIN NULL; -- see trigger converter",
       "NEW.col := nextval('seq')", ["measured"]),
    _e("TRG-03", A_TRG, "INSERTING / UPDATING('col') / DELETING", "BEGIN NULL; -- see trigger converter",
       "TG_OP; UPDATING('c') → NEW.c IS DISTINCT FROM OLD.c", ["aws-sct"]),
    _e("TRG-04", A_TRG, "COMPOUND TRIGGER", "BEGIN NULL; -- COMPOUND TRIGGER",
       "one trigger per timing point; the shared declarations carried between them in "
       "transaction-local settings and re-initialised before each statement", ["aws-sct", "measured"]),
    _e("TRG-05", A_TRG, "INSTEAD OF trigger on a view", "BEGIN NULL; -- INSTEAD OF",
       "INSTEAD OF triggers exist on views", ["aws-sct"]),
    _e("TRG-06", A_TRG, "System / DDL / LOGON triggers", "BEGIN NULL; -- AFTER LOGON ON DATABASE",
       "event triggers (DDL only); no logon trigger", ["aws-sct"], redesign=True),
    _e("TRG-07", A_TRG, "FOLLOWS / PRECEDES ordering", "BEGIN NULL; -- FOLLOWS other_trg",
       "PostgreSQL fires triggers in name order", ["aws-sct"]),
    _e("TRG-08", A_TRG, "Disabled triggers", "BEGIN NULL; -- ALTER TRIGGER t DISABLE",
       "ALTER TABLE ... DISABLE TRIGGER (kept disabled)", ["measured"]),

    # ── Tables, indexes & DDL ───────────────────────────────────────────────
    _e("DDL-01", A_DDL, "Standalone sequences", "BEGIN NULL; -- CREATE SEQUENCE s START WITH 1041",
       "CREATE SEQUENCE starting at LAST_NUMBER; MAXVALUE clamped to bigint", ["measured"]),
    _e("DDL-02", A_DDL, "Identifiers longer than 63 bytes", "BEGIN NULL;",
       "deterministic hashed names; collisions reported", ["measured"]),
    _e("DDL-03", A_DDL, "Foreign key column type differs from the referenced key", "BEGIN NULL;",
       "align the referencing column type (NUMBER(30,0) vs NUMBER(10))", ["measured"]),
    _e("DDL-04", A_DDL, "Global temporary tables", "BEGIN NULL;",
       "an UNLOGGED template (guarded, never holds rows); each converted routine that uses it first runs "
       "ora_gtt_ensure, which creates the session's temporary copy (ON COMMIT DELETE / PRESERVE ROWS kept); "
       "pg_temp is searched first, so the code is unchanged", ["aws-sct", "pgwiki", "measured"]),
    _e("DDL-05", A_DDL, "Index-organized tables", "BEGIN NULL;", "regular table + PK (CLUSTER once)",
       ["aws-sct"]),
    _e("DDL-06", A_DDL, "Bitmap / reverse-key / domain indexes", "BEGIN NULL;",
       "btree/gin/brin; bitmap scans are automatic", ["aws-sct"]),
    _e("DDL-07", A_DDL, "Virtual columns", "BEGIN NULL;", "GENERATED ALWAYS AS (...) STORED (PG12+)",
       ["aws-sct", "pgwiki"]),
    _e("DDL-08", A_DDL, "Partitioning (range/list/hash/interval/reference)", "BEGIN NULL;",
       "declarative partitioning; interval/reference partitions need scripting", ["aws-sct"]),
    _e("DDL-09", A_DDL, "Materialized views with fast refresh", "BEGIN NULL;",
       "materialized views; incremental refresh needs custom logic", ["aws-sct"], redesign=True),
    _e("DDL-10", A_DDL, "Views (incl. WITH READ ONLY / CHECK OPTION)", "BEGIN NULL;",
       "views; READ ONLY by privileges", ["aws-sct"]),
    _e("DDL-11", A_DDL, "NOVALIDATE / disabled constraints", "BEGIN NULL;",
       "NOT VALID; disabled FKs are not created", ["measured"]),
    _e("DDL-12", A_DDL, "Empty string stored as NULL in NOT NULL columns", "BEGIN NULL;",
       "'' is a value in PostgreSQL; check NOT NULL columns", ["pgwiki", "google"]),

    # ── Packages & routines ─────────────────────────────────────────────────
    _e("PKG-01", A_PKG, "Package procedures/functions", "BEGIN NULL;",
       "one function per routine, named pkg__routine; calls rewritten", ["aws-sct", "google"]),
    _e("PKG-02", A_PKG, "Package variables and initialisation block", "BEGIN NULL;",
       "session state via custom GUCs or a temp table", ["aws-sct", "google"], redesign=True),
    _e("PKG-03", A_PKG, "Overloaded routines", "BEGIN NULL;",
       "PostgreSQL overloads by argument types — one function per signature", ["aws-sct"]),
    _e("PKG-04", A_PKG, "OUT / IN OUT parameters", """
CREATE OR REPLACE PROCEDURE probe (p_in IN NUMBER, p_out OUT NUMBER) IS BEGIN p_out := p_in * 2; END;""",
       "OUT parameters (functions return them as a record)", ["aws-sct"], kind="routine"),
    _e("PKG-05", A_PKG, "Default parameter values", """
CREATE OR REPLACE FUNCTION probe (p IN NUMBER DEFAULT 1) RETURN NUMBER IS BEGIN RETURN p; END;""",
       "DEFAULT supported", ["pg-docs"], kind="routine"),
    _e("PKG-06", A_PKG, "Named notation  p => v", "BEGIN other_proc(p => 1);", "p => v supported",
       ["pg-docs"]),
    _e("PKG-07", A_PKG, "DETERMINISTIC functions", """
CREATE OR REPLACE FUNCTION probe (p IN NUMBER) RETURN NUMBER DETERMINISTIC IS BEGIN RETURN p; END;""",
       "IMMUTABLE", ["ora2pg"], ["IMMUTABLE"], kind="routine"),
    _e("PKG-08", A_PKG, "Java / external (C) routines", "BEGIN NULL;", "PL/Java or rewrite",
       ["aws-sct"], redesign=True),
    _e("PKG-09", A_PKG, "Wrapped (encrypted) PL/SQL source", "BEGIN NULL;",
       "source must be obtained unwrapped", ["aws-sct"], redesign=True),

    # ── Oracle-supplied packages (see schema/dbms_map.py for all 59 members) ─
    _e("DBMS-01", A_DBMS, "DBMS_OUTPUT.PUT_LINE", "BEGIN DBMS_OUTPUT.PUT_LINE('hi');", "RAISE NOTICE",
       ["ora2pg", "aws-sct"], ["RAISE NOTICE"]),
    _e("DBMS-02", A_DBMS, "DBMS_LOB.GETLENGTH / SUBSTR / INSTR", "c CLOB; n NUMBER; BEGIN n := DBMS_LOB.GETLENGTH(c);",
       "length() / substr() / strpos()", ["aws-sct"], reject=["DBMS_LOB"]),
    _e("DBMS-03", A_DBMS, "DBMS_RANDOM", "n NUMBER; BEGIN n := DBMS_RANDOM.VALUE;", "random()", ["ora2pg"],
       reject=["DBMS_RANDOM"]),
    _e("DBMS-04", A_DBMS, "DBMS_UTILITY.GET_TIME", "n NUMBER; BEGIN n := DBMS_UTILITY.GET_TIME;",
       "extract(epoch from clock_timestamp())*100", ["ora2pg"]),
    _e("DBMS-05", A_DBMS, "DBMS_LOCK.SLEEP / DBMS_SESSION.SLEEP", "BEGIN DBMS_LOCK.SLEEP(1);", "pg_sleep()",
       ["ora2pg"], reject=["DBMS_LOCK"]),
    _e("DBMS-06", A_DBMS, "DBMS_SQL dynamic cursors", """c INTEGER; n INTEGER; BEGIN
  c := DBMS_SQL.OPEN_CURSOR;
  DBMS_SQL.PARSE(c, 'UPDATE emp SET sal = sal WHERE id = :id', DBMS_SQL.NATIVE);
  DBMS_SQL.BIND_VARIABLE(c, ':id', 1);
  n := DBMS_SQL.EXECUTE(c);
  DBMS_SQL.CLOSE_CURSOR(c);""",
       "OPEN/PARSE/BIND/DEFINE/EXECUTE/FETCH_ROWS/COLUMN_VALUE/CLOSE -> EXECUTE ... USING or OPEN ... FOR "
       "EXECUTE + FETCH; placeholders bound by name at run time (ora_sql_binds); DDL runs at PARSE",
       ["aws-sct", "measured"], ["EXECUTE ora_sql_binds(__dsql_c, ARRAY['id']::text[]) USING 1;"], ["DBMS_SQL."]),
    _e("DBMS-07", A_DBMS, "DBMS_SCHEDULER / DBMS_JOB", "BEGIN NULL; -- DBMS_SCHEDULER.CREATE_JOB",
       "existing jobs read from ALL_SCHEDULER_JOBS become pg_cron jobs: calendar strings converted only where "
       "cron gives the same run times (checked against EVALUATE_CALENDAR_STRING), procedure and PL/SQL-block "
       "jobs call the converted code, disabled jobs stay inactive; a script when pg_cron is elsewhere",
       ["aws-sct", "ora2pg", "measured"]),
    _e("DBMS-08", A_DBMS, "UTL_FILE", "BEGIN NULL; -- UTL_FILE.FOPEN", "COPY / file_fdw / application",
       ["aws-sct", "ora2pg"], redesign=True),
    _e("DBMS-09", A_DBMS, "UTL_HTTP / UTL_MAIL / UTL_SMTP", "BEGIN NULL; -- UTL_HTTP.REQUEST",
       "application layer or the http extension", ["aws-sct"], redesign=True),

    # ── Behaviour differences ───────────────────────────────────────────────
    _e("PKG-10", A_PKG, "Types declared in a package spec (TABLE OF / RECORD / REF CURSOR / INDEX BY)",
       "BEGIN NULL;", "schema-level types <package>__<type> created first; references renamed; %TYPE fields "
       "resolved from the source columns", ["aws-sct", "measured"]),
    _e("PKG-11", A_PKG, "Exceptions declared in a package spec", "BEGIN NULL;",
       "declarations carried into each routine using them: one SQLSTATE across the package", ["measured"]),
    _e("PLS-14", A_PLSQL, "Dynamic SQL with binds and RETURNING INTO",
       "s VARCHAR2(200); n VARCHAR2(80); BEGIN s := 'UPDATE emp SET sal = sal WHERE id = :1 RETURNING name INTO :2'; "
       "EXECUTE IMMEDIATE s USING 1 RETURNING INTO n;",
       ":n placeholders -> $1..$n by position when the statement runs (ora_sql_pos); EXECUTE ... INTO ... USING",
       ["aws-sct", "measured"], ["EXECUTE ora_sql_pos(s) INTO n USING 1"]),
    _e("PLS-16", A_PLSQL, "FOR i IN REVERSE lo..hi",
       "BEGIN FOR i IN REVERSE 1..10 LOOP NULL; END LOOP;",
       "bounds swapped: PL/pgSQL counts down from the FIRST bound (PostgreSQL 18 manual 41.13)",
       ["pg-docs", "measured"], ["REVERSE 10 .. 1"]),
    _e("TXN-05", A_TXN, "SAVEPOINT at block start + ROLLBACK TO in its exception handler",
       "BEGIN BEGIN SAVEPOINT s1; UPDATE emp SET sal = 1; EXCEPTION WHEN OTHERS THEN ROLLBACK TO s1; END;",
       "dropped: PL/pgSQL rolls the block back on a caught exception (PostgreSQL 18 manual 41.13.2.1)",
       ["pg-docs"], reject=["SAVEPOINT"]),
    _e("PLS-15", A_PLSQL, "END LOOP <label> that is really a missing ';'", "CREATE OR REPLACE PROCEDURE probe IS "
       "BEGIN FOR i IN 1..2 LOOP NULL; end loop\ncommit;\nEND;",
       "label dropped; Oracle never ran the 'commit' it swallowed", ["measured"],
       ["END LOOP;"], kind="routine"),
    _e("SQL-17", A_SQL, "FOR UPDATE OF column", "n NUMBER; BEGIN SELECT sal INTO n FROM emp WHERE id = 1 FOR UPDATE OF sal NOWAIT;",
       "FOR UPDATE [NOWAIT|SKIP LOCKED] (PostgreSQL names tables, not columns)", ["aws-sct", "measured"],
       ["FOR UPDATE NOWAIT"], ["OF sal"]),
    _e("COL-13", A_COLL, "FORALL ... SAVE EXCEPTIONS / SQL%BULK_EXCEPTIONS",
       "TYPE t IS TABLE OF NUMBER INDEX BY PLS_INTEGER; v t; BEGIN "
       "FORALL i IN 1 .. v.COUNT SAVE EXCEPTIONS UPDATE emp SET sal = 1 WHERE id = v(i);",
       "per-row BEGIN/EXCEPTION collecting index/SQLSTATE/message, ORA-24381 raised as SQLSTATE UB381",
       ["aws-sct", "measured"], ["UB381"], ["FORALL"]),
    _e("JOIN-07", A_JOIN, "ORDER SIBLINGS BY in a hierarchical query",
       "BEGIN FOR x IN (SELECT e.id FROM emp e START WITH e.mgr IS NULL CONNECT BY PRIOR e.id = e.mgr "
       "ORDER SIBLINGS BY e.name) LOOP NULL; END LOOP;",
       "recursive CTE carrying the sort path; ORDER BY path gives Oracle's depth-first order",
       ["ora2pg", "measured"], ["ORDER BY __path"], ["SIBLINGS"]),
    _e("FN-21", A_FUNC, "TO_CLOB / TO_NCLOB", "c CLOB; BEGIN c := TO_CLOB('x');", "::text",
       ["measured"], reject=["TO_CLOB("]),
    _e("SEM-11", A_SEM, "Text inserted into a DATE / NUMBER column (implicit conversion)", "BEGIN NULL;",
       "type-aware repair: the target's column type decides; ora_to_date() (NLS) / ::numeric",
       ["measured"]),
    _e("SEM-12", A_SEM, "NLS-format date literal compared with a DATE column", "BEGIN NULL;",
       "type-aware repair wraps the literal in ora_to_date() when the column is a date", ["measured"]),
    _e("SEM-13", A_SEM, "ALTER TABLE ... DISABLE / ENABLE CONSTRAINT in dynamic SQL", """BEGIN
  EXECUTE IMMEDIATE 'ALTER TABLE emp DISABLE CONSTRAINT emp_dept_fk';
  UPDATE emp SET dept = 99 WHERE dept = 10;
  EXECUTE IMMEDIATE 'ALTER TABLE emp ENABLE NOVALIDATE CONSTRAINT emp_dept_fk';""",
       "no disabled constraints in PostgreSQL: ora_disable_constraint saves the definition and drops it; "
       "ora_enable_constraint adds it back (validated, or NOT VALID for NOVALIDATE)", ["aws-sct", "measured"],
       ["ora_disable_constraint('emp', 'emp_dept_fk')", "ora_enable_constraint('emp', 'emp_dept_fk', false)"],
       ["DISABLE CONSTRAINT", "ENABLE NOVALIDATE"]),
    _e("SEM-01", A_SEM, "Empty string is NULL in Oracle", "v VARCHAR2(10) := ''; BEGIN IF v IS NULL THEN NULL; END IF;",
       "'' IS NOT NULL in PostgreSQL — audit IS NULL tests and concatenation", ["pgwiki", "google", "ora2pg"]),
    _e("SEM-02", A_SEM, "NULL concatenation", "v VARCHAR2(20); w VARCHAR2(20); BEGIN v := 'a' || NULL; w := v || w;",
       "every || chain becomes concat(...), which skips NULLs as Oracle's || does; NULLIF(concat(...), '') "
       "when the chain has no literal (an empty result is NULL in Oracle). Generated columns, index "
       "expressions and CHECKs use the IMMUTABLE coalesce(x::text, '') || ... form", ["pgwiki", "measured"],
       ["concat('a', NULL)", "NULLIF(concat(ora_str(v), ora_str(w)), '')"], ["'a' || NULL"]),
    _e("SEM-03", A_SEM, "Unquoted identifiers fold to upper vs lower case", "BEGIN NULL;",
       "lower case in PostgreSQL; quoted mixed-case names must match exactly", ["pgwiki", "aws-sct"]),
    _e("SEM-04", A_SEM, "Implicit type conversion in comparisons (number = string)",
       "v NUMBER; s VARCHAR2(10) := '1'; BEGIN SELECT COUNT(*) INTO v FROM emp WHERE id = s;",
       "compatibility pack operators convert the string to a number, as Oracle does",
       ["cybertec", "measured"]),
    _e("SEM-08", A_SEM, "DATE arithmetic in days (d + 1, d - 0.5)",
       "v DATE; BEGIN SELECT MAX(hired) + 1 INTO v FROM emp; v := v - 0.5;",
       "compatibility pack timestamp ± numeric operators (days)", ["pgwiki", "measured"]),
    _e("SEM-09", A_SEM, "Variable named like a column", "BEGIN NULL;",
       "#variable_conflict use_column in every routine (Oracle resolves to the column)",
       ["pg-docs", "measured"]),
    _e("SEM-10", A_SEM, "Implicit date/number to string (SUBSTR(date), LENGTH(number), TO_CHAR(n))",
       "v VARCHAR2(10); n NUMBER; BEGIN SELECT SUBSTR(MAX(hired), 1, 10) INTO v FROM emp; n := LENGTH(12.5);",
       "compatibility pack overloads (ISO date text)", ["measured"]),
    _e("SEM-05", A_SEM, "Transaction begins implicitly / autocommit", "BEGIN NULL;",
       "clients autocommit unless BEGIN is issued", ["pgwiki"]),
    _e("SEM-06", A_SEM, "Zero bytes / invalid characters in text data", "BEGIN NULL;",
       "PostgreSQL rejects \\0 in text; clean during load", ["cybertec"]),
    _e("SEM-07", A_SEM, "Sort order and collation of NULLs", "BEGIN NULL;",
       "NULLs sort last ascending in both, but collations differ", ["pgwiki"]),

    # ── Web sweep 2026-11-17: gaps found and fixed ──────────────────────────
    _e("SEM-14", A_SEM, "Division of NUMBER(p,0) values (integer / integer truncates)",
       "v NUMBER; BEGIN SELECT SUM(sal) / COUNT(*) INTO v FROM emp;",
       "ora_div(x, y): the compatibility pack's Oracle quotient keeps the fraction (and Oracle's "
       "precision, SEM-20); with native division the divisor is cast (x / y::numeric)",
       ["aws-blog", "pg-docs", "web-2026-11"], ["ora_div(SUM(sal), COUNT(*))"]),
    _e("SEM-15", A_SEM, "SYSDATE read twice to time work (t1 - t0 was always 0)",
       "t0 DATE; t1 DATE; BEGIN t0 := SYSDATE; t1 := SYSDATE;",
       "assignments read clock_timestamp(); SYSDATE inside a query is the statement-stable "
       "LOCALTIMESTAMP; both truncated to whole seconds (SEM-17)",
       ["aws-blog", "pg-docs", "web-2026-11"], ["clock_timestamp()"]),
    _e("SEM-16", A_SEM, "LIKE pattern containing a backslash",
       r"n NUMBER; BEGIN SELECT COUNT(*) INTO n FROM emp WHERE name LIKE 'A\_%';",
       "ESCAPE '' added: Oracle has no default LIKE escape, PostgreSQL's is backslash",
       ["pg-docs", "web-2026-11"], ["ESCAPE ''"]),
    _e("DDL-13", A_DDL, "Composite unique key with NULL columns", "BEGIN NULL;",
       "Oracle rejects a second (1, NULL); PostgreSQL accepts it. Partial UNIQUE ... NULLS NOT DISTINCT "
       "index (PostgreSQL 15+) added beside the constraint", ["aws-blog", "pg-docs", "web-2026-11"]),
    _e("DDL-14", A_DDL, "More than 1,600 columns (23ai/26ai MAX_COLUMNS = EXTENDED allows 4,096)",
       "BEGIN NULL;", "PostgreSQL's hard limit is 1,600 columns: split the table or move sparse "
       "columns to jsonb", ["oracle-23ai", "pg-docs"], redesign=True),
    _e("TYP-15", A_TYPES, "Native JSON data type (21c+, binary OSON)", "BEGIN NULL;",
       "jsonb; numbers stay JSON numbers (the driver returns Decimal)", ["oracle-23ai", "aws-udt"]),
    _e("TYP-16", A_TYPES, "VECTOR data type (23ai AI Vector Search)", "BEGIN NULL;",
       "DOUBLE PRECISION[] (lossless for every format); ALTER ... TYPE vector(n) USING c::vector for pgvector",
       ["oracle-23ai", "web-2026-11"]),
    _e("TYP-17", A_TYPES, "BINARY_FLOAT / BINARY_DOUBLE NaN and Infinity", "BEGIN NULL;",
       "loaded as NaN / Infinity / -Infinity — they were silently loaded as NULL", ["pg-docs", "web-2026-11"]),
    _e("TYP-18", A_TYPES, "BOOLEAN columns (23ai)", "BEGIN NULL;", "boolean", ["oracle-23ai"]),
    _e("ADB-01", A_ADB, "Connecting to Autonomous Database (TCPS / wallet mTLS)", "BEGIN NULL;",
       "TCPS, or the wallet's tnsnames.ora + ewallet.pem (config_dir, wallet_location, "
       "wallet_password) in python-oracledb Thin mode; plain TCP is refused", ["oracle-adb", "python-oracledb"]),
    _e("ADB-02", A_ADB, "DBMS_LOGMNR.ADD_LOGFILE is not allowed on Autonomous Database", "BEGIN NULL;",
       "START_LOGMNR with an SCN range only; the CDC reader skips log registration there", ["oracle-adb"]),
    _e("ADB-03", A_ADB, "Supplemental logging: ALTER PLUGGABLE DATABASE (none on Always Free)", "BEGIN NULL;",
       "ALTER PLUGGABLE DATABASE ADD SUPPLEMENTAL LOG DATA as ADMIN; DBA_SUPPLEMENTAL_LOGGING shows it",
       ["oracle-adb"]),
    _e("ADB-04", A_ADB, "Archived redo kept 7 days; one LogMiner session per database", "BEGIN NULL;",
       "a CDC outage longer than 7 days needs a fresh initial load; no second LogMiner tool at the same time",
       ["oracle-adb"]),
    _e("LOAD-01", A_LOAD, "ORA-01555 snapshot too old during a long initial load", "BEGIN NULL;",
       "size UNDO_RETENTION to the load time (--consistent-snapshot reads AS OF one SCN); split big tables",
       ["web-2026-11"]),
    _e("LOAD-02", A_LOAD, "Year-0 / out-of-range DATE values", "BEGIN NULL;",
       "PostgreSQL rejects year 0 ('date/time field value out of range'); such values are found before the load",
       ["web-2026-11"]),
    _e("LOAD-03", A_LOAD, "LONG / LONG RAW columns", "BEGIN NULL;",
       "text / bytea; python-oracledb reads them directly (ora2pg cannot export LONG RAW)", ["web-2026-11"]),
    _e("LOAD-04", A_LOAD, "Windows-1252 / mis-declared character set data", "BEGIN NULL;",
       "'invalid byte sequence for encoding UTF8': the driver converts from the database character set; "
       "bytes stored under the wrong NLS setting must be fixed at the source", ["web-2026-11"]),
    # ── 250-item failure list review (2026-11-17) ──────────────────────────
    _e("SQL-18", A_SQL, "LNNVL(condition)",
       "n NUMBER; BEGIN SELECT COUNT(*) INTO n FROM emp WHERE LNNVL(sal > 10);",
       "NOT COALESCE((cond), false): TRUE when the condition is FALSE or UNKNOWN",
       ["aws-sct", "list-250"], ["NOT COALESCE((sal > 10), false)"], ["LNNVL"]),
    _e("SQL-19", A_SQL, "MAX/MIN ... KEEP (DENSE_RANK FIRST/LAST ORDER BY ...)",
       "n NUMBER; BEGIN SELECT MAX(sal) KEEP (DENSE_RANK FIRST ORDER BY hired) INTO n FROM emp;",
       "(array_agg(e ORDER BY key, e DESC NULLS LAST))[1]; LAST reverses the key with Oracle's NULL "
       "order. Live-checked on ties, NULL keys and LAST. SUM/AVG/COUNT ... KEEP are reported",
       ["aws-sct", "list-250"], ["array_agg(sal ORDER BY hired, sal DESC NULLS LAST))[1]"], ["KEEP"]),
    _e("SQL-20", A_SQL, "SAMPLE (p) [SEED (s)] table sampling",
       "n NUMBER; BEGIN SELECT COUNT(*) INTO n FROM emp SAMPLE (10) SEED (7) e;",
       "alias TABLESAMPLE BERNOULLI (p) REPEATABLE (s); SAMPLE BLOCK uses the SYSTEM method",
       ["pg-docs", "list-250"], ["e TABLESAMPLE BERNOULLI (10) REPEATABLE (7)"], ["SAMPLE ("]),
    _e("SQL-21", A_SQL, "Flashback query (AS OF SCN / TIMESTAMP, VERSIONS BETWEEN)", "BEGIN NULL;",
       "no equivalent: keep history in an audit/temporal table, or query a restored copy; the "
       "converter reports it", ["aws-sct", "list-250"], redesign=True),
    _e("DICT-01", A_SQL, "Data dictionary views (USER_ / ALL_ / DBA_ OBJECTS, TABLES, TAB_COLUMNS, CONSTRAINTS ...)",
       "n NUMBER; BEGIN SELECT COUNT(*) INTO n FROM SYS.ALL_TABLES WHERE owner = USER;",
       "compatibility-pack views over pg_catalog with Oracle's upper-case names, type names and codes; "
       "USER_ is the routine's schema; Oracle's USER in such a query becomes upper(current_schema())",
       ["measured"], ["FROM ALL_TABLES WHERE owner = upper(current_schema())"], ["SYS."]),
    _e("TRG-09", A_TRG, "PRAGMA AUTONOMOUS_TRANSACTION in a trigger", "BEGIN NULL;",
       "the body runs as a DO block in a second session through dblink; NEW/OLD/TG_OP values are "
       "passed as typed literals, so the audit row survives a rollback of the triggering statement. "
       "A body that assigns NEW runs in the caller's transaction (a second session cannot change the row)",
       ["aws-sct", "ora2pg", "list-250"]),
    _e("TRG-10", A_TRG, "Mutating-table workarounds (ORA-04091)", "BEGIN NULL;",
       "PostgreSQL has no mutating-table error, so a row trigger may query its own table; the Oracle "
       "workaround (package collection + statement trigger) converts but can usually be simplified",
       ["cybertec", "list-250"]),
    _e("TYP-19", A_TYPES, "VARCHAR2(n BYTE) vs VARCHAR2(n CHAR) length semantics", "BEGIN NULL;",
       "varchar(n) in characters, sized from CHAR_LENGTH, so multibyte data never truncates",
       ["aws-sct", "list-250"]),
    _e("TYP-20", A_TYPES, "INTERVAL YEAR TO MONTH / TIMESTAMP WITH LOCAL TIME ZONE", "BEGIN NULL;",
       "interval / timestamptz (an instant, shown in the session time zone as Oracle does)",
       ["aws-sct", "list-250"]),
    _e("TYP-21", A_TYPES, "SDO_GEOMETRY / BFILE", "BEGIN NULL;",
       "SDO_GEOMETRY -> PostGIS geometry (needs the extension; SRIDs to check); BFILE points at a file "
       "outside the database: store the path as text and move the files", ["aws-sct", "list-250"],
       redesign=True),
    _e("DDL-15", A_DDL, "Invisible columns (12c+)", "BEGIN NULL;",
       "created as ordinary columns: PostgreSQL has none, so SELECT * now returns them", ["list-250"]),
    _e("DDL-16", A_DDL, "External tables / private temporary tables (18c)", "BEGIN NULL;",
       "external table -> file_fdw (or COPY into a table); private temporary table -> CREATE TEMP TABLE "
       "(dropped at session end, not at commit unless ON COMMIT DROP)", ["aws-sct", "list-250"],
       redesign=True),
    _e("DDL-17", A_DDL, "Materialized view logs and refresh groups", "BEGIN NULL;",
       "no equivalent: REFRESH MATERIALIZED VIEW [CONCURRENTLY] on a schedule (pg_cron), or "
       "trigger-maintained summary tables for incremental refresh", ["aws-sct", "list-250"], redesign=True),
    _e("DDL-18", A_DDL, "Sequence position after the load", "BEGIN NULL;",
       "sequences reset from MAX(column) after the load so new keys never collide (duplicate key on the "
       "first insert otherwise)", ["measured", "list-250"]),
    _e("DBMS-10", A_DBMS, "DBMS_PIPE (PACK/SEND/RECEIVE/UNPACK_MESSAGE)",
       "v VARCHAR2(30); n NUMBER; BEGIN DBMS_PIPE.PACK_MESSAGE('job'); n := DBMS_PIPE.SEND_MESSAGE('jobs', n); "
       "n := DBMS_PIPE.RECEIVE_MESSAGE('jobs', 0); IF n = 0 THEN DBMS_PIPE.UNPACK_MESSAGE(v); END IF;",
       "dbms_pipe.* (orafce, or the compatibility pack's queue table sent and received through dblink, so "
       "a message is visible at once and survives the sender's rollback); UNPACK_MESSAGE(v) -> "
       "v := dbms_pipe.unpack_message_<type of v>(); NUMBER timeouts cast to integer",
       ["ora2pg", "aws-sct", "list-250"],
       ["dbms_pipe.send_message('jobs', (n)::integer)", "v := dbms_pipe.unpack_message_text()"],
       ["DBMS_PIPE.UNPACK_MESSAGE"]),
    _e("DBMS-11", A_DBMS, "DBMS_ALERT (REGISTER / SIGNAL / WAITONE / WAITANY)",
       "m VARCHAR2(100); st INTEGER; BEGIN DBMS_ALERT.REGISTER('evt'); DBMS_ALERT.WAITONE('evt', m, st, 5); "
       "DBMS_ALERT.SIGNAL('evt', 'done');",
       "dbms_alert.* (orafce, or the compatibility pack: delivered on COMMIT, latest message per alert, "
       "SIGNAL also pg_notify for LISTENing applications, with orafce too); WAITONE/WAITANY -> SELECT "
       "message, status INTO ... FROM dbms_alert.waitone(...)",
       ["ora2pg", "aws-sct", "list-250"],
       ["SELECT w.message, w.status INTO m, st FROM dbms_alert.waitone('evt', (5)::double precision) w",
        "PERFORM dbms_alert.signal('evt', 'done'); PERFORM pg_notify('evt', 'done')"], ["DBMS_ALERT.WAITONE"]),
    _e("DBMS-12", A_DBMS, "DBMS_AQ / DBMS_AQADM (Advanced Queuing)",
       "eo DBMS_AQ.ENQUEUE_OPTIONS_T; mp DBMS_AQ.MESSAGE_PROPERTIES_T; mid RAW(16); txt VARCHAR2(100); "
       "BEGIN DBMS_AQ.ENQUEUE(queue_name => 'q', enqueue_options => eo, message_properties => mp, "
       "payload => txt, msgid => mid);",
       "dbms_aq.enqueue/dequeue over a queue table in the compatibility pack (option and property records as "
       "composite types, priority, delay, expiration, correlation, browse, multi-consumer, NO_WAIT/FOREVER, "
       "ORA-25228 -> SQLSTATE UA228); per-queue ENQUEUE/DEQUEUE privileges enforced by row-level security; "
       "queue-ddl recreates the queues and their grants from DBA_QUEUES / DBA_TAB_PRIVS",
       ["aws-sct", "list-250"], ["mid := dbms_aq.enqueue('q', eo, mp, txt)"], ["DBMS_AQ.ENQUEUE("]),
    _e("FN-22", A_FUNC, "TO_DATE with a time in the format",
       "v DATE; BEGIN v := TO_DATE('2026-11-18 10:30', 'YYYY-MM-DD HH24:MI');",
       "to_timestamp(s, fmt)::timestamp: PostgreSQL's to_date() returns a date and silently dropped the time",
       ["pg-docs", "measured"], ["TO_TIMESTAMP('2026-11-18 10:30', 'YYYY-MM-DD HH24:MI')::timestamp"]),
    _e("FN-23", A_FUNC, "SYS_CONTEXT application context and USERENV attributes",
       "v VARCHAR2(30); BEGIN v := SYS_CONTEXT('APP_CTX', 'DEPT_ID'); v := SYS_CONTEXT('USERENV', 'SESSION_USER');",
       "NULLIF(current_setting('ns.attr', true), '') (what DBMS_SESSION.SET_CONTEXT sets); USERENV -> "
       "session_user, current_schema(), inet_client_addr(), pg_backend_pid(), ...",
       ["ora2pg", "aws-sct"], ["NULLIF(current_setting('app_ctx.dept_id', true), '')", "session_user::text"],
       ["SYS_CONTEXT"]),
    _e("SEC-01", A_SECU, "Users, roles, profiles and grants", "BEGIN NULL;",
       "login/group roles, role memberships (WITH ADMIN OPTION), schema USAGE, table/column/sequence/"
       "routine/type grants (WITH GRANT OPTION), safe system privileges (SELECT ANY TABLE -> "
       "pg_read_all_data, CREATE USER -> CREATEROLE, SESSIONS_PER_USER -> CONNECTION LIMIT). Passwords "
       "are never migrated; DBA and ANY-DDL privileges and password profiles are listed for a decision",
       ["aws-sct", "list-250"]),
    _e("SEC-02", A_SECU, "Virtual Private Database (DBMS_RLS) and application contexts", "BEGIN NULL;",
       "ENABLE + FORCE ROW LEVEL SECURITY; each policy a RESTRICTIVE policy (ANDed, as in Oracle) beside a "
       "PERMISSIVE base; the policy function's predicate evaluated into an expression over "
       "current_setting()/current_user (IF/ELSIF chains -> CASE); update_check -> WITH CHECK; "
       "EXEMPT ACCESS POLICY -> BYPASSRLS. A function that queries tables is created fail-closed",
       ["aws-sct", "list-250"]),
    _e("SEC-03", A_SECU, "Fine-grained / unified auditing, TDE, Database Vault", "BEGIN NULL;",
       "pgaudit for auditing; storage/volume encryption of the managed service for TDE; no Database "
       "Vault equivalent (separate roles)", ["aws-sct", "list-250"], redesign=True),

    # ── Web sweep 2026-12-04: hidden behaviour, performance and application issues.
    # Every difference re-measured on Oracle 19c and PostgreSQL 17 before it was listed.
    _e("SEM-17", A_SEM, "DATE drops fractional seconds; timestamp(0) rounds them",
       "d DATE; t TIMESTAMP; BEGIN d := CAST(t AS DATE); "
       "INSERT INTO audit_log (id, msg, at) VALUES (1, 'x', SYSDATE);",
       "Oracle truncates (CAST(TIMESTAMP '..23:59:59.7' AS DATE) is 23:59:59); PostgreSQL's ::timestamp(0) "
       "rounds (the next day, 00:00:00) and CURRENT_TIMESTAMP keeps microseconds in a TIMESTAMP column. "
       "SYSDATE -> date_trunc('second', LOCALTIMESTAMP), CAST(x AS DATE) -> date_trunc('second', CAST(x AS TIMESTAMP))",
       ["web-2026-12", "aws-blog", "pg-docs"],
       ["date_trunc('second', CAST(t AS TIMESTAMP))", "date_trunc('second', LOCALTIMESTAMP)"],
       ["::timestamp(0)"]),
    _e("SEM-18", A_SEM, "A number written as text (TO_CHAR(n), n || '...')", "BEGIN NULL;",
       "Oracle writes 1.50 as 1.5 and 0.5 as .5; PostgreSQL's text form keeps the scale (1.50, "
       "2.5000000000000000 for 10/4) and the leading zero. TO_CHAR(n), LENGTH(n) and SUBSTR(n, ..) use "
       "the compatibility pack's ora_num_text (Oracle's form); every non-literal || operand is "
       "wrapped in ora_str (ora_str_i in generated columns, indexes and CHECKs), which writes a "
       "number the same way and any other type as concat() does (about 0.2 us per numeric value)",
       ["web-2026-12", "pg-docs"]),
    _e("SEM-19", A_SEM, "Text sort order: NLS_SORT=BINARY vs the database collation", "BEGIN NULL;",
       "Oracle's default sorts by byte ('B' < '_' < 'a'); a PostgreSQL database created with a language "
       "locale sorts linguistically ('_' < 'a' < 'B'), changing ORDER BY, <, >, BETWEEN and MIN/MAX on "
       "text without an error. Checked before every Oracle -> PostgreSQL migration "
       "(core/collation_check.py); the fix is LOCALE 'C' for the database or COLLATE \"C\" on columns",
       ["web-2026-12", "pg-docs"]),
    _e("SEM-20", A_SEM, "Division precision: NUMBER keeps 38-40 digits, numeric about 16-20",
       "v NUMBER; BEGIN v := 100 / 7; v := v * 7;",
       "Oracle rounds every NUMBER to 20 base-100 digits (100/7 = 14.28571428571428571428571428571428571429; "
       "PostgreSQL: 14.2857142857142857). a / b -> ora_div(a, b), Oracle's quotient digit for digit "
       "(28 measured cases); TO_CHAR / || round an over-long product as Oracle does (100/7*7 shows 100). "
       "Left: PostgreSQL multiplies exactly, so ora_div(100, 7) * 7 = 100 is false where Oracle's rounded "
       "product makes it true (Oracle itself gives false for 1/3*3 = 1). About 2-3 us a division; "
       "migrations can choose native division (--native-division, desktop option)",
       ["web-2026-12", "aws-blog", "pg-docs"], ["ora_div(100, 7)"], ["100 / 7"]),
    _e("SEM-21", A_SEM, "CHAR padding: LENGTH, SUBSTR, INSTR, REPLACE ... and CHAR = VARCHAR2",
       "v CHAR(5) := 'A1'; n NUMBER; BEGIN n := LENGTH(v);",
       "Oracle keeps a CHAR value's blank padding: CHAR(5) 'A1' has LENGTH 5, SUBSTR(c, 3) = '   ', "
       "INSTR(c, ' ') = 3, REPLACE(c, ' ', '_') = 'A1___'; PostgreSQL drops it when character(n) "
       "becomes text (2, '', 0, 'A1'). LENGTH -> ora_length; SUBSTR, INSTR, REPLACE, RPAD, LPAD, LTRIM, "
       "RTRIM, TRIM(set), TRANSLATE, INITCAP and REGEXP_REPLACE get character(n) overloads that keep "
       "the padding (24 cases measured on Oracle 19c); || already keeps it (concat). Function-based "
       "indexes on a CHAR column bind the same overloads, so converted queries still use them. "
       "CHAR compared with a VARCHAR2 value (column, variable, function result) is exact, as in Oracle: "
       "CHAR(5) 'A1' = VARCHAR2 'A1' is false, = 'A1   ' true, > 'A1' true (22 cases measured); "
       "compatibility-pack operators on (character, text), inlined so the CHAR column's index and hash "
       "joins still work; CHAR with CHAR or a literal ignores the padding in both. Left: UPPER/LOWER(c) "
       "give unpadded text (kept so indexes on UPPER(c) match) and a CHAR compared with a "
       "concatenation of literals only (Oracle: CHAR) is compared exactly. About 0.1-0.4 us more per "
       "CHAR value; VARCHAR2 values cost nothing extra",
       ["web-2026-12", "pg-docs"], ["ora_length(v)"], ["LENGTH(v)"]),
    _e("FN-24", A_FUNC, "REGEXP_REPLACE replaces every match",
       "v VARCHAR2(10); BEGIN v := REGEXP_REPLACE('aaa', 'a', 'b');",
       "Oracle replaces every match by default ('aaa' -> 'bbb'; from position 2: 'abb'); "
       "PostgreSQL replaces the first ('baa'; from position 2: 'aba'). Converted with the 'g' "
       "flag, or occurrence 0 = every match for the position forms (PostgreSQL 16+); match "
       "parameters i/c/x/m mapped. Measured on Oracle 19c",
       ["measured"], ["regexp_replace('aaa', 'a', 'b', 'g')"]),
    _e("TYP-22", A_TYPES, "TIMESTAMP(7..9): PostgreSQL keeps microseconds", "BEGIN NULL;",
       "PostgreSQL timestamps have at most 6 fractional digits; a 7-9 digit Oracle value is rounded to "
       "the microsecond on load", ["web-2026-12", "pg-docs"]),
    _e("TXN-06", A_TXN, "DDL commits the open transaction in Oracle", "BEGIN NULL;",
       "EXECUTE IMMEDIATE 'TRUNCATE ...' / 'CREATE ...' commits first in Oracle; PostgreSQL DDL is "
       "transactional, so a later ROLLBACK also undoes the DDL and the DML before it. Code that relied "
       "on the implicit commit needs an explicit COMMIT (in a procedure)", ["web-2026-12", "pg-docs"]),
    # Runtime defects: converted and created, then failing when run (found
    # running BANKCORE's migrated code and by ai-convert, 2026-12-08).
    _e("TXN-07", A_TXN, "COMMIT / ROLLBACK inside a block with an EXCEPTION handler", "BEGIN NULL;",
       "PostgreSQL runs such a block in a subtransaction and refuses to end the transaction in it: the "
       "procedure is created, then fails every time. schema/txn_blocks.py cuts the protected part at its "
       "COMMITs, records the error, and runs the handler after the block (its ROLLBACK/COMMIT legal, RAISE "
       "re-raising the same SQLSTATE). Measured against Oracle 19c (same rows committed, same error). A "
       "piece that CALLs committing procedures runs unprotected (PostgreSQL refuses a COMMIT under any "
       "handler); an autonomous function's ROLLBACK in its handler is a no-op",
       ["measured", "pg-docs"]),
    _e("TXN-08", A_TXN, "Cursor fetched across COMMIT", "BEGIN NULL;",
       "Oracle keeps fetching an open cursor after COMMIT; PostgreSQL closes it (\"cursor does not exist\" "
       "on the next FETCH, e.g. OPEN; FETCH BULK COLLECT LIMIT; ...; COMMIT; END LOOP). Such a cursor "
       "becomes a SQL cursor WITH HOLD (the OPEN snapshot kept, as Oracle's read consistency); measured "
       "row for row against Oracle 19c", ["measured", "pg-docs"]),
    _e("DBMS-13", A_DBMS, "DBMS_LOB.READ / CONVERTTOCLOB / INSTR(offset, nth) / COMPARE(amount, offsets)",
       "c CLOB; a INTEGER := 4; o INTEGER := 1; buf VARCHAR2(10); BEGIN DBMS_LOB.READ(c, a, o, buf);",
       "READ: amount back as read, NO_DATA_FOUND past the end; CONVERTTOCLOB: decoded into dest at "
       "dest_offset, both offsets advanced; INSTR -> oracle_instr; COMPARE compares only the given ranges "
       "and returns -1/0/1 (it ignored them before). Measured on Oracle 19c",
       ["measured"], ["RAISE no_data_found"], ["DBMS_LOB.READ"]),
    _e("DBMS-14", A_DBMS, "DBMS_SESSION.CLEAR_CONTEXT / CLEAR_ALL_CONTEXT",
       "BEGIN DBMS_SESSION.CLEAR_ALL_CONTEXT('BANK_CTX');",
       "compatibility pack: SET_CONTEXT records each attribute so CLEAR_ALL_CONTEXT can clear them "
       "(custom settings are not listed in pg_settings)", ["measured"],
       ["ora_clear_all_context('BANK_CTX')"], ["DBMS_SESSION"]),
    _e("DBMS-15", A_DBMS, "UTL_MATCH (EDIT_DISTANCE[_SIMILARITY], JARO_WINKLER[_SIMILARITY])",
       "n NUMBER; BEGIN n := UTL_MATCH.JARO_WINKLER_SIMILARITY('MARTHA', 'MARHTA');",
       "Oracle works on bytes (multibyte characters count per byte), -1/0 for an empty argument, Winkler "
       "boost with no threshold, similarities floored: compatibility pack functions, 22 pairs measured on "
       "Oracle 19c (levenshtein() counts characters)", ["measured"],
       ["utl_match_jaro_winkler_similarity("], ["UTL_MATCH"]),
    _e("DBMS-16", A_DBMS, "UTL_CALL_STACK.CONCATENATE_SUBPROGRAM(SUBPROGRAM(n)) / DYNAMIC_DEPTH",
       "v VARCHAR2(100); BEGIN v := UTL_CALL_STACK.CONCATENATE_SUBPROGRAM(UTL_CALL_STACK.SUBPROGRAM(1));",
       "read from PL/pgSQL's context, named as Oracle names them (PROC, PKG.PROC, __anonymous_block); "
       "measured on Oracle 19c", ["measured"], ["ora_call_stack_subprogram(1)"], ["UTL_CALL_STACK"]),
    _e("DBMS-17", A_DBMS, "DBMS_PARALLEL_EXECUTE", "BEGIN NULL;",
       "compatibility package: CREATE_TASK, CREATE_CHUNKS_BY_NUMBER_COL / BY_SQL, RUN_TASK (:start_id / "
       ":end_id), RESUME_TASK, TASK_STATUS, DROP_TASK with Oracle's states; chunks run one after another "
       "in the caller's session, each all-or-nothing (parallel_level not used; chunks commit with the "
       "caller)", ["measured"]),
    _e("DBMS-18", A_DBMS, "DBMS_DB_VERSION used as a value (outside $IF)",
       "v VARCHAR2(20); BEGIN v := DBMS_DB_VERSION.VERSION || '.' || DBMS_DB_VERSION.RELEASE;",
       "the source's numbers and booleans, as the package constants are (no dbms_db_version in PostgreSQL: "
       "the routine failed when run)", ["measured"], ["ora_str(19)"], ["DBMS_DB_VERSION"]),
    _e("DDL-19", A_DDL, "Column DEFAULT seq.NEXTVAL (Oracle 12c+)", "BEGIN NULL;",
       "was dropped (only sequences owned by a column were attached), so inserts relying on it failed "
       "with a NOT NULL violation (71 BANKCORE columns); now nextval('schema.seq'::text::regclass)",
       ["measured"]),
    _e("COLL-12", A_COLL, "SELECT * BULK COLLECT INTO a collection of rows",
       "TYPE tt IS TABLE OF emp%ROWTYPE; l tt; BEGIN SELECT * BULK COLLECT INTO l FROM emp;",
       "ARRAY(SELECT emp FROM emp): ARRAY() takes one column (\"subquery must return only one column\" "
       "when run)", ["measured"], ["ARRAY(SELECT emp FROM emp)"]),
    _e("EXC-09", A_EXC, "DBMS_UTILITY.FORMAT_ERROR_STACK in a logging routine called from a handler",
       "BEGIN INSERT INTO err_log (stack) VALUES (DBMS_UTILITY.FORMAT_ERROR_STACK);",
       "was a bare SQLERRM, which PL/pgSQL allows only inside a handler (the routine failed when run). "
       "Oracle 19c: a routine called from a handler, autonomous ones too, reads the caller's error; the "
       "stack is SQLERRM + newline, NULL with no error. Now ora_error_stack(), from the error the "
       "calling handler records; the autonomous session receives it",
       ["measured"], ["ora_error_stack()"], ["SQLERRM"]),
    _e("EXC-10", A_EXC, "Named handler calling a logging routine",
       "BEGIN NULL; EXCEPTION WHEN ZERO_DIVIDE THEN log_it('x');",
       "only WHEN OTHERS recorded the error, and a nested BEGIN ... END in the handler hid the call; the "
       "logging routine then wrote 'normal, successful completion'. Every handler that calls a "
       "routine now records it", ["measured"], ["ora_set_error(SQLSTATE, SQLERRM)"]),
    _e("EXC-11", A_EXC, "RAISE_APPLICATION_ERROR with the code in a variable",
       "c PLS_INTEGER := -20101; BEGIN RAISE_APPLICATION_ERROR(c, 'x', TRUE);",
       "the code was dropped (SQLSTATE P0001, SQLCODE -20000 instead of -20101), so handlers for the "
       "package's exceptions did not match; now USING ERRCODE = ora_app_errcode(c)",
       ["measured"], ["ora_app_errcode(c)"]),
    _e("COLL-13", A_COLL, "EXISTS on an INDEX BY PLS_INTEGER table with negative or sparse keys",
       "TYPE t IS TABLE OF VARCHAR2(20) INDEX BY PLS_INTEGER; m t; BEGIN m(-20101) := 'a'; "
       "IF m.EXISTS(-20101) THEN NULL; END IF;",
       "was 'key BETWEEN 1 AND cardinality', false for every negative key (PKG_ERRORS' message lookup "
       "always fell through); now m[key] IS NOT NULL", ["measured"], ["IS NOT NULL"]),
    _e("PERF-01", A_PERF, "Planner statistics right after the load", "BEGIN NULL;",
       "a freshly loaded table has no statistics until autovacuum reaches it, and the first queries "
       "after cutover are planned blind (the most-cited cause of 'slower than Oracle'). Every loaded "
       "table is ANALYZEd at the end of its load", ["web-2026-12", "pg-docs"]),
    _e("PERF-02", A_PERF, "EXCEPTION block inside a loop", "BEGIN NULL;",
       "every PL/pgSQL block with an EXCEPTION clause opens a subtransaction; entered per row it slows "
       "the loop sharply and, past 64 per transaction with DML, contends on SubtransSLRU. The "
       "verifier flags it; prefer IF NOT FOUND / GET DIAGNOSTICS checks or set-based SQL",
       ["web-2026-12", "pg-docs"]),
    _e("APP-01", A_APP, "JDBC fetch size: PgJDBC reads the whole result by default", "BEGIN NULL;",
       "Oracle's driver fetches 10 rows at a time; PgJDBC buffers the entire result set unless "
       "autocommit is off and a fetch size is set, so a large query that streamed on Oracle can run out "
       "of memory", ["web-2026-12"]),
    _e("APP-02", A_APP, "Cursors held across COMMIT", "BEGIN NULL;",
       "Oracle keeps open cursors across a commit; a PostgreSQL cursor closes at commit unless declared "
       "WITH HOLD (JDBC: ResultSet.HOLD_CURSORS_OVER_COMMIT)", ["web-2026-12", "pg-docs"]),
    _e("APP-03", A_APP, "Result column names come back lower case", "BEGIN NULL;",
       "Oracle reports unquoted aliases in upper case, PostgreSQL in lower case; application code that "
       "reads columns by an upper-case name (rs.getString(\"EMP_NAME\") with a case-sensitive mapper, "
       "dict keys) must match the new case", ["web-2026-12", "pg-docs"]),
]


#: Status of entries handled outside the PL/SQL converter (tables, DDL,
#: triggers, packages), where a one-line snippet cannot show the behaviour.
#: "auto" = converted automatically and measured; "partial" = converted with
#: limits; "open" = a known gap still being fixed; "manual" = needs design.
DOC_STATUS = {
    "SQL-12": ("manual", ""),
    "JOIN-06": ("manual", ""),
    "TRG-01": ("auto", "schema/trigger_converter.py; SCOTT 185/185 triggers fire"),
    "TRG-02": ("auto", "SCOTT: 177 triggers used this idiom"),
    "TRG-03": ("auto", "schema/trigger_converter.py"),
    "TRG-04": ("auto", "schema/compound_trigger.py; ERAS TRG_PS_TXN_COMPOUND live: per-statement "
                       "state, audit lines match Oracle"),
    "TRG-05": ("auto", "schema/trigger_converter.py"),
    "TRG-06": ("manual", ""),
    "TRG-07": ("partial", "order follows trigger names"),
    "TRG-08": ("auto", "kept disabled on the target"),
    "DDL-01": ("auto", "SCOTT 242/242 sequences"),
    "DDL-02": ("auto", "schema/identifiers.py"),
    # web sweep 2026-12-04
    "SEM-18": ("auto", "compat pack ora_num_text / ora_str; 'x' || 1.50 = x1.5 and 'x' || 0.5 = x.5 live"),
    "SEM-19": ("partial", "core/collation_check.py warns before the load; the collation is the team's choice"),
    "SEM-21": ("partial", "functions and comparisons as Oracle; UPPER/LOWER(c) unpadded"),
    "TYP-22": ("partial", "rounded to microseconds"),
    "TXN-06": ("manual", "add an explicit COMMIT where the implicit one mattered"),
    "TXN-07": ("partial", "schema/txn_blocks.py; a piece that CALLs committing procedures runs unprotected"),
    "TXN-08": ("auto", "schema/txn_blocks.py hold_cursors_across_commit"),
    "DBMS-17": ("partial", "compat package; sequential, chunks commit with the caller"),
    "DDL-19": ("auto", "metadata_migrator._translate_default"),
    "PERF-01": ("auto", "core/engine.py ANALYZE after each table's load"),
    "PERF-02": ("partial", "schema/conversion_verifier.py flags it; rewriting is by hand"),
    "APP-01": ("manual", "application setting"),
    "APP-02": ("manual", "application setting"),
    "APP-03": ("manual", "application code"),
    "DDL-03": ("auto", "referencing column aligned to the key type, FK created (SCOTT 8 FKs)"),
    "DDL-04": ("partial", "schema/gtt.py; live: per-session rows, ON COMMIT DELETE/PRESERVE, copy remade "
                          "after ROLLBACK; SQL sent by the application (not a routine) must call "
                          "ora_gtt_ensure first — the template refuses rows with that hint"),
    "DDL-05": ("partial", "created as heap tables with their primary key"),
    "DDL-06": ("partial", "schema/index_converter.py"),
    "DDL-07": ("auto", "GENERATED ALWAYS AS (expr) STORED added after the load; live: values identical, index kept, recomputed on update"),
    "DDL-08": ("partial", "schema/partition_converter.py"),
    "DDL-09": ("manual", ""),
    "DDL-10": ("auto", "schema/view_converter.py; converted SELECT, Oracle column names, dependency rounds"),
    "DDL-11": ("auto", "NOVALIDATE -> NOT VALID; disabled FK -> NOT ENFORCED on PostgreSQL 18+, not created before 18"),
    "DDL-12": ("manual", "data check"),
    "PKG-01": ("auto", "schema/package_converter.py"),
    "PKG-02": ("partial", "package state rewritten where recognised"),
    "PKG-03": ("auto", "every version created as a PostgreSQL overload; identical PG signatures reported"),
    "PKG-08": ("manual", ""),
    "PKG-09": ("manual", ""),
    "COL-10": ("partial", "schema/type_methods.py; live: member/static functions, member procedure "
                          "changing SELF, SELF.m() inside methods; user-defined constructors, OUT parameters "
                          "of member procedures, methods on collection elements or in SQL are reported"),
    "COL-11": ("manual", ""),
    "DBMS-06": ("partial", "schema/dbms_sql.py; live: DML with binds, fetch loops, rebinding in a loop, DDL "
                           "at PARSE; DESCRIBE_COLUMNS, bind arrays and VARIABLE_VALUE are reported, not converted"),
    "DICT-01": ("partial", "schema/dictionary_views.py; live against pg_catalog; CREATED / LAST_DDL_TIME are "
                           "NULL; USER_SOURCE shows the PostgreSQL source"),
    "DBMS-07": ("partial", "schema/scheduler_jobs.py; 23/23 convertible calendars give Oracle's run times "
                           "(EVALUATE_CALENDAR_STRING); seconds within the minute are dropped; cron.timezone must "
                           "match the jobs' zone; named schedules, events, chains, job arguments reported"),
    "SQL-10": ("partial", "schema/synonyms.py; live: write-through view fires the table's triggers; a view "
                          "keeps the columns the table had when it was created; application SQL must name "
                          "sequences/routines directly"),
    "DBMS-08": ("manual", ""),
    "DBMS-09": ("manual", ""),
    "SEM-03": ("auto", "names lower-cased consistently"),
    "SEM-05": ("auto", "behaviour of the client, not the code"),
    "SEM-06": ("partial", "verify during load"),
    "SEM-07": ("manual", "review ORDER BY on mixed-case text"),
    "SEM-09": ("auto", "#variable_conflict use_column"),
    "SEM-11": ("auto", "schema/type_repair.py — SCOTT: 2 routines"),
    "SEM-12": ("auto", "schema/type_repair.py — SCOTT: 1 routine"),
    "DDL-13": ("auto", "schema/metadata_migrator.py — partial NULLS NOT DISTINCT index; live-checked on PG 17"),
    "DDL-14": ("manual", "split vertically or move sparse columns to jsonb"),
    "TYP-15": ("auto", "core/type_mapper.py → jsonb; core/flash_pipe.py keeps numbers"),
    "TYP-16": ("partial", "DOUBLE PRECISION[]; switch to pgvector by ALTER TYPE"),
    "TYP-17": ("auto", "core/flash_pipe.py, core/arrow_buffer.py"),
    "TYP-18": ("auto", "core/type_mapper.py"),
    "ADB-01": ("auto", "connectors/oracle.py oracle_connect_kwargs"),
    "ADB-02": ("auto", "cdc/logminer.py mines by SCN range on Autonomous Database"),
    "ADB-03": ("auto", "cdc/preflight.py gives the PLUGGABLE DATABASE command"),
    "ADB-04": ("partial", "cdc/preflight.py warns; restart needs a fresh load"),
    "LOAD-01": ("partial", "consistent snapshot needs enough UNDO"),
    "LOAD-02": ("auto", "connectors/oracle.py DATE_IN_RANGE guard"),
    "LOAD-03": ("partial", "mapped to text / bytea; not live-tested on this rig"),
    "LOAD-04": ("manual", "fix mis-declared bytes at the source"),
    "SQL-21": ("manual", "reported by the converter"),
    "TRG-09": ("auto", "schema/trigger_converter.py; live: audit row kept after the caller's ROLLBACK"),
    "TRG-10": ("partial", "converts; simplify by hand"),
    "TYP-19": ("auto", "connectors/oracle.py reads CHAR_LENGTH"),
    "TYP-20": ("auto", "core/type_mapper.py"),
    "TYP-21": ("partial", "SDO_GEOMETRY mapped to PostGIS geometry; BFILE reported by the assessor"),
    "DDL-15": ("partial", "data migrated; invisibility lost"),
    "DDL-16": ("manual", ""),
    "DDL-17": ("manual", ""),
    "DDL-18": ("auto", "identity columns reset after the load (schema/metadata_migrator.py); sequences start at LAST_NUMBER; reconcile-sequences / autopilot after CDC cutover"),

    "SEC-01": ("partial", "schema/security_converter.py, main.py security-ddl; live Oracle 19c -> PG 17: 16/16 access checks; passwords, DBA and password profiles need a decision"),
    "SEC-02": ("partial", "schema/vpd_converter.py via security-ddl; live Oracle 19c -> PG 17: 10/10 row checks; "
               "policy functions that query tables are created fail-closed"),
    "SEC-03": ("manual", "platform configuration"),
}


def is_doc_only(entry: dict) -> bool:
    """Entries whose snippet is only a placeholder (status comes from DOC_STATUS)."""
    return entry["id"] in DOC_STATUS and entry["oracle"].lstrip().upper().startswith("BEGIN NULL;")


#: Entries whose converted code compiles but can return different results
#: from Oracle. The checker reports them as "converted with limits" so the
#: document never presents a behaviour change as a clean conversion.
BEHAVIOUR_DIFFERS = {
    "SQL-15": "statement-level triggers fire once per row; past the reject limit the error rows survive "
              "only if the caller handles the error (Oracle logs them autonomously)",
    "DICT-01": "CREATED / LAST_DDL_TIME are NULL and USER_SOURCE shows the PostgreSQL source",
    "FN-04": "SYSDATE is statement time; now() is transaction start (clock_timestamp() matches)",
    "DBMS-10": "sent and received in their own session through dblink, as in Oracle; without dblink a "
               "message is delivered on the sender's COMMIT",
    "DBMS-12": "no exception queues, retry counting on rollback, message grouping, propagation or LISTEN; "
               "messages still in Oracle queues are not copied (drain before cutover). A waiting DEQUEUE polls "
               "(0.05 s backing off to 0.5 s) and, like any long statement, holds back VACUUM while it waits: "
               "prefer finite waits in a loop over FOREVER",
    "TXN-02": "one extra connection per call (slower than Oracle), needs the dblink extension and a "
              "login for the second session (dbmigrate.atx_conn); like Oracle, the body does not see "
              "the caller's uncommitted rows",
    "FN-09": "most format models match; 'J', 'SSSSS', 'RR' and NLS-dependent masks differ",
    "SEM-01": "'' is NULL in Oracle and an empty string in PostgreSQL",
    "SEM-04": "a string that is not a number raises an error, as ORA-01722 does; other implicit casts may need one",
    "SEM-10": "dates become ISO text (YYYY-MM-DD HH24:MI:SS); Oracle uses the session NLS_DATE_FORMAT",
    "TYP-14": "timestamptz keeps the instant, not the original time zone name",
}
