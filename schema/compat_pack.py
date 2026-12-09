"""Oracle compatibility pack — functions and operators in their own schema
(``oracle_compat``), on the search path of every converted routine only, so
converted code keeps Oracle's behaviour where PostgreSQL is stricter while
every other session and application sees plain PostgreSQL.

Found by calling every converted SCOTT routine once (scripts/code_bench.py
--smoke): code that compiles still failed at run time on Oracle's implicit
conversions —

* ``numeric_col = varchar_var`` (Oracle converts the string to a number),
* ``date_col + 1`` / ``date_col - 7`` (Oracle DATE arithmetic is in days),
* ``SUBSTR(date_col, 1, 10)``, ``LENGTH(number)``, ``TO_CHAR(number)``,
* ``TRUNC(date[, 'MM'])``, and ``oracle_instr()``, which the converter emits
  for INSTR with a start position / occurrence but nothing created.

Everything here is a plain SQL function (inlined by the planner, so an
indexed column compared with a converted string still uses its index) or an
operator over such a function. The string side of every comparison operator is ``text``, never ``varchar``:
with ``varchar`` PostgreSQL preferred the pack's operator for an ordinary
``varchar_col = 'OPEN'`` (exact match on the left type) and failed casting
'OPEN' to a number. With ``text``, an untyped literal resolves to the
built-in string comparison, while ``varchar_col = 5`` finds the Oracle-style
one. Even so, an untyped ``ts + '1 day'`` becomes ambiguous next to the
day-arithmetic operator — which is why the pack lives in its own schema and
is reached only through each converted routine's ``SET search_path``
(``with_search_path``). That clause also makes the routine resolve its own
tables whatever the caller's search_path is.

Install with ``install(cursor)``; re-running it is harmless.
"""
from __future__ import annotations

import re
from typing import List

