# Oracle → PostgreSQL conversion issue catalog

Generated 2026-11-29 by `scripts/catalog_check.py` from `schema/conversion_catalog.py`. Every entry with a code sample was converted by the production converter and compiled on PostgreSQL; the status column is that measured result, not a claim. Re-run the script after any converter change.

## Summary

**200 known issues** collected from the AWS SCT action-code index, ora2pg, the PostgreSQL wiki, Cybertec, Google Cloud and AWS guides, and failures measured on a real schema.

| Status | Issues |
|---|---|
| Converted automatically | 151 |
| Converted with limits | 31 |
| Needs design (no faithful automatic mapping) | 18 |

| Area | Issues | Auto | With limits | Failing / open | Needs design |
|---|---|---|---|---|---|
| Data types | 21 | 16 | 3 | 0 | 2 |
| Built-in functions | 23 | 21 | 2 | 0 | 0 |
| SQL syntax | 22 | 17 | 3 | 0 | 2 |
| Joins & hierarchical queries | 7 | 7 | 0 | 0 | 0 |
| PL/SQL statements | 16 | 16 | 0 | 0 | 0 |
| Cursors | 7 | 7 | 0 | 0 | 0 |
| Exceptions & errors | 8 | 8 | 0 | 0 | 0 |
| Collections & object types | 13 | 11 | 1 | 0 | 1 |
| Transactions | 5 | 4 | 1 | 0 | 0 |
| Triggers | 10 | 7 | 2 | 0 | 1 |
| Tables, indexes & DDL | 18 | 8 | 5 | 0 | 5 |
| Packages & routines | 11 | 8 | 1 | 0 | 2 |
| Oracle-supplied packages | 12 | 7 | 3 | 0 | 2 |
| Behaviour differences | 16 | 10 | 5 | 0 | 1 |
| Autonomous Database | 4 | 3 | 1 | 0 | 0 |
| Data load | 4 | 1 | 2 | 0 | 1 |
| Security & administration | 3 | 0 | 2 | 0 | 1 |

## Measured on real schemas

### SCOTT

`scripts/code_bench.py` on schema **SCOTT**: 567 code objects, **562 compile on PostgreSQL (99.1%)**.

| Object type | Applied | Failed | Other |
|---|---|---|---|
| FUNCTION | 91 | 0 | 2 |
| PACKAGE ROUTINE | 26 | 0 | 0 |
| PROCEDURE | 99 | 0 | 3 |
| TRIGGER | 185 | 0 | 0 |
| TYPE | 160 | 0 | 0 |
| VIEW | 1 | 0 | 0 |

**Run once each** (`--smoke`: every routine called with NULL arguments against the empty tables of a scratch copy; functions inside a rolled-back transaction, procedures at the top level as a client would CALL them) — 216 routines:

| Result | Routines | Meaning |
|---|---|---|
| ran | 181 | completed without error |
| input | 7 | stopped by the NULL test inputs (no data found, NOT NULL) |
| as in Oracle | 6 | same failure in Oracle (missing table, no RETURN) |
| external | 19 | reads a database-link table — needs the oracle_fdw import |
| invalid in Oracle | 1 | the source object is INVALID in Oracle |
| error | 2 | conversion defects still being fixed |

### ERAS

`scripts/code_bench.py` on schema **ERAS**: 20 code objects, **20 compile on PostgreSQL (100.0%)**.

| Object type | Applied | Failed | Other |
|---|---|---|---|
| FUNCTION | 1 | 0 | 0 |
| PACKAGE ROUTINE | 12 | 0 | 0 |
| PROCEDURE | 1 | 0 | 0 |
| TRIGGER | 4 | 0 | 0 |
| TYPE | 1 | 0 | 0 |
| VIEW | 1 | 0 | 0 |

**Run once each** (`--smoke`: every routine called with NULL arguments against the empty tables of a scratch copy; functions inside a rolled-back transaction, procedures at the top level as a client would CALL them) — 13 routines:

| Result | Routines | Meaning |
|---|---|---|
| ran | 11 | completed without error |
| input | 2 | stopped by the NULL test inputs (no data found, NOT NULL) |
| as in Oracle | 0 | same failure in Oracle (missing table, no RETURN) |
| external | 0 | reads a database-link table — needs the oracle_fdw import |
| invalid in Oracle | 0 | the source object is INVALID in Oracle |
| error | 0 | conversion defects still being fixed |

## Data types

