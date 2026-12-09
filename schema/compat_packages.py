"""
Oracle-supplied packages that converted code calls at run time, emulated in
schemas of their own names — installed only when converted code uses them
(compat_pack.ensure_packages), like DBMS_PIPE / DBMS_ALERT / DBMS_AQ.

* ``dbms_sql``    — method-4 dynamic SQL: OPEN_CURSOR, PARSE, BIND_VARIABLE,
  DESCRIBE_COLUMNS[2], DEFINE_COLUMN, EXECUTE, FETCH_ROWS, COLUMN_VALUE,
  VARIABLE_VALUE, IS_OPEN, CLOSE_CURSOR, LAST_ROW_COUNT. A cursor's state
  lives in a session temporary table; binds are inlined as literals
  (quote_nullable) — the number of binds is only known at run time — and a
  query's rows are read when it executes (as json, which keeps column order).
  Used where the converter's static rewrite (schema/dbms_sql.py) cannot be
  exact: a column list only known at run time.
* ``dbms_xmlgen``  — NEWCONTEXT, SETBINDVALUE, SETROWSETTAG, SETROWTAG,
  SETNULLHANDLING, SETMAXROWS, GETXML, GETNUMROWSPROCESSED, CLOSECONTEXT, over
  query_to_xml, with Oracle's ROWSET/ROW element names.
* ``utl_file``     — FOPEN / PUT / PUT_LINE / NEW_LINE / PUTF / GET_LINE /
  FFLUSH / FCLOSE / FCLOSE_ALL / IS_OPEN / FREMOVE / FRENAME / FCOPY.
  Directory objects map to server paths in ``utl_file.directories``
  (filled from the source's ALL_DIRECTORIES; adjust the paths for the
  target host). Writes are buffered per handle and written at FFLUSH /
  FCLOSE with lo_export (exact bytes); reads use pg_read_file. Needs the
  pg_write_server_files / pg_read_server_files roles (or superuser).
  Errors carry SQLSTATEs the converter maps UTL_FILE's exceptions to.
* ``utl_smtp``     — the SMTP conversation is recorded; QUIT queues the
  finished message in ``utl_smtp.outbox`` (PostgreSQL cannot open a socket):
  a sender process delivers the outbox. Mail becomes transactional — it
  leaves only if the transaction commits.
* ``utl_http``     — BEGIN_REQUEST / SET_HEADER / WRITE_TEXT / GET_RESPONSE /
  READ_TEXT / READ_LINE / END_RESPONSE / END_REQUEST. A real HTTP call through
  PL/Python (plpython3u) when the server has it; without it GET_RESPONSE
  raises UH001 saying so.
"""
from __future__ import annotations

from typing import List

# SQLSTATEs raised by the emulations; the transpiler maps the packages'
# named exceptions to these (UTL_FILE.INVALID_PATH → SQLSTATE 'UF001', ...).
EXCEPTION_CODES = {
    "UTL_FILE.INVALID_PATH": "UF001", "UTL_FILE.INVALID_MODE": "UF002",
    "UTL_FILE.INVALID_FILEHANDLE": "UF003", "UTL_FILE.INVALID_OPERATION": "UF004",
    "UTL_FILE.READ_ERROR": "UF005", "UTL_FILE.WRITE_ERROR": "UF006", "UTL_FILE.INTERNAL_ERROR": "UF007",
    "UTL_FILE.INVALID_FILENAME": "UF008", "UTL_FILE.ACCESS_DENIED": "UF009",
    "UTL_FILE.INVALID_MAXLINESIZE": "UF010", "UTL_FILE.FILE_OPEN": "UF011",
    "UTL_SMTP.TRANSIENT_ERROR": "US001", "UTL_SMTP.PERMANENT_ERROR": "US002", "UTL_SMTP.INVALID_OPERATION": "US003",
    "UTL_HTTP.END_OF_BODY": "UH002", "UTL_HTTP.REQUEST_FAILED": "UH001", "UTL_HTTP.TRANSFER_TIMEOUT": "UH003",
    "UTL_HTTP.HTTP_SERVER_ERROR": "UH004", "UTL_HTTP.HTTP_CLIENT_ERROR": "UH005",
    "UTL_HTTP.TOO_MANY_REQUESTS": "UH006", "UTL_HTTP.BAD_ARGUMENT": "UH007",
}