_FUNCTIONS = r"""
CREATE OR REPLACE FUNCTION {s}.oracle_instr(str text, sub text, pos integer DEFAULT 1, occ integer DEFAULT 1)
RETURNS integer LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE i integer; found integer := 0; n integer := length(str); m integer := length(sub);
BEGIN
  IF str IS NULL OR sub IS NULL OR pos IS NULL OR occ IS NULL OR occ < 1 OR pos = 0 THEN RETURN NULL; END IF;
  IF pos > 0 THEN
    i := pos;
    WHILE i <= n - m + 1 LOOP
      IF substr(str, i, m) = sub THEN found := found + 1; IF found = occ THEN RETURN i; END IF; END IF;
      i := i + 1;
    END LOOP;
  ELSE
    i := n + pos + 1 - m + 1;            -- search backwards from |pos| chars before the end
    IF i > n - m + 1 THEN i := n - m + 1; END IF;
    WHILE i >= 1 LOOP
      IF substr(str, i, m) = sub THEN found := found + 1; IF found = occ THEN RETURN i; END IF; END IF;
      i := i - 1;
    END LOOP;
  END IF;
  RETURN 0;
END $f$;

CREATE OR REPLACE FUNCTION {s}.oracle_months_between(d1 timestamp, d2 timestamp)
RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE
    WHEN d1 IS NULL OR d2 IS NULL THEN NULL
    WHEN extract(day FROM d1) = extract(day FROM d2)
      OR (d1::date = (date_trunc('month', d1) + interval '1 month - 1 day')::date
          AND d2::date = (date_trunc('month', d2) + interval '1 month - 1 day')::date)
    THEN ((extract(year FROM d1) - extract(year FROM d2)) * 12 + extract(month FROM d1) - extract(month FROM d2))::numeric
    ELSE ((extract(year FROM d1) - extract(year FROM d2)) * 12 + extract(month FROM d1) - extract(month FROM d2))::numeric
         + (extract(day FROM d1) - extract(day FROM d2)
            + (extract(epoch FROM d1::time) - extract(epoch FROM d2::time)) / 86400.0) / 31.0
  END $f$;

CREATE OR REPLACE FUNCTION {s}.oracle_months_between(d1 timestamptz, d2 timestamp)
RETURNS numeric LANGUAGE sql STABLE AS $f$ SELECT {s}.oracle_months_between(d1::timestamp, d2) $f$;
CREATE OR REPLACE FUNCTION {s}.oracle_months_between(d1 timestamp, d2 timestamptz)
RETURNS numeric LANGUAGE sql STABLE AS $f$ SELECT {s}.oracle_months_between(d1, d2::timestamp) $f$;
CREATE OR REPLACE FUNCTION {s}.oracle_months_between(d1 timestamptz, d2 timestamptz)
RETURNS numeric LANGUAGE sql STABLE AS $f$ SELECT {s}.oracle_months_between(d1::timestamp, d2::timestamp) $f$;

-- Oracle's own names, for code that reaches PostgreSQL unconverted: the text
-- of a dynamic PL/SQL block built at run time (ora_exec_block below).
CREATE OR REPLACE FUNCTION {s}.add_months(d timestamp, n numeric) RETURNS timestamp
LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN d::date = (date_trunc('month', d) + interval '1 month - 1 day')::date
              THEN date_trunc('month', d + n * interval '1 month') + interval '1 month - 1 day' + d::time
              ELSE d + n * interval '1 month' END $f$;
CREATE OR REPLACE FUNCTION {s}.last_day(d timestamp) RETURNS timestamp
LANGUAGE sql IMMUTABLE AS $f$ SELECT date_trunc('month', d) + interval '1 month - 1 day' + d::time $f$;
CREATE OR REPLACE FUNCTION {s}.months_between(d1 timestamp, d2 timestamp) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $f$ SELECT {s}.oracle_months_between(d1, d2) $f$;

-- CURSOR(subquery) expressions: a refcursor opened for the query text.
CREATE OR REPLACE FUNCTION {s}.ora_open_cursor(q text) RETURNS refcursor LANGUAGE plpgsql AS $f$
DECLARE c refcursor;
BEGIN
  OPEN c FOR EXECUTE q;
  RETURN c;
END $f$;

-- Nested-table MULTISET operators. ALL keeps multiplicities (Oracle's
-- default); DISTINCT removes duplicates. Element order is not defined in
-- Oracle either; the left operand's order is kept.
CREATE OR REPLACE FUNCTION {s}.ora_multiset_union(a anycompatiblearray, b anycompatiblearray, dist boolean)
RETURNS anycompatiblearray LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN a IS NULL OR b IS NULL THEN NULL
              WHEN dist THEN (SELECT coalesce(array_agg(x ORDER BY min_n), a[0:0]) FROM
                               (SELECT x, min(n) AS min_n FROM unnest(a || b) WITH ORDINALITY u(x, n) GROUP BY x) d)
              ELSE a || b END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_multiset_intersect(a anycompatiblearray, b anycompatiblearray, dist boolean)
RETURNS anycompatiblearray LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN a IS NULL OR b IS NULL THEN NULL ELSE (
    SELECT coalesce(array_agg(x ORDER BY n), a[0:0]) FROM (
      SELECT x, n, row_number() OVER (PARTITION BY x ORDER BY n) AS k FROM unnest(a) WITH ORDINALITY u(x, n)) s
     WHERE s.k <= CASE WHEN dist THEN 1 ELSE (SELECT count(*) FROM unnest(b) y WHERE y IS NOT DISTINCT FROM s.x) END
       AND EXISTS (SELECT 1 FROM unnest(b) y WHERE y IS NOT DISTINCT FROM s.x)) END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_multiset_except(a anycompatiblearray, b anycompatiblearray, dist boolean)
RETURNS anycompatiblearray LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN a IS NULL OR b IS NULL THEN NULL ELSE (
    SELECT coalesce(array_agg(x ORDER BY n), a[0:0]) FROM (
      SELECT x, n, row_number() OVER (PARTITION BY x ORDER BY n) AS k FROM unnest(a) WITH ORDINALITY u(x, n)) s
     WHERE CASE WHEN dist THEN s.k = 1 AND NOT EXISTS (SELECT 1 FROM unnest(b) y WHERE y IS NOT DISTINCT FROM s.x)
                ELSE s.k > (SELECT count(*) FROM unnest(b) y WHERE y IS NOT DISTINCT FROM s.x) END) END $f$;
-- SET(c): the distinct elements
CREATE OR REPLACE FUNCTION {s}.ora_set(a anyarray) RETURNS anyarray LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN a IS NULL THEN NULL ELSE (SELECT coalesce(array_agg(x ORDER BY min_n), a[0:0]) FROM
    (SELECT x, min(n) AS min_n FROM unnest(a) WITH ORDINALITY u(x, n) GROUP BY x) d) END $f$;
-- a SUBMULTISET OF b: every element of a, with its multiplicity, is in b
CREATE OR REPLACE FUNCTION {s}.ora_submultiset(a anycompatiblearray, b anycompatiblearray) RETURNS boolean
LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN a IS NULL OR b IS NULL THEN NULL
              ELSE coalesce(cardinality({s}.ora_multiset_except(a, b, false)), 0) = 0 END $f$;

-- JSON_MERGEPATCH: RFC 7396 — objects merge recursively, a null member
-- deletes, anything else replaces.
CREATE OR REPLACE FUNCTION {s}.ora_json_mergepatch(target jsonb, patch jsonb) RETURNS jsonb
LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE k text; v jsonb;
BEGIN
  IF patch IS NULL OR jsonb_typeof(patch) <> 'object' THEN RETURN patch; END IF;
  IF target IS NULL OR jsonb_typeof(target) <> 'object' THEN target := '{{}}'::jsonb; END IF;
  FOR k, v IN SELECT * FROM jsonb_each(patch) LOOP
    IF jsonb_typeof(v) = 'null' THEN
      target := target - k;
    ELSE
      target := jsonb_set(target, ARRAY[k], {s}.ora_json_mergepatch(target -> k, v), true);
    END IF;
  END LOOP;
  RETURN target;
END $f$;

-- date - date in Oracle: a number of days (fractional).
CREATE OR REPLACE FUNCTION {s}.ora_days_between(a timestamp, b timestamp) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $f$ SELECT (extract(epoch FROM (a - b)) / 86400)::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.ora_days_between(a timestamptz, b timestamptz) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $f$ SELECT (extract(epoch FROM (a - b)) / 86400)::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.ora_days_between(a timestamptz, b timestamp) RETURNS numeric
LANGUAGE sql STABLE AS $f$ SELECT (extract(epoch FROM (a::timestamp - b)) / 86400)::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.ora_days_between(a timestamp, b timestamptz) RETURNS numeric
LANGUAGE sql STABLE AS $f$ SELECT (extract(epoch FROM (a - b::timestamp)) / 86400)::numeric $f$;

-- A number as Oracle writes it with no format (TO_CHAR(n), n || '', SUBSTR(n, ..)):
-- no trailing zeros and no leading zero before the point (1.50 -> 1.5, 0.5 -> .5,
-- -0.5 -> -.5). Measured on Oracle 19c.
-- A value rounded to Oracle NUMBER's precision: 20 base-100 digits from the
-- first non-zero pair (38-40 decimal digits). PostgreSQL multiplies exactly,
-- so ora_div(100, 7) * 7 is 100.00000000000000000000000000000000000003 where
-- Oracle rounds the product to 100.
CREATE OR REPLACE FUNCTION {s}.ora_round40(x numeric) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $f$
DECLARE t text; e int;
BEGIN
  IF x IS NULL OR x = 0 THEN RETURN x; END IF;
  t := abs(x)::text;
  IF t LIKE '0.%' THEN
    e := -((length(t) - 2 - length(ltrim(substr(t, 3), '0'))) / 2) - 1;
  ELSE
    e := (coalesce(nullif(position('.' in t), 0) - 1, length(t)) - 1) / 2;
  END IF;
  RETURN trim_scale(round(x, 2 * (19 - e)));
END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_num_text_long(x numeric) RETURNS text
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $f$
DECLARE r numeric := {s}.ora_round40(x);
BEGIN
  IF r > -1 AND r < 1 AND r <> 0 THEN
    RETURN CASE WHEN r < 0 THEN '-' || substr(r::text, 3) ELSE substr(r::text, 2) END;
  END IF;
  RETURN r::text;
END $f$;
-- (substr, not a regex: 0.19 us a value against 0.40, measured on 1M rows;
-- only a value with more than 30 decimals takes the ora_round40 path; the
-- scale() test costs about 0.15 us a value)
CREATE OR REPLACE FUNCTION {s}.ora_num_text(numeric) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT CASE WHEN scale($1) > 30 THEN {s}.ora_num_text_long($1)
              WHEN $1 > -1 AND $1 < 1 AND $1 <> 0
              THEN CASE WHEN $1 < 0 THEN '-' || substr(trim_scale($1)::text, 3)
                        ELSE substr(trim_scale($1)::text, 2) END
              ELSE trim_scale($1)::text END $f$;

-- a / b as Oracle computes it (catalog SEM-20). An Oracle NUMBER holds 20
-- base-100 digits from the first non-zero pair (38-40 decimal digits) and
-- every quotient is rounded to that: 1/3 = .3333333333333333333333333333333333333333,
-- 100/7 = 14.28571428571428571428571428571428571429. PostgreSQL's numeric
-- division keeps about 16-20 digits. Matches Oracle 19c on 28 measured
-- quotients (tiny, huge, negative, exact powers of 100). Costs about 2-3 us a
-- call against 0.25 us native; migrations can choose native division.
CREATE OR REPLACE FUNCTION {s}.ora_div(a numeric, b numeric) RETURNS numeric
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $f$
DECLARE q numeric; l float8; e int; t text; d int;
BEGIN
  q := round(a, 62) / b;                  -- NULL in, NULL out; b = 0 raises division_by_zero (ORA-01476)
  IF q IS NULL THEN RETURN NULL; END IF;
  IF q = 0 THEN RETURN 0; END IF;
  l := log(abs(q)::float8) / 2;           -- index of the leading base-100 digit
  e := floor(l);
  IF l - e < 1e-9 OR l - e > 1 - 1e-9 OR e < -9 THEN   -- near a power of 100, or tiny: from the digits
    t := abs(q)::text;
    IF t LIKE '0.%' THEN
      d := length(t) - 2 - length(ltrim(substr(t, 3), '0'));
      IF d > 20 THEN
        q := round(a, least(1000, d + 62)) / b;
      END IF;
      e := -(d / 2) - 1;
    ELSE
      e := (coalesce(nullif(position('.' in t), 0) - 1, length(t)) - 1) / 2;
    END IF;
  END IF;
  RETURN trim_scale(round(q, 2 * (19 - e)));
END $f$;
-- Integer arguments: exact matches, so they never resolve to the float8
-- version (PostgreSQL would prefer float8 for an int / int call).
CREATE OR REPLACE FUNCTION {s}.ora_div(smallint, smallint) RETURNS numeric LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_div($1::numeric, $2::numeric) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_div(smallint, integer) RETURNS numeric LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_div($1::numeric, $2::numeric) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_div(smallint, bigint) RETURNS numeric LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_div($1::numeric, $2::numeric) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_div(integer, smallint) RETURNS numeric LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_div($1::numeric, $2::numeric) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_div(integer, integer) RETURNS numeric LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_div($1::numeric, $2::numeric) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_div(integer, bigint) RETURNS numeric LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_div($1::numeric, $2::numeric) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_div(bigint, smallint) RETURNS numeric LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_div($1::numeric, $2::numeric) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_div(bigint, integer) RETURNS numeric LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_div($1::numeric, $2::numeric) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_div(bigint, bigint) RETURNS numeric LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_div($1::numeric, $2::numeric) $f$;
-- BINARY_DOUBLE / FLOAT (double precision): IEEE division, as in Oracle.
CREATE OR REPLACE FUNCTION {s}.ora_div(double precision, double precision) RETURNS double precision
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$ SELECT $1 / $2 $f$;
-- INTERVAL / number.
CREATE OR REPLACE FUNCTION {s}.ora_div(interval, double precision) RETURNS interval
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$ SELECT $1 / $2 $f$;

-- UTL_MATCH, as Oracle computes it: on the bytes of the strings (AL32UTF8),
-- not the characters ('Ünïcödé' / 'Unicode' is edit distance 8), -1 / 0 for
-- an empty or NULL argument, Winkler's prefix boost (up to 4, factor 0.1)
-- with no threshold, similarities floored. Matches Oracle 19c on 22
-- measured pairs.
CREATE OR REPLACE FUNCTION {s}.utl_match_edit_distance(a text, b text) RETURNS integer
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $f$
DECLARE x bytea; y bytea; lx int; ly int; prev int[]; cur int[]; i int; j int;
BEGIN
  IF a IS NULL OR b IS NULL OR a = '' OR b = '' THEN RETURN -1; END IF;
  x := convert_to(a, 'UTF8'); y := convert_to(b, 'UTF8'); lx := length(x); ly := length(y);
  prev := array_fill(0, ARRAY[ly + 1], ARRAY[0]);          -- indexed from 0, as cur
  FOR j IN 0 .. ly LOOP prev[j] := j; END LOOP;
  FOR i IN 1 .. lx LOOP
    cur := array_fill(0, ARRAY[ly + 1], ARRAY[0]); cur[0] := i;
    FOR j IN 1 .. ly LOOP
      cur[j] := least(prev[j] + 1, cur[j - 1] + 1,
                      prev[j - 1] + CASE WHEN get_byte(x, i - 1) = get_byte(y, j - 1) THEN 0 ELSE 1 END);
    END LOOP;
    prev := cur;
  END LOOP;
  RETURN prev[ly];
END $f$;
CREATE OR REPLACE FUNCTION {s}.utl_match_edit_distance_similarity(a text, b text) RETURNS integer
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT CASE WHEN a IS NULL OR b IS NULL OR a = '' OR b = '' THEN 0
    ELSE 100 - floor({s}.utl_match_edit_distance(a, b) * 100.0
                     / greatest(octet_length(convert_to(a, 'UTF8')), octet_length(convert_to(b, 'UTF8'))))::int END $f$;
CREATE OR REPLACE FUNCTION {s}.utl_match_jaro_winkler(a text, b text) RETURNS double precision
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $f$
DECLARE x bytea; y bytea; lx int; ly int; win int; mx boolean[]; my boolean[];
        m int := 0; t int := 0; i int; j int; k int := 1; l int := 0; jaro double precision;
BEGIN
  IF a IS NULL OR b IS NULL OR a = '' OR b = '' THEN RETURN 0; END IF;
  x := convert_to(a, 'UTF8'); y := convert_to(b, 'UTF8'); lx := length(x); ly := length(y);
  win := greatest(greatest(lx, ly) / 2 - 1, 0);
  mx := array_fill(false, ARRAY[lx]); my := array_fill(false, ARRAY[ly]);
  FOR i IN 1 .. lx LOOP
    FOR j IN greatest(1, i - win) .. least(ly, i + win) LOOP
      IF NOT my[j] AND get_byte(x, i - 1) = get_byte(y, j - 1) THEN
        mx[i] := true; my[j] := true; m := m + 1; EXIT;
      END IF;
    END LOOP;
  END LOOP;
  IF m = 0 THEN RETURN 0; END IF;
  FOR i IN 1 .. lx LOOP
    IF mx[i] THEN
      WHILE NOT my[k] LOOP k := k + 1; END LOOP;
      IF get_byte(x, i - 1) <> get_byte(y, k - 1) THEN t := t + 1; END IF;
      k := k + 1;
    END IF;
  END LOOP;
  jaro := (m::double precision / lx + m::double precision / ly + (m - t / 2.0) / m) / 3;
  WHILE l < 4 AND l < least(lx, ly) AND get_byte(x, l) = get_byte(y, l) LOOP l := l + 1; END LOOP;
  RETURN jaro + l * 0.1 * (1 - jaro);
END $f$;
CREATE OR REPLACE FUNCTION {s}.utl_match_jaro_winkler_similarity(a text, b text) RETURNS integer
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT floor(round(({s}.utl_match_jaro_winkler(a, b) * 100)::numeric, 9))::int $f$;

-- DBMS_SESSION.SET_CONTEXT / CLEAR_CONTEXT / CLEAR_ALL_CONTEXT. An
-- application context attribute is the session setting <namespace>.<attribute>
-- (SYS_CONTEXT reads it, '' meaning NULL). Custom settings are not listed in
-- pg_settings, so each namespace keeps the names it was given in
-- <namespace>.__attrs, for CLEAR_ALL_CONTEXT.
CREATE OR REPLACE FUNCTION {s}.ora_set_context(ns text, attr text, val text) RETURNS void
LANGUAGE plpgsql VOLATILE AS $f$
DECLARE k text := lower(ns) || '.__attrs'; l text;
BEGIN
  PERFORM set_config(lower(ns) || '.' || lower(attr), coalesce(val, ''), false);
  l := coalesce(current_setting(k, true), '');
  IF NOT lower(attr) = ANY (string_to_array(l, ',')) OR l = '' THEN
    PERFORM set_config(k, CASE WHEN l = '' THEN lower(attr) ELSE l || ',' || lower(attr) END, false);
  END IF;
END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_clear_all_context(ns text) RETURNS void
LANGUAGE plpgsql VOLATILE AS $f$
DECLARE a text;
BEGIN
  FOREACH a IN ARRAY coalesce(string_to_array(nullif(current_setting(lower(ns) || '.__attrs', true), ''), ','),
                              '{{}}'::text[]) LOOP
    PERFORM set_config(lower(ns) || '.' || a, '', false);
  END LOOP;
END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_clear_context(ns text, client_id text DEFAULT NULL, attr text DEFAULT NULL)
RETURNS void LANGUAGE plpgsql VOLATILE AS $f$
BEGIN
  IF attr IS NULL THEN
    PERFORM {s}.ora_clear_all_context(ns);
  ELSE
    PERFORM set_config(lower(ns) || '.' || lower(attr), '', false);
  END IF;
END $f$;

-- UTL_CALL_STACK.CONCATENATE_SUBPROGRAM(UTL_CALL_STACK.SUBPROGRAM(n)): the
-- n-th routine on the stack the way Oracle names it ("PROC", "PKG.PROC"),
-- read from PL/pgSQL's context; past the outermost routine it is the
-- caller's anonymous block, as in Oracle. Flattened package routines
-- (pkg__proc, _pkg__proc) and autonomous bodies (x_atx) get their Oracle name.
CREATE OR REPLACE FUNCTION {s}.ora_call_stack_frames() RETURNS text[]
LANGUAGE plpgsql VOLATILE AS $f$
DECLARE c text; out text[] := '{{}}'; m text[];
BEGIN
  GET DIAGNOSTICS c = PG_CONTEXT;
  FOR m IN SELECT regexp_match(l, 'function (?:[^.(]+\.)?([^.(]+)\(') FROM unnest(string_to_array(c, E'\n')) l
                   WHERE l LIKE 'PL/pgSQL function %' LOOP
    out := out || regexp_replace(regexp_replace(upper(m[1]), '_ATX$', ''), '^_?([A-Z0-9_$#]+?)__', '\1.');
  END LOOP;
  -- out[1] is this function; the SQL wrappers below are not PL/pgSQL frames
  RETURN out[2:];
END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_call_stack_subprogram(n integer) RETURNS text
LANGUAGE sql VOLATILE AS $f$
  SELECT coalesce(({s}.ora_call_stack_frames())[n], '__anonymous_block') $f$;
CREATE OR REPLACE FUNCTION {s}.ora_call_stack_depth() RETURNS integer
LANGUAGE sql VOLATILE AS $f$ SELECT coalesce(cardinality({s}.ora_call_stack_frames()), 0) + 1 $f$;

-- An operand of Oracle's || as Oracle writes it (null_concat.py wraps every
-- non-literal operand): numbers in Oracle's form, any other type exactly as
-- concat() writes it today (CHAR padding kept). The integer overloads are
-- exact matches, so an int argument is not ambiguous with anyelement.
CREATE OR REPLACE FUNCTION {s}.ora_str(numeric) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_num_text($1) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str(smallint) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT $1::text $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str(integer) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT $1::text $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str(bigint) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT $1::text $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str(anyelement) RETURNS text LANGUAGE sql STABLE PARALLEL SAFE
  AS $f$ SELECT concat($1) $f$;
-- The same for generated columns, index keys and CHECKs (IMMUTABLE, as Oracle
-- requires DETERMINISTIC there); other types as ::text, as before.
CREATE OR REPLACE FUNCTION {s}.ora_str_i(numeric) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_num_text($1) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str_i(smallint) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT $1::text $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str_i(integer) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT $1::text $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str_i(bigint) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT $1::text $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str_i(anyelement) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT $1::text $f$;

-- CHAR(n) keeps its blank padding in Oracle's string functions (catalog
-- SEM-21): CHAR(5) 'A1' has LENGTH 5, SUBSTR(c, 3) = '   ', INSTR(c, ' ') = 3,
-- REPLACE(c, ' ', '_') = 'A1___'. PostgreSQL stores the padding too but drops
-- it whenever a character(n) value becomes text, so its functions see 'A1'.
-- ora_char_text gives the stored value with its padding (trailing blanks are
-- one byte each, so octet_length tells how many there are). The overloads
-- below take character(n) exactly, so they are chosen only for CHAR values;
-- text and varchar arguments go to PostgreSQL's own functions as before.
-- Measured on Oracle 19c. UPPER/LOWER are left to PostgreSQL: Oracle returns
-- CHAR for them, and an index on UPPER(c) must keep matching the queries.
CREATE OR REPLACE FUNCTION {s}.ora_char_text(bpchar) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE STRICT
  AS $f$ SELECT rpad($1::text, length($1) + octet_length($1) - octet_length($1::text)) $f$;
-- text/varchar: exact matches, so they are not ambiguous between anyelement and bpchar.
CREATE OR REPLACE FUNCTION {s}.ora_str_i(text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT $1 $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str_i(varchar) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT $1::text $f$;
CREATE OR REPLACE FUNCTION {s}.ora_str_i(bpchar) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.ora_char_text($1) $f$;
-- LENGTH: the converter writes ora_length (PostgreSQL's length(character) is
-- built in and cannot be overloaded). '' is NULL in Oracle, so its length is too.
CREATE OR REPLACE FUNCTION {s}.ora_length(text) RETURNS integer LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT length(nullif($1, '')) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_length(bpchar) RETURNS integer LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT nullif(length($1) + octet_length($1) - octet_length($1::text), 0) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_length(numeric) RETURNS integer LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT length({s}.ora_num_text($1)) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_length(bytea) RETURNS integer LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT nullif(length($1), 0) $f$;
CREATE OR REPLACE FUNCTION {s}.substr(bpchar, integer) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT substr({s}.ora_char_text($1), $2) $f$;
CREATE OR REPLACE FUNCTION {s}.substr(bpchar, integer, integer) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT substr({s}.ora_char_text($1), $2, $3) $f$;
CREATE OR REPLACE FUNCTION {s}.strpos(bpchar, text) RETURNS integer LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT strpos({s}.ora_char_text($1), $2) $f$;
-- REPLACE(s, x) (no replacement) removes x; PostgreSQL has only the 3-argument form.
CREATE OR REPLACE FUNCTION {s}.replace(text, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT replace($1, $2, '') $f$;
CREATE OR REPLACE FUNCTION {s}.replace(bpchar, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT replace({s}.ora_char_text($1), $2, '') $f$;
CREATE OR REPLACE FUNCTION {s}.replace(bpchar, text, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT replace({s}.ora_char_text($1), $2, coalesce($3, '')) $f$;
CREATE OR REPLACE FUNCTION {s}.rpad(bpchar, integer) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT rpad({s}.ora_char_text($1), $2) $f$;
CREATE OR REPLACE FUNCTION {s}.rpad(bpchar, integer, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT rpad({s}.ora_char_text($1), $2, $3) $f$;
CREATE OR REPLACE FUNCTION {s}.lpad(bpchar, integer) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT lpad({s}.ora_char_text($1), $2) $f$;
CREATE OR REPLACE FUNCTION {s}.lpad(bpchar, integer, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT lpad({s}.ora_char_text($1), $2, $3) $f$;
CREATE OR REPLACE FUNCTION {s}.ltrim(bpchar) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT ltrim({s}.ora_char_text($1)) $f$;
CREATE OR REPLACE FUNCTION {s}.ltrim(bpchar, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT ltrim({s}.ora_char_text($1), $2) $f$;
CREATE OR REPLACE FUNCTION {s}.rtrim(bpchar, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT rtrim({s}.ora_char_text($1), $2) $f$;
CREATE OR REPLACE FUNCTION {s}.btrim(bpchar, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT btrim({s}.ora_char_text($1), $2) $f$;
CREATE OR REPLACE FUNCTION {s}.translate(bpchar, text, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT translate({s}.ora_char_text($1), $2, $3) $f$;
CREATE OR REPLACE FUNCTION {s}.initcap(bpchar) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT initcap({s}.ora_char_text($1)) $f$;
CREATE OR REPLACE FUNCTION {s}.regexp_replace(bpchar, text, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT regexp_replace({s}.ora_char_text($1), $2, $3) $f$;
CREATE OR REPLACE FUNCTION {s}.regexp_replace(bpchar, text, text, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT regexp_replace({s}.ora_char_text($1), $2, $3, $4) $f$;
-- (start, N[, flags]) forms: PostgreSQL 16+.
CREATE OR REPLACE FUNCTION {s}.regexp_replace(bpchar, text, text, integer, integer) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT regexp_replace({s}.ora_char_text($1), $2, $3, $4, $5) $f$;
CREATE OR REPLACE FUNCTION {s}.regexp_replace(bpchar, text, text, integer, integer, text) RETURNS text LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT regexp_replace({s}.ora_char_text($1), $2, $3, $4, $5, $6) $f$;
CREATE OR REPLACE FUNCTION {s}.oracle_instr(str bpchar, sub text, pos integer DEFAULT 1, occ integer DEFAULT 1)
RETURNS integer LANGUAGE sql IMMUTABLE PARALLEL SAFE
  AS $f$ SELECT {s}.oracle_instr({s}.ora_char_text(str), sub, pos, occ) $f$;

-- IMMUTABLE TO_CHAR / TO_NUMBER, for generated columns and indexes (Oracle
-- requires DETERMINISTIC functions there; PostgreSQL's are STABLE because a
-- TM month name follows lc_time).
CREATE OR REPLACE FUNCTION {s}.ora_to_char_i(v timestamp, fmt text) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$ SELECT pg_catalog.to_char(v, fmt) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_to_char_i(v numeric, fmt text) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$ SELECT pg_catalog.to_char(v, fmt) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_to_char_i(v timestamp) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$ SELECT v::text $f$;
CREATE OR REPLACE FUNCTION {s}.ora_to_char_i(v numeric) RETURNS text
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$ SELECT {s}.ora_num_text(v) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_to_number_i(v text, fmt text) RETURNS numeric
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$ SELECT pg_catalog.to_number(v, fmt) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_to_number_i(v text) RETURNS numeric
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$ SELECT v::numeric $f$;

-- a - b with Oracle's result type: dates give a number of days.
CREATE OR REPLACE FUNCTION {s}.ora_sub(a timestamp, b timestamp) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $f$ SELECT {s}.ora_days_between(a, b) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_sub(a timestamptz, b timestamptz) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $f$ SELECT {s}.ora_days_between(a, b) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_sub(a numeric, b numeric) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $f$ SELECT a - b $f$;

-- MEDIAN(x): Oracle's aggregate (and analytic) median, as an ordinary
-- aggregate, so it works with GROUP BY and OVER (...) alike.
CREATE OR REPLACE FUNCTION {s}.__ora_median_final(numeric[]) RETURNS numeric
LANGUAGE sql IMMUTABLE AS $f$
  SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY v)::numeric FROM unnest($1) v WHERE v IS NOT NULL $f$;
DO $f$ BEGIN
  CREATE AGGREGATE {s}.median(numeric) (SFUNC = array_append, STYPE = numeric[], FINALFUNC = {s}.__ora_median_final);
EXCEPTION WHEN duplicate_function THEN NULL;
END $f$;

-- AGG(x) KEEP (DENSE_RANK FIRST|LAST ORDER BY k): the aggregate over the rows
-- whose k is the lowest (FIRST) / highest (LAST). ora_sortkey makes k a
-- number (timestamps by their epoch); the state is [key, sum, count, min, max].
CREATE OR REPLACE FUNCTION {s}.ora_sortkey(numeric) RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$ SELECT $1 $f$;
CREATE OR REPLACE FUNCTION {s}.ora_sortkey(timestamp) RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$
  SELECT extract(epoch FROM $1)::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.ora_sortkey(timestamptz) RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$
  SELECT extract(epoch FROM $1)::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.ora_sortkey(date) RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$
  SELECT ($1 - date '1970-01-01')::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_keep_step(st numeric[], v numeric, k numeric, last boolean)
RETURNS numeric[] LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE
    WHEN k IS NULL THEN st
    WHEN st IS NULL OR (last AND k > st[1]) OR (NOT last AND k < st[1])
      THEN ARRAY[k, v, CASE WHEN v IS NULL THEN 0 ELSE 1 END, v, v]
    WHEN k = st[1]
      THEN ARRAY[k, CASE WHEN v IS NULL THEN st[2] ELSE coalesce(st[2], 0) + v END,
                 st[3] + CASE WHEN v IS NULL THEN 0 ELSE 1 END, least(st[4], v), greatest(st[5], v)]
    ELSE st END $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_keep_sum(numeric[]) RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$ SELECT $1[2] $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_keep_count(numeric[]) RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$ SELECT coalesce($1[3], 0) $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_keep_min(numeric[]) RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$ SELECT $1[4] $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_keep_max(numeric[]) RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$ SELECT $1[5] $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_keep_avg(numeric[]) RETURNS numeric LANGUAGE sql IMMUTABLE AS $f$
  SELECT $1[2] / NULLIF($1[3], 0) $f$;
DO $f$ DECLARE a text; BEGIN
  FOREACH a IN ARRAY ARRAY['sum', 'count', 'min', 'max', 'avg'] LOOP
    BEGIN
      EXECUTE format('CREATE AGGREGATE {s}.ora_keep_%s(numeric, numeric, boolean) '
                     '(SFUNC = {s}.__ora_keep_step, STYPE = numeric[], FINALFUNC = {s}.__ora_keep_%s)', a, a);
    EXCEPTION WHEN duplicate_function THEN NULL;
    END;
  END LOOP;
END $f$;

-- EXECUTE IMMEDIATE 'BEGIN ' || x || ' END;' : a PL/SQL block whose text is
-- only known at run time. Each statement that calls a routine becomes CALL
-- (procedure) or PERFORM (function); pkg.routine is the flattened
-- pkg__routine. The block then runs as a DO block in the same transaction.
CREATE OR REPLACE FUNCTION {s}.ora_exec_block(p_block text) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE
  b text := btrim(p_block); stmt text; nm text; tgt text; k "char"; body text := '';
BEGIN
  b := regexp_replace(b, '^BEGIN\s+', '', 'i');
  b := regexp_replace(b, '\s*END\s*;?\s*$', '', 'i');
  FOREACH stmt IN ARRAY regexp_split_to_array(b, ';') LOOP
    stmt := btrim(stmt);
    CONTINUE WHEN stmt = '';
    nm := substring(stmt FROM '^([A-Za-z_][A-Za-z0-9_$#.]*)\s*(?:\(|$)');
    k := NULL;
    IF nm IS NOT NULL AND lower(nm) NOT IN ('null', 'commit', 'rollback', 'raise', 'return') THEN
      tgt := lower(nm);
      IF position('.' IN tgt) > 0 AND to_regnamespace(split_part(tgt, '.', 1)) IS NULL THEN
        tgt := replace(tgt, '.', '__');
      END IF;
      SELECT p.prokind INTO k FROM pg_proc p
       WHERE p.proname = regexp_replace(tgt, '^.*\.', '')
         AND (position('.' IN tgt) = 0 OR p.pronamespace = to_regnamespace(split_part(tgt, '.', 1)))
       LIMIT 1;
      IF k IS NOT NULL THEN
        stmt := CASE WHEN k = 'p' THEN 'CALL ' ELSE 'PERFORM ' END || tgt || substr(stmt, length(nm) + 1);
        IF stmt !~ '\)\s*$' THEN stmt := stmt || '()'; END IF;
      END IF;
    END IF;
    body := body || stmt || E';\n';
  END LOOP;
  EXECUTE 'DO $ora_blk$ BEGIN ' || body || ' END $ora_blk$';
END $f$;

-- Oracle DATE arithmetic: a number is a count of days.
CREATE OR REPLACE FUNCTION {s}.__ora_ts_plus(timestamp, numeric) RETURNS timestamp
  LANGUAGE sql IMMUTABLE AS $f$ SELECT $1 + $2 * interval '1 day' $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_ts_minus(timestamp, numeric) RETURNS timestamp
  LANGUAGE sql IMMUTABLE AS $f$ SELECT $1 - $2 * interval '1 day' $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_num_plus_ts(numeric, timestamp) RETURNS timestamp
  LANGUAGE sql IMMUTABLE AS $f$ SELECT $2 + $1 * interval '1 day' $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_tstz_plus(timestamptz, numeric) RETURNS timestamptz
  LANGUAGE sql STABLE AS $f$ SELECT $1 + $2 * interval '1 day' $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_tstz_minus(timestamptz, numeric) RETURNS timestamptz
  LANGUAGE sql STABLE AS $f$ SELECT $1 - $2 * interval '1 day' $f$;

-- Oracle compares a number with a string by converting the string to a number,
-- and a date with a string by converting the string to a date.
CREATE OR REPLACE FUNCTION {s}.__ora_n_eq_v(numeric, text)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1 =  $2::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_n_ne_v(numeric, text)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1 <> $2::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_n_lt_v(numeric, text)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1 <  $2::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_n_le_v(numeric, text)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1 <= $2::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_n_gt_v(numeric, text)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1 >  $2::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_n_ge_v(numeric, text)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1 >= $2::numeric $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_v_eq_n(text, numeric)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1::numeric =  $2 $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_v_ne_n(text, numeric)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1::numeric <> $2 $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_v_lt_n(text, numeric)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1::numeric <  $2 $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_v_le_n(text, numeric)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1::numeric <= $2 $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_v_gt_n(text, numeric)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1::numeric >  $2 $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_v_ge_n(text, numeric)  RETURNS boolean LANGUAGE sql IMMUTABLE AS $f$ SELECT $1::numeric >= $2 $f$;
-- The source database's NLS_DATE_FORMAT (PostgreSQL pattern): Oracle uses it
-- for every implicit date <-> string conversion.
CREATE OR REPLACE FUNCTION {s}.nls_date_format() RETURNS text LANGUAGE sql IMMUTABLE
  AS $f$ SELECT '{nls}'::text $f$;

-- String -> date the way the source database does it: '' is NULL, an ISO
-- string is accepted, anything else is read with NLS_DATE_FORMAT.
CREATE OR REPLACE FUNCTION {s}.ora_to_date(s text) RETURNS timestamp LANGUAGE plpgsql STABLE AS $f$
BEGIN
  IF s IS NULL OR btrim(s) = '' THEN RETURN NULL; END IF;
  IF s ~ '^\s*\d{{4}}-\d{{1,2}}-\d{{1,2}}' THEN RETURN s::timestamp; END IF;
  BEGIN
    RETURN to_timestamp(s, {s}.nls_date_format())::timestamp;
  EXCEPTION WHEN others THEN
    -- Oracle's string-to-date rules let MON match a numeric month ('19-03-17').
    RETURN to_timestamp(s, replace(upper({s}.nls_date_format()), 'MON', 'MM'))::timestamp;
  END;
END $f$;

CREATE OR REPLACE FUNCTION {s}.__ora_t_eq_v(timestamp, text) RETURNS boolean LANGUAGE sql STABLE AS $f$ SELECT $1 =  {s}.ora_to_date($2) $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_t_lt_v(timestamp, text) RETURNS boolean LANGUAGE sql STABLE AS $f$ SELECT $1 <  {s}.ora_to_date($2) $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_t_le_v(timestamp, text) RETURNS boolean LANGUAGE sql STABLE AS $f$ SELECT $1 <= {s}.ora_to_date($2) $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_t_gt_v(timestamp, text) RETURNS boolean LANGUAGE sql STABLE AS $f$ SELECT $1 >  {s}.ora_to_date($2) $f$;
CREATE OR REPLACE FUNCTION {s}.__ora_t_ge_v(timestamp, text) RETURNS boolean LANGUAGE sql STABLE AS $f$ SELECT $1 >= {s}.ora_to_date($2) $f$;

-- Oracle subtracts / adds numeric strings as numbers.
CREATE OR REPLACE FUNCTION {s}.__ora_txt_minus(text, text) RETURNS numeric LANGUAGE sql IMMUTABLE
  AS $f$ SELECT $1::numeric - $2::numeric $f$;

-- SUM over a string column: Oracle converts each value to a number.
CREATE OR REPLACE FUNCTION {s}.__ora_sum_txt(numeric, text) RETURNS numeric LANGUAGE sql IMMUTABLE
  AS $f$ SELECT CASE WHEN $2 IS NULL OR btrim($2) = '' THEN $1 ELSE coalesce($1, 0) + $2::numeric END $f$;
DO $agg$ BEGIN
  CREATE AGGREGATE {s}.sum(text) (SFUNC = {s}.__ora_sum_txt, STYPE = numeric);
EXCEPTION WHEN duplicate_function OR duplicate_object THEN NULL;
END $agg$;

-- Functions Oracle applies to dates/numbers through implicit conversion.
CREATE OR REPLACE FUNCTION {s}.substr(timestamp, integer) RETURNS text LANGUAGE sql STABLE
  AS $f$ SELECT substr(to_char($1, {s}.nls_date_format()), $2) $f$;
CREATE OR REPLACE FUNCTION {s}.substr(timestamp, integer, integer) RETURNS text LANGUAGE sql STABLE
  AS $f$ SELECT substr(to_char($1, {s}.nls_date_format()), $2, $3) $f$;
CREATE OR REPLACE FUNCTION {s}.substr(numeric, integer) RETURNS text LANGUAGE sql IMMUTABLE
  AS $f$ SELECT substr({s}.ora_num_text($1), $2) $f$;
CREATE OR REPLACE FUNCTION {s}.substr(numeric, integer, integer) RETURNS text LANGUAGE sql IMMUTABLE
  AS $f$ SELECT substr({s}.ora_num_text($1), $2, $3) $f$;
CREATE OR REPLACE FUNCTION {s}.length(numeric) RETURNS integer LANGUAGE sql IMMUTABLE
  AS $f$ SELECT length({s}.ora_num_text($1)) $f$;
CREATE OR REPLACE FUNCTION {s}.length(timestamp) RETURNS integer LANGUAGE sql STABLE
  AS $f$ SELECT length(to_char($1, {s}.nls_date_format())) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_length(timestamp) RETURNS integer LANGUAGE sql STABLE PARALLEL SAFE
  AS $f$ SELECT length(to_char($1, {s}.nls_date_format())) $f$;
CREATE OR REPLACE FUNCTION {s}.to_char(numeric) RETURNS text LANGUAGE sql IMMUTABLE
  AS $f$ SELECT {s}.ora_num_text($1) $f$;
CREATE OR REPLACE FUNCTION {s}.to_char(timestamp) RETURNS text LANGUAGE sql STABLE
  AS $f$ SELECT to_char($1, {s}.nls_date_format()) $f$;
CREATE OR REPLACE FUNCTION {s}.to_char(varchar) RETURNS text LANGUAGE sql IMMUTABLE
  AS $f$ SELECT $1::text $f$;
-- TO_CHAR(string, fmt): Oracle first converts the string to a date (date
-- format) or a number (numeric format).
CREATE OR REPLACE FUNCTION {s}.to_char(varchar, text) RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT CASE WHEN $2 ~* '(Y|MON|DD|HH|MI|SS|RR|DAY)' THEN to_char({s}.ora_to_date($1), $2)
              ELSE to_char($1::numeric, $2) END $f$;
-- TO_DATE(date, fmt): Oracle round-trips through text; the effect intended
-- (and the result whenever the formats agree) is the date at the format's
-- precision.
CREATE OR REPLACE FUNCTION {s}.to_date(timestamp, text) RETURNS timestamp LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN $2 ~* '(HH|MI|SS)' THEN $1 ELSE date_trunc('day', $1) END $f$;
-- The converter writes TO_DATE(x, 'fmt with time') as to_timestamp(x, fmt)
-- so the time survives; when x is already a date this one is used.
CREATE OR REPLACE FUNCTION {s}.to_timestamp(timestamp, text) RETURNS timestamp LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN $2 ~* '(HH|MI|SS)' THEN $1 ELSE date_trunc('day', $1) END $f$;
CREATE OR REPLACE FUNCTION {s}.trunc(timestamp) RETURNS timestamp LANGUAGE sql IMMUTABLE
  AS $f$ SELECT date_trunc('day', $1) $f$;
CREATE OR REPLACE FUNCTION {s}.trunc(timestamptz) RETURNS timestamptz LANGUAGE sql STABLE
  AS $f$ SELECT date_trunc('day', $1) $f$;
CREATE OR REPLACE FUNCTION {s}.trunc(timestamp, text) RETURNS timestamp LANGUAGE sql IMMUTABLE AS $f$
  SELECT date_trunc(CASE upper($2)
           WHEN 'YYYY' THEN 'year' WHEN 'YEAR' THEN 'year' WHEN 'YY' THEN 'year' WHEN 'Y' THEN 'year'
           WHEN 'Q' THEN 'quarter' WHEN 'MM' THEN 'month' WHEN 'MONTH' THEN 'month' WHEN 'MON' THEN 'month'
           WHEN 'IW' THEN 'week' WHEN 'DD' THEN 'day' WHEN 'DDD' THEN 'day' WHEN 'J' THEN 'day'
           WHEN 'HH' THEN 'hour' WHEN 'HH24' THEN 'hour' WHEN 'MI' THEN 'minute' ELSE 'day' END, $1) $f$;
CREATE OR REPLACE FUNCTION {s}.trunc(timestamptz, text) RETURNS timestamptz LANGUAGE sql STABLE
  AS $f$ SELECT {s}.trunc($1::timestamp, $2)::timestamptz $f$;
-- GREATEST / LEAST (catalog FN-16): Oracle returns NULL when any argument is
-- NULL; PostgreSQL's built-ins ignore NULLs. Each argument is evaluated once.
CREATE OR REPLACE FUNCTION {s}.ora_greatest(VARIADIC a anycompatiblearray) RETURNS anycompatible
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT CASE WHEN array_position(a, NULL) IS NULL THEN (SELECT max(x) FROM unnest(a) x) END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_least(VARIADIC a anycompatiblearray) RETURNS anycompatible
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT CASE WHEN array_position(a, NULL) IS NULL THEN (SELECT min(x) FROM unnest(a) x) END $f$;
-- ALTER TABLE t DISABLE / ENABLE CONSTRAINT c (catalog SEM-13). PostgreSQL
-- cannot disable a constraint: disabling saves its definition and drops it;
-- enabling adds it back from the saved definition, so it is validated and
-- fails on a violating row as Oracle's ENABLE [VALIDATE] does. ENABLE
-- NOVALIDATE adds a foreign key / check NOT VALID (existing rows unchecked).
-- Both are no-ops when the constraint is already in that state, as in Oracle.
DO $f$ BEGIN
  CREATE TABLE IF NOT EXISTS {s}.disabled_constraints (
    relid oid NOT NULL, conname name NOT NULL, condef text NOT NULL,
    disabled_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (relid, conname));
END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_disable_constraint(tbl text, con text) RETURNS void
LANGUAGE plpgsql AS $f$
DECLARE rel regclass := lower(tbl)::regclass; c record;
BEGIN
  SELECT oid, conname, pg_get_constraintdef(oid) AS def INTO c
    FROM pg_constraint WHERE conrelid = rel AND lower(conname) = lower(con);
  IF NOT FOUND THEN
    IF EXISTS (SELECT 1 FROM {s}.disabled_constraints d WHERE d.relid = rel AND lower(d.conname) = lower(con)) THEN
      RETURN;                                            -- already disabled
    END IF;
    RAISE EXCEPTION 'cannot disable constraint (%) - no such constraint', con USING ERRCODE = '42704';
  END IF;
  INSERT INTO {s}.disabled_constraints (relid, conname, condef) VALUES (rel, c.conname, c.def)
    ON CONFLICT (relid, conname) DO UPDATE SET condef = EXCLUDED.condef, disabled_at = now();
  EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', rel, c.conname);
END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_enable_constraint(tbl text, con text, validate boolean DEFAULT true)
RETURNS void LANGUAGE plpgsql AS $f$
DECLARE rel regclass := lower(tbl)::regclass; d record; def text;
BEGIN
  IF EXISTS (SELECT 1 FROM pg_constraint WHERE conrelid = rel AND lower(conname) = lower(con)) THEN
    RETURN;                                              -- already enabled
  END IF;
  SELECT * INTO d FROM {s}.disabled_constraints x WHERE x.relid = rel AND lower(x.conname) = lower(con);
  IF NOT FOUND THEN
    RAISE EXCEPTION 'cannot enable constraint (%) - no such constraint', con USING ERRCODE = '42704';
  END IF;
  def := d.condef;
  IF NOT validate AND def ~* '^(FOREIGN KEY|CHECK)' AND def !~* 'NOT VALID' THEN
    def := def || ' NOT VALID';
  END IF;
  EXECUTE format('ALTER TABLE %s ADD CONSTRAINT %I %s', rel, d.conname, def);
  DELETE FROM {s}.disabled_constraints x WHERE x.relid = d.relid AND x.conname = d.conname;
END $f$;
-- DBMS_SQL (catalog DBMS-06): a statement's named placeholders (:id, :1)
-- become $1, $2 ... in the order of ``names``, outside string literals,
-- quoted identifiers and comments; '::' casts are left alone.
CREATE OR REPLACE FUNCTION {s}.ora_sql_binds(stmt text, names text[]) RETURNS text
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $f$
DECLARE out text := ''; i int := 1; n int := length(stmt); ch text; j int; w text; k int;
BEGIN
  WHILE i <= n LOOP
    ch := substr(stmt, i, 1);
    IF ch = '''' OR ch = '"' THEN
      j := i + 1;
      LOOP
        EXIT WHEN j > n;
        IF substr(stmt, j, 1) = ch THEN
          EXIT WHEN substr(stmt, j + 1, 1) <> ch;
          j := j + 1;
        END IF;
        j := j + 1;
      END LOOP;
      out := out || substr(stmt, i, j - i + 1); i := j + 1;
    ELSIF substr(stmt, i, 2) = '--' THEN
      j := strpos(substr(stmt, i), chr(10)); j := CASE WHEN j = 0 THEN n + 1 ELSE i + j - 1 END;
      out := out || substr(stmt, i, j - i); i := j;
    ELSIF substr(stmt, i, 2) = '/*' THEN
      j := strpos(substr(stmt, i + 2), '*/'); j := CASE WHEN j = 0 THEN n + 1 ELSE i + j + 3 END;
      out := out || substr(stmt, i, j - i); i := j;
    ELSIF ch = ':' AND substr(stmt, i + 1, 1) = ':' THEN
      out := out || '::'; i := i + 2;
    ELSIF ch = ':' AND substr(stmt, i + 1, 1) ~ '[A-Za-z0-9_]' THEN
      w := substring(substr(stmt, i + 1) FROM '^[A-Za-z0-9_$#]+');
      k := array_position(names, lower(w));
      out := out || CASE WHEN k IS NULL THEN ':' || w ELSE '$' || k END;
      i := i + 1 + length(w);
    ELSE
      out := out || ch; i := i + 1;
    END IF;
  END LOOP;
  RETURN out;
END $f$;
-- EXECUTE IMMEDIATE / OPEN ... FOR with USING: Oracle binds dynamic SQL by
-- position — the n-th placeholder in the final text takes the n-th USING
-- argument, whatever its name. The text is only known at run time (often
-- assembled from CASE branches), so the renumbering happens here: :x → $1,
-- $2 ... by occurrence, outside literals, quoted names and comments; a
-- RETURNING ... INTO :x tail loses its INTO (EXECUTE ... INTO receives it).
CREATE OR REPLACE FUNCTION {s}.ora_sql_pos(stmt text) RETURNS text
LANGUAGE plpgsql IMMUTABLE PARALLEL SAFE AS $f$
DECLARE out text := ''; i int := 1; n int; ch text; j int; w text; k int := 0;
BEGIN
  stmt := regexp_replace(stmt, '(\mRETURNING\M.*?)\s+INTO\s+:[A-Za-z0-9_$#]+(\s*,\s*:[A-Za-z0-9_$#]+)*', '\1', 'i');
  n := length(stmt);
  WHILE i <= n LOOP
    ch := substr(stmt, i, 1);
    IF ch = '''' OR ch = '"' THEN
      j := i + 1;
      LOOP
        EXIT WHEN j > n;
        IF substr(stmt, j, 1) = ch THEN
          EXIT WHEN substr(stmt, j + 1, 1) <> ch;
          j := j + 1;
        END IF;
        j := j + 1;
      END LOOP;
      out := out || substr(stmt, i, j - i + 1); i := j + 1;
    ELSIF substr(stmt, i, 2) = '--' THEN
      j := strpos(substr(stmt, i), chr(10)); j := CASE WHEN j = 0 THEN n + 1 ELSE i + j - 1 END;
      out := out || substr(stmt, i, j - i); i := j;
    ELSIF substr(stmt, i, 2) = '/*' THEN
      j := strpos(substr(stmt, i + 2), '*/'); j := CASE WHEN j = 0 THEN n + 1 ELSE i + j + 3 END;
      out := out || substr(stmt, i, j - i); i := j;
    ELSIF ch = ':' AND substr(stmt, i + 1, 1) = ':' THEN
      out := out || '::'; i := i + 2;
    ELSIF ch = ':' AND substr(stmt, i + 1, 1) ~ '[A-Za-z0-9_]' THEN
      w := substring(substr(stmt, i + 1) FROM '^[A-Za-z0-9_$#]+');
      k := k + 1;
      out := out || '$' || k;
      i := i + 1 + length(w);
    ELSE
      out := out || ch; i := i + 1;
    END IF;
  END LOOP;
  RETURN out;
END $f$;
-- LOG ERRORS (catalog SQL-15): the ORA- number Oracle writes to
-- ORA_ERR_NUMBER$ for the PostgreSQL error of a failing row.
CREATE OR REPLACE FUNCTION {s}.ora_err_number(state text, msg text DEFAULT NULL) RETURNS integer
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT CASE WHEN state = '23503' AND msg LIKE 'update or delete on table%' THEN 2292  -- child record found
  ELSE CASE state
    WHEN '23505' THEN 1        -- unique constraint violated
    WHEN '23502' THEN 1400     -- cannot insert NULL
    WHEN '23503' THEN 2291     -- integrity constraint violated - parent key not found
    WHEN '23514' THEN 2290     -- check constraint violated
    WHEN '22P02' THEN 1722     -- invalid number
    WHEN '22001' THEN 12899    -- value too large for column
    WHEN '22003' THEN 1438     -- value larger than specified precision
    WHEN '22007' THEN 1858     -- a non-numeric character was found where a numeric was expected (date)
    WHEN '22008' THEN 1847     -- day of month must be between 1 and last day of month
    WHEN '22012' THEN 1476     -- divisor is equal to zero
    ELSE 20000 END END $f$;
-- SQLCODE: Oracle's error number for a PostgreSQL SQLSTATE. RAISE_APPLICATION_
-- ERROR(-20xxx) is raised as U0xxx, user exceptions as UE..., the pack's
-- AQ / FORALL errors as UAnnn / UB381 (see the transpiler's ORA_CONDITIONS).
CREATE OR REPLACE FUNCTION {s}.ora_sqlcode(state text) RETURNS integer
LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN state IS NULL OR state = '00000' THEN 0
              WHEN state = 'P0002' THEN 100
              WHEN state ~ '^U[0-9]{{4}}$' THEN -(20000 + substr(state, 2)::int)
              WHEN state ~ '^UE' THEN 1
              WHEN state = 'UB381' THEN -24381
              WHEN state ~ '^UA[0-9]{{3}}$' THEN
                   -(CASE WHEN substr(state, 3, 1) = '2' THEN 25000 ELSE 24000 END + substr(state, 3)::int)
              ELSE -{s}.ora_err_number(state) END $f$;
-- The current error, for SQLCODE / SQLERRM read outside a handler (a logging
-- routine called from one): a converted WHEN OTHERS handler records it.
CREATE OR REPLACE FUNCTION {s}.ora_set_error(state text, msg text) RETURNS void
LANGUAGE sql AS $f$
  SELECT set_config('ora.sqlstate', coalesce(state, ''), false), set_config('ora.sqlerrm', coalesce(msg, ''), false) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_sqlcode() RETURNS integer LANGUAGE sql STABLE AS $f$
  SELECT {s}.ora_sqlcode(NULLIF(current_setting('ora.sqlstate', true), '')) $f$;
CREATE OR REPLACE FUNCTION {s}.ora_sqlerrm() RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT coalesce(NULLIF(current_setting('ora.sqlerrm', true), ''), 'ORA-0000: normal, successful completion') $f$;
-- RAISE_APPLICATION_ERROR with a code held in a variable: -20101 → 'U0101',
-- the SQLSTATE a literal code gets (ora_sqlcode maps it back).
CREATE OR REPLACE FUNCTION {s}.ora_app_errcode(code numeric) RETURNS text
LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE WHEN code BETWEEN -20999 AND -20000
              THEN 'U' || lpad((-code - 20000)::int::text, 4, '0') ELSE 'P0001' END $f$;
-- DBMS_UTILITY.FORMAT_ERROR_STACK outside a handler: the message and a newline,
-- NULL when there is no current error (as Oracle).
CREATE OR REPLACE FUNCTION {s}.ora_error_stack() RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT NULLIF(current_setting('ora.sqlerrm', true), '') || chr(10) $f$;

-- DDL runs when DBMS_SQL.PARSE is called, not at EXECUTE.
CREATE OR REPLACE FUNCTION {s}.ora_sql_is_ddl(stmt text) RETURNS boolean
LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$
  SELECT stmt ~* '^\s*(CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|COMMENT|RENAME)\M' $f$;
-- Global temporary tables (catalog DDL-04). PostgreSQL's temporary tables
-- exist per session and must be created by it; Oracle's GTT is one shared
-- definition whose rows each session sees alone. The migrated table is kept
-- as an empty UNLOGGED template (registered here, guarded so no row is ever
-- written to it), and a converted routine that uses the table first calls
-- ora_gtt_ensure, which creates this session's temporary copy (LIKE the
-- template: columns, defaults, checks, indexes) if it has none yet.
-- PostgreSQL searches the session's temporary schema first for tables, so the
-- routine's unqualified name then means the session's copy.
DO $f$ BEGIN
  CREATE TABLE IF NOT EXISTS {s}.gtt_templates (
    relid oid PRIMARY KEY, on_commit_delete boolean NOT NULL);
END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_gtt_guard() RETURNS trigger LANGUAGE plpgsql AS $f$
BEGIN
  RAISE EXCEPTION 'global temporary table %.% used before this session created its copy', TG_TABLE_SCHEMA, TG_TABLE_NAME
    USING ERRCODE = '55000',
          HINT = format('run SELECT {s}.ora_gtt_ensure(%L) first in this session', TG_TABLE_NAME);
END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_gtt_register(tbl regclass, delete_rows boolean) RETURNS void
LANGUAGE plpgsql AS $f$
BEGIN
  INSERT INTO {s}.gtt_templates VALUES (tbl, delete_rows)
    ON CONFLICT (relid) DO UPDATE SET on_commit_delete = EXCLUDED.on_commit_delete;
  EXECUTE format('DROP TRIGGER IF EXISTS ora_gtt_template ON %s', tbl);
  EXECUTE format('CREATE TRIGGER ora_gtt_template BEFORE INSERT OR UPDATE OR DELETE ON %s '
                 'FOR EACH ROW EXECUTE FUNCTION {s}.ora_gtt_guard()', tbl);
END $f$;
CREATE OR REPLACE FUNCTION {s}.ora_gtt_ensure(VARIADIC names text[]) RETURNS void
LANGUAGE plpgsql AS $f$
DECLARE nm text; sch text; rel text; tmpl oid; del boolean;
BEGIN
  FOREACH nm IN ARRAY names LOOP
    IF position('.' IN nm) > 0 THEN
      sch := lower(split_part(nm, '.', 1)); rel := lower(split_part(nm, '.', 2));
    ELSE
      sch := current_schema(); rel := lower(nm);
    END IF;
    CONTINUE WHEN EXISTS (SELECT 1 FROM pg_class
                           WHERE relnamespace = pg_my_temp_schema() AND relname = rel);
    SELECT g.relid, g.on_commit_delete INTO tmpl, del
      FROM {s}.gtt_templates g JOIN pg_class c ON c.oid = g.relid
      JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE c.relname = rel AND n.nspname = sch;
    CONTINUE WHEN NOT FOUND;
    EXECUTE format('CREATE TEMP TABLE %I (LIKE %s INCLUDING ALL) ON COMMIT %s', rel, tmpl::regclass,
                   CASE WHEN del THEN 'DELETE ROWS' ELSE 'PRESERVE ROWS' END);
  END LOOP;
END $f$;
"""

