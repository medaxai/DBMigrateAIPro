-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  04d_plsql_anonymous_blocks.sql                                            ║
-- ║                                                                            ║
-- ║  Anonymous PL/SQL blocks — code that doesn't get stored in the database,   ║
-- ║  but executes once when the script runs.  Anonymous blocks appear all      ║
-- ║  through real Oracle codebases: DBA scripts, deploy gates, ETL jobs.       ║
-- ║  DBMigrateAIPro must convert them too (typically to PG anonymous DO        ║
-- ║  blocks: `DO $$ BEGIN … END $$ LANGUAGE plpgsql;`).                        ║
-- ║                                                                            ║
-- ║  Each block in this file demonstrates a distinct conversion pattern:       ║
-- ║                                                                            ║
-- ║    Block 1  Initialisation seed     • static INSERT + COMMIT               ║
-- ║    Block 2  Cursor ETL              • cursor + BULK COLLECT + FORALL       ║
-- ║    Block 3  Sanity validation       • SELECT-INTO + RAISE_APPLICATION_ERROR║
-- ║    Block 4  Nested anonymous block  • BEGIN inside BEGIN with EXCEPTION    ║
-- ║                                                                            ║
-- ║  Run AS demo_src after 02_ddl_tables.sql + 04a_plsql_procedures.sql        ║
-- ║  (block 1 references app_segment_counts).                                  ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

SET ECHO ON
SET FEEDBACK ON
SET SERVEROUTPUT ON SIZE 1000000


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  Block 1: Initialisation seed                                              ║
-- ║                                                                            ║
-- ║  Populate app_segment_counts with the four known segment codes at zero    ║
-- ║  counts so downstream MERGE statements always find an existing row.        ║
-- ║                                                                            ║
-- ║  Idempotent — re-running the block has no effect after the first run.     ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─── Block 1 — initialise app_segment_counts with the four segment codes ───

DECLARE
  TYPE seg_arr IS TABLE OF VARCHAR2(20);
  v_segments seg_arr := seg_arr('PREMIUM', 'STANDARD', 'BASIC', 'CHURN_RISK');
  v_existing NUMBER;
BEGIN
  FOR i IN 1 .. v_segments.COUNT LOOP
    SELECT COUNT(*) INTO v_existing
      FROM app_segment_counts
     WHERE segment_code = v_segments(i);

    IF v_existing = 0 THEN
      INSERT INTO app_segment_counts (segment_code, customer_cnt, last_refresh)
      VALUES (v_segments(i), 0, SYSTIMESTAMP);
    END IF;
  END LOOP;
  COMMIT;

  DBMS_OUTPUT.PUT_LINE('Block 1 done — app_segment_counts has '
                       || v_segments.COUNT || ' rows.');
END;
/


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  Block 2: Cursor + BULK COLLECT + FORALL ETL                               ║
-- ║                                                                            ║
-- ║  Populate the app_event_log with a synthetic startup-banner event for      ║
-- ║  each of the segment codes.  Demonstrates the canonical Oracle high-       ║
-- ║  throughput pattern: pull a key set with BULK COLLECT, push with FORALL.   ║
-- ║                                                                            ║
-- ║  Conversion target: PG plpgsql with single-statement INSERT … SELECT,      ║
-- ║  since PG doesn't need explicit BULK / FORALL for this small case.         ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─── Block 2 — bulk-load a banner event for each segment ───

DECLARE
  TYPE str_arr IS TABLE OF VARCHAR2(20);
  v_segs str_arr;
BEGIN
  -- Phase 1: BULK COLLECT all segment codes we care about
  SELECT segment_code
    BULK COLLECT INTO v_segs
    FROM app_segment_counts
   ORDER BY segment_code;

  IF v_segs.COUNT = 0 THEN
    DBMS_OUTPUT.PUT_LINE('Block 2 — nothing to do (no segments yet).');
    RETURN;
  END IF;

  -- Phase 2: FORALL bulk-insert a banner event per segment
  FORALL i IN 1 .. v_segs.COUNT
    INSERT INTO app_event_log
      (event_id, event_level, source_proc, message)
    VALUES
      (seq_event_id.NEXTVAL,
       'INFO',
       '04d_block_2',
       'startup banner for segment=' || v_segs(i));

  COMMIT;

  DBMS_OUTPUT.PUT_LINE('Block 2 done — ' || v_segs.COUNT
                       || ' banner events recorded.');