DBMS_SQL_SQL: List[str] = [
    "CREATE SCHEMA IF NOT EXISTS dbms_sql",
    """DO $f$ BEGIN
  CREATE TYPE dbms_sql.desc_rec AS (col_type int, col_max_len int, col_name text, col_name_len int,
    col_schema_name text, col_schema_name_len int, col_precision int, col_scale int, col_charsetid int,
    col_charsetform int, col_null_ok boolean);
EXCEPTION WHEN duplicate_object THEN NULL; END $f$""",
    """DO $f$ BEGIN
  CREATE DOMAIN dbms_sql.desc_rec2 AS dbms_sql.desc_rec;
EXCEPTION WHEN duplicate_object THEN NULL; END $f$""",
    """DO $f$ BEGIN
  CREATE DOMAIN dbms_sql.desc_rec3 AS dbms_sql.desc_rec;
EXCEPTION WHEN duplicate_object THEN NULL; END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql._sid() RETURNS text LANGUAGE sql VOLATILE AS $f$
  SELECT coalesce(nullif(current_setting('dbm.session_key', true), ''),
                  set_config('dbm.session_key', gen_random_uuid()::text, false)) $f$""",
    """CREATE UNLOGGED TABLE IF NOT EXISTS dbms_sql.cursors (
    sid text NOT NULL DEFAULT dbms_sql._sid(), created_at timestamptz NOT NULL DEFAULT now(),
    id int NOT NULL, stmt text, binds jsonb NOT NULL DEFAULT '{}', rows json,
    pos int NOT NULL DEFAULT 0, last_count int NOT NULL DEFAULT 0,
    PRIMARY KEY (sid, id))""",
    """CREATE OR REPLACE FUNCTION dbms_sql._state() RETURNS void LANGUAGE sql AS $f$
  DELETE FROM dbms_sql.cursors WHERE sid = dbms_sql._sid() AND sid = dbms_sql._sid() AND created_at < now() - interval '1 day' $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.open_cursor() RETURNS int LANGUAGE plpgsql AS $f$
DECLARE c int;
BEGIN
  PERFORM dbms_sql._state();
  SELECT coalesce(max(id), 0) + 1 INTO c FROM dbms_sql.cursors WHERE sid = dbms_sql._sid();
  INSERT INTO dbms_sql.cursors (id) VALUES (c);
  RETURN c;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.open_cursor(security_level int) RETURNS int LANGUAGE sql AS $f$
  SELECT dbms_sql.open_cursor() $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.is_open(c int) RETURNS boolean LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM dbms_sql._state();
  RETURN EXISTS (SELECT 1 FROM dbms_sql.cursors WHERE sid = dbms_sql._sid() AND sid = dbms_sql._sid() AND id = c);
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql._cur(c int) RETURNS dbms_sql.cursors LANGUAGE plpgsql AS $f$
DECLARE r dbms_sql.cursors;
BEGIN
  SELECT * INTO r FROM dbms_sql.cursors WHERE sid = dbms_sql._sid() AND id = c;
  IF NOT FOUND THEN
    RAISE EXCEPTION 'ORA-29471: DBMS_SQL access denied (invalid cursor %)', c USING ERRCODE = 'UD471';
  END IF;
  RETURN r;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.parse(c int, stmt text, language_flag int DEFAULT 1) RETURNS void
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM dbms_sql._state();
  PERFORM dbms_sql._cur(c);
  stmt := regexp_replace(stmt, ';\\s*$', '');
  UPDATE dbms_sql.cursors SET stmt = parse.stmt, binds = '{}', rows = NULL, pos = 0 WHERE sid = dbms_sql._sid() AND id = c;
  IF stmt ~* '^\\s*(CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|COMMENT|RENAME)\\M' THEN
    EXECUTE stmt;                       -- Oracle runs DDL at PARSE
  END IF;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.bind_variable(c int, name text, value anyelement) RETURNS void
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM dbms_sql._cur(c);
  UPDATE dbms_sql.cursors SET binds = binds || jsonb_build_object(lower(ltrim(name, ':')), value::text)
   WHERE sid = dbms_sql._sid() AND id = c;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.bind_variable(c int, name text, value anyelement, out_value_size int)
RETURNS void LANGUAGE sql AS $f$ SELECT dbms_sql.bind_variable(c, name, value) $f$""",
    # the statement with each :name replaced by its bound value as a literal
    """CREATE OR REPLACE FUNCTION dbms_sql._inline(stmt text, binds jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE out text := ''; i int := 1; n int := length(stmt); ch text; j int; w text;
BEGIN
  WHILE i <= n LOOP
    ch := substr(stmt, i, 1);
    IF ch = '''' OR ch = '"' THEN
      j := i + 1;
      LOOP
        EXIT WHEN j > n;
        IF substr(stmt, j, 1) = ch THEN EXIT WHEN substr(stmt, j + 1, 1) <> ch; j := j + 1; END IF;
        j := j + 1;
      END LOOP;
      out := out || substr(stmt, i, j - i + 1); i := j + 1;
    ELSIF ch = ':' AND substr(stmt, i + 1, 1) = ':' THEN
      out := out || '::'; i := i + 2;
    ELSIF ch = ':' AND substr(stmt, i + 1, 1) ~ '[A-Za-z0-9_]' THEN
      w := substring(substr(stmt, i + 1) FROM '^[A-Za-z0-9_$#]+');
      out := out || CASE WHEN binds ? lower(w) THEN quote_nullable(binds ->> lower(w)) ELSE ':' || w END;
      i := i + 1 + length(w);
    ELSE
      out := out || ch; i := i + 1;
    END IF;
  END LOOP;
  RETURN out;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql._oracle_type(t oid) RETURNS int LANGUAGE sql IMMUTABLE AS $f$
  SELECT CASE
    WHEN t IN ('numeric'::regtype, 'int2'::regtype, 'int4'::regtype, 'int8'::regtype,
               'float4'::regtype, 'float8'::regtype) THEN 2
    WHEN t IN ('timestamp'::regtype, 'date'::regtype) THEN 12
    WHEN t = 'timestamptz'::regtype THEN 181
    WHEN t = 'bytea'::regtype THEN 23
    WHEN t = 'bpchar'::regtype THEN 96
    WHEN t = 'text'::regtype THEN 112
    ELSE 1 END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.describe_columns2(c int, OUT col_cnt int, OUT desc_t dbms_sql.desc_rec[])
LANGUAGE plpgsql AS $f$
DECLARE r dbms_sql.cursors := dbms_sql._cur(c); tmp text := '__dbms_sql_desc_' || c;
BEGIN
  EXECUTE format('DROP TABLE IF EXISTS pg_temp.%I', tmp);
  EXECUTE format('CREATE TEMP TABLE %I AS SELECT * FROM (%s) q WITH NO DATA', tmp,
                 dbms_sql._inline(r.stmt, r.binds));
  SELECT count(*), array_agg(ROW(dbms_sql._oracle_type(a.atttypid),
           CASE WHEN a.atttypmod > 4 THEN a.atttypmod - 4 ELSE 4000 END,
           upper(a.attname), length(a.attname), NULL, 0,
           CASE WHEN a.atttypid = 'numeric'::regtype AND a.atttypmod > 4 THEN ((a.atttypmod - 4) >> 16) END,
           CASE WHEN a.atttypid = 'numeric'::regtype AND a.atttypmod > 4 THEN ((a.atttypmod - 4) & 65535) END,
           0, 0, NOT a.attnotnull)::dbms_sql.desc_rec ORDER BY a.attnum)
    INTO col_cnt, desc_t
    FROM pg_attribute a
   WHERE a.attrelid = ('pg_temp.' || quote_ident(tmp))::regclass AND a.attnum > 0 AND NOT a.attisdropped;
  EXECUTE format('DROP TABLE IF EXISTS pg_temp.%I', tmp);
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.describe_columns(c int, OUT col_cnt int, OUT desc_t dbms_sql.desc_rec[])
LANGUAGE sql AS $f$ SELECT * FROM dbms_sql.describe_columns2(c) $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.describe_columns3(c int, OUT col_cnt int, OUT desc_t dbms_sql.desc_rec[])
LANGUAGE sql AS $f$ SELECT * FROM dbms_sql.describe_columns2(c) $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.define_column(c int, pos int, col anyelement) RETURNS void
LANGUAGE sql AS $f$ SELECT NULL::void $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.define_column(c int, pos int, col anyelement, col_size int) RETURNS void
LANGUAGE sql AS $f$ SELECT NULL::void $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.execute(c int) RETURNS int LANGUAGE plpgsql AS $f$
DECLARE r dbms_sql.cursors := dbms_sql._cur(c); s text; n int := 0; js json;
BEGIN
  s := dbms_sql._inline(r.stmt, r.binds);
  IF s ~* '^\\s*(SELECT|WITH|VALUES|TABLE)\\M' THEN
    EXECUTE format('SELECT coalesce(json_agg(q), ''[]''::json) FROM (%s) q', s) INTO js;
    UPDATE dbms_sql.cursors SET rows = js, pos = 0, last_count = 0 WHERE sid = dbms_sql._sid() AND id = c;
    RETURN 0;
  ELSIF s ~* '^\\s*(CREATE|ALTER|DROP|TRUNCATE|GRANT|REVOKE|COMMENT|RENAME)\\M' THEN
    RETURN 0;                                  -- already run at PARSE
  END IF;
  EXECUTE s;
  GET DIAGNOSTICS n = ROW_COUNT;
  UPDATE dbms_sql.cursors SET last_count = n WHERE sid = dbms_sql._sid() AND id = c;
  RETURN n;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.fetch_rows(c int) RETURNS int LANGUAGE plpgsql AS $f$
DECLARE r dbms_sql.cursors := dbms_sql._cur(c);
BEGIN
  IF r.rows IS NULL OR r.pos >= json_array_length(r.rows) THEN RETURN 0; END IF;
  UPDATE dbms_sql.cursors SET pos = pos + 1, last_count = last_count + 1 WHERE sid = dbms_sql._sid() AND id = c;
  RETURN 1;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.execute_and_fetch(c int, exact boolean DEFAULT false) RETURNS int
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM dbms_sql.execute(c);
  RETURN dbms_sql.fetch_rows(c);
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.column_value(c int, pos int, value anyelement) RETURNS anyelement
LANGUAGE plpgsql AS $f$
DECLARE r dbms_sql.cursors := dbms_sql._cur(c); txt text;
BEGIN
  IF r.pos < 1 THEN
    RAISE EXCEPTION 'ORA-01002: fetch out of sequence' USING ERRCODE = 'UD002';
  END IF;
  SELECT e.value INTO txt FROM json_each_text(r.rows -> (r.pos - 1)) WITH ORDINALITY e(key, value, n)
   WHERE e.n = pos;
  IF txt IS NULL THEN RETURN NULL; END IF;
  EXECUTE format('SELECT %L::%s', txt, pg_typeof(value)) INTO value;
  RETURN value;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.variable_value(c int, name text, value anyelement) RETURNS anyelement
LANGUAGE plpgsql AS $f$
DECLARE r dbms_sql.cursors := dbms_sql._cur(c); txt text := r.binds ->> lower(ltrim(name, ':'));
BEGIN
  IF txt IS NULL THEN RETURN NULL; END IF;
  EXECUTE format('SELECT %L::%s', txt, pg_typeof(value)) INTO value;
  RETURN value;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.last_row_count() RETURNS int LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM dbms_sql._state();
  RETURN coalesce((SELECT last_count FROM dbms_sql.cursors WHERE sid = dbms_sql._sid() ORDER BY id DESC LIMIT 1), 0);
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_sql.close_cursor(c int) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM dbms_sql._state();
  DELETE FROM dbms_sql.cursors WHERE sid = dbms_sql._sid() AND sid = dbms_sql._sid() AND id = c;
END $f$""",
]