_OPERATORS = [
    # (operator, left, right, function, commutator-or-None)
    ("+", "timestamp", "numeric", "__ora_ts_plus", None),
    ("-", "timestamp", "numeric", "__ora_ts_minus", None),
    ("+", "numeric", "timestamp", "__ora_num_plus_ts", None),
    ("+", "timestamptz", "numeric", "__ora_tstz_plus", None),
    ("-", "timestamptz", "numeric", "__ora_tstz_minus", None),
    ("=", "numeric", "text", "__ora_n_eq_v", None), ("<>", "numeric", "text", "__ora_n_ne_v", None),
    ("<", "numeric", "text", "__ora_n_lt_v", None), ("<=", "numeric", "text", "__ora_n_le_v", None),
    (">", "numeric", "text", "__ora_n_gt_v", None), (">=", "numeric", "text", "__ora_n_ge_v", None),
    ("=", "text", "numeric", "__ora_v_eq_n", None), ("<>", "text", "numeric", "__ora_v_ne_n", None),
    ("<", "text", "numeric", "__ora_v_lt_n", None), ("<=", "text", "numeric", "__ora_v_le_n", None),
    (">", "text", "numeric", "__ora_v_gt_n", None), (">=", "text", "numeric", "__ora_v_ge_n", None),
    ("=", "timestamp", "text", "__ora_t_eq_v", None), ("<", "timestamp", "text", "__ora_t_lt_v", None),
    ("<=", "timestamp", "text", "__ora_t_le_v", None), (">", "timestamp", "text", "__ora_t_gt_v", None),
    (">=", "timestamp", "text", "__ora_t_ge_v", None),
    ("-", "text", "text", "__ora_txt_minus", None),
]


