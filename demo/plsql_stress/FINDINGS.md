# PL/SQL conversion — stress corpus results

Measured 2026-10-12 against Oracle 19c and PostgreSQL 16.

## Method

Thirteen objects of deliberately hard PL/SQL were installed in Oracle first,
and **all thirteen compile there** (`install.py` reports `all objects VALID`).
A corpus Oracle itself rejects would prove nothing, so this matters: every
failure below belongs to the conversion, not to the test.

The converted output was then fed to a real PostgreSQL server, one object per
transaction, and the server's verdict recorded.

```
python demo/plsql_stress/install.py        # install + compile-check in Oracle
python main.py transpile -i ... -o ...     # convert
python demo/plsql_stress/compile_check.py  # compile the output in PostgreSQL
```

## Result

| | |
|---|---|
| Objects valid in Oracle | **13 / 13** |
| Converted objects accepted by PostgreSQL | **0 / 9** |
| `verify-conversion` classification | 3 clean · 1 with changes · 2 review · 1 partial · 5 unsupported |

The gap between the third row and the second is the point. Classification says
how an object was *categorised*; compilation says whether PostgreSQL will take
it. They are different claims, and only the second is a migration.

## What PostgreSQL rejected

| Count | Error | Cause |
|---|---|---|
| 2 | `syntax error at or near "/"` | SQL*Plus terminators copied into the output |
| 1 | `syntax error at or near "PACKAGE"` | `CREATE PACKAGE` emitted unchanged; PostgreSQL has no packages |
| 1 | `"g_call_count" is not a known variable` | package-level state referenced but never declared |
| 1 | `syntax error at or near "ELSE"` | `CASE` arm mis-emitted |
| 1 | `syntax error at or near "WITH"` | `CONNECT BY` → `WITH RECURSIVE` rewrite incomplete |
| 1 | `syntax error at or near "PKG_ACCOUNT_ENGINE"` | package-qualified call left as `pkg.proc(...)` |
| 1 | `syntax error at or near "FOR"` | compound trigger emitted verbatim |
| 1 | `syntax error at or near "ON"` | `SET SERVEROUTPUT ON` carried through |

## Defects, in the order worth fixing

1. **`/` terminators reach the output.** Trivial, affects every file, and
   guarantees a syntax error before anything else is judged.
2. **SQL\*Plus directives are not stripped** (`SET SERVEROUTPUT ON`). Same
   class, same cost.
3. **Package spec is not converted.** `CREATE PACKAGE ... AS` should become a
   schema, and package-level state has no PostgreSQL equivalent — it needs a
   named decision (session GUC, temp table, or explicit parameter), not
   silence. The body already converts to individual functions.
4. **Package-qualified calls** keep Oracle's `PKG.PROC(...)` form rather than
   resolving to the generated function.
5. **`INSERTING` / `UPDATING` / `DELETING` survive** into trigger bodies,
   where PostgreSQL wants `TG_OP`.
6. **Compound triggers are emitted verbatim.** They have no equivalent and
   need decomposing into separate triggers plus somewhere to hold the shared
   state — an architectural rewrite the converter should flag rather than
   attempt silently.
7. **`CONNECT BY` → `WITH RECURSIVE` is incomplete** on the harder shapes
   (`ORDER SIBLINGS BY`, `LEVEL` inside a pipelined loop).

The verifier already reports most of these honestly as `unsupported` or
`requires_manual_review` — the conversion is not claiming to have succeeded.
What this corpus adds is the compile evidence behind each classification.

## 2026-10-14 — re-measured after the converter fixes

Measured with the desktop app's own code-migration path (the real worker,
not the CLI) against the ERAS schema in Oracle and PostgreSQL 17, every
apply inside a transaction that is rolled back.

| Object | Before | After |
|---|---|---|
| `FN_RISK_SCORE` | syntax error at "ELSE" | **applied** |
| `SP_REBUILD_SUMMARY` | syntax error at "WITH" | **applied** |
| `TRG_PS_ACCOUNT_AS` | syntax error at "PKG_ACCOUNT_ENGINE" | **applied** |
| `TRG_PS_ACCOUNT_BIU` | syntax error at "(" | **applied** |
| `TRG_PS_TXN_COMPOUND` | syntax error at "g_touched" | needs review — compound trigger |
| `TRG_V_PS_OPEN_IOF` | half-applied, then failed | failed cleanly — its view is not on the target |
| `PKG_ACCOUNT_ENGINE` | whole package failed | 3 of 7 routines applied; 4 blocked on package collection types; overloaded `BALANCE_OF` flagged |

What changed: balanced-argument rewrites for NVL2, ADD_MONTHS,
MONTHS_BETWEEN, LAST_DAY and RAISE_APPLICATION_ERROR; `UPDATING('col')`;
CONNECT BY inside a cursor `FOR` loop; implicit loop records declared;
`GOTO <label at the end of the loop>` → `CONTINUE <loop>` (any other GOTO is
a blocker); `SQL%ROWCOUNT` → `GET DIAGNOSTICS`; `SQLCODE` → `SQLSTATE`;
`FF6` → `US`; package variables detected exactly and kept as session
settings; calls into a package rewritten to the flattened names with
`CALL` / `PERFORM`; packages applied routine by routine.

"Applied" means PostgreSQL accepted the CREATE. PL/pgSQL checks a body's
structure then, but some errors only surface when it runs — these objects
still need their behaviour tested. Still open: package collection and
record TYPEs, compound triggers, overloads.

## Fixed while measuring

`_detect_object_type` searched the raw source with the `CREATE` prefix
optional, so prose containing "a package that uses…" was reported, converted
and counted as `PACKAGE THAT`. Phantom objects compile cleanly — they are
comments — so they inflated the pass rate in the flattering direction.
Comments are now stripped and a definition is anchored on `CREATE`.

The same reasoning applies to `compile_check.py`, which no longer counts a
comment-only chunk as a compiled object. That is what moved the honest figure
from 3/12 to 0/9.