DBMS_XMLGEN_SQL: List[str] = [
    "CREATE SCHEMA IF NOT EXISTS dbms_xmlgen",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen._sid() RETURNS text LANGUAGE sql VOLATILE AS $f$
  SELECT coalesce(nullif(current_setting('dbm.session_key', true), ''),
                  set_config('dbm.session_key', gen_random_uuid()::text, false)) $f$""",
    """CREATE UNLOGGED TABLE IF NOT EXISTS dbms_xmlgen.contexts (
    sid text NOT NULL DEFAULT dbms_xmlgen._sid(), created_at timestamptz NOT NULL DEFAULT now(),
    id int NOT NULL, query text, binds jsonb NOT NULL DEFAULT '{}', rowset_tag text DEFAULT 'ROWSET',
    row_tag text DEFAULT 'ROW', null_handling int NOT NULL DEFAULT 0, max_rows int, processed int DEFAULT 0,
    PRIMARY KEY (sid, id))""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen._state() RETURNS void LANGUAGE sql AS $f$
  DELETE FROM dbms_xmlgen.contexts WHERE sid = dbms_xmlgen._sid() AND sid = dbms_xmlgen._sid() AND created_at < now() - interval '1 day' $f$""",
    # NULL handling constants: DROP_NULLS 0, NULL_ATTR 1, EMPTY_TAG 2
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.newcontext(query text) RETURNS int LANGUAGE plpgsql AS $f$
DECLARE c int;
BEGIN
  PERFORM dbms_xmlgen._state();
  SELECT coalesce(max(id), 0) + 1 INTO c FROM dbms_xmlgen.contexts WHERE sid = dbms_xmlgen._sid();
  INSERT INTO dbms_xmlgen.contexts (id, query) VALUES (c, regexp_replace(query, ';\\s*$', ''));
  RETURN c;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.setbindvalue(ctx int, bindname text, bindvalue text) RETURNS void
LANGUAGE sql AS $f$
  UPDATE dbms_xmlgen.contexts SET binds = binds || jsonb_build_object(lower(ltrim(bindname, ':')), bindvalue)
   WHERE sid = dbms_xmlgen._sid() AND id = ctx $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.setrowsettag(ctx int, tag text) RETURNS void LANGUAGE sql AS $f$
  UPDATE dbms_xmlgen.contexts SET rowset_tag = tag WHERE sid = dbms_xmlgen._sid() AND id = ctx $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.setrowtag(ctx int, tag text) RETURNS void LANGUAGE sql AS $f$
  UPDATE dbms_xmlgen.contexts SET row_tag = tag WHERE sid = dbms_xmlgen._sid() AND id = ctx $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.setnullhandling(ctx int, flag int) RETURNS void LANGUAGE sql AS $f$
  UPDATE dbms_xmlgen.contexts SET null_handling = flag WHERE sid = dbms_xmlgen._sid() AND id = ctx $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.setmaxrows(ctx int, maxrows int) RETURNS void LANGUAGE sql AS $f$
  UPDATE dbms_xmlgen.contexts SET max_rows = maxrows WHERE sid = dbms_xmlgen._sid() AND id = ctx $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.getnumrowsprocessed(ctx int) RETURNS int LANGUAGE sql AS $f$
  SELECT processed FROM dbms_xmlgen.contexts WHERE sid = dbms_xmlgen._sid() AND id = ctx $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.closecontext(ctx int) RETURNS void LANGUAGE sql AS $f$
  DELETE FROM dbms_xmlgen.contexts WHERE sid = dbms_xmlgen._sid() AND sid = dbms_xmlgen._sid() AND id = ctx $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen._binds(stmt text, binds jsonb) RETURNS text
LANGUAGE plpgsql IMMUTABLE AS $f$
DECLARE k text;
BEGIN
  FOR k IN SELECT jsonb_object_keys(binds) LOOP
    stmt := regexp_replace(stmt, ':' || k || '\\M', quote_nullable(binds ->> k), 'gi');
  END LOOP;
  RETURN stmt;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.getxml(ctx int, dtdorschema int DEFAULT 0) RETURNS text
LANGUAGE plpgsql AS $f$
DECLARE c dbms_xmlgen.contexts; q text; x text; n int;
BEGIN
  PERFORM dbms_xmlgen._state();
  SELECT * INTO c FROM dbms_xmlgen.contexts WHERE sid = dbms_xmlgen._sid() AND id = ctx;
  q := dbms_xmlgen._binds(c.query, c.binds);
  IF c.max_rows IS NOT NULL THEN q := format('SELECT * FROM (%s) q LIMIT %s', q, c.max_rows); END IF;
  EXECUTE format('SELECT count(*) FROM (%s) q', q) INTO n;
  UPDATE dbms_xmlgen.contexts SET processed = n WHERE sid = dbms_xmlgen._sid() AND id = ctx;
  IF n = 0 THEN RETURN NULL; END IF;              -- Oracle returns NULL for no rows
  x := query_to_xml(q, c.null_handling <> 0, false, '')::text;
  x := regexp_replace(x, '^<table[^>]*>', '<' || c.rowset_tag || '>');
  x := regexp_replace(x, '</table>\\s*$', '</' || c.rowset_tag || '>');
  x := regexp_replace(x, '<row>', '<' || c.row_tag || '>', 'g');
  x := regexp_replace(x, '</row>', '</' || c.row_tag || '>', 'g');
  IF c.null_handling = 2 THEN                     -- EMPTY_TAG: <col/>
    x := regexp_replace(x, ' xsi:nil="true"', '', 'g');
  END IF;
  RETURN '<?xml version="1.0"?>' || chr(10) || x;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_xmlgen.getxml(query text) RETURNS text LANGUAGE plpgsql AS $f$
DECLARE c int := dbms_xmlgen.newcontext(query); x text;
BEGIN
  x := dbms_xmlgen.getxml(c);
  PERFORM dbms_xmlgen.closecontext(c);
  RETURN x;
END $f$""",
]

