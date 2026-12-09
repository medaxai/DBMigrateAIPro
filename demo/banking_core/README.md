# BANKCORE: an enterprise core-banking test schema (Oracle, metadata only)

BANKCORE is a stress test for Oracle → PostgreSQL conversion. It models a core bank across 12 domains:
- reference data
- customers and parties
- KYC, AML and compliance
- accounts and deposits
- transactions and general ledger
- lending
- collateral
- cards
- payments
- treasury, FX and trade finance
- channels and security
- audit and risk

It deliberately uses every object kind, column type, constraint kind and PL/SQL feature that a local Oracle 19c Enterprise Edition offers. It holds no rows.

```
python demo/banking_core/build.py     # regenerate the generated SQL (tables, FKs, indexes, sequences, key/audit triggers, comments)
python demo/banking_core/apply.py     # drop + create BANKCORE in Oracle, then report errors and invalid objects
python demo/banking_core/convert.py   # convert to PostgreSQL with the tool's desktop pipeline (MigrationWorker, scope "schema")
```

Local development databases only. `apply.py` creates the `BANKCORE` user through the ERAS dev account (DBA role). `convert.py` writes into `dbm_perf.bankcore`. It migrates the tables the tool itself lists (the Oracle connector's `list_tables`, which leaves out MV containers and logs, nested-table storage, Oracle Text, AQ and recycle-bin tables), and writes every converted routine with its Oracle original to `out/code/`.

## What is in it (verified 2026-11-30: clean build, 1,804 objects, 0 errors, 0 invalid)

| Area | Content |
|---|---|
| Tables | **251** in total:<ul><li>225 generated from the domain spec in `build.py`;</li><li>8 partitioned: range-interval monthly, reference, range-hash composite and compressed, hash, list-range composite with DEFAULT, daily interval, automatic list, and range with a global partitioned index;</li><li>2 IOTs, 2 index-cluster tables and 1 hash-cluster table;</li><li>2 GTTs (DELETE / PRESERVE ROWS);</li><li>an object table with OIDs and a REF … SCOPE IS table;</li><li>nested-table and VARRAY columns;</li><li>LONG and LONG RAW tables;</li><li>an external table (ORACLE_LOADER);</li><li>a read-only table;</li><li>a table with columns named `LIMIT`, `OFFSET`, `ANALYSE` and `WINDOW`;</li><li>a DML error-log table.</li></ul> |
| Column types | NUMBER (with and without precision, negative scale), INTEGER/SMALLINT/DECIMAL/NUMERIC, FLOAT, REAL, DOUBLE PRECISION, BINARY_FLOAT/DOUBLE, VARCHAR2 (BYTE/CHAR), NVARCHAR2, CHAR, NCHAR, RAW, LONG, LONG RAW, DATE, TIMESTAMP(0–9), WITH TIME ZONE, WITH LOCAL TIME ZONE, INTERVAL YEAR TO MONTH and DAY TO SECOND, CLOB, NCLOB, BLOB (SecureFile, dedup/compress), BFILE, XMLTYPE (binary XML), JSON (`IS JSON` checks on CLOB and VARCHAR2), ROWID, UROWID, SDO_GEOMETRY, ANYDATA, AQ JMS payload, user object types, VARRAYs and nested tables |
| Columns | identity (BY DEFAULT ON NULL, ALWAYS), sequence `DEFAULT`, sequence plus trigger, virtual, invisible |
| Constraints | 246 PK (single and composite), 328 FK (ON DELETE CASCADE / SET NULL, self-referencing, deferrable), 114 unique, 353 check, view WITH CHECK OPTION |
| Indexes | 728: B-tree, bitmap, bitmap join, function-based (UPPER, CASE, JSON_VALUE), descending, reverse key, compressed, invisible, local and global partitioned, on object attributes, on a nested table, Oracle Text CONTEXT, spatial |
| Types | 18 object types: inheritance (NOT FINAL / NOT INSTANTIABLE / UNDER / OVERRIDING), MAP and ORDER methods, STATIC methods, 7 type bodies, an ODCI user-defined aggregate type |
| PL/SQL | **324 units, 6,000+ lines**:<ul><li>32 packages (31 bodies, 157 packaged subprograms): posting engine (double entry), accounts, interest, fees, statements, deposits, limits, customer, KYC, AML, lending, provisioning (ECL), collateral, collections, cards, payments (ISO 20022 pacs.008, SWIFT MT), FX, treasury, trade finance, GL, EOD orchestrator, reporting, archiving, notifications, reconciliation, security, audit, JSON API, context, utilities, errors, constants;</li><li>19 procedures and 24 functions, including a user-defined aggregate, a Java call spec and a C external call spec;</li><li>242 triggers: compound, INSTEAD OF on a view and on an object view, statement-level, AFTER DDL ON SCHEMA, AFTER LOGON ON SCHEMA, WHEN, FOLLOWS, UPDATING('col'), and one disabled.</li></ul> |
| PL/SQL features | BULK COLLECT LIMIT, FORALL SAVE EXCEPTIONS, INDICES OF, autonomous transactions, PRAGMA EXCEPTION_INIT, RAISE_APPLICATION_ERROR, savepoints, SELECT FOR UPDATE NOWAIT/WAIT/SKIP LOCKED, pipelined and parallel-enabled functions, RESULT_CACHE, DETERMINISTIC, AUTHID CURRENT_USER, ref cursors (strong, weak, cursor expressions), DBMS_SQL, EXECUTE IMMEDIATE, conditional compilation, GOTO, labelled loops, CONTINUE, collections (MULTISET, SET, MEMBER OF, SUBMULTISET, CARDINALITY, TABLE()), REF/DEREF/TREAT/IS OF, JSON_OBJECT_T, XMLELEMENT/XMLAGG/XMLTABLE, DBMS_XMLGEN, DBMS_LOB, BFILE, UTL_FILE, UTL_SMTP, UTL_HTTP, UTL_MATCH, DBMS_PARALLEL_EXECUTE, DBMS_AQ (dynamic), LOG ERRORS, MERGE with DELETE, INSERT ALL, flashback query |
| Views | 39, including:<ul><li>`(+)` joins, ROLLUP/GROUPING;</li><li>analytics: windowing, RATIO_TO_REPORT, KEEP DENSE_RANK, MEDIAN, PERCENTILE_CONT;</li><li>CONNECT BY (SYS_CONNECT_BY_PATH, CONNECT_BY_ROOT) and recursive WITH (SEARCH/CYCLE);</li><li>PIVOT, UNPIVOT, MODEL, MATCH_RECOGNIZE;</li><li>JSON_TABLE, JSON_VALUE/QUERY/EXISTS, XMLTABLE with namespaces;</li><li>TABLE() over collections, an object view;</li><li>SDO_GEOM, a database link, WITH READ ONLY.</li></ul> |
| Materialized views | 8: fast refresh ON COMMIT, fast refresh on demand, a ROWID join MV, query rewrite, a partitioned MV with a scheduled complete refresh, a nested MV, a PIVOT MV; 5 MV logs |
| Other objects | 231 sequences (ORDER, CYCLE, SESSION, SCALE, negative), private and public synonyms, a database link, an application context, VPD policies (DBMS_RLS), AQ queues (object payload, multi-consumer JMS with subscribers), scheduler programs, a schedule, 8 jobs and a chain, a legacy DBMS_JOB, roles and grants, a dimension, an operator, an attribute dimension, a hierarchy and an analytic view, an external library, Java source, 832 comments |

## Conversion with the tool (current, 2026-12-03, `convert.py`, 68 s)

After PRs #165 and #166, with PostGIS installed:

| Object | Result |
|---|---|
| Tables | 249 created (all the tool lists; 110 partitions) |
| Keys and constraints | 245 PK, 328 FK, 114 unique, 352 check |
| Indexes / views / materialized views | 830 / 41 / 8 |
| Code | 550 standalone objects applied, 32 packages converted, **0 failed**; 2 for manual review: `FN_HSM_SIGN` (C external) and `FN_JAVA_MOD97` (Java) |
| Jobs | 5 reported as not convertible to pg_cron (named schedule, chain, PL/SQL-expression intervals) |

The rest of this file records the first run and the defects it found.

## Conversion with the tool (first run, 2026-11-30, `convert.py`, 75 s)

| Object | Oracle | Created in PostgreSQL | Note |
|---|---|---|---|
| Tables | 251 | 242 | 8 need PostGIS (not installed on this PostgreSQL); 1 defect (D1) |
| Partitioned tables | 7 | 0 partitioned | **D2**: created as plain tables, no warning |
| Primary keys | 246 | 231 | mostly on the 9 missing tables |
| Foreign keys | 328 | 304 | missing tables; 3 FKs to keys that did not come across |
| Unique / check | 114 / 353 | 110 / 339 | |
| Indexes | 728 | 422 created | **D3**: 31 function-based indexes failed, read back as hidden `sys_nc$` columns; bitmap join and object-attribute indexes failed |
| Views | 39 | 19 | **D4**: MEDIAN, RATIO_TO_REPORT, object methods in SQL, interval arithmetic, nested-table/VARRAY TABLE(), JSON/XML functions and more |
| Materialized views | 8 | 0 | **D5**: not migrated and not reported |
| Code objects | 32 packages, 43 routines, 242 triggers, 7 type bodies | 396 applied, 3 for manual review, **113 failed** | D6, below |
| Jobs | 8 | written to a pg_cron script (pg_cron not installed here) | |

The run's own summary does report "Not created: 133", but its `[POST] Complete` line says "251 table(s) OK, 0 warning(s)" (**D7**).

**Code failures, by cause:**
- Syntax errors from constructs the transpiler leaves unconverted: XMLELEMENT with quoted names, `REF CURSOR RETURN`, `DBMS_AQ` types, `FORALL … INDICES OF`, compound triggers, `OPERATOR`, and others.
- Unknown schemas or types: `mdsys.*`, `utl_smtp`, `utl_http`, `ora_name_list_t`, `json_object_t`.
- `%ROWTYPE` record arrays.
- Parameter-default ordering.
- Unmapped exception names.
- Objects that depend on the 9 missing tables.

Full log and summary: `out/convert_run.log` and `out/convert_summary.json`, regenerated by each run and not committed.