#: Oracle date-format elements whose PostgreSQL spelling differs.
_FMT_MAP = [("RRRR", "YYYY"), ("RR", "YY"), ("SSXFF", "SS.US"), ("XFF", ".US"), ("FF6", "US"),
            ("FF3", "MS"), ("FF", "US"), ("SSSSS", "SSSS")]


def pg_date_format(oracle_format: str) -> str:
    """An Oracle NLS date format as a PostgreSQL to_char/to_timestamp pattern."""
    out = oracle_format or "DD-MON-RR"
    for ora, pg in _FMT_MAP:
        out = re.sub(ora, pg, out, flags=re.IGNORECASE)
    return out


def statements(schema: str, nls_date_format: str = "DD-MON-RR") -> List[str]:
    """Every statement of the pack for ``schema``, in install order.
    ``nls_date_format`` is the source database's NLS_DATE_FORMAT (Oracle
    syntax); Oracle's implicit date <-> string conversions follow it."""
    s = f'"{schema}"'
    nls = pg_date_format(nls_date_format).replace("'", "''")
    flat: List[str] = []
    buf: List[str] = []
    for line in _FUNCTIONS.format(s=s, nls=nls).splitlines():
        if not buf and (not line.strip() or line.strip().startswith("--")):
            continue                              # comment / blank between statements
        buf.append(line)
        if re.search(r"\$\w*\$;\s*$", line):      # every statement ends "$f$;" or "$agg$;"
            flat.append("\n".join(buf).rstrip()[:-1])
            buf = []
    for op, left, right, fn, _ in _OPERATORS:
        flat.append(
            "DO $op$ BEGIN\n"
            f"  CREATE OPERATOR {s}.{op} (LEFTARG = {left}, RIGHTARG = {right}, FUNCTION = {s}.{fn});\n"
            "EXCEPTION WHEN duplicate_function OR duplicate_object THEN NULL;\nEND $op$")
    flat += _char_compare_statements(s)
    from schema.dictionary_views import statements as dictionary_statements
    flat += dictionary_statements(schema)          # USER_* / ALL_* / DBA_* (catalog DICT-01)
    return flat