UTL_FILE_SQL: List[str] = [
    "CREATE SCHEMA IF NOT EXISTS utl_file",
    "CREATE TABLE IF NOT EXISTS utl_file.directories (name text PRIMARY KEY, path text NOT NULL)",
    """DO $f$ BEGIN
  CREATE TYPE utl_file.file_type AS (id int, datatype int, byte_mode boolean);
EXCEPTION WHEN duplicate_object THEN NULL; END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file._sid() RETURNS text LANGUAGE sql VOLATILE AS $f$
  SELECT coalesce(nullif(current_setting('dbm.session_key', true), ''),
                  set_config('dbm.session_key', gen_random_uuid()::text, false)) $f$""",
    """CREATE UNLOGGED TABLE IF NOT EXISTS utl_file.handles (
    sid text NOT NULL DEFAULT utl_file._sid(), created_at timestamptz NOT NULL DEFAULT now(),
    id int NOT NULL, path text NOT NULL, mode text NOT NULL, buf text NOT NULL DEFAULT '',
    lines text[], line_no int NOT NULL DEFAULT 0,
    PRIMARY KEY (sid, id))""",
    """CREATE OR REPLACE FUNCTION utl_file._state() RETURNS void LANGUAGE sql AS $f$
  DELETE FROM utl_file.handles WHERE sid = utl_file._sid() AND sid = utl_file._sid() AND created_at < now() - interval '1 day' $f$""",
    """CREATE OR REPLACE FUNCTION utl_file._path(location text, filename text) RETURNS text
LANGUAGE plpgsql STABLE AS $f$
DECLARE p text;
BEGIN
  SELECT path INTO p FROM utl_file.directories WHERE upper(name) = upper(location);
  IF p IS NULL THEN
    IF location ~ '^(/|[A-Za-z]:)' THEN p := location;   -- a path given directly (old UTL_FILE_DIR style)
    ELSE
      RAISE EXCEPTION 'ORA-29280: invalid directory object %', location USING ERRCODE = 'UF001';
    END IF;
  END IF;
  IF filename ~ '[\\\\/]' THEN
    RAISE EXCEPTION 'ORA-29288: invalid file name %', filename USING ERRCODE = 'UF008';
  END IF;
  RETURN rtrim(p, '/\\') || '/' || filename;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.fopen(location text, filename text, open_mode text,
    max_linesize int DEFAULT 1024) RETURNS utl_file.file_type LANGUAGE plpgsql AS $f$
DECLARE h int; p text := utl_file._path(location, filename); m text := lower(open_mode); content text;
BEGIN
  PERFORM utl_file._state();
  IF m NOT IN ('r', 'w', 'a', 'rb', 'wb', 'ab') THEN
    RAISE EXCEPTION 'ORA-29281: invalid mode %', open_mode USING ERRCODE = 'UF002';
  END IF;
  SELECT coalesce(max(id), 0) + 1 INTO h FROM utl_file.handles WHERE sid = utl_file._sid();
  IF m LIKE 'r%' THEN
    BEGIN
      content := pg_read_file(p);
    EXCEPTION WHEN OTHERS THEN
      RAISE EXCEPTION 'ORA-29283: invalid file operation: %', SQLERRM USING ERRCODE = 'UF004';
    END;
    INSERT INTO utl_file.handles (id, path, mode, lines)
    VALUES (h, p, m, string_to_array(regexp_replace(content, E'\\n$', ''), E'\\n'));
  ELSE
    IF m LIKE 'a%' THEN
      BEGIN content := pg_read_file(p); EXCEPTION WHEN OTHERS THEN content := ''; END;
    END IF;
    INSERT INTO utl_file.handles (id, path, mode, buf) VALUES (h, p, m, coalesce(content, ''));
  END IF;
  RETURN ROW(h, 1, m LIKE '%b')::utl_file.file_type;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.is_open(file utl_file.file_type) RETURNS boolean
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_file._state();
  RETURN file IS NOT NULL AND EXISTS (SELECT 1 FROM utl_file.handles WHERE sid = utl_file._sid() AND id = (file).id);
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file._check(file utl_file.file_type, writing boolean) RETURNS void
LANGUAGE plpgsql AS $f$
DECLARE m text;
BEGIN
  PERFORM utl_file._state();
  SELECT mode INTO m FROM utl_file.handles WHERE sid = utl_file._sid() AND id = (file).id;
  IF m IS NULL THEN
    RAISE EXCEPTION 'ORA-29282: invalid file ID' USING ERRCODE = 'UF003';
  ELSIF writing AND m LIKE 'r%' OR NOT writing AND m NOT LIKE 'r%' THEN
    RAISE EXCEPTION 'ORA-29283: invalid file operation' USING ERRCODE = 'UF004';
  END IF;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.put(file utl_file.file_type, buffer text) RETURNS void
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_file._check(file, true);
  UPDATE utl_file.handles SET buf = buf || coalesce(buffer, '') WHERE sid = utl_file._sid() AND id = (file).id;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.put_line(file utl_file.file_type, buffer text, autoflush boolean DEFAULT false)
RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_file.put(file, coalesce(buffer, '') || E'\\n');
  IF autoflush THEN PERFORM utl_file.fflush(file); END IF;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.new_line(file utl_file.file_type, lines int DEFAULT 1) RETURNS void
LANGUAGE sql AS $f$ SELECT utl_file.put(file, repeat(E'\\n', lines)) $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.putf(file utl_file.file_type, format text, arg1 text DEFAULT NULL,
    arg2 text DEFAULT NULL, arg3 text DEFAULT NULL, arg4 text DEFAULT NULL, arg5 text DEFAULT NULL)
RETURNS void LANGUAGE plpgsql AS $f$
DECLARE s text := replace(format, '\\n', E'\\n'); a text[] := ARRAY[arg1, arg2, arg3, arg4, arg5]; i int := 1;
BEGIN
  WHILE position('%s' IN s) > 0 AND i <= 5 LOOP
    s := overlay(s placing coalesce(a[i], '') from position('%s' IN s) for 2);
    i := i + 1;
  END LOOP;
  PERFORM utl_file.put(file, replace(s, '%s', ''));
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.fflush(file utl_file.file_type) RETURNS void
LANGUAGE plpgsql AS $f$
DECLARE h utl_file.handles; lo oid;
BEGIN
  PERFORM utl_file._check(file, true);
  SELECT * INTO h FROM utl_file.handles WHERE sid = utl_file._sid() AND id = (file).id;
  BEGIN
    lo := lo_from_bytea(0, convert_to(h.buf, 'UTF8'));
    PERFORM lo_export(lo, h.path);
    PERFORM lo_unlink(lo);
  EXCEPTION WHEN OTHERS THEN
    RAISE EXCEPTION 'ORA-29285: file write error: %', SQLERRM USING ERRCODE = 'UF006';
  END;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.get_line(file utl_file.file_type, OUT buffer text, len int DEFAULT NULL)
LANGUAGE plpgsql AS $f$
DECLARE h utl_file.handles;
BEGIN
  PERFORM utl_file._check(file, false);
  SELECT * INTO h FROM utl_file.handles WHERE sid = utl_file._sid() AND id = (file).id;
  IF h.line_no >= coalesce(cardinality(h.lines), 0) THEN
    RAISE EXCEPTION 'no data found' USING ERRCODE = 'P0002';
  END IF;
  buffer := h.lines[h.line_no + 1];
  IF len IS NOT NULL THEN buffer := left(buffer, len); END IF;
  UPDATE utl_file.handles SET line_no = line_no + 1 WHERE sid = utl_file._sid() AND id = (file).id;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.fclose(file utl_file.file_type) RETURNS void LANGUAGE plpgsql AS $f$
DECLARE m text;
BEGIN
  PERFORM utl_file._state();
  SELECT mode INTO m FROM utl_file.handles WHERE sid = utl_file._sid() AND id = (file).id;
  IF m IS NULL THEN RETURN; END IF;
  IF m NOT LIKE 'r%' THEN PERFORM utl_file.fflush(file); END IF;
  DELETE FROM utl_file.handles WHERE sid = utl_file._sid() AND sid = utl_file._sid() AND id = (file).id;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.fclose_all() RETURNS void LANGUAGE plpgsql AS $f$
DECLARE h int;
BEGIN
  PERFORM utl_file._state();
  FOR h IN SELECT id FROM utl_file.handles WHERE sid = utl_file._sid() LOOP
    PERFORM utl_file.fclose(ROW(h, 1, false)::utl_file.file_type);
  END LOOP;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.fremove(location text, filename text) RETURNS void
LANGUAGE plpgsql AS $f$
DECLARE lo oid;
BEGIN
  -- no portable unlink in core PostgreSQL: the file is emptied
  lo := lo_from_bytea(0, ''::bytea);
  PERFORM lo_export(lo, utl_file._path(location, filename));
  PERFORM lo_unlink(lo);
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.fcopy(src_location text, src_filename text, dest_location text,
    dest_filename text, start_line int DEFAULT 1, end_line int DEFAULT NULL) RETURNS void
LANGUAGE plpgsql AS $f$
DECLARE l text[]; lo oid;
BEGIN
  l := string_to_array(pg_read_file(utl_file._path(src_location, src_filename)), E'\\n');
  l := l[start_line:coalesce(end_line, cardinality(l))];
  lo := lo_from_bytea(0, convert_to(array_to_string(l, E'\\n'), 'UTF8'));
  PERFORM lo_export(lo, utl_file._path(dest_location, dest_filename));
  PERFORM lo_unlink(lo);
END $f$""",
    # BFILE: a locator 'DIRECTORY|file name' (BFILENAME), read-only, resolved
    # through utl_file.directories like UTL_FILE's directory objects.
    """CREATE OR REPLACE FUNCTION utl_file.bfile_path(f text) RETURNS text LANGUAGE sql STABLE AS $f$
  SELECT utl_file._path(split_part(f, '|', 1), split_part(f, '|', 2)) $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.bfile_exists(f text) RETURNS int LANGUAGE plpgsql AS $f$
BEGIN
  RETURN CASE WHEN (pg_stat_file(utl_file.bfile_path(f), true)).size IS NOT NULL THEN 1 ELSE 0 END;
EXCEPTION WHEN OTHERS THEN
  RETURN 0;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.bfile_length(f text) RETURNS bigint LANGUAGE sql AS $f$
  SELECT (pg_stat_file(utl_file.bfile_path(f))).size $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.bfile_read(f text) RETURNS bytea LANGUAGE sql AS $f$
  SELECT pg_read_binary_file(utl_file.bfile_path(f)) $f$""",
    """CREATE OR REPLACE FUNCTION utl_file.frename(src_location text, src_filename text, dest_location text,
    dest_filename text, overwrite boolean DEFAULT false) RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_file.fcopy(src_location, src_filename, dest_location, dest_filename);
  PERFORM utl_file.fremove(src_location, src_filename);
END $f$""",
]