END;
/


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  Block 3: Sanity validation                                                ║
-- ║                                                                            ║
-- ║  Confirm the demo schema landed coherently: at least one row in each of   ║
-- ║  the key dimensions, and the four expected segment codes.  Any failure   ║
-- ║  raises ORA-20XXX so the wrapping load script (load.bat) halts.           ║
-- ║                                                                            ║
-- ║  Conversion target: PG with RAISE EXCEPTION + ROLLBACK-on-error.          ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─── Block 3 — sanity validation of demo schema ───

DECLARE
  v_count NUMBER;

  PROCEDURE assert_min_rows (
    p_table_name VARCHAR2,
    p_min_rows   NUMBER
  ) IS
    v_actual NUMBER;
  BEGIN
    EXECUTE IMMEDIATE 'SELECT COUNT(*) FROM ' || p_table_name INTO v_actual;
    IF v_actual < p_min_rows THEN
      RAISE_APPLICATION_ERROR(-20400,
        'sanity check failed: ' || p_table_name ||
        ' has ' || v_actual || ' rows, expected at least ' || p_min_rows);
    END IF;
    DBMS_OUTPUT.PUT_LINE('  ' || RPAD(p_table_name, 24)
                         || ' rows=' || v_actual || ' [ok]');
  END assert_min_rows;
BEGIN
  DBMS_OUTPUT.PUT_LINE('Sanity check beginning ...');

  assert_min_rows('date_dim',             100);
  assert_min_rows('store',                  1);
  assert_min_rows('app_segment_counts',     4);

  -- Segment-code completeness check
  SELECT COUNT(DISTINCT segment_code) INTO v_count
    FROM app_segment_counts
   WHERE segment_code IN ('PREMIUM', 'STANDARD', 'BASIC', 'CHURN_RISK');

  IF v_count <> 4 THEN
    RAISE_APPLICATION_ERROR(-20401,
      'sanity check failed: expected 4 distinct segment_codes, found ' || v_count);
  END IF;
  DBMS_OUTPUT.PUT_LINE('  segment_code completeness            [ok]');

  DBMS_OUTPUT.PUT_LINE('Block 3 done — sanity validation passed.');
END;
/


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  Block 4: Nested anonymous block with EXCEPTION                            ║
-- ║                                                                            ║
-- ║  Demonstrates an outer block that delegates to an inner block, and        ║
-- ║  recovers gracefully on a known failure mode.  Useful conversion target   ║
-- ║  for nested-transaction-with-savepoint patterns.                          ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─── Block 4 — nested block with savepoint + exception recovery ───

DECLARE
  v_outer_state VARCHAR2(20) := 'init';
BEGIN
  v_outer_state := 'inner_start';

  BEGIN
    SAVEPOINT before_risky_op;

    -- Intentionally cause a known-recoverable failure: insert a duplicate
    -- segment_code so the unique-constraint violation triggers the EXCEPTION
    -- handler instead of bubbling up.
    INSERT INTO app_segment_counts (segment_code, customer_cnt)
    VALUES ('PREMIUM', 999);   -- duplicate PK

  EXCEPTION
    WHEN DUP_VAL_ON_INDEX THEN
      ROLLBACK TO before_risky_op;
      DBMS_OUTPUT.PUT_LINE('  inner block hit DUP_VAL_ON_INDEX -> recovered.');
  END;

  v_outer_state := 'outer_end';
  DBMS_OUTPUT.PUT_LINE('Block 4 done — outer state="' || v_outer_state || '"');
END;
/


PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  Four anonymous blocks executed successfully.
PROMPT ─────────────────────────────────────────────────────────────────────────