#: Oracle compares CHAR with a VARCHAR2 value (column, variable, function
#: result) without blank-padding: CHAR(5) 'A1' (stored 'A1   ') = VARCHAR2
#: 'A1' is false, = 'A1   ' is true, and 'A1   ' > 'A1'. CHAR with CHAR or
#: with a literal ignores the padding, as PostgreSQL's bpchar does (catalog
#: SEM-21, 22 cases measured on Oracle 19c). These operators take exactly
#: (character, text) or the reverse (a varchar operand converts to text, which
#: PostgreSQL prefers), so its own bpchar and text comparisons are untouched. They are SQL functions PostgreSQL inlines:
#: = keeps "c = v::bpchar" first, so an index on the CHAR column still
#: serves the lookup and a join can still hash on it.
_CHAR_CMP = [("=", "eq", "eqsel", "eqjoinsel"), ("<>", "ne", "neqsel", "neqjoinsel"),
             ("<", "lt", "scalarltsel", "scalarltjoinsel"), ("<=", "le", "scalarlesel", "scalarlejoinsel"),
             (">", "gt", "scalargtsel", "scalargtjoinsel"), (">=", "ge", "scalargesel", "scalargejoinsel")]
_CHAR_CMP_SWAP = {"=": "=", "<>": "<>", "<": ">", "<=": ">=", ">": "<", ">=": "<="}
_CHAR_CMP_NEG = {"=": "<>", "<>": "=", "<": ">=", "<=": ">", ">": "<=", ">=": "<"}


def _char_compare_statements(s: str) -> List[str]:
    out = []
    for other in ("text",):          # varchar converts to text; a varchar variant would make varchar = varchar ambiguous
        for op, name, rsel, jsel in _CHAR_CMP:
            for left, right in (("bpchar", other), (other, "bpchar")):
                a = f"{s}.ora_char_text($1)" if left == "bpchar" else "$1::text"
                b = f"{s}.ora_char_text($2)" if right == "bpchar" else "$2::text"
                body = f"{a} {op} {b}"
                if op == "=":                    # index-friendly first test, then the exact one
                    body = ("$1 = $2::bpchar AND " if left == "bpchar" else "$1::bpchar = $2 AND ") + body
                out.append(f"CREATE OR REPLACE FUNCTION {s}.ora_char_{name}({left}, {right}) RETURNS boolean "
                           f"LANGUAGE sql IMMUTABLE PARALLEL SAFE AS $f$ SELECT {body} $f$")
                out.append(
                    "DO $op$ BEGIN\n"
                    f"  CREATE OPERATOR {s}.{op} (LEFTARG = {left}, RIGHTARG = {right}, "
                    f"FUNCTION = {s}.ora_char_{name}, COMMUTATOR = OPERATOR({s}.{_CHAR_CMP_SWAP[op]}), "
                    f"NEGATOR = OPERATOR({s}.{_CHAR_CMP_NEG[op]}), RESTRICT = {rsel}, JOIN = {jsel});\n"
                    "EXCEPTION WHEN duplicate_function OR duplicate_object THEN NULL;\nEND $op$")
    return out


COMPAT_SCHEMA = "oracle_compat"


def search_path(target_schema: str) -> str:
    """The search_path a converted routine runs with."""
    return f'"{target_schema}", {COMPAT_SCHEMA}, public'


_TXN = re.compile(r"(?i)\b(?:COMMIT|ROLLBACK)\b(?!\s+TO\b)\s*;")


def with_search_path(sql: str, target_schema: str, gtt_tables=()) -> str:
    """Give the first CREATE FUNCTION/PROCEDURE in ``sql`` its search_path;
    idempotent. ``gtt_tables``: the source's global temporary tables — a
    routine that uses one first creates this session's copy (schema/gtt.py).

    Normally a ``SET search_path`` clause. PostgreSQL forbids that clause on
    a procedure that COMMITs or ROLLBACKs, so such a procedure sets it at the
    start of its body instead — transaction-local, and again after every
    COMMIT/ROLLBACK, because a new transaction starts without it."""
    if gtt_tables:
        from schema.gtt import add_gtt_ensure
        return add_gtt_ensure(with_search_path(sql, target_schema), gtt_tables)
    if re.search(r"(?i)\bSET\s+search_path\b|set_config\('search_path'", sql):
        return sql
    sp = search_path(target_schema)
    head = re.search(r"(?is)CREATE\s+OR\s+REPLACE\s+(FUNCTION|PROCEDURE)\b.*?(\bAS)\s+(\$\w*\$)", sql)
    if not head:
        return sql
    body_start = head.end()
    body_end = sql.find(head.group(3), body_start)
    if body_end == -1:
        body_end = len(sql)
    body = sql[body_start:body_end]
    if head.group(1).upper() == "PROCEDURE" and _TXN.search(body):
        setter = f"PERFORM set_config('search_path', '{sp}', true);"
        begin = re.search(r"(?i)\bBEGIN\b", body)
        if not begin:
            return sql
        body = body[:begin.end()] + f"\n  {setter}" + body[begin.end():]
        body = _TXN.sub(lambda m: f"{m.group(0)} {setter}", body)
        return sql[:body_start] + body + sql[body_end:]
    at = head.start(2)                              # before "AS"
    return sql[:at].rstrip() + f"\n  SET search_path = {sp}\n" + sql[at:]


def source_nls_date_format(oracle_conn) -> str:
    """The source database's NLS_DATE_FORMAT (default DD-MON-RR)."""
    try:
        row = oracle_conn.fetchall("SELECT value FROM nls_database_parameters "
                                   "WHERE parameter = 'NLS_DATE_FORMAT'")
        return (row[0][0] if row and row[0][0] else "DD-MON-RR")
    except Exception:
        return "DD-MON-RR"