UTL_SMTP_SQL: List[str] = [
    "CREATE SCHEMA IF NOT EXISTS utl_smtp",
    """CREATE TABLE IF NOT EXISTS utl_smtp.outbox (
    id bigserial PRIMARY KEY, host text, port int, sender text, recipients text[], data text,
    queued_at timestamptz NOT NULL DEFAULT now(), sent_at timestamptz, status text NOT NULL DEFAULT 'QUEUED',
    error text)""",
    """DO $f$ BEGIN
  CREATE TYPE utl_smtp.connection AS (id int, host text, port int, tx_timeout int);
EXCEPTION WHEN duplicate_object THEN NULL; END $f$""",
    """DO $f$ BEGIN
  CREATE TYPE utl_smtp.reply AS (code int, text text);
EXCEPTION WHEN duplicate_object THEN NULL; END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp._sid() RETURNS text LANGUAGE sql VOLATILE AS $f$
  SELECT coalesce(nullif(current_setting('dbm.session_key', true), ''),
                  set_config('dbm.session_key', gen_random_uuid()::text, false)) $f$""",
    """CREATE UNLOGGED TABLE IF NOT EXISTS utl_smtp.sessions (
    sid text NOT NULL DEFAULT utl_smtp._sid(), created_at timestamptz NOT NULL DEFAULT now(),
    id int NOT NULL, host text, port int, sender text, recipients text[] NOT NULL DEFAULT '{}',
    data text NOT NULL DEFAULT '', in_data boolean NOT NULL DEFAULT false,
    PRIMARY KEY (sid, id))""",
    """CREATE OR REPLACE FUNCTION utl_smtp._state() RETURNS void LANGUAGE sql AS $f$
  DELETE FROM utl_smtp.sessions WHERE sid = utl_smtp._sid() AND sid = utl_smtp._sid() AND created_at < now() - interval '1 day' $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.open_connection(host text, port int DEFAULT 25, tx_timeout int DEFAULT NULL)
RETURNS utl_smtp.connection LANGUAGE plpgsql AS $f$
DECLARE c int;
BEGIN
  PERFORM utl_smtp._state();
  SELECT coalesce(max(id), 0) + 1 INTO c FROM utl_smtp.sessions WHERE sid = utl_smtp._sid();
  INSERT INTO utl_smtp.sessions (id, host, port) VALUES (c, host, port);
  RETURN ROW(c, host, port, tx_timeout)::utl_smtp.connection;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp._ok(c utl_smtp.connection, code int DEFAULT 250) RETURNS utl_smtp.reply
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_smtp._state();
  IF NOT EXISTS (SELECT 1 FROM utl_smtp.sessions WHERE sid = utl_smtp._sid() AND id = (c).id) THEN
    RAISE EXCEPTION 'ORA-29277: invalid SMTP operation' USING ERRCODE = 'US003';
  END IF;
  RETURN ROW(code, 'OK')::utl_smtp.reply;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.helo(c utl_smtp.connection, domain text) RETURNS utl_smtp.reply
LANGUAGE sql AS $f$ SELECT utl_smtp._ok(c) $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.ehlo(c utl_smtp.connection, domain text) RETURNS utl_smtp.reply
LANGUAGE sql AS $f$ SELECT utl_smtp._ok(c) $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.mail(c utl_smtp.connection, sender text, parameters text DEFAULT NULL)
RETURNS utl_smtp.reply LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_smtp._ok(c);
  UPDATE utl_smtp.sessions SET sender = mail.sender, recipients = '{}', data = '' WHERE sid = utl_smtp._sid() AND id = (c).id;
  RETURN ROW(250, 'OK')::utl_smtp.reply;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.rcpt(c utl_smtp.connection, recipient text, parameters text DEFAULT NULL)
RETURNS utl_smtp.reply LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_smtp._ok(c);
  UPDATE utl_smtp.sessions SET recipients = recipients || recipient WHERE sid = utl_smtp._sid() AND id = (c).id;
  RETURN ROW(250, 'OK')::utl_smtp.reply;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.open_data(c utl_smtp.connection) RETURNS utl_smtp.reply
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_smtp._ok(c);
  UPDATE utl_smtp.sessions SET in_data = true WHERE sid = utl_smtp._sid() AND id = (c).id;
  RETURN ROW(354, 'Start mail input')::utl_smtp.reply;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.write_data(c utl_smtp.connection, data text) RETURNS void
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_smtp._ok(c);
  UPDATE utl_smtp.sessions SET data = utl_smtp.sessions.data || coalesce(write_data.data, '') WHERE sid = utl_smtp._sid() AND id = (c).id;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.write_raw_data(c utl_smtp.connection, data bytea) RETURNS void
LANGUAGE sql AS $f$ SELECT utl_smtp.write_data(c, convert_from(data, 'UTF8')) $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.data(c utl_smtp.connection, body text) RETURNS utl_smtp.reply
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_smtp.open_data(c);
  PERFORM utl_smtp.write_data(c, body);
  RETURN utl_smtp.close_data(c);
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.close_data(c utl_smtp.connection) RETURNS utl_smtp.reply
LANGUAGE plpgsql AS $f$
DECLARE s utl_smtp.sessions;
BEGIN
  PERFORM utl_smtp._ok(c);
  SELECT * INTO s FROM utl_smtp.sessions WHERE sid = utl_smtp._sid() AND id = (c).id;
  INSERT INTO utl_smtp.outbox (host, port, sender, recipients, data)
  VALUES (s.host, s.port, s.sender, s.recipients, s.data);
  UPDATE utl_smtp.sessions SET in_data = false, data = '', recipients = '{}' WHERE sid = utl_smtp._sid() AND id = (c).id;
  RETURN ROW(250, 'Queued')::utl_smtp.reply;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.quit(c utl_smtp.connection) RETURNS utl_smtp.reply
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM utl_smtp._state();
  DELETE FROM utl_smtp.sessions WHERE sid = utl_smtp._sid() AND sid = utl_smtp._sid() AND id = (c).id;
  RETURN ROW(221, 'Bye')::utl_smtp.reply;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_smtp.close_connection(c utl_smtp.connection) RETURNS void
LANGUAGE sql AS $f$ SELECT NULL::void FROM utl_smtp.quit(c) $f$""",
]