Reference: [Oracle SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/index.html) · [PostgreSQL Data Types](https://www.postgresql.org/docs/current/datatype.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| TYP-01 | NUMBER / NUMBER(p,s) variables | numeric(p,s); integers may be integer/bigint for speed | Converted automatically |  | aws-sct, pgwiki |
| TYP-02 | VARCHAR2 / NVARCHAR2 | varchar(n) (PostgreSQL lengths are in characters) | Converted automatically |  | aws-sct, pgwiki |
| TYP-03 | DATE carries a time of day | timestamp(0) — Oracle DATE has hours/minutes/seconds | Converted automatically |  | pgwiki, aws-sct |
| TYP-04 | PLS_INTEGER / BINARY_INTEGER | integer | Converted automatically |  | ora2pg |
| TYP-05 | BOOLEAN variables | boolean (identical in PL/pgSQL) | Converted automatically |  | pg-docs |
| TYP-06 | CLOB / BLOB variables | text / bytea | Converted automatically |  | pgwiki, aws-sct |
| TYP-07 | %TYPE anchored declarations | %TYPE works the same in PL/pgSQL | Converted automatically |  | pg-docs |
| TYP-08 | %ROWTYPE records | %ROWTYPE works the same | Converted automatically |  | pg-docs |
| TYP-09 | RAW(n) | bytea (no length) | Converted automatically |  | aws-sct, measured |
| TYP-10 | BINARY_FLOAT / BINARY_DOUBLE | real / double precision | Converted automatically |  | pgwiki |
| TYP-11 | ROWID / UROWID | no stable row address: ctid (unstable) or a key column | Needs design (no faithful automatic mapping) | PostgreSQL: type "ctid" does not exist; needs design review | aws-sct, ora2pg |
| TYP-12 | XMLTYPE | xml type + xpath() | Needs design (no faithful automatic mapping) | converted text compiles, but needs design review | aws-sct, ora2pg |
| TYP-13 | INTERVAL DAY TO SECOND | interval; NUMTODSINTERVAL(n,'DAY') → n * interval '1 day' | Converted automatically |  | pgwiki |
| TYP-14 | TIMESTAMP WITH TIME ZONE keeps the zone | timestamptz stores UTC and converts on display; keep the zone in its own column if needed | Converted with limits | compiles; results can differ: timestamptz keeps the instant, not the original time zone name | pgwiki |
| TYP-15 | Native JSON data type (21c+, binary OSON) | jsonb; numbers stay JSON numbers (the driver returns Decimal) | Converted automatically | core/type_mapper.py → jsonb; core/flash_pipe.py keeps numbers | oracle-23ai, aws-udt |
| TYP-16 | VECTOR data type (23ai AI Vector Search) | DOUBLE PRECISION[] (lossless for every format); ALTER ... TYPE vector(n) USING c::vector for pgvector | Converted with limits | DOUBLE PRECISION[]; switch to pgvector by ALTER TYPE | oracle-23ai, web-2026-11 |
| TYP-17 | BINARY_FLOAT / BINARY_DOUBLE NaN and Infinity | loaded as NaN / Infinity / -Infinity — they were silently loaded as NULL | Converted automatically | core/flash_pipe.py, core/arrow_buffer.py | pg-docs, web-2026-11 |
| TYP-18 | BOOLEAN columns (23ai) | boolean | Converted automatically | core/type_mapper.py | oracle-23ai |
| TYP-19 | VARCHAR2(n BYTE) vs VARCHAR2(n CHAR) length semantics | varchar(n) in characters, sized from CHAR_LENGTH, so multibyte data never truncates | Converted automatically | connectors/oracle.py reads CHAR_LENGTH | aws-sct, list-250 |
| TYP-20 | INTERVAL YEAR TO MONTH / TIMESTAMP WITH LOCAL TIME ZONE | interval / timestamptz (an instant, shown in the session time zone as Oracle does) | Converted automatically | core/type_mapper.py | aws-sct, list-250 |
| TYP-21 | SDO_GEOMETRY / BFILE | SDO_GEOMETRY -> PostGIS geometry (needs the extension; SRIDs to check); BFILE points at a file outside the database: store the path as text and move the files | Converted with limits | SDO_GEOMETRY mapped to PostGIS geometry; BFILE reported by the assessor | aws-sct, list-250 |

## Built-in functions

Reference: [Oracle SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/index.html) · [PostgreSQL Functions and Operators](https://www.postgresql.org/docs/current/functions.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| FN-01 | NVL | coalesce(a, b) | Converted automatically |  | pgwiki, ora2pg |
| FN-02 | NVL2 | CASE WHEN a IS NOT NULL THEN b ELSE c END | Converted automatically |  | pgwiki |
| FN-03 | DECODE | CASE — note DECODE matches NULL = NULL, CASE x WHEN NULL never does | Converted automatically |  | pgwiki, ora2pg |
| FN-04 | SYSDATE / SYSTIMESTAMP | clock_timestamp()/now() (transaction start vs statement) | Converted with limits | compiles; results can differ: SYSDATE is statement time; now() is transaction start (clock_timestamp() matches) | pgwiki |
| FN-05 | ADD_MONTHS | date + interval 'n months' | Converted automatically |  | ora2pg |
| FN-06 | MONTHS_BETWEEN | oracle_months_between() from the compatibility pack — Oracle's fractional result | Converted automatically |  | ora2pg, measured |
| FN-07 | LAST_DAY | date_trunc('month', d) + interval '1 month - 1 day' | Converted automatically |  | ora2pg |
| FN-08 | TRUNC(date) | date_trunc('day', d) | Converted automatically |  | ora2pg |
| FN-09 | TO_DATE / TO_CHAR format models | to_date/to_timestamp; most format models match, 'J' and 'SSSSS' differ | Converted with limits | compiles; results can differ: most format models match; 'J', 'SSSSS', 'RR' and NLS-dependent masks differ | ora2pg |
| FN-10 | INSTR with start/occurrence | strpos() for 2 args; a helper for start/occurrence | Converted automatically |  | ora2pg |
| FN-11 | SUBSTR with negative start | right(s, n) — PostgreSQL substr counts from the start only | Converted automatically |  | pgwiki |
| FN-12 | LISTAGG | string_agg(x, ',' ORDER BY x) | Converted automatically |  | aws-sct |
| FN-13 | SYS_GUID | gen_random_uuid() | Converted automatically |  | ora2pg |
| FN-14 | REGEXP_LIKE | s ~ pattern | Converted automatically |  | ora2pg |
| FN-15 | REGEXP_SUBSTR / REGEXP_INSTR / REGEXP_COUNT | substring(s from pattern) / regexp_matches / regexp_count (PG15+) | Converted automatically |  | ora2pg |
| FN-16 | GREATEST / LEAST with NULL | ora_greatest / ora_least (compatibility pack): NULL when any argument is NULL, as in Oracle — PostgreSQL's own GREATEST/LEAST ignore NULLs | Converted automatically |  | aws-sct, measured |
| FN-17 | TO_NUMBER | cast or to_number(s, fmt) | Converted automatically |  | ora2pg |
| FN-18 | USER / SYS_CONTEXT('USERENV', ...) | current_user; SYS_CONTEXT → current_setting()/inet_client_addr() | Converted automatically |  | ora2pg |
| FN-19 | NUMTODSINTERVAL / NUMTOYMINTERVAL | n * interval '1 hour' | Converted automatically |  | pgwiki |
| FN-20 | EMPTY_CLOB() / EMPTY_BLOB() | '' / ''::bytea | Converted automatically |  | ora2pg, measured |
| FN-21 | TO_CLOB / TO_NCLOB | ::text | Converted automatically |  | measured |
| FN-22 | TO_DATE with a time in the format | to_timestamp(s, fmt)::timestamp: PostgreSQL's to_date() returns a date and silently dropped the time | Converted automatically |  | pg-docs, measured |
| FN-23 | SYS_CONTEXT application context and USERENV attributes | NULLIF(current_setting('ns.attr', true), '') (what DBMS_SESSION.SET_CONTEXT sets); USERENV -> session_user, current_schema(), inet_client_addr(), pg_backend_pid(), ... | Converted automatically |  | ora2pg, aws-sct |

## SQL syntax

Reference: [Oracle SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/index.html) · [PostgreSQL SQL Commands](https://www.postgresql.org/docs/current/sql-commands.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| SQL-01 | FROM DUAL | SELECT without FROM | Converted automatically |  | pgwiki |
| SQL-02 | ROWNUM limit | LIMIT n (ROWNUM is assigned before ORDER BY) | Converted automatically |  | pgwiki, ora2pg |
| SQL-03 | seq.NEXTVAL / CURRVAL | nextval('seq') / currval('seq') | Converted automatically |  | pgwiki |
| SQL-04 | MINUS | EXCEPT | Converted automatically |  | pgwiki |
| SQL-05 | MERGE INTO | MERGE (PostgreSQL 15+) or INSERT ... ON CONFLICT | Converted automatically |  | aws-sct, ora2pg |
| SQL-06 | Subquery in FROM without alias | PostgreSQL < 16 requires an alias | Converted automatically |  | pgwiki |
| SQL-07 | q'[...]' alternative quoting | standard '' quoting or $$...$$ | Converted automatically |  | ora2pg |
| SQL-08 | Optimizer hints /*+ ... */ | comments, ignored (pg_hint_plan if needed) | Converted automatically |  | aws-sct |
| SQL-09 | Database links  obj@link | foreign tables via oracle_fdw/postgres_fdw in a schema per link | Converted automatically |  | aws-sct, measured |
| SQL-10 | Synonyms (private and PUBLIC, chains, over database links) | a table/view synonym becomes a view of the same name (writable, WITH security_invoker; PUBLIC ones in schema public, after the schema's own names); sequence/routine/package synonyms are replaced in converted code by the object they name | Converted with limits | schema/synonyms.py; live: write-through view fires the table's triggers; a view keeps the columns the table had when it was created; application SQL must name sequences/routines directly | aws-sct, measured |
| SQL-11 | PIVOT / UNPIVOT | PIVOT: aggregate(...) FILTER (WHERE col = value) grouped by the source's other columns (the source must be a subquery naming its columns; a bare table is explained, not guessed); UNPIVOT: CROSS JOIN LATERAL (VALUES ...), NULLs dropped unless INCLUDE NULLS | Converted automatically |  | aws-sct, measured |
| SQL-12 | MODEL clause | window functions / recursive CTE | Needs design (no faithful automatic mapping) |  | aws-sct |
| SQL-13 | FOR UPDATE WAIT n / SKIP LOCKED | FOR UPDATE SKIP LOCKED / NOWAIT; WAIT n → lock_timeout | Converted automatically |  | aws-sct |
| SQL-14 | INSERT ALL / INSERT FIRST (multi-table insert) | one statement of data-modifying CTEs: the source query runs once; FIRST adds '(earlier condition) IS NOT TRUE' to each later branch; ELSE when no WHEN is true | Converted automatically |  | aws-sct, measured |
| SQL-15 | DML error logging (LOG ERRORS) | row-by-row loop, each row in a sub-block: failing rows go to the error table with ORA_ERR_NUMBER$ / MESG$ / ROWID$ / OPTYP$ / TAG$ and their values; past REJECT LIMIT the statement is undone and the row's error raised | Converted with limits | compiles; results can differ: statement-level triggers fire once per row; past the reject limit the error rows survive only if the caller handles the error (Oracle logs them autonomously) | aws-sct, measured |
| SQL-16 | GROUPING SETS / CUBE / ROLLUP | supported natively | Converted automatically |  | aws-sct |
| SQL-17 | FOR UPDATE OF column | FOR UPDATE [NOWAIT/SKIP LOCKED] (PostgreSQL names tables, not columns) | Converted automatically |  | aws-sct, measured |
| SQL-18 | LNNVL(condition) | NOT COALESCE((cond), false): TRUE when the condition is FALSE or UNKNOWN | Converted automatically |  | aws-sct, list-250 |
| SQL-19 | MAX/MIN ... KEEP (DENSE_RANK FIRST/LAST ORDER BY ...) | (array_agg(e ORDER BY key, e DESC NULLS LAST))[1]; LAST reverses the key with Oracle's NULL order. Live-checked on ties, NULL keys and LAST. SUM/AVG/COUNT ... KEEP are reported | Converted automatically |  | aws-sct, list-250 |
| SQL-20 | SAMPLE (p) [SEED (s)] table sampling | alias TABLESAMPLE BERNOULLI (p) REPEATABLE (s); SAMPLE BLOCK uses the SYSTEM method | Converted automatically |  | pg-docs, list-250 |
| SQL-21 | Flashback query (AS OF SCN / TIMESTAMP, VERSIONS BETWEEN) | no equivalent: keep history in an audit/temporal table, or query a restored copy; the converter reports it | Needs design (no faithful automatic mapping) | reported by the converter | aws-sct, list-250 |
| DICT-01 | Data dictionary views (USER_ / ALL_ / DBA_ OBJECTS, TABLES, TAB_COLUMNS, CONSTRAINTS ...) | compatibility-pack views over pg_catalog with Oracle's upper-case names, type names and codes; USER_ is the routine's schema; Oracle's USER in such a query becomes upper(current_schema()) | Converted with limits | compiles; results can differ: CREATED / LAST_DDL_TIME are NULL and USER_SOURCE shows the PostgreSQL source | measured |

## Joins & hierarchical queries

Reference: [Oracle SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/index.html) · [PostgreSQL SQL Commands](https://www.postgresql.org/docs/current/sql-commands.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| JOIN-01 | (+) outer join, two tables | LEFT JOIN | Converted automatically |  | pgwiki, ora2pg, aws-sct |
| JOIN-02 | (+) outer join chain over 3+ tables | LEFT JOINs ordered by dependency; constant filters on the optional side go in ON | Converted automatically |  | ora2pg, measured |
| JOIN-03 | CONNECT BY hierarchy | WITH RECURSIVE (LEVEL carried as a counter; add a cycle guard) | Converted automatically |  | pgwiki, ora2pg, aws-sct |
| JOIN-04 | CONNECT BY string split idiom | LATERAL regexp_matches(s, pattern, 'g') | Converted automatically |  | measured |
| JOIN-05 | CONNECT BY LEVEL row generator | generate_series(1, n) | Converted automatically |  | pgwiki |
| JOIN-06 | SYS_CONNECT_BY_PATH / CONNECT_BY_ROOT / CONNECT_BY_ISLEAF | columns carried by the recursive CTE: path built with concat() (NULL adds an empty segment, as in Oracle), root copied down, leaf = no child row | Converted automatically |  | ora2pg, measured |
| JOIN-07 | ORDER SIBLINGS BY in a hierarchical query | recursive CTE carrying the sort path; ORDER BY path gives Oracle's depth-first order | Converted automatically |  | ora2pg, measured |

## PL/SQL statements

Reference: [Oracle PL/SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/lnpls/index.html) · [PostgreSQL PL/pgSQL](https://www.postgresql.org/docs/current/plpgsql.html) · [PostgreSQL: Porting from Oracle PL/SQL](https://www.postgresql.org/docs/current/plpgsql-porting.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| PLS-01 | SELECT INTO must raise NO_DATA_FOUND / TOO_MANY_ROWS | SELECT ... INTO STRICT | Converted automatically |  | pgwiki, pg-docs |
| PLS-02 | INSERT after a cursor-FOR loop SELECT | INSERT INTO unchanged (no STRICT) | Converted automatically |  | measured |
| PLS-03 | Implicit cursor-FOR loop record | declare r RECORD | Converted automatically |  | measured |
| PLS-04 | EXECUTE IMMEDIATE ... INTO ... USING | EXECUTE ... INTO ... USING with $1 placeholders | Converted automatically |  | aws-sct, ora2pg |
| PLS-05 | Bare procedure call statement | PERFORM other_proc(1) (procedures convert to void functions) | Converted automatically |  | measured |
| PLS-06 | GOTO to end of loop | CONTINUE; other GOTOs need restructuring | Converted automatically |  | aws-sct, ora2pg |
| PLS-07 | Trailing comment after END | dropped | Converted automatically |  | measured |
| PLS-08 | Named END label  END proc_name; | END; | Converted automatically |  | pg-docs |
| PLS-09 | Conditional compilation $IF / $$PLSQL_UNIT | no preprocessor in PL/pgSQL: resolved at conversion as Oracle resolves it at compile time (source version, $$PLSQL_UNIT/LINE, the unit's PLSQL_CCFLAGS); only the branch that compiled is kept | Converted automatically |  | aws-sct, measured |
| PLS-10 | RETURNING ... INTO | identical | Converted automatically |  | pg-docs |
| PLS-11 | SQL%ROWCOUNT | GET DIAGNOSTICS v = ROW_COUNT | Converted automatically |  | aws-sct, ora2pg |
| PLS-12 | SQL%FOUND / %NOTFOUND | FOUND / NOT FOUND | Converted automatically |  | aws-sct |
| PLS-13 | Anonymous bind variables :x in static SQL | use the parameter name directly | Converted automatically |  | aws-sct, measured |
| PLS-14 | Dynamic SQL with binds and RETURNING INTO | :n placeholders -> $1..$n in SQL literals; EXECUTE ... INTO ... USING | Converted automatically |  | aws-sct, measured |
| PLS-16 | FOR i IN REVERSE lo..hi | bounds swapped: PL/pgSQL counts down from the FIRST bound (PostgreSQL 18 manual 41.13) | Converted automatically |  | pg-docs, measured |
| PLS-15 | END LOOP <label> that is really a missing ';' | label dropped; Oracle never ran the 'commit' it swallowed | Converted automatically |  | measured |

## Cursors

Reference: [Oracle PL/SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/lnpls/index.html) · [PostgreSQL PL/pgSQL](https://www.postgresql.org/docs/current/plpgsql.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| CUR-01 | Explicit cursor declaration | c1 CURSOR IS/FOR ... (name first) | Converted automatically |  | measured, pg-docs |
| CUR-02 | Parameterised cursor with defaults | c1 CURSOR (p numeric) FOR ... (no defaults) | Converted automatically |  | aws-sct |
| CUR-03 | OPEN/FETCH/CLOSE loop | identical, %NOTFOUND → NOT FOUND | Converted automatically |  | pg-docs |
| CUR-04 | SYS_REFCURSOR OUT parameter | refcursor parameter / RETURNS refcursor | Converted automatically |  | aws-sct |
| CUR-05 | TYPE ... IS REF CURSOR | refcursor | Converted automatically |  | aws-sct |
| CUR-06 | %ISOPEN | track open state in a variable | Converted automatically |  | aws-sct, ora2pg |
| CUR-07 | %ROWCOUNT on an explicit cursor | count fetched rows in a variable | Converted automatically |  | aws-sct, ora2pg |

## Exceptions & errors

Reference: [Oracle PL/SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/lnpls/index.html) · [PostgreSQL PL/pgSQL](https://www.postgresql.org/docs/current/plpgsql.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| EXC-01 | NO_DATA_FOUND / TOO_MANY_ROWS handlers | same names in PL/pgSQL (requires INTO STRICT) | Converted automatically |  | pg-docs |
| EXC-02 | DUP_VAL_ON_INDEX | unique_violation | Converted automatically |  | aws-sct |
| EXC-03 | RAISE_APPLICATION_ERROR | RAISE EXCEPTION '...' USING ERRCODE | Converted automatically |  | pgwiki, ora2pg |
| EXC-04 | User-defined exceptions | RAISE EXCEPTION with a custom SQLSTATE | Converted automatically |  | aws-sct |
| EXC-05 | PRAGMA EXCEPTION_INIT | map ORA- code to a SQLSTATE condition (foreign_key_violation) | Converted automatically |  | aws-sct, ora2pg |
| EXC-06 | SQLCODE / SQLERRM | SQLSTATE / SQLERRM (SQLCODE is text in PG) | Converted automatically |  | aws-sct, ora2pg |
| EXC-07 | WHEN OTHERS THEN NULL (swallowed errors) | same syntax; flag for review — it hides failures | Converted automatically |  | ora2pg |
| EXC-08 | DBMS_UTILITY.FORMAT_ERROR_BACKTRACE | GET STACKED DIAGNOSTICS ... PG_EXCEPTION_CONTEXT | Converted automatically |  | measured |

## Collections & object types

Reference: [Oracle PL/SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/lnpls/index.html) · [PostgreSQL PL/pgSQL](https://www.postgresql.org/docs/current/plpgsql.html) · [PostgreSQL Data Types](https://www.postgresql.org/docs/current/datatype.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| COL-01 | Schema OBJECT type | composite type | Converted automatically |  | aws-udt, aws-sct, measured |
| COL-02 | Schema TABLE OF / VARRAY type | domain over an array | Converted automatically |  | aws-udt, measured |
| COL-03 | Function returning a collection (TABLE(fn()) callers) | RETURNS SETOF element; callers use fn() as a table | Converted automatically |  | aws-sct, measured |
| COL-04 | BULK COLLECT INTO | v := ARRAY(SELECT ...) | Converted automatically |  | aws-sct, ora2pg |
| COL-05 | FORALL | FOR i IN ... LOOP <dml>; END LOOP | Converted automatically |  | aws-sct, ora2pg |
| COL-06 | Collection methods COUNT/EXTEND/DELETE/EXISTS | cardinality(), //, array_fill, '{}' | Converted automatically |  | aws-sct |
| COL-07 | Local TABLE OF ... INDEX BY PLS_INTEGER | array of the element type | Converted automatically |  | aws-sct, ora2pg |
| COL-08 | Associative array INDEX BY VARCHAR2 | jsonb object: element read/assign, FIRST/NEXT/LAST/PRIOR in binary key order, EXISTS/COUNT/DELETE | Converted automatically |  | aws-sct, aws-udt, measured |
| COL-09 | Local RECORD type | a schema-level composite type, or RECORD | Converted automatically |  | aws-sct, ora2pg |
| COL-10 | Object type methods (TYPE BODY) | <type>__<method> functions: MEMBER takes self first (attributes read through self), a MEMBER PROCEDURE returns the changed object (SELF is IN OUT), STATIC takes its own arguments; v.m(...) / T.m(...) calls rewritten | Converted with limits | schema/type_methods.py; live: member/static functions, member procedure changing SELF, SELF.m() inside methods; user-defined constructors, OUT parameters of member procedures, methods on collection elements or in SQL are reported | aws-sct, measured |
| COL-11 | Nested table columns | array column or a child table | Needs design (no faithful automatic mapping) |  | aws-sct, aws-udt |
| COL-12 | PIPELINED / PIPE ROW | RETURNS SETOF + RETURN NEXT | Converted automatically |  | ora2pg, aws-sct |
| COL-13 | FORALL ... SAVE EXCEPTIONS / SQL%BULK_EXCEPTIONS | per-row BEGIN/EXCEPTION collecting index/SQLSTATE/message, ORA-24381 raised as SQLSTATE UB381 | Converted automatically |  | aws-sct, measured |

## Transactions

Reference: [Oracle PL/SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/lnpls/index.html) · [PostgreSQL PL/pgSQL](https://www.postgresql.org/docs/current/plpgsql.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| TXN-01 | COMMIT / ROLLBACK inside routines | PROCEDURE (and every procedure calling it), invoked with CALL; search_path set in the body | Converted automatically |  | aws-sct, ora2pg, pgwiki, measured |
| TXN-02 | PRAGMA AUTONOMOUS_TRANSACTION | body as <name>_atx run in a second session through dblink by a wrapper with the original name and parameters; commits on its own and survives the caller's rollback | Converted with limits | compiles; results can differ: one extra connection per call (slower than Oracle), needs the dblink extension and a login for the second session (dbmigrate.atx_conn); like Oracle, the body does not see the caller's uncommitted rows | aws-sct, google, ora2pg |
| TXN-03 | SAVEPOINT / ROLLBACK TO in routines | a sub-block that raises a private SQLSTATE to undo its work (PL/pgSQL's implicit savepoint); converted when nothing in the region runs after the rollback, otherwise reported | Converted automatically |  | aws-sct, ora2pg, measured |
| TXN-04 | SET TRANSACTION ISOLATION LEVEL | same, but only as the transaction's first statement | Converted automatically |  | aws-sct |
| TXN-05 | SAVEPOINT at block start + ROLLBACK TO in its exception handler | dropped: PL/pgSQL rolls the block back on a caught exception (PostgreSQL 18 manual 41.13.2.1) | Converted automatically |  | pg-docs |

## Triggers

Reference: [Oracle PL/SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/lnpls/index.html) · [PostgreSQL Triggers](https://www.postgresql.org/docs/current/triggers.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| TRG-01 | Row trigger with :NEW/:OLD | trigger function + CREATE TRIGGER; :NEW → NEW | Converted automatically | schema/trigger_converter.py; SCOTT 185/185 triggers fire | aws-sct, pgwiki, measured |
| TRG-02 | SELECT seq.NEXTVAL INTO :NEW.col FROM DUAL | NEW.col := nextval('seq') | Converted automatically | SCOTT: 177 triggers used this idiom | measured |
| TRG-03 | INSERTING / UPDATING('col') / DELETING | TG_OP; UPDATING('c') → NEW.c IS DISTINCT FROM OLD.c | Converted automatically | schema/trigger_converter.py | aws-sct |
| TRG-04 | COMPOUND TRIGGER | one trigger per timing point; the shared declarations carried between them in transaction-local settings and re-initialised before each statement | Converted automatically | schema/compound_trigger.py; ERAS TRG_PS_TXN_COMPOUND live: per-statement state, audit lines match Oracle | aws-sct, measured |
| TRG-05 | INSTEAD OF trigger on a view | INSTEAD OF triggers exist on views | Converted automatically | schema/trigger_converter.py | aws-sct |
| TRG-06 | System / DDL / LOGON triggers | event triggers (DDL only); no logon trigger | Needs design (no faithful automatic mapping) |  | aws-sct |
| TRG-07 | FOLLOWS / PRECEDES ordering | PostgreSQL fires triggers in name order | Converted with limits | order follows trigger names | aws-sct |
| TRG-08 | Disabled triggers | ALTER TABLE ... DISABLE TRIGGER (kept disabled) | Converted automatically | kept disabled on the target | measured |
| TRG-09 | PRAGMA AUTONOMOUS_TRANSACTION in a trigger | the body runs as a DO block in a second session through dblink; NEW/OLD/TG_OP values are passed as typed literals, so the audit row survives a rollback of the triggering statement. A body that assigns NEW runs in the caller's transaction (a second session cannot change the row) | Converted automatically | schema/trigger_converter.py; live: audit row kept after the caller's ROLLBACK | aws-sct, ora2pg, list-250 |
| TRG-10 | Mutating-table workarounds (ORA-04091) | PostgreSQL has no mutating-table error, so a row trigger may query its own table; the Oracle workaround (package collection + statement trigger) converts but can usually be simplified | Converted with limits | converts; simplify by hand | cybertec, list-250 |

## Tables, indexes & DDL

Reference: [Oracle SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/index.html) · [PostgreSQL SQL Commands](https://www.postgresql.org/docs/current/sql-commands.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| DDL-01 | Standalone sequences | CREATE SEQUENCE starting at LAST_NUMBER; MAXVALUE clamped to bigint | Converted automatically | SCOTT 242/242 sequences | measured |
| DDL-02 | Identifiers longer than 63 bytes | deterministic hashed names; collisions reported | Converted automatically | schema/identifiers.py | measured |
| DDL-03 | Foreign key column type differs from the referenced key | align the referencing column type (NUMBER(30,0) vs NUMBER(10)) | Converted automatically | referencing column aligned to the key type, FK created (SCOTT 8 FKs) | measured |
| DDL-04 | Global temporary tables | an UNLOGGED template (guarded, never holds rows); each converted routine that uses it first runs ora_gtt_ensure, which creates the session's temporary copy (ON COMMIT DELETE / PRESERVE ROWS kept); pg_temp is searched first, so the code is unchanged | Converted with limits | schema/gtt.py; live: per-session rows, ON COMMIT DELETE/PRESERVE, copy remade after ROLLBACK; SQL sent by the application (not a routine) must call ora_gtt_ensure first — the template refuses rows with that hint | aws-sct, pgwiki, measured |
| DDL-05 | Index-organized tables | regular table + PK (CLUSTER once) | Converted with limits | created as heap tables with their primary key | aws-sct |
| DDL-06 | Bitmap / reverse-key / domain indexes | btree/gin/brin; bitmap scans are automatic | Converted with limits | schema/index_converter.py | aws-sct |
| DDL-07 | Virtual columns | GENERATED ALWAYS AS (...) STORED (PG12+) | Converted automatically | GENERATED ALWAYS AS (expr) STORED added after the load; live: values identical, index kept, recomputed on update | aws-sct, pgwiki |
| DDL-08 | Partitioning (range/list/hash/interval/reference) | declarative partitioning; interval/reference partitions need scripting | Converted with limits | schema/partition_converter.py | aws-sct |
| DDL-09 | Materialized views with fast refresh | materialized views; incremental refresh needs custom logic | Needs design (no faithful automatic mapping) |  | aws-sct |
| DDL-10 | Views (incl. WITH READ ONLY / CHECK OPTION) | views; READ ONLY by privileges | Converted automatically | schema/view_converter.py; converted SELECT, Oracle column names, dependency rounds | aws-sct |
| DDL-11 | NOVALIDATE / disabled constraints | NOT VALID; disabled FKs are not created | Converted automatically | NOVALIDATE -> NOT VALID; disabled FK -> NOT ENFORCED on PostgreSQL 18+, not created before 18 | measured |
| DDL-12 | Empty string stored as NULL in NOT NULL columns | '' is a value in PostgreSQL; check NOT NULL columns | Needs design (no faithful automatic mapping) | data check | pgwiki, google |
| DDL-13 | Composite unique key with NULL columns | Oracle rejects a second (1, NULL); PostgreSQL accepts it. Partial UNIQUE ... NULLS NOT DISTINCT index (PostgreSQL 15+) added beside the constraint | Converted automatically | schema/metadata_migrator.py — partial NULLS NOT DISTINCT index; live-checked on PG 17 | aws-blog, pg-docs, web-2026-11 |
| DDL-14 | More than 1,600 columns (23ai/26ai MAX_COLUMNS = EXTENDED allows 4,096) | PostgreSQL's hard limit is 1,600 columns: split the table or move sparse columns to jsonb | Needs design (no faithful automatic mapping) | split vertically or move sparse columns to jsonb | oracle-23ai, pg-docs |
| DDL-15 | Invisible columns (12c+) | created as ordinary columns: PostgreSQL has none, so SELECT * now returns them | Converted with limits | data migrated; invisibility lost | list-250 |
| DDL-16 | External tables / private temporary tables (18c) | external table -> file_fdw (or COPY into a table); private temporary table -> CREATE TEMP TABLE (dropped at session end, not at commit unless ON COMMIT DROP) | Needs design (no faithful automatic mapping) |  | aws-sct, list-250 |
| DDL-17 | Materialized view logs and refresh groups | no equivalent: REFRESH MATERIALIZED VIEW [CONCURRENTLY] on a schedule (pg_cron), or trigger-maintained summary tables for incremental refresh | Needs design (no faithful automatic mapping) |  | aws-sct, list-250 |
| DDL-18 | Sequence position after the load | sequences reset from MAX(column) after the load so new keys never collide (duplicate key on the first insert otherwise) | Converted automatically | identity columns reset after the load (schema/metadata_migrator.py); sequences start at LAST_NUMBER; reconcile-sequences / autopilot after CDC cutover | measured, list-250 |

## Packages & routines

Reference: [Oracle PL/SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/lnpls/index.html) · [PostgreSQL: Porting from Oracle PL/SQL](https://www.postgresql.org/docs/current/plpgsql-porting.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| PKG-01 | Package procedures/functions | one function per routine, named pkg__routine; calls rewritten | Converted automatically | schema/package_converter.py | aws-sct, google |
| PKG-02 | Package variables and initialisation block | session state via custom GUCs or a temp table | Converted with limits | package state rewritten where recognised | aws-sct, google |
| PKG-03 | Overloaded routines | PostgreSQL overloads by argument types — one function per signature | Converted automatically | every version created as a PostgreSQL overload; identical PG signatures reported | aws-sct |
| PKG-04 | OUT / IN OUT parameters | OUT parameters (functions return them as a record) | Converted automatically |  | aws-sct |
| PKG-05 | Default parameter values | DEFAULT supported | Converted automatically |  | pg-docs |
| PKG-06 | Named notation  p => v | p => v supported | Converted automatically |  | pg-docs |
| PKG-07 | DETERMINISTIC functions | IMMUTABLE | Converted automatically |  | ora2pg |
| PKG-08 | Java / external (C) routines | PL/Java or rewrite | Needs design (no faithful automatic mapping) |  | aws-sct |
| PKG-09 | Wrapped (encrypted) PL/SQL source | source must be obtained unwrapped | Needs design (no faithful automatic mapping) |  | aws-sct |
| PKG-10 | Types declared in a package spec (TABLE OF / RECORD / REF CURSOR / INDEX BY) | schema-level types <package>__<type> created first; references renamed; %TYPE fields resolved from the source columns | Converted automatically |  | aws-sct, measured |
| PKG-11 | Exceptions declared in a package spec | declarations carried into each routine using them: one SQLSTATE across the package | Converted automatically |  | measured |

## Oracle-supplied packages

Reference: [Oracle PL/SQL Packages and Types Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/arpls/index.html) · [PostgreSQL Functions and Operators](https://www.postgresql.org/docs/current/functions.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| DBMS-01 | DBMS_OUTPUT.PUT_LINE | RAISE NOTICE | Converted automatically |  | ora2pg, aws-sct |
| DBMS-02 | DBMS_LOB.GETLENGTH / SUBSTR / INSTR | length() / substr() / strpos() | Converted automatically |  | aws-sct |
| DBMS-03 | DBMS_RANDOM | random() | Converted automatically |  | ora2pg |
| DBMS-04 | DBMS_UTILITY.GET_TIME | extract(epoch from clock_timestamp())*100 | Converted automatically |  | ora2pg |
| DBMS-05 | DBMS_LOCK.SLEEP / DBMS_SESSION.SLEEP | pg_sleep() | Converted automatically |  | ora2pg |
| DBMS-06 | DBMS_SQL dynamic cursors | OPEN/PARSE/BIND/DEFINE/EXECUTE/FETCH_ROWS/COLUMN_VALUE/CLOSE -> EXECUTE ... USING or OPEN ... FOR EXECUTE + FETCH; placeholders bound by name at run time (ora_sql_binds); DDL runs at PARSE | Converted automatically |  | aws-sct, measured |
| DBMS-07 | DBMS_SCHEDULER / DBMS_JOB | existing jobs read from ALL_SCHEDULER_JOBS become pg_cron jobs: calendar strings converted only where cron gives the same run times (checked against EVALUATE_CALENDAR_STRING), procedure and PL/SQL-block jobs call the converted code, disabled jobs stay inactive; a script when pg_cron is elsewhere | Converted with limits | schema/scheduler_jobs.py; 23/23 convertible calendars give Oracle's run times (EVALUATE_CALENDAR_STRING); seconds within the minute are dropped; cron.timezone must match the jobs' zone; named schedules, events, chains, job arguments reported | aws-sct, ora2pg, measured |
| DBMS-08 | UTL_FILE | COPY / file_fdw / application | Needs design (no faithful automatic mapping) |  | aws-sct, ora2pg |
| DBMS-09 | UTL_HTTP / UTL_MAIL / UTL_SMTP | application layer or the http extension | Needs design (no faithful automatic mapping) |  | aws-sct |
| DBMS-10 | DBMS_PIPE (PACK/SEND/RECEIVE/UNPACK_MESSAGE) | dbms_pipe.* (orafce, or the compatibility pack's queue table sent and received through dblink, so a message is visible at once and survives the sender's rollback); UNPACK_MESSAGE(v) -> v := dbms_pipe.unpack_message_<type of v>(); NUMBER timeouts cast to integer | Converted with limits | compiles; results can differ: sent and received in their own session through dblink, as in Oracle; without dblink a message is delivered on the sender's COMMIT | ora2pg, aws-sct, list-250 |
| DBMS-11 | DBMS_ALERT (REGISTER / SIGNAL / WAITONE / WAITANY) | dbms_alert.* (orafce, or the compatibility pack: delivered on COMMIT, latest message per alert, SIGNAL also pg_notify for LISTENing applications, with orafce too); WAITONE/WAITANY -> SELECT message, status INTO ... FROM dbms_alert.waitone(...) | Converted automatically |  | ora2pg, aws-sct, list-250 |
| DBMS-12 | DBMS_AQ / DBMS_AQADM (Advanced Queuing) | dbms_aq.enqueue/dequeue over a queue table in the compatibility pack (option and property records as composite types, priority, delay, expiration, correlation, browse, multi-consumer, NO_WAIT/FOREVER, ORA-25228 -> SQLSTATE UA228); per-queue ENQUEUE/DEQUEUE privileges enforced by row-level security; queue-ddl recreates the queues and their grants from DBA_QUEUES / DBA_TAB_PRIVS | Converted with limits | compiles; results can differ: no exception queues, retry counting on rollback, message grouping, propagation or LISTEN; messages still in Oracle queues are not copied (drain before cutover). A waiting DEQUEUE polls (0.05 s backing off to 0.5 s) and, like any long statement, holds back VACUUM while it waits: prefer finite waits in a loop over FOREVER | aws-sct, list-250 |

## Behaviour differences

Reference: [Oracle SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/index.html) · [Oracle Globalization Support Guide 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/nlspg/index.html) · [PostgreSQL: Porting from Oracle PL/SQL](https://www.postgresql.org/docs/current/plpgsql-porting.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| SEM-11 | Text inserted into a DATE / NUMBER column (implicit conversion) | type-aware repair: the target's column type decides; ora_to_date() (NLS) / ::numeric | Converted automatically | schema/type_repair.py — SCOTT: 2 routines | measured |
| SEM-12 | NLS-format date literal compared with a DATE column | type-aware repair wraps the literal in ora_to_date() when the column is a date | Converted automatically | schema/type_repair.py — SCOTT: 1 routine | measured |
| SEM-13 | ALTER TABLE ... DISABLE / ENABLE CONSTRAINT in dynamic SQL | no disabled constraints in PostgreSQL: ora_disable_constraint saves the definition and drops it; ora_enable_constraint adds it back (validated, or NOT VALID for NOVALIDATE) | Converted automatically |  | aws-sct, measured |
| SEM-01 | Empty string is NULL in Oracle | '' IS NOT NULL in PostgreSQL — audit IS NULL tests and concatenation | Converted with limits | compiles; results can differ: '' is NULL in Oracle and an empty string in PostgreSQL | pgwiki, google, ora2pg |
| SEM-02 | NULL concatenation | 'a' // NULL is NULL in PostgreSQL (concat() ignores NULLs) | Converted with limits | compiles; results can differ: 'a' \|\| NULL is NULL in PostgreSQL and 'a' in Oracle | pgwiki |
| SEM-03 | Unquoted identifiers fold to upper vs lower case | lower case in PostgreSQL; quoted mixed-case names must match exactly | Converted automatically | names lower-cased consistently | pgwiki, aws-sct |
| SEM-04 | Implicit type conversion in comparisons (number = string) | compatibility pack operators convert the string to a number, as Oracle does | Converted with limits | compiles; results can differ: a string that is not a number raises an error, as ORA-01722 does; other implicit casts may need one | cybertec, measured |
| SEM-08 | DATE arithmetic in days (d + 1, d - 0.5) | compatibility pack timestamp ± numeric operators (days) | Converted automatically |  | pgwiki, measured |
| SEM-09 | Variable named like a column | #variable_conflict use_column in every routine (Oracle resolves to the column) | Converted automatically | #variable_conflict use_column | pg-docs, measured |
| SEM-10 | Implicit date/number to string (SUBSTR(date), LENGTH(number), TO_CHAR(n)) | compatibility pack overloads (ISO date text) | Converted with limits | compiles; results can differ: dates become ISO text (YYYY-MM-DD HH24:MI:SS); Oracle uses the session NLS_DATE_FORMAT | measured |
| SEM-05 | Transaction begins implicitly / autocommit | clients autocommit unless BEGIN is issued | Converted automatically | behaviour of the client, not the code | pgwiki |
| SEM-06 | Zero bytes / invalid characters in text data | PostgreSQL rejects \0 in text; clean during load | Converted with limits | verify during load | cybertec |
| SEM-07 | Sort order and collation of NULLs | NULLs sort last ascending in both, but collations differ | Needs design (no faithful automatic mapping) | review ORDER BY on mixed-case text | pgwiki |
| SEM-14 | Division of NUMBER(p,0) values (integer / integer truncates) | divisor cast to numeric (x / y::numeric) so the result keeps its fraction, as in Oracle | Converted automatically |  | aws-blog, pg-docs, web-2026-11 |
| SEM-15 | SYSDATE read twice to time work (t1 - t0 was always 0) | assignments read clock_timestamp(); SYSDATE inside a query stays CURRENT_TIMESTAMP | Converted automatically |  | aws-blog, pg-docs, web-2026-11 |
| SEM-16 | LIKE pattern containing a backslash | ESCAPE '' added: Oracle has no default LIKE escape, PostgreSQL's is backslash | Converted automatically |  | pg-docs, web-2026-11 |

## Autonomous Database

Reference: [Autonomous Database: Oracle LogMiner](https://docs.oracle.com/en/cloud/paas/autonomous-database/serverless/adbsb/autonomous-logminer.html) · [Autonomous Database: Connect Python Applications with a Wallet (mTLS)](https://docs.oracle.com/en/cloud/paas/autonomous-database/serverless/adbsb/connecting-python-mtls.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| ADB-01 | Connecting to Autonomous Database (TCPS / wallet mTLS) | TCPS, or the wallet's tnsnames.ora + ewallet.pem (config_dir, wallet_location, wallet_password) in python-oracledb Thin mode; plain TCP is refused | Converted automatically | connectors/oracle.py oracle_connect_kwargs | oracle-adb, python-oracledb |
| ADB-02 | DBMS_LOGMNR.ADD_LOGFILE is not allowed on Autonomous Database | START_LOGMNR with an SCN range only; the CDC reader skips log registration there | Converted automatically | cdc/logminer.py mines by SCN range on Autonomous Database | oracle-adb |
| ADB-03 | Supplemental logging: ALTER PLUGGABLE DATABASE (none on Always Free) | ALTER PLUGGABLE DATABASE ADD SUPPLEMENTAL LOG DATA as ADMIN; DBA_SUPPLEMENTAL_LOGGING shows it | Converted automatically | cdc/preflight.py gives the PLUGGABLE DATABASE command | oracle-adb |
| ADB-04 | Archived redo kept 7 days; one LogMiner session per database | a CDC outage longer than 7 days needs a fresh initial load; no second LogMiner tool at the same time | Converted with limits | cdc/preflight.py warns; restart needs a fresh load | oracle-adb |

## Data load

Reference: [Oracle SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/index.html) · [PostgreSQL Data Types](https://www.postgresql.org/docs/current/datatype.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| LOAD-01 | ORA-01555 snapshot too old during a long initial load | size UNDO_RETENTION to the load time (--consistent-snapshot reads AS OF one SCN); split big tables | Converted with limits | consistent snapshot needs enough UNDO | web-2026-11 |
| LOAD-02 | Year-0 / out-of-range DATE values | PostgreSQL rejects year 0 ('date/time field value out of range'); such values are found before the load | Converted automatically | connectors/oracle.py DATE_IN_RANGE guard | web-2026-11 |
| LOAD-03 | LONG / LONG RAW columns | text / bytea; python-oracledb reads them directly (ora2pg cannot export LONG RAW) | Converted with limits | mapped to text / bytea; not live-tested on this rig | web-2026-11 |
| LOAD-04 | Windows-1252 / mis-declared character set data | 'invalid byte sequence for encoding UTF8': the driver converts from the database character set; bytes stored under the wrong NLS setting must be fixed at the source | Needs design (no faithful automatic mapping) | fix mis-declared bytes at the source | web-2026-11 |

## Security & administration

Reference: [Oracle SQL Language Reference 26ai](https://docs.oracle.com/en/database/oracle/oracle-database/26/sqlrf/index.html) · [PostgreSQL SQL Commands](https://www.postgresql.org/docs/current/sql-commands.html)

| ID | Issue | PostgreSQL | Status | Notes | Sources |
|---|---|---|---|---|---|
| SEC-01 | Users, roles, profiles and grants | login/group roles, role memberships (WITH ADMIN OPTION), schema USAGE, table/column/sequence/routine/type grants (WITH GRANT OPTION), safe system privileges (SELECT ANY TABLE -> pg_read_all_data, CREATE USER -> CREATEROLE, SESSIONS_PER_USER -> CONNECTION LIMIT). Passwords are never migrated; DBA and ANY-DDL privileges and password profiles are listed for a decision | Converted with limits | schema/security_converter.py, main.py security-ddl; live Oracle 19c -> PG 17: 16/16 access checks; passwords, DBA and password profiles need a decision | aws-sct, list-250 |
| SEC-02 | Virtual Private Database (DBMS_RLS) and application contexts | ENABLE + FORCE ROW LEVEL SECURITY; each policy a RESTRICTIVE policy (ANDed, as in Oracle) beside a PERMISSIVE base; the policy function's predicate evaluated into an expression over current_setting()/current_user (IF/ELSIF chains -> CASE); update_check -> WITH CHECK; EXEMPT ACCESS POLICY -> BYPASSRLS. A function that queries tables is created fail-closed | Converted with limits | schema/vpd_converter.py via security-ddl; live Oracle 19c -> PG 17: 10/10 row checks; policy functions that query tables are created fail-closed | aws-sct, list-250 |
| SEC-03 | Fine-grained / unified auditing, TDE, Database Vault | pgaudit for auditing; storage/volume encryption of the managed service for TDE; no Database Vault equivalent (separate roles) | Needs design (no faithful automatic mapping) | platform configuration | aws-sct, list-250 |

## Sources

- **aws-sct** — AWS SCT action code index — Oracle to Aurora PostgreSQL playbook (docs.aws.amazon.com/dms/latest/oracle-to-aurora-postgresql-migration-playbook)
- **ora2pg** — ora2pg PL/SQL conversion docs and PLSQL.pm %UNCOVERED_SCORE (ora2pg.darold.net)
- **pgwiki** — PostgreSQL wiki — Oracle to Postgres Conversion (wiki.postgresql.org)
- **cybertec** — Cybertec — Oracle to PostgreSQL migration guides (cybertec-postgresql.com)
- **google** — Google Cloud — Oracle to Cloud SQL/AlloyDB PostgreSQL developer guides
- **aws-udt** — AWS playbook — Oracle and PostgreSQL user-defined types
- **pg-docs** — PostgreSQL documentation (PL/pgSQL, porting from Oracle PL/SQL)
- **measured** — measured on a real customer-like schema (SCOTT: 566 objects) with scripts/code_bench.py
- **oracle-adb** — Oracle Autonomous Database docs — LogMiner restrictions, GoldenGate capture prerequisites, connecting Python with a wallet (docs.oracle.com/en/cloud/paas/autonomous-database)
- **oracle-23ai** — Oracle AI Database 23ai/26ai docs — native JSON, VECTOR, BOOLEAN, MAX_COLUMNS
- **aws-blog** — AWS Database Blog — converting NUMBER and SYSDATE, unique constraints with NULLs
- **python-oracledb** — python-oracledb docs — Thin mode, mTLS wallets (python-oracledb.readthedocs.io)
- **list-250** — 250-item Oracle to PostgreSQL failure-pattern list reviewed 2026-11-17 (schema, PL/SQL, built-ins, security, CDC, performance)
- **web-2026-11** — web sweep 2026-11-17: Cybertec, AWS, Google, PostgreSQL docs and mailing lists, ora2pg release notes, Oracle docs