# ── DBMS_PIPE ────────────────────────────────────────────────────────────────
# Oracle pipes carry messages between sessions outside any transaction: a
# message is visible to RECEIVE_MESSAGE as soon as SEND_MESSAGE returns, and
# a received message is gone even if the receiver rolls back. orafce
# implements DBMS_PIPE in shared memory; where orafce is not available (most
# managed services ship it, some do not) these functions give the same API
# over a queue table, sending and receiving through a dblink session so both
# take effect at once, as in Oracle. Without dblink a message is delivered
# when the sender commits. Buffers are per session (set_config), item types
# use Oracle's codes (6 number, 9 varchar2, 12 date, 23 raw).
PIPE_SQL = [
    "CREATE SCHEMA IF NOT EXISTS dbms_pipe",
    "CREATE TABLE IF NOT EXISTS dbms_pipe.queue (id bigserial PRIMARY KEY, pipe text NOT NULL, "
    "items jsonb NOT NULL, sent timestamptz NOT NULL DEFAULT clock_timestamp())",
    "CREATE INDEX IF NOT EXISTS queue_pipe_id ON dbms_pipe.queue (pipe, id)",
    """CREATE OR REPLACE FUNCTION dbms_pipe._conn() RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT COALESCE(NULLIF(current_setting('dbmigrate.atx_conn', true), ''),
         format('dbname=%s port=%s host=%s user=%s', current_database(), current_setting('port'),
                COALESCE(host(inet_server_addr()), 'localhost'), current_user))
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_pipe._buf(name text) RETURNS jsonb LANGUAGE sql VOLATILE AS $f$
  SELECT COALESCE(NULLIF(current_setting('dbms_pipe.' || name, true), ''), '[]')::jsonb
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_pipe._pack(t integer, v text) RETURNS void LANGUAGE sql VOLATILE AS $f$
  SELECT set_config('dbms_pipe.sendbuf',
         (dbms_pipe._buf('sendbuf') || jsonb_build_array(jsonb_build_object('t', t, 'v', v)))::text, false)
$f$""",
    "CREATE OR REPLACE FUNCTION dbms_pipe.pack_message(item text) RETURNS void LANGUAGE sql VOLATILE "
    "AS $f$ SELECT dbms_pipe._pack(9, item) $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.pack_message(item numeric) RETURNS void LANGUAGE sql VOLATILE "
    "AS $f$ SELECT dbms_pipe._pack(6, item::text) $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.pack_message(item timestamp) RETURNS void LANGUAGE sql VOLATILE "
    "AS $f$ SELECT dbms_pipe._pack(12, item::text) $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.pack_message(item timestamptz) RETURNS void LANGUAGE sql VOLATILE "
    "AS $f$ SELECT dbms_pipe._pack(12, item::timestamp::text) $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.pack_message(item date) RETURNS void LANGUAGE sql VOLATILE "
    "AS $f$ SELECT dbms_pipe._pack(12, item::timestamp::text) $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.pack_message(item bytea) RETURNS void LANGUAGE sql VOLATILE "
    "AS $f$ SELECT dbms_pipe._pack(23, encode(item, 'hex')) $f$",
    """CREATE OR REPLACE FUNCTION dbms_pipe.send_message(pipename text, timeout integer DEFAULT 86400000,
    maxpipesize integer DEFAULT 8192) RETURNS integer LANGUAGE plpgsql VOLATILE AS $f$
DECLARE items jsonb := dbms_pipe._buf('sendbuf'); c text;
BEGIN
  BEGIN
    c := 'dbms_pipe_' || md5(random()::text || clock_timestamp()::text);
    PERFORM dblink_connect(c, dbms_pipe._conn());
    PERFORM dblink_exec(c, format('INSERT INTO dbms_pipe.queue (pipe, items) VALUES (%L, %L)', pipename, items));
    PERFORM dblink_disconnect(c);
  EXCEPTION WHEN OTHERS THEN
    BEGIN PERFORM dblink_disconnect(c); EXCEPTION WHEN OTHERS THEN NULL; END;
    INSERT INTO dbms_pipe.queue (pipe, items) VALUES (pipename, items);   -- delivered on COMMIT
  END;
  PERFORM set_config('dbms_pipe.sendbuf', '[]', false);
  RETURN 0;
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_pipe.receive_message(pipename text, timeout integer DEFAULT 86400000)
    RETURNS integer LANGUAGE plpgsql VOLATILE AS $f$
DECLARE deadline timestamptz := clock_timestamp() + make_interval(secs => greatest(timeout, 0));
        got jsonb; c text; linked boolean := true; nap double precision := 0.05;
        take text := format('DELETE FROM dbms_pipe.queue WHERE id = (SELECT id FROM dbms_pipe.queue '
                            'WHERE pipe = %L ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED) RETURNING items', pipename);
BEGIN
  LOOP
    got := NULL;
    IF linked THEN
      BEGIN
        IF c IS NULL THEN
          c := 'dbms_pipe_' || md5(random()::text || clock_timestamp()::text);
          PERFORM dblink_connect(c, dbms_pipe._conn());
        END IF;
        SELECT r.items INTO got FROM dblink(c, take) AS r(items jsonb);
      EXCEPTION WHEN OTHERS THEN
        linked := false;
        BEGIN PERFORM dblink_disconnect(c); EXCEPTION WHEN OTHERS THEN NULL; END;
        c := NULL;
      END;
    END IF;
    IF NOT linked THEN
      EXECUTE take INTO got;
    END IF;
    IF got IS NOT NULL OR clock_timestamp() >= deadline THEN
      IF c IS NOT NULL THEN PERFORM dblink_disconnect(c); END IF;
      IF got IS NULL THEN RETURN 1; END IF;                      -- timed out
      PERFORM set_config('dbms_pipe.recvbuf', got::text, false);
      PERFORM set_config('dbms_pipe.recvpos', '0', false);
      RETURN 0;
    END IF;
    PERFORM pg_sleep(nap);
    nap := least(nap * 2, 0.5);
  END LOOP;
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_pipe._next() RETURNS jsonb LANGUAGE plpgsql VOLATILE AS $f$
DECLARE pos integer := COALESCE(NULLIF(current_setting('dbms_pipe.recvpos', true), '')::integer, 0);
        item jsonb := dbms_pipe._buf('recvbuf') -> pos;
BEGIN
  IF item IS NULL THEN
    RAISE EXCEPTION 'ORA-06556: the pipe is empty, cannot fulfill the unpack_message request';
  END IF;
  PERFORM set_config('dbms_pipe.recvpos', (pos + 1)::text, false);
  RETURN item;
END
$f$""",
    "CREATE OR REPLACE FUNCTION dbms_pipe.unpack_message_text() RETURNS text LANGUAGE sql VOLATILE "
    "AS $f$ SELECT dbms_pipe._next() ->> 'v' $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.unpack_message_number() RETURNS numeric LANGUAGE sql VOLATILE "
    "AS $f$ SELECT (dbms_pipe._next() ->> 'v')::numeric $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.unpack_message_timestamp() RETURNS timestamp LANGUAGE sql VOLATILE "
    "AS $f$ SELECT (dbms_pipe._next() ->> 'v')::timestamp $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.unpack_message_date() RETURNS date LANGUAGE sql VOLATILE "
    "AS $f$ SELECT (dbms_pipe._next() ->> 'v')::timestamp::date $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.unpack_message_bytea() RETURNS bytea LANGUAGE sql VOLATILE "
    "AS $f$ SELECT decode(dbms_pipe._next() ->> 'v', 'hex') $f$",
    """CREATE OR REPLACE FUNCTION dbms_pipe.next_item_type() RETURNS integer LANGUAGE sql VOLATILE AS $f$
  SELECT COALESCE((dbms_pipe._buf('recvbuf')
         -> COALESCE(NULLIF(current_setting('dbms_pipe.recvpos', true), '')::integer, 0) ->> 't')::integer, 0)
$f$""",
    "CREATE OR REPLACE FUNCTION dbms_pipe.reset_buffer() RETURNS void LANGUAGE sql VOLATILE "
    "AS $f$ SELECT set_config('dbms_pipe.sendbuf', '[]', false) $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.purge(pipename text) RETURNS void LANGUAGE sql VOLATILE "
    "AS $f$ DELETE FROM dbms_pipe.queue WHERE pipe = pipename $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.remove_pipe(pipename text) RETURNS integer LANGUAGE sql VOLATILE "
    "AS $f$ DELETE FROM dbms_pipe.queue WHERE pipe = pipename; SELECT 0 $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.create_pipe(pipename text, maxpipesize integer DEFAULT 8192, "
    "private boolean DEFAULT true) RETURNS integer LANGUAGE sql IMMUTABLE AS $f$ SELECT 0 $f$",
    "CREATE OR REPLACE FUNCTION dbms_pipe.unique_session_name() RETURNS text LANGUAGE sql STABLE "
    "AS $f$ SELECT 'ORA$PIPE$' || lpad(upper(to_hex(pg_backend_pid())), 8, '0') $f$",
]


def install_dbms_pipe(cursor) -> List[str]:
    """DBMS_PIPE for converted code: nothing when orafce is installed (its
    dbms_pipe has the same API), else the queue-table version above.
    Returns failures, like ``install``."""
    cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'orafce'")
    if cursor.fetchone():
        return []
    failed = []
    for st in PIPE_SQL:
        try:
            cursor.execute("SAVEPOINT pipe")
            cursor.execute(st)
            cursor.execute("RELEASE SAVEPOINT pipe")
        except Exception as exc:
            cursor.execute("ROLLBACK TO SAVEPOINT pipe")
            failed.append(f"{st.splitlines()[0][:80]}: {str(exc).splitlines()[0]}")
    return failed + _open_to_roles(cursor, "dbms_pipe",
                                   ("send_message", "receive_message", "purge", "remove_pipe"))


# ── DBMS_ALERT ───────────────────────────────────────────────────────────────
# Oracle alerts are transactional (delivered when the signalling transaction
# commits) and not queued: a registered session receives the latest message
# of each alert signalled since it last looked. orafce provides dbms_alert;
# without it these functions keep the same API over two tables. The
# converter writes SIGNAL as dbms_alert.signal + pg_notify, so an application
# that LISTENs is told too, with orafce or without.
ALERT_SQL = [
    "CREATE SCHEMA IF NOT EXISTS dbms_alert",
    "CREATE SEQUENCE IF NOT EXISTS dbms_alert.seq",
    "CREATE TABLE IF NOT EXISTS dbms_alert.signals (name text PRIMARY KEY, message text, seq bigint NOT NULL)",
    "CREATE TABLE IF NOT EXISTS dbms_alert.registrations (pid integer NOT NULL, started timestamptz NOT NULL, "
    "name text NOT NULL, seen bigint NOT NULL, PRIMARY KEY (pid, started, name))",
    """CREATE OR REPLACE FUNCTION dbms_alert._started() RETURNS timestamptz LANGUAGE sql STABLE AS $f$
  SELECT backend_start FROM pg_stat_activity WHERE pid = pg_backend_pid()
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_alert.register(name text, cleanup boolean DEFAULT true)
    RETURNS void LANGUAGE plpgsql VOLATILE AS $f$
BEGIN
  IF cleanup THEN                      -- registrations of sessions that are gone
    DELETE FROM dbms_alert.registrations r WHERE NOT EXISTS (
      SELECT 1 FROM pg_stat_activity a WHERE a.pid = r.pid AND a.backend_start = r.started);
  END IF;
  INSERT INTO dbms_alert.registrations (pid, started, name, seen)
  VALUES (pg_backend_pid(), dbms_alert._started(), upper(register.name),
          COALESCE((SELECT s.seq FROM dbms_alert.signals s WHERE s.name = upper(register.name)), 0))
  ON CONFLICT DO NOTHING;
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_alert.signal(name text, message text) RETURNS void
    LANGUAGE plpgsql VOLATILE AS $f$
BEGIN
  INSERT INTO dbms_alert.signals (name, message, seq) VALUES (upper(signal.name), signal.message,
         nextval('dbms_alert.seq'))
  ON CONFLICT ON CONSTRAINT signals_pkey DO UPDATE SET message = EXCLUDED.message, seq = EXCLUDED.seq;
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_alert.waitany(timeout double precision DEFAULT 86400000,
    OUT name text, OUT message text, OUT status integer) LANGUAGE plpgsql VOLATILE AS $f$
DECLARE deadline timestamptz := clock_timestamp() + make_interval(secs => greatest(timeout, 0));
        q bigint; nap double precision := 0.05;
BEGIN
  LOOP
    SELECT s.name, s.message, s.seq INTO waitany.name, waitany.message, q
      FROM dbms_alert.signals s JOIN dbms_alert.registrations r ON r.name = s.name
     WHERE r.pid = pg_backend_pid() AND r.started = dbms_alert._started() AND s.seq > r.seen
     ORDER BY s.seq LIMIT 1;
    IF q IS NOT NULL THEN
      UPDATE dbms_alert.registrations r SET seen = q
       WHERE r.pid = pg_backend_pid() AND r.started = dbms_alert._started() AND r.name = waitany.name;
      status := 0;
      RETURN;
    END IF;
    IF clock_timestamp() >= deadline THEN
      name := NULL; message := NULL; status := 1;        -- timed out
      RETURN;
    END IF;
    PERFORM pg_sleep(nap);
    nap := least(nap * 2, 0.5);
  END LOOP;
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_alert.waitone(name text, timeout double precision DEFAULT 86400000,
    OUT message text, OUT status integer) LANGUAGE plpgsql VOLATILE AS $f$
DECLARE deadline timestamptz := clock_timestamp() + make_interval(secs => greatest(timeout, 0));
        q bigint; nap double precision := 0.05;
BEGIN
  LOOP
    q := NULL;
    SELECT s.message, s.seq INTO waitone.message, q
      FROM dbms_alert.signals s JOIN dbms_alert.registrations r ON r.name = s.name
     WHERE r.pid = pg_backend_pid() AND r.started = dbms_alert._started()
       AND s.name = upper(waitone.name) AND s.seq > r.seen;
    IF q IS NOT NULL THEN
      UPDATE dbms_alert.registrations r SET seen = q
       WHERE r.pid = pg_backend_pid() AND r.started = dbms_alert._started() AND r.name = upper(waitone.name);
      status := 0;
      RETURN;
    END IF;
    IF clock_timestamp() >= deadline THEN
      message := NULL; status := 1;
      RETURN;
    END IF;
    PERFORM pg_sleep(nap);
    nap := least(nap * 2, 0.5);
  END LOOP;
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_alert.remove(name text) RETURNS void LANGUAGE sql VOLATILE AS $f$
  DELETE FROM dbms_alert.registrations r
   WHERE r.pid = pg_backend_pid() AND r.started = dbms_alert._started() AND r.name = upper($1)
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_alert.removeall() RETURNS void LANGUAGE sql VOLATILE AS $f$
  DELETE FROM dbms_alert.registrations r WHERE r.pid = pg_backend_pid() AND r.started = dbms_alert._started()
$f$""",
    "CREATE OR REPLACE FUNCTION dbms_alert.set_defaults(sensitivity double precision) RETURNS void "
    "LANGUAGE sql IMMUTABLE AS $f$ SELECT $f$",
]


def install_dbms_alert(cursor) -> List[str]:
    """DBMS_ALERT for converted code: orafce's when installed, else ALERT_SQL."""
    cursor.execute("SELECT 1 FROM pg_extension WHERE extname = 'orafce'")
    if cursor.fetchone():
        return []
    return _run_all(cursor, ALERT_SQL, "alert") + _open_to_roles(
        cursor, "dbms_alert", ("register", "signal", "waitany", "waitone", "remove", "removeall"))