UTL_HTTP_SQL: List[str] = [
    "CREATE SCHEMA IF NOT EXISTS utl_http",
    """DO $f$ BEGIN
  CREATE TYPE utl_http.req AS (id int, url text, method text, http_version text);
EXCEPTION WHEN duplicate_object THEN NULL; END $f$""",
    """DO $f$ BEGIN
  CREATE TYPE utl_http.resp AS (id int, status_code int, reason_phrase text, http_version text);
EXCEPTION WHEN duplicate_object THEN NULL; END $f$""",
    """CREATE OR REPLACE FUNCTION utl_http._sid() RETURNS text LANGUAGE sql VOLATILE AS $f$
  SELECT coalesce(nullif(current_setting('dbm.session_key', true), ''),
                  set_config('dbm.session_key', gen_random_uuid()::text, false)) $f$""",
    """CREATE UNLOGGED TABLE IF NOT EXISTS utl_http.requests (
    sid text NOT NULL DEFAULT utl_http._sid(), created_at timestamptz NOT NULL DEFAULT now(),
    id int NOT NULL, url text, method text, headers jsonb NOT NULL DEFAULT '{}', body text NOT NULL DEFAULT '',
    status int, reason text, resp_body text, pos int NOT NULL DEFAULT 0,
    PRIMARY KEY (sid, id))""",
    """CREATE OR REPLACE FUNCTION utl_http._state() RETURNS void LANGUAGE sql AS $f$
  DELETE FROM utl_http.requests WHERE sid = utl_http._sid() AND sid = utl_http._sid() AND created_at < now() - interval '1 day' $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.begin_request(url text, method text DEFAULT 'GET',
    http_version text DEFAULT 'HTTP/1.1', request_context int DEFAULT NULL, https_host text DEFAULT NULL)
RETURNS utl_http.req LANGUAGE plpgsql AS $f$
DECLARE r int;
BEGIN
  PERFORM utl_http._state();
  SELECT coalesce(max(id), 0) + 1 INTO r FROM utl_http.requests WHERE sid = utl_http._sid();
  INSERT INTO utl_http.requests (id, url, method) VALUES (r, url, upper(method));
  RETURN ROW(r, url, upper(method), http_version)::utl_http.req;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.set_header(r utl_http.req, name text, value text DEFAULT NULL)
RETURNS void LANGUAGE sql AS $f$
  UPDATE utl_http.requests SET headers = headers || jsonb_build_object(name, value) WHERE sid = utl_http._sid() AND id = (r).id $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.write_text(r utl_http.req, data text) RETURNS void LANGUAGE sql AS $f$
  UPDATE utl_http.requests SET body = body || coalesce(data, '') WHERE sid = utl_http._sid() AND id = (r).id $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.write_line(r utl_http.req, data text) RETURNS void LANGUAGE sql AS $f$
  UPDATE utl_http.requests SET body = body || coalesce(data, '') || E'\\r\\n' WHERE sid = utl_http._sid() AND id = (r).id $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.write_raw(r utl_http.req, data bytea) RETURNS void LANGUAGE sql AS $f$
  UPDATE utl_http.requests SET body = body || convert_from(data, 'UTF8') WHERE sid = utl_http._sid() AND id = (r).id $f$""",
    # the request itself: PL/Python when the server has it (see _HTTP_PY)
    """CREATE OR REPLACE FUNCTION utl_http._send(url text, method text, headers jsonb, body text,
    OUT status int, OUT reason text, OUT resp_body text) LANGUAGE plpgsql AS $f$
BEGIN
  RAISE EXCEPTION 'ORA-29273: HTTP request failed: UTL_HTTP needs PL/Python (CREATE EXTENSION plpython3u) '
                  'on this server to make HTTP calls' USING ERRCODE = 'UH001';
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.get_response(r utl_http.req, return_info_response boolean DEFAULT false)
RETURNS utl_http.resp LANGUAGE plpgsql AS $f$
DECLARE q utl_http.requests; s record;
BEGIN
  PERFORM utl_http._state();
  SELECT * INTO q FROM utl_http.requests WHERE sid = utl_http._sid() AND id = (r).id;
  SELECT * INTO s FROM utl_http._send(q.url, q.method, q.headers, q.body);
  UPDATE utl_http.requests SET status = s.status, reason = s.reason, resp_body = s.resp_body, pos = 0
   WHERE sid = utl_http._sid() AND id = (r).id;
  RETURN ROW((r).id, s.status, s.reason, (r).http_version)::utl_http.resp;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.read_text(r utl_http.resp, OUT data text, len int DEFAULT NULL)
LANGUAGE plpgsql AS $f$
DECLARE q utl_http.requests;
BEGIN
  SELECT * INTO q FROM utl_http.requests WHERE sid = utl_http._sid() AND id = (r).id;
  IF q.pos >= length(coalesce(q.resp_body, '')) THEN
    RAISE EXCEPTION 'ORA-29266: end-of-body reached' USING ERRCODE = 'UH002';
  END IF;
  data := substr(q.resp_body, q.pos + 1, coalesce(len, 32767));
  UPDATE utl_http.requests SET pos = pos + length(data) WHERE sid = utl_http._sid() AND id = (r).id;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.read_line(r utl_http.resp, OUT data text, remove_crlf boolean DEFAULT false)
LANGUAGE plpgsql AS $f$
DECLARE q utl_http.requests; rest text; nl int;
BEGIN
  SELECT * INTO q FROM utl_http.requests WHERE sid = utl_http._sid() AND id = (r).id;
  rest := substr(coalesce(q.resp_body, ''), q.pos + 1);
  IF rest = '' THEN
    RAISE EXCEPTION 'ORA-29266: end-of-body reached' USING ERRCODE = 'UH002';
  END IF;
  nl := position(E'\\n' IN rest);
  data := CASE WHEN nl = 0 THEN rest ELSE left(rest, nl) END;
  UPDATE utl_http.requests SET pos = pos + length(data) WHERE sid = utl_http._sid() AND id = (r).id;
  IF remove_crlf THEN data := rtrim(data, E'\\r\\n'); END IF;
END $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.end_response(r utl_http.resp) RETURNS void LANGUAGE sql AS $f$
  DELETE FROM utl_http.requests WHERE sid = utl_http._sid() AND sid = utl_http._sid() AND id = (r).id $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.end_request(r utl_http.req) RETURNS void LANGUAGE sql AS $f$
  DELETE FROM utl_http.requests WHERE sid = utl_http._sid() AND sid = utl_http._sid() AND id = (r).id $f$""",
    """CREATE OR REPLACE FUNCTION utl_http.request(url text, proxy text DEFAULT NULL) RETURNS text
LANGUAGE plpgsql AS $f$
DECLARE s record;
BEGIN
  SELECT * INTO s FROM utl_http._send(url, 'GET', '{}'::jsonb, '');
  RETURN left(s.resp_body, 2000);
END $f$""",
]

