# CHAR padding and REGEXP_REPLACE: Oracle vs PostgreSQL

Script: [char_padding_oracle.sql](char_padding_oracle.sql), run on **Oracle Database 19c, schema BANKCORE**
(it creates and drops its own table, so any schema works). Same table and data on PostgreSQL 17
(`branch_code char(5)`, `branch_name varchar(10)`, one row `'A1', 'A1'`).

| Check | Oracle 19c | PostgreSQL, run as-is | PostgreSQL, after conversion |
|---|---|---|---|
| `LENGTH(branch_code)` | `5` | `2` | `5` |
| `LENGTH(branch_name)` | `2` | `2` | `2` |
| `'[' \|\| branch_code \|\| ']'` | `[A1   ]` | `[A1]` | `[A1   ]` |
| `SUBSTR(branch_code, 3)` | `[   ]` | `[]` | `[   ]` |
| `INSTR(branch_code, ' ')` | `3` | `0` | `3` |
| `REPLACE(branch_code, ' ', '_')` | `A1___` | `A1` | `A1___` |
| `RPAD(branch_code, 7, '*')` | `A1   **` | `A1*****` | `A1   **` |
| `branch_code = 'A1'` | `TRUE` | `TRUE` | `TRUE` |
| `branch_code = branch_name` | `FALSE` | `TRUE` | `FALSE` |
| `branch_code = TRIM(branch_code)` | `FALSE` | `TRUE` | `FALSE` |
| `branch_code > branch_name` | `TRUE` | `FALSE` | `TRUE` |
| `REGEXP_REPLACE('aaa', 'a', 'b')` | `bbb` | `baa` | `bbb` |
| `REGEXP_REPLACE('aaa', 'a', 'b', 2)` | `abb` | `aba` | `abb` |

Why: a `CHAR(5)` value is stored as `'A1   '` by both databases. Oracle's string functions see the
three trailing blanks; PostgreSQL removes them whenever a `character(n)` value is turned into text.
Oracle's `REGEXP_REPLACE` replaces every match by default; PostgreSQL replaces the first unless given `'g'`.

Comparisons: Oracle compares a `CHAR` with a `VARCHAR2` value (column, variable or function result such
as `TRIM`) exactly, padding included, so `'A1   '` is not equal to `'A1'`. A `CHAR` compared with a literal
or another `CHAR` ignores the padding, in both databases.

Still different after conversion: `UPPER(branch_code)` / `LOWER(branch_code)` return the value without its
padding (kept so an index on `UPPER(branch_code)` is still used).