def _open_to_roles(cursor, schema: str, definer: tuple) -> List[str]:
    """Let application roles use the package, as EXECUTE on DBMS_ALERT /
    DBMS_PIPE does in Oracle: the functions that touch the package's tables
    run as their owner (SECURITY DEFINER, fixed search_path: pg_catalog and
    dblink's schema), the tables stay private, and the schema is usable by
    PUBLIC. To restrict it, REVOKE EXECUTE ON ALL FUNCTIONS IN SCHEMA <schema>
    FROM PUBLIC and grant it to the roles that had EXECUTE in Oracle."""
    stmts = [f"GRANT USAGE ON SCHEMA {schema} TO PUBLIC"]
    cursor.execute("SELECT n.nspname FROM pg_extension e JOIN pg_namespace n ON n.oid = e.extnamespace "
                   "WHERE e.extname = 'dblink'")
    row = cursor.fetchone()
    path = "pg_catalog" + (f", {row[0]}" if row else ", public")
    cursor.execute("SELECT p.oid::regprocedure::text FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                   "WHERE n.nspname = %s AND p.proname = ANY(%s)", (schema, list(definer)))
    for (sig,) in cursor.fetchall():
        stmts.append(f"ALTER FUNCTION {sig} SECURITY DEFINER SET search_path = {path}")
    return _run_all(cursor, stmts, "pkg_access")


# ── DBMS_AQ / DBMS_AQADM ─────────────────────────────────────────────────────
# No PostgreSQL extension implements Oracle Advanced Queuing, so the pack
# provides the PL/SQL API over one message table:
#   * ENQUEUE/DEQUEUE with Oracle's option and property records (as composite
#     types of the same names), priority and enqueue-time ordering, delay,
#     expiration, correlation, BROWSE / LOCKED / REMOVE modes with
#     FIRST_MESSAGE / NEXT_MESSAGE navigation, wait (NO_WAIT, FOREVER, n s),
#     single- and multi-consumer queues (subscribers or a recipient list);
#   * dequeue in the caller's transaction with FOR UPDATE SKIP LOCKED, so a
#     rollback puts the message back and concurrent consumers never get the
#     same message; enqueue visibility ON_COMMIT (default) in the caller's
#     transaction, IMMEDIATE through a dblink session;
#   * Oracle's errors with fixed SQLSTATEs (ORA-25228 -> UA228, ...), which the
#     converter maps PRAGMA EXCEPTION_INIT handlers to.
# Payloads are stored as jsonb (to_jsonb of the object type / RAW / text).
# Not reproduced: exception queues and retry counting on rollback, message
# grouping, propagation, LISTEN, notification callbacks.
AQ_SQL = [
    "CREATE SCHEMA IF NOT EXISTS dbms_aq",
    "CREATE SCHEMA IF NOT EXISTS dbms_aqadm",
    "CREATE TABLE IF NOT EXISTS dbms_aq.queue_tables (name text PRIMARY KEY, payload_type text, "
    "multiple_consumers boolean NOT NULL DEFAULT false, sort_list text)",
    "CREATE TABLE IF NOT EXISTS dbms_aq.queues (name text PRIMARY KEY, queue_table text NOT NULL "
    "REFERENCES dbms_aq.queue_tables (name), queue_type integer NOT NULL DEFAULT 0, max_retries integer, "
    "retry_delay integer, retention_time integer, enqueue_enabled boolean NOT NULL DEFAULT false, "
    "dequeue_enabled boolean NOT NULL DEFAULT false)",
    "CREATE TABLE IF NOT EXISTS dbms_aq.subscribers (queue text NOT NULL REFERENCES dbms_aq.queues (name) "
    "ON DELETE CASCADE, name text NOT NULL, PRIMARY KEY (queue, name))",
    "CREATE TABLE IF NOT EXISTS dbms_aq.messages (seq bigserial PRIMARY KEY, msgid bytea NOT NULL, "
    "queue text NOT NULL, consumer text, priority integer NOT NULL DEFAULT 1, "
    "enq_time timestamptz NOT NULL DEFAULT clock_timestamp(), available_at timestamptz, expire_at timestamptz, "
    "correlation text, attempts integer NOT NULL DEFAULT 0, payload jsonb)",
    "CREATE INDEX IF NOT EXISTS messages_queue ON dbms_aq.messages (queue, consumer, priority, seq)",
    "CREATE TABLE IF NOT EXISTS dbms_aq.queue_privileges (queue text NOT NULL, grantee text NOT NULL, "
    "can_enqueue boolean NOT NULL DEFAULT false, can_dequeue boolean NOT NULL DEFAULT false, "
    "grant_option boolean NOT NULL DEFAULT false, PRIMARY KEY (queue, grantee))",
    """DO $t$ BEGIN
  CREATE TYPE dbms_aq.enqueue_options_t AS (visibility integer, relative_msgid bytea, sequence_deviation integer,
    transformation text, delivery_mode integer);
EXCEPTION WHEN duplicate_object THEN NULL;
END $t$""",
    """DO $t$ BEGIN
  CREATE TYPE dbms_aq.dequeue_options_t AS (consumer_name text, dequeue_mode integer, navigation integer,
    visibility integer, wait integer, msgid bytea, correlation text, deq_condition text, signature text,
    transformation text, delivery_mode integer);
EXCEPTION WHEN duplicate_object THEN NULL;
END $t$""",
    """DO $t$ BEGIN
  CREATE TYPE dbms_aq.message_properties_t AS (priority integer, delay integer, expiration integer,
    correlation text, attempts integer, recipient_list text[], exception_queue text, enqueue_time timestamp,
    state integer, sender_id text, original_msgid bytea, signature text, transaction_group text,
    user_property text, delivery_mode integer);
EXCEPTION WHEN duplicate_object THEN NULL;
END $t$""",
    """DO $t$ BEGIN
  CREATE TYPE dbms_aq.dequeue_result_t AS (msgid bytea, payload jsonb,
    message_properties dbms_aq.message_properties_t);
EXCEPTION WHEN duplicate_object THEN NULL;
END $t$""",
    # Queue names are schema-qualified, as in Oracle: 'Q' is the queue in the
    # current schema (a converted routine's own schema, first on its
    # search_path); 'OWNER.Q' names the owner's queue, OWNER mapped to its
    # PostgreSQL schema through schema_aliases (queue-ddl fills it).
    "CREATE TABLE IF NOT EXISTS dbms_aq.schema_aliases (owner text PRIMARY KEY, pg_schema text NOT NULL)",
    """CREATE OR REPLACE FUNCTION dbms_aq._qname(n text) RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT CASE
    WHEN btrim(n) = '*' THEN '*'
    WHEN position('.' IN btrim(n)) > 0 THEN
      COALESCE((SELECT a.pg_schema FROM dbms_aq.schema_aliases a
                 WHERE a.owner = lower(split_part(replace(btrim(n), '"', ''), '.', 1))),
               lower(split_part(replace(btrim(n), '"', ''), '.', 1)))
      || '.' || upper(split_part(replace(btrim(n), '"', ''), '.', 2))
    ELSE current_schema() || '.' || upper(replace(btrim(n), '"', ''))
  END
$f$""",
    "GRANT SELECT ON dbms_aq.schema_aliases TO PUBLIC",
    """CREATE OR REPLACE FUNCTION dbms_aq._conn() RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT COALESCE(NULLIF(current_setting('dbmigrate.atx_conn', true), ''),
         format('dbname=%s port=%s host=%s user=%s', current_database(), current_setting('port'),
                COALESCE(host(inet_server_addr()), 'localhost'), current_user))
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aq._enqueue(queue_name text, enqueue_options dbms_aq.enqueue_options_t,
    message_properties dbms_aq.message_properties_t, payload jsonb) RETURNS bytea LANGUAGE plpgsql VOLATILE AS $f$
DECLARE q dbms_aq.queues; multi boolean; recipients text[]; mid bytea;
        c text; sql text; now_ts timestamptz := clock_timestamp();
        avail timestamptz; expire timestamptz; mp dbms_aq.message_properties_t := message_properties;
BEGIN
  SELECT * INTO q FROM dbms_aq.queues WHERE name = dbms_aq._qname(queue_name);
  IF NOT FOUND THEN
    RAISE EXCEPTION 'ORA-24010: QUEUE % does not exist', queue_name USING ERRCODE = 'UA010';
  END IF;
  IF NOT q.enqueue_enabled THEN
    RAISE EXCEPTION 'ORA-25207: enqueue failed, queue % is disabled from enqueueing', q.name
      USING ERRCODE = 'UA207';
  END IF;
  PERFORM dbms_aq._check(q.name, 'ENQUEUE');
  SELECT t.multiple_consumers INTO multi FROM dbms_aq.queue_tables t WHERE t.name = q.queue_table;
  IF mp.recipient_list IS NOT NULL AND cardinality(mp.recipient_list) > 0 AND NOT multi THEN
    RAISE EXCEPTION 'ORA-24039: Queue % not created for multiple consumers', q.name USING ERRCODE = 'UA039';
  END IF;
  IF mp.recipient_list IS NOT NULL AND cardinality(mp.recipient_list) > 0 THEN
    recipients := (SELECT array_agg(upper(r)) FROM unnest(mp.recipient_list) r);
  ELSIF multi THEN
    recipients := (SELECT array_agg(s.name) FROM dbms_aq.subscribers s WHERE s.queue = q.name);
    IF recipients IS NULL THEN
      RAISE EXCEPTION 'ORA-24033: no recipients for message' USING ERRCODE = 'UA033';
    END IF;
  ELSE
    recipients := ARRAY[NULL::text];
  END IF;
  mid := decode(md5(random()::text || clock_timestamp()::text || pg_backend_pid()::text), 'hex');
  avail := CASE WHEN COALESCE(mp.delay, 0) > 0 THEN now_ts + make_interval(secs => mp.delay) END;
  expire := CASE WHEN COALESCE(mp.expiration, -1) > 0
                 THEN COALESCE(avail, now_ts) + make_interval(secs => mp.expiration) END;
  sql := format('INSERT INTO dbms_aq.messages (msgid, queue, consumer, priority, enq_time, available_at, '
                'expire_at, correlation, payload) SELECT %L::bytea, %L, r, %s, %L::timestamptz, %L::timestamptz, '
                '%L::timestamptz, %L, %L::jsonb FROM unnest(%L::text[]) r',
                mid, q.name, COALESCE(mp.priority, 1), now_ts, avail, expire, mp.correlation, payload, recipients);
  IF COALESCE(enqueue_options.visibility, 2) = 1 THEN          -- IMMEDIATE: its own transaction
    c := 'dbms_aq_' || md5(random()::text || clock_timestamp()::text);
    BEGIN
      PERFORM dblink_connect(c, dbms_aq._conn());
    EXCEPTION WHEN OTHERS THEN
      -- No second session (no dblink, or a non-superuser without a password):
      -- the message is still enqueued, but visible only when the caller commits.
      RAISE WARNING 'IMMEDIATE enqueue on % runs in the caller''s transaction: %. Set dbmigrate.atx_conn '
                    'to a dblink server with a user mapping for Oracle''s behaviour.', q.name, SQLERRM;
      c := NULL;
    END;
    IF c IS NULL THEN
      EXECUTE sql;
    ELSE
      BEGIN
        PERFORM dblink_exec(c, sql);
      EXCEPTION WHEN OTHERS THEN
        PERFORM dblink_disconnect(c);
        RAISE;
      END;
      PERFORM dblink_disconnect(c);
    END IF;
  ELSE                                                         -- ON_COMMIT: the caller's transaction
    EXECUTE sql;
  END IF;
  RETURN mid;
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aq.enqueue(queue_name text, enqueue_options dbms_aq.enqueue_options_t,
    message_properties dbms_aq.message_properties_t, payload anyelement) RETURNS bytea LANGUAGE sql VOLATILE AS $f$
  SELECT dbms_aq._enqueue(queue_name, enqueue_options, message_properties, to_jsonb(payload))
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aq.enqueue(queue_name text, enqueue_options dbms_aq.enqueue_options_t,
    message_properties dbms_aq.message_properties_t, payload text) RETURNS bytea LANGUAGE sql VOLATILE AS $f$
  SELECT dbms_aq._enqueue(queue_name, enqueue_options, message_properties, to_jsonb(payload))
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aq.dequeue(queue_name text, dequeue_options dbms_aq.dequeue_options_t)
    RETURNS dbms_aq.dequeue_result_t LANGUAGE plpgsql VOLATILE AS $f$
DECLARE q dbms_aq.queues; multi boolean; sort text; o dbms_aq.dequeue_options_t := dequeue_options;
        mode integer := COALESCE(o.dequeue_mode, 3); wait integer := COALESCE(o.wait, -1);
        nap double precision := 0.05;
        deadline timestamptz; m dbms_aq.messages; res dbms_aq.dequeue_result_t;
        props dbms_aq.message_properties_t; pos_key text; last_seq bigint; sql text;
BEGIN
  SELECT * INTO q FROM dbms_aq.queues WHERE name = dbms_aq._qname(queue_name);
  IF NOT FOUND THEN
    RAISE EXCEPTION 'ORA-24010: QUEUE % does not exist', queue_name USING ERRCODE = 'UA010';
  END IF;
  IF NOT q.dequeue_enabled THEN
    RAISE EXCEPTION 'ORA-25226: dequeue failed, queue % is not enabled for dequeue', q.name
      USING ERRCODE = 'UA226';
  END IF;
  PERFORM dbms_aq._check(q.name, 'DEQUEUE');
  SELECT t.multiple_consumers, upper(COALESCE(t.sort_list, 'ENQ_TIME')) INTO multi, sort
    FROM dbms_aq.queue_tables t WHERE t.name = q.queue_table;
  IF multi AND o.consumer_name IS NULL THEN
    RAISE EXCEPTION 'ORA-25231: cannot dequeue because CONSUMER_NAME not specified' USING ERRCODE = 'UA231';
  END IF;
  -- BROWSE with NEXT_MESSAGE continues after the last message this session browsed.
  pos_key := 'dbms_aq.browse_' || md5(q.name || '/' || COALESCE(upper(o.consumer_name), ''));
  IF mode = 1 AND COALESCE(o.navigation, 3) <> 1 THEN
    last_seq := NULLIF(current_setting(pos_key, true), '')::bigint;
  END IF;
  deadline := CASE WHEN wait < 0 THEN 'infinity'::timestamptz
                   ELSE clock_timestamp() + make_interval(secs => wait) END;
  sql := 'SELECT * FROM dbms_aq.messages WHERE queue = $1 AND consumer IS NOT DISTINCT FROM $2'
      || ' AND (available_at IS NULL OR available_at <= clock_timestamp())'
      || ' AND (expire_at IS NULL OR expire_at > clock_timestamp())'
      || ' AND ($3::text IS NULL OR correlation LIKE $3) AND ($4::bytea IS NULL OR msgid = $4)'
      || ' AND ($5::bigint IS NULL OR seq > $5)'
      || ' ORDER BY ' || CASE WHEN sort LIKE 'PRIORITY%' THEN 'priority, seq' ELSE 'seq' END
      || ' LIMIT 1' || CASE WHEN mode = 1 THEN '' ELSE ' FOR UPDATE SKIP LOCKED' END;
  LOOP
    EXECUTE sql INTO m USING q.name, upper(o.consumer_name), o.correlation, o.msgid, last_seq;
    EXIT WHEN m.seq IS NOT NULL;
    IF clock_timestamp() >= deadline THEN
      RAISE EXCEPTION 'ORA-25228: timeout or end-of-fetch during message dequeue from %', q.name
        USING ERRCODE = 'UA228';
    END IF;
    PERFORM pg_sleep(nap);
    nap := least(nap * 2, 0.5);
  END LOOP;
  IF mode IN (3, 4) THEN
    DELETE FROM dbms_aq.messages WHERE seq = m.seq;
  ELSIF mode = 1 THEN
    PERFORM set_config(pos_key, m.seq::text, false);
  END IF;
  props.priority := m.priority;
  props.correlation := m.correlation;
  props.attempts := m.attempts;
  props.enqueue_time := m.enq_time::timestamp;
  props.state := 0;
  props.delay := 0;
  props.expiration := -1;
  res.msgid := m.msgid;
  res.payload := CASE WHEN mode = 4 THEN NULL ELSE m.payload END;
  res.message_properties := props;
  RETURN res;
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.create_queue_table(queue_table text, queue_payload_type text,
    storage_clause text DEFAULT NULL, sort_list text DEFAULT NULL, multiple_consumers boolean DEFAULT false,
    message_grouping integer DEFAULT 0, comment text DEFAULT NULL, auto_commit boolean DEFAULT true,
    primary_instance integer DEFAULT 0, secondary_instance integer DEFAULT 0, compatible text DEFAULT NULL,
    secure boolean DEFAULT false) RETURNS void LANGUAGE sql VOLATILE AS $f$
  INSERT INTO dbms_aq.queue_tables (name, payload_type, multiple_consumers, sort_list)
  VALUES (dbms_aq._qname(queue_table), queue_payload_type, COALESCE(multiple_consumers, false), sort_list)
  ON CONFLICT (name) DO UPDATE SET payload_type = EXCLUDED.payload_type,
    multiple_consumers = EXCLUDED.multiple_consumers, sort_list = EXCLUDED.sort_list
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.create_queue(queue_name text, queue_table text,
    queue_type integer DEFAULT 0, max_retries integer DEFAULT 5, retry_delay integer DEFAULT 0,
    retention_time integer DEFAULT 0, dependency_tracking boolean DEFAULT false, comment text DEFAULT NULL,
    auto_commit boolean DEFAULT true) RETURNS void LANGUAGE sql VOLATILE AS $f$
  INSERT INTO dbms_aq.queues (name, queue_table, queue_type, max_retries, retry_delay, retention_time)
  VALUES (dbms_aq._qname(queue_name), dbms_aq._qname(queue_table), COALESCE(queue_type, 0), max_retries,
          retry_delay, retention_time)
  ON CONFLICT (name) DO UPDATE SET queue_table = EXCLUDED.queue_table, queue_type = EXCLUDED.queue_type,
    max_retries = EXCLUDED.max_retries, retry_delay = EXCLUDED.retry_delay
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.start_queue(queue_name text, enqueue boolean DEFAULT true,
    dequeue boolean DEFAULT true) RETURNS void LANGUAGE sql VOLATILE AS $f$
  UPDATE dbms_aq.queues SET enqueue_enabled = enqueue_enabled OR COALESCE(enqueue, true),
                            dequeue_enabled = dequeue_enabled OR COALESCE(dequeue, true)
   WHERE name = dbms_aq._qname(queue_name)
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.stop_queue(queue_name text, enqueue boolean DEFAULT true,
    dequeue boolean DEFAULT true, wait boolean DEFAULT true) RETURNS void LANGUAGE sql VOLATILE AS $f$
  UPDATE dbms_aq.queues SET enqueue_enabled = enqueue_enabled AND NOT COALESCE(enqueue, true),
                            dequeue_enabled = dequeue_enabled AND NOT COALESCE(dequeue, true)
   WHERE name = dbms_aq._qname(queue_name)
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.drop_queue(queue_name text, auto_commit boolean DEFAULT true)
    RETURNS void LANGUAGE sql VOLATILE AS $f$
  DELETE FROM dbms_aq.messages WHERE queue = dbms_aq._qname(queue_name);
  DELETE FROM dbms_aq.queue_privileges WHERE queue = dbms_aq._qname(queue_name);
  DELETE FROM dbms_aq.queues WHERE name = dbms_aq._qname(queue_name)
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.drop_queue_table(queue_table text, force boolean DEFAULT false,
    auto_commit boolean DEFAULT true) RETURNS void LANGUAGE sql VOLATILE AS $f$
  DELETE FROM dbms_aq.messages WHERE queue IN (SELECT name FROM dbms_aq.queues
                                               WHERE queue_table = dbms_aq._qname($1));
  DELETE FROM dbms_aq.queue_privileges WHERE queue IN (SELECT name FROM dbms_aq.queues
                                                       WHERE queue_table = dbms_aq._qname($1));
  DELETE FROM dbms_aq.queues WHERE queue_table = dbms_aq._qname($1);
  DELETE FROM dbms_aq.queue_tables WHERE name = dbms_aq._qname($1)
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.add_subscriber(queue_name text, subscriber text, rule text DEFAULT NULL,
    transformation text DEFAULT NULL, queue_to_queue boolean DEFAULT false, delivery_mode integer DEFAULT 1)
    RETURNS void LANGUAGE sql VOLATILE AS $f$
  INSERT INTO dbms_aq.subscribers (queue, name) VALUES (dbms_aq._qname(queue_name), upper(subscriber))
  ON CONFLICT DO NOTHING
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.remove_subscriber(queue_name text, subscriber text)
    RETURNS void LANGUAGE sql VOLATILE AS $f$
  DELETE FROM dbms_aq.subscribers WHERE queue = dbms_aq._qname(queue_name) AND name = upper(subscriber)
$f$""",
    # ── Per-queue privileges ────────────────────────────────────────────────
    # All queues share one message table, so table GRANTs alone would let a
    # role granted one queue read every queue. Row-level security on the
    # message table checks the queue privilege row by row, as Oracle checks
    # it per queue: ENQUEUE allows INSERT, DEQUEUE allows SELECT/UPDATE/DELETE.
    # queue '*' is ENQUEUE_ANY / DEQUEUE_ANY. The table owner and superusers
    # (the migration and admin roles) are not subject to the policies.
    """CREATE OR REPLACE FUNCTION dbms_aq._allowed(q text, want text, who name) RETURNS boolean
    LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $f$
  SELECT EXISTS (
    SELECT 1 FROM dbms_aq.queue_privileges p
     WHERE p.queue IN (q, '*')
       AND CASE want WHEN 'ENQUEUE' THEN p.can_enqueue ELSE p.can_dequeue END
       AND (p.grantee = 'public'
            OR EXISTS (SELECT 1 FROM pg_roles r
                        WHERE r.rolname = p.grantee AND pg_has_role(who, r.oid, 'MEMBER'))))
$f$""",
    # Checked up front too, so a role without the privilege gets ORA-01031
    # at once instead of an "empty" queue (and a FOREVER wait).
    """CREATE OR REPLACE FUNCTION dbms_aq._check(q text, want text) RETURNS void LANGUAGE plpgsql STABLE AS $f$
BEGIN
  IF EXISTS (SELECT 1 FROM pg_roles r WHERE r.rolname = current_user AND (r.rolsuper OR r.rolbypassrls))
     OR pg_has_role(current_user, (SELECT c.relowner FROM pg_class c WHERE c.oid = 'dbms_aq.messages'::regclass),
                    'MEMBER')
     OR dbms_aq._allowed(q, want, current_user) THEN
    RETURN;
  END IF;
  RAISE EXCEPTION 'ORA-01031: insufficient privileges to % queue %', lower(want), q USING ERRCODE = '42501';
END
$f$""",
    "ALTER TABLE dbms_aq.messages ENABLE ROW LEVEL SECURITY",
    "DROP POLICY IF EXISTS aq_dequeue_select ON dbms_aq.messages",
    "CREATE POLICY aq_dequeue_select ON dbms_aq.messages FOR SELECT "
    "USING (dbms_aq._allowed(queue, 'DEQUEUE', current_user))",
    "DROP POLICY IF EXISTS aq_dequeue_update ON dbms_aq.messages",
    "CREATE POLICY aq_dequeue_update ON dbms_aq.messages FOR UPDATE "
    "USING (dbms_aq._allowed(queue, 'DEQUEUE', current_user))",
    "DROP POLICY IF EXISTS aq_dequeue_delete ON dbms_aq.messages",
    "CREATE POLICY aq_dequeue_delete ON dbms_aq.messages FOR DELETE "
    "USING (dbms_aq._allowed(queue, 'DEQUEUE', current_user))",
    "DROP POLICY IF EXISTS aq_enqueue ON dbms_aq.messages",
    "CREATE POLICY aq_enqueue ON dbms_aq.messages FOR INSERT "
    "WITH CHECK (dbms_aq._allowed(queue, 'ENQUEUE', current_user))",
    """CREATE OR REPLACE FUNCTION dbms_aq._grant_access(grantee text, enq boolean, deq boolean)
    RETURNS void LANGUAGE plpgsql VOLATILE AS $f$
BEGIN
  IF grantee = 'public' THEN grantee := 'PUBLIC'; ELSE grantee := quote_ident(grantee); END IF;
  EXECUTE format('GRANT USAGE ON SCHEMA dbms_aq TO %s', grantee);
  EXECUTE format('GRANT SELECT ON dbms_aq.queues, dbms_aq.queue_tables, dbms_aq.subscribers TO %s', grantee);
  IF enq THEN
    EXECUTE format('GRANT INSERT ON dbms_aq.messages TO %s', grantee);
    EXECUTE format('GRANT USAGE ON SEQUENCE dbms_aq.messages_seq_seq TO %s', grantee);
  END IF;
  IF deq THEN
    EXECUTE format('GRANT SELECT, UPDATE, DELETE ON dbms_aq.messages TO %s', grantee);
  END IF;
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.grant_queue_privilege(privilege text, queue_name text, grantee text,
    grant_option boolean DEFAULT false) RETURNS void LANGUAGE plpgsql VOLATILE AS $f$
DECLARE enq boolean := upper(privilege) IN ('ENQUEUE', 'ALL');
        deq boolean := upper(privilege) IN ('DEQUEUE', 'ALL');
        g text := lower(grantee);
BEGIN
  IF NOT (enq OR deq) THEN
    RAISE EXCEPTION 'privilege must be ENQUEUE, DEQUEUE or ALL, not %', privilege;
  END IF;
  INSERT INTO dbms_aq.queue_privileges AS p (queue, grantee, can_enqueue, can_dequeue, grant_option)
  VALUES (dbms_aq._qname(queue_name), g, enq, deq, COALESCE(grant_option, false))
  ON CONFLICT ON CONSTRAINT queue_privileges_pkey DO UPDATE SET can_enqueue = p.can_enqueue OR EXCLUDED.can_enqueue,
    can_dequeue = p.can_dequeue OR EXCLUDED.can_dequeue, grant_option = p.grant_option OR EXCLUDED.grant_option;
  PERFORM dbms_aq._grant_access(g, enq, deq);
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.revoke_queue_privilege(privilege text, queue_name text, grantee text)
    RETURNS void LANGUAGE plpgsql VOLATILE AS $f$
BEGIN
  UPDATE dbms_aq.queue_privileges p
     SET can_enqueue = p.can_enqueue AND upper(revoke_queue_privilege.privilege) NOT IN ('ENQUEUE', 'ALL'),
         can_dequeue = p.can_dequeue AND upper(revoke_queue_privilege.privilege) NOT IN ('DEQUEUE', 'ALL')
   WHERE p.queue = dbms_aq._qname(revoke_queue_privilege.queue_name)
     AND p.grantee = lower(revoke_queue_privilege.grantee);
  DELETE FROM dbms_aq.queue_privileges p WHERE NOT (p.can_enqueue OR p.can_dequeue);
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.grant_system_privilege(privilege text, grantee text,
    admin_option boolean DEFAULT false) RETURNS void LANGUAGE plpgsql VOLATILE AS $f$
DECLARE p text := upper(replace(privilege, ' ', '_'));
        enq boolean := p IN ('ENQUEUE_ANY', 'ENQUEUE_ANY_QUEUE', 'MANAGE_ANY', 'MANAGE_ANY_QUEUE');
        deq boolean := p IN ('DEQUEUE_ANY', 'DEQUEUE_ANY_QUEUE', 'MANAGE_ANY', 'MANAGE_ANY_QUEUE');
BEGIN
  IF NOT (enq OR deq) THEN
    RAISE EXCEPTION 'system privilege must be ENQUEUE_ANY, DEQUEUE_ANY or MANAGE_ANY, not %', privilege;
  END IF;
  INSERT INTO dbms_aq.queue_privileges AS q (queue, grantee, can_enqueue, can_dequeue, grant_option)
  VALUES ('*', lower(grantee), enq, deq, COALESCE(admin_option, false))
  ON CONFLICT ON CONSTRAINT queue_privileges_pkey DO UPDATE SET can_enqueue = q.can_enqueue OR EXCLUDED.can_enqueue,
    can_dequeue = q.can_dequeue OR EXCLUDED.can_dequeue;
  PERFORM dbms_aq._grant_access(lower(grantee), enq, deq);
END
$f$""",
    """CREATE OR REPLACE FUNCTION dbms_aqadm.revoke_system_privilege(privilege text, grantee text)
    RETURNS void LANGUAGE sql VOLATILE AS $f$
  SELECT dbms_aqadm.revoke_queue_privilege(
    CASE WHEN upper(privilege) LIKE 'ENQUEUE%' THEN 'ENQUEUE' WHEN upper(privilege) LIKE 'DEQUEUE%'
         THEN 'DEQUEUE' ELSE 'ALL' END, '*', grantee)
$f$""",
]


def install_dbms_aq(cursor) -> List[str]:
    """DBMS_AQ / DBMS_AQADM for converted code (no extension provides them)."""
    return _run_all(cursor, AQ_SQL, "aq")


def _run_all(cursor, stmts: List[str], tag: str) -> List[str]:
    failed = []
    for st in stmts:
        try:
            cursor.execute(f"SAVEPOINT {tag}")
            cursor.execute(st)
            cursor.execute(f"RELEASE SAVEPOINT {tag}")
        except Exception as exc:
            cursor.execute(f"ROLLBACK TO SAVEPOINT {tag}")
            failed.append(f"{st.splitlines()[0][:80]}: {str(exc).splitlines()[0]}")
    return failed


#: Contrib extensions converted code calls (DBMS_CRYPTO -> pgcrypto,
#: UTL_MATCH -> fuzzystrmatch), in public, when the server ships them.
_EXTENSIONS = """DO $f$ DECLARE e text; BEGIN
  FOREACH e IN ARRAY ARRAY['pgcrypto', 'fuzzystrmatch'] LOOP
    IF EXISTS (SELECT 1 FROM pg_available_extensions WHERE name = e) THEN
      BEGIN
        EXECUTE format('CREATE EXTENSION IF NOT EXISTS %I SCHEMA public', e);
      EXCEPTION WHEN insufficient_privilege OR duplicate_object THEN NULL;
      END;
    END IF;
  END LOOP;
END $f$"""


def install(cursor, schema: str = COMPAT_SCHEMA, nls_date_format: str = "DD-MON-RR") -> List[str]:
    """Install the pack into ``schema`` (created if missing); returns the
    statements that failed (each as "statement head: error"), so one failure
    never stops the rest. Pass the source's NLS_DATE_FORMAT
    (``source_nls_date_format``)."""
    failed = []
    cursor.execute(f'CREATE SCHEMA IF NOT EXISTS "{schema}"')
    for st in [_EXTENSIONS] + statements(schema, nls_date_format):
        try:
            cursor.execute("SAVEPOINT compat")
            cursor.execute(st)
            cursor.execute("RELEASE SAVEPOINT compat")
        except Exception as exc:
            cursor.execute("ROLLBACK TO SAVEPOINT compat")
            failed.append(f"{st.splitlines()[0][:80]}: {str(exc).splitlines()[0]}")
    return failed


#: Oracle packages whose PostgreSQL version lives in its own schema, installed
#: only when converted code uses it: (pattern, schema, a function it defines).
def _lazy(name):
    def run(cursor):
        from schema import compat_packages
        return getattr(compat_packages, name)(cursor)
    return run


_PACKAGES = {
    "pipe": (r"\bdbms_pipe\s*\.", "dbms_pipe", "receive_message", install_dbms_pipe),
    "alert": (r"\bdbms_alert\s*\.", "dbms_alert", "waitone", install_dbms_alert),
    "aq": (r"\bdbms_aq(?:adm)?\s*\.", "dbms_aq", "dequeue", install_dbms_aq),
    # schema/compat_packages.py
    "sql": (r"\bdbms_sql\s*\.", "dbms_sql", "describe_columns2", _lazy("install_dbms_sql")),
    "xmlgen": (r"\bdbms_xmlgen\s*\.", "dbms_xmlgen", "getxml", _lazy("install_dbms_xmlgen")),
    "file": (r"\butl_file\s*\.", "utl_file", "fopen", _lazy("install_utl_file")),
    "smtp": (r"\butl_smtp\s*\.", "utl_smtp", "open_connection", _lazy("install_utl_smtp")),
    "http": (r"\butl_http\s*\.", "utl_http", "begin_request", _lazy("install_utl_http")),
    "parallel": (r"\bdbms_parallel_execute\s*\.", "dbms_parallel_execute", "run_task",
                 _lazy("install_dbms_parallel_execute")),
}


def ensure_packages(cursor, sql: str) -> List[str]:
    """Install DBMS_PIPE / DBMS_ALERT / DBMS_AQ support if ``sql`` (converted
    code) uses it and the target does not have it yet (from orafce or an
    earlier call). Call before creating the routine: PL/pgSQL resolves the
    dbms_aq record types when the function is created. Returns failures."""
    failed: List[str] = []
    for pattern, schema, marker, installer in _PACKAGES.values():
        if not re.search(pattern, sql or "", re.IGNORECASE):
            continue
        cursor.execute("SELECT EXISTS (SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace "
                       "WHERE n.nspname = %s AND p.proname = %s)", (schema, marker))
        if not cursor.fetchone()[0]:
            failed += installer(cursor)
    return failed


def install_all_packages(cursor) -> List[str]:
    """Every package schema (catalog checks, tests)."""
    return install_dbms_pipe(cursor) + install_dbms_alert(cursor) + install_dbms_aq(cursor)