# The HTTP call in PL/Python (urllib), when plpython3u can be created.
_HTTP_PY = [
    "CREATE EXTENSION IF NOT EXISTS plpython3u",
    """CREATE OR REPLACE FUNCTION utl_http._send(url text, method text, headers jsonb, body text,
    OUT status int, OUT reason text, OUT resp_body text) LANGUAGE plpython3u AS $f$
import json, urllib.request, urllib.error
req = urllib.request.Request(url, data=(body.encode('utf-8') if body else None), method=method)
for k, v in json.loads(headers or '{}').items():
    if v is not None and k.lower() != 'content-length':
        req.add_header(k, str(v))
try:
    with urllib.request.urlopen(req, timeout=60) as r:
        return (r.status, r.reason, r.read().decode('utf-8', 'replace'))
except urllib.error.HTTPError as e:
    return (e.code, e.reason, e.read().decode('utf-8', 'replace'))
except Exception as e:
    plpy.error('ORA-29273: HTTP request failed: %s' % e, sqlstate='UH001')
$f$""",
]


def _run(cursor, stmts: List[str], tag: str) -> List[str]:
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


def install_dbms_sql(cursor) -> List[str]:
    return _run(cursor, DBMS_SQL_SQL, "dsql")


def install_dbms_xmlgen(cursor) -> List[str]:
    return _run(cursor, DBMS_XMLGEN_SQL, "xgen")


def install_utl_file(cursor) -> List[str]:
    return _run(cursor, UTL_FILE_SQL, "ufile")


def install_utl_smtp(cursor) -> List[str]:
    return _run(cursor, UTL_SMTP_SQL, "usmtp")


def install_utl_http(cursor) -> List[str]:
    failed = _run(cursor, UTL_HTTP_SQL, "uhttp")
    py = _run(cursor, _HTTP_PY, "uhttppy")
    if py:          # no PL/Python: GET_RESPONSE raises UH001 saying what is missing
        failed.append("UTL_HTTP: PL/Python (plpython3u) not available — HTTP calls raise UH001")
    return failed



# ── DBMS_PARALLEL_EXECUTE ────────────────────────────────────────────────────
# Oracle splits a table into chunks (by number column or by a query) and runs
# one statement per chunk with :start_id / :end_id bound, each chunk in its own
# scheduler job and transaction. Here the chunks run one after another in the
# caller's session: each chunk is all-or-nothing (a failed chunk is rolled back
# and recorded as PROCESSED_WITH_ERROR, as in Oracle), the task ends FINISHED
# or FINISHED_WITH_ERROR, RESUME_TASK re-runs what failed. Differences:
# parallel_level is not used, and the chunks commit with the caller's
# transaction rather than one by one. States and numbers are Oracle's.
DBMS_PARALLEL_EXECUTE_SQL = [
    "CREATE SCHEMA IF NOT EXISTS dbms_parallel_execute",
    """CREATE TABLE IF NOT EXISTS dbms_parallel_execute.tasks (
  task_name text PRIMARY KEY, status integer NOT NULL, sql_stmt text, task_comment text,
  created timestamptz NOT NULL DEFAULT now())""",
    """CREATE TABLE IF NOT EXISTS dbms_parallel_execute.chunks (
  task_name text NOT NULL REFERENCES dbms_parallel_execute.tasks ON DELETE CASCADE,
  chunk_id bigserial PRIMARY KEY, status integer NOT NULL DEFAULT 0,
  start_id numeric, end_id numeric, error_code integer, error_message text,
  start_ts timestamptz, end_ts timestamptz)""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.create_task(task_name text, comment text DEFAULT NULL)
RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  INSERT INTO dbms_parallel_execute.tasks (task_name, status, task_comment) VALUES (upper(task_name), 1, comment);
EXCEPTION WHEN unique_violation THEN
  RAISE EXCEPTION 'ORA-29497: duplicate task name %', upper(task_name) USING ERRCODE = 'UP497';
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute._task(name text) RETURNS dbms_parallel_execute.tasks
LANGUAGE plpgsql AS $f$
DECLARE t dbms_parallel_execute.tasks;
BEGIN
  SELECT * INTO t FROM dbms_parallel_execute.tasks WHERE task_name = upper(name);
  IF NOT FOUND THEN
    RAISE EXCEPTION 'ORA-29498: task % not found', upper(name) USING ERRCODE = 'UP498';
  END IF;
  RETURN t;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.create_chunks_by_number_col(
  task_name text, table_owner text, table_name text, table_column text, chunk_size numeric)
RETURNS void LANGUAGE plpgsql AS $f$
DECLARE rel regclass; lo numeric; hi numeric; s numeric;
BEGIN
  PERFORM dbms_parallel_execute._task(task_name);
  -- the owner as a schema when there is one; else the table on the search_path
  rel := coalesce(to_regclass(format('%I.%I', lower(table_owner), lower(table_name))),
                  to_regclass(format('%I', lower(table_name))));
  IF rel IS NULL THEN
    RAISE EXCEPTION 'table %.% does not exist', table_owner, table_name USING ERRCODE = '42P01';
  END IF;
  EXECUTE format('SELECT min(%1$I), max(%1$I) FROM %2$s', lower(table_column), rel) INTO lo, hi;
  IF lo IS NULL THEN
    UPDATE dbms_parallel_execute.tasks SET status = 4 WHERE tasks.task_name = upper(create_chunks_by_number_col.task_name);
    RETURN;
  END IF;
  s := lo;
  WHILE s <= hi LOOP
    INSERT INTO dbms_parallel_execute.chunks (task_name, start_id, end_id)
    VALUES (upper(create_chunks_by_number_col.task_name), s, s + chunk_size - 1);
    s := s + chunk_size;
  END LOOP;
  UPDATE dbms_parallel_execute.tasks SET status = 5 WHERE tasks.task_name = upper(create_chunks_by_number_col.task_name);
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.create_chunks_by_sql(task_name text, sql_stmt text, by_rowid boolean)
RETURNS void LANGUAGE plpgsql AS $f$
DECLARE n integer;
BEGIN
  PERFORM dbms_parallel_execute._task(task_name);
  IF by_rowid THEN
    RAISE EXCEPTION 'chunks by ROWID: use number ranges in PostgreSQL' USING ERRCODE = '0A000';
  END IF;
  EXECUTE format('INSERT INTO dbms_parallel_execute.chunks (task_name, start_id, end_id) '
                 'SELECT %L, q.s, q.e FROM (%s) AS q(s, e)', upper(task_name), sql_stmt);
  GET DIAGNOSTICS n = ROW_COUNT;
  UPDATE dbms_parallel_execute.tasks SET status = CASE WHEN n = 0 THEN 4 ELSE 5 END
   WHERE tasks.task_name = upper(create_chunks_by_sql.task_name);
END $f$""",
    r"""CREATE OR REPLACE FUNCTION dbms_parallel_execute._run_chunks(name text, retry boolean)
RETURNS void LANGUAGE plpgsql AS $f$
DECLARE t dbms_parallel_execute.tasks; c record; stmt text; bad integer;
BEGIN
  t := dbms_parallel_execute._task(name);
  stmt := regexp_replace(regexp_replace(t.sql_stmt, ':start_id\M', '$1', 'gi'), ':end_id\M', '$2', 'gi');
  UPDATE dbms_parallel_execute.tasks SET status = 6 WHERE task_name = t.task_name;
  FOR c IN SELECT * FROM dbms_parallel_execute.chunks
            WHERE task_name = t.task_name AND (status = 0 OR (retry AND status = 3)) ORDER BY chunk_id LOOP
    BEGIN
      UPDATE dbms_parallel_execute.chunks SET start_ts = clock_timestamp() WHERE chunk_id = c.chunk_id;
      EXECUTE stmt USING c.start_id, c.end_id;
      UPDATE dbms_parallel_execute.chunks SET status = 2, end_ts = clock_timestamp(),
             error_code = NULL, error_message = NULL WHERE chunk_id = c.chunk_id;
    EXCEPTION WHEN OTHERS THEN               -- this chunk's work is rolled back, as in Oracle
      UPDATE dbms_parallel_execute.chunks SET status = 3, end_ts = clock_timestamp(),
             error_code = oracle_compat.ora_sqlcode(SQLSTATE), error_message = SQLERRM
       WHERE chunk_id = c.chunk_id;
    END;
  END LOOP;
  SELECT count(*) INTO bad FROM dbms_parallel_execute.chunks WHERE task_name = t.task_name AND status = 3;
  UPDATE dbms_parallel_execute.tasks SET status = CASE WHEN bad > 0 THEN 8 ELSE 7 END WHERE task_name = t.task_name;
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.run_task(task_name text, sql_stmt text, language_flag integer,
  edition text DEFAULT NULL, apply_crossedition_trigger text DEFAULT NULL, fire_apply_trigger boolean DEFAULT true,
  parallel_level integer DEFAULT 0, job_class text DEFAULT 'DEFAULT_JOB_CLASS')
RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM dbms_parallel_execute._task(task_name);
  UPDATE dbms_parallel_execute.tasks SET sql_stmt = run_task.sql_stmt WHERE tasks.task_name = upper(run_task.task_name);
  PERFORM dbms_parallel_execute._run_chunks(task_name, false);
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.resume_task(task_name text, sql_stmt text DEFAULT NULL,
  language_flag integer DEFAULT NULL, edition text DEFAULT NULL, apply_crossedition_trigger text DEFAULT NULL,
  fire_apply_trigger boolean DEFAULT true, parallel_level integer DEFAULT 0, job_class text DEFAULT 'DEFAULT_JOB_CLASS',
  force boolean DEFAULT false)
RETURNS void LANGUAGE plpgsql AS $f$
BEGIN
  IF resume_task.sql_stmt IS NOT NULL THEN
    UPDATE dbms_parallel_execute.tasks SET sql_stmt = resume_task.sql_stmt WHERE tasks.task_name = upper(resume_task.task_name);
  END IF;
  PERFORM dbms_parallel_execute._run_chunks(task_name, true);
END $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.task_status(task_name text) RETURNS integer
LANGUAGE sql AS $f$ SELECT (dbms_parallel_execute._task(task_name)).status $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.drop_chunks(task_name text) RETURNS void
LANGUAGE sql AS $f$ DELETE FROM dbms_parallel_execute.chunks WHERE chunks.task_name = upper($1);
  UPDATE dbms_parallel_execute.tasks SET status = 1 WHERE tasks.task_name = upper($1) $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.purge_processed_chunks(task_name text) RETURNS void
LANGUAGE sql AS $f$ DELETE FROM dbms_parallel_execute.chunks WHERE chunks.task_name = upper($1) AND status = 2 $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.stop_task(task_name text, level integer DEFAULT NULL)
RETURNS void LANGUAGE sql AS $f$ SELECT NULL::void $f$""",
    """CREATE OR REPLACE FUNCTION dbms_parallel_execute.drop_task(task_name text) RETURNS void
LANGUAGE plpgsql AS $f$
BEGIN
  PERFORM dbms_parallel_execute._task(task_name);
  DELETE FROM dbms_parallel_execute.tasks WHERE tasks.task_name = upper(drop_task.task_name);
END $f$""",
]


def install_dbms_parallel_execute(cursor) -> List[str]:
    return _run(cursor, DBMS_PARALLEL_EXECUTE_SQL, "dpe")


def register_directories(cursor, directories) -> None:
    """``directories``: [(name, path)] — Oracle DIRECTORY objects (paths as on
    the source host; adjust them for the target's file system)."""
    install_utl_file(cursor)
    for name, path in directories or []:
        cursor.execute("INSERT INTO utl_file.directories (name, path) VALUES (%s, %s) "
                       "ON CONFLICT (name) DO NOTHING", (str(name).upper(), str(path)))
