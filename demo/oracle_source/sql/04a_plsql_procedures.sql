-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  04a_plsql_procedures.sql                                                  ║
-- ║                                                                            ║
-- ║  Standalone (non-packaged) PL/SQL procedures.  Together with the existing  ║
-- ║  04_plsql_packages.sql and the sibling 04b/04c/04d files, these give the   ║
-- ║  DBMigrateAIPro transpiler a broad surface of PL/SQL idioms to convert:    ║
-- ║                                                                            ║
-- ║    proc_log_event                 • dynamic DML via EXECUTE IMMEDIATE      ║
-- ║                                     + USING bind variables                 ║
-- ║    proc_update_customer_segment   • single-row UPDATE + EXCEPTION          ║
-- ║                                     + nested SELECT-INTO + procedure call  ║
-- ║    proc_archive_audit_logs        • PRAGMA AUTONOMOUS_TRANSACTION          ║
-- ║                                     + SQL%ROWCOUNT + OUT parameter         ║
-- ║    proc_create_audit_partition    • dynamic DDL via EXECUTE IMMEDIATE      ║
-- ║                                     (no bind vars allowed in DDL)          ║
-- ║    proc_recalc_segment_counts     • cursor FOR-LOOP + nested SELECT INTO   ║
-- ║                                     + MERGE statement                      ║
-- ║                                                                            ║
-- ║  Run AS demo_src after 02_ddl_tables.sql + 04_plsql_packages.sql.          ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

SET ECHO ON
SET FEEDBACK ON
SET SERVEROUTPUT ON SIZE 1000000


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  Support tables created for these procedures                               ║
-- ║                                                                            ║
-- ║  Wrapped in an anonymous block that catches ORA-00955 ("object exists")    ║
-- ║  so the script can be re-run safely.  Oracle does NOT have a PG/MySQL      ║
-- ║  style IF-NOT-EXISTS clause on CREATE — this is the canonical workaround.  ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating support tables (app_event_log, app_segment_counts) ...

DECLARE
  e_already EXCEPTION;
  PRAGMA EXCEPTION_INIT (e_already, -955);
BEGIN
  EXECUTE IMMEDIATE
    'CREATE TABLE app_event_log ( '                                            ||
    '  event_id     NUMBER(15)   NOT NULL, '                                   ||
    '  event_ts     TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL, '              ||
    '  event_level  VARCHAR2(10) NOT NULL, '                                   ||
    '  source_proc  VARCHAR2(60), '                                            ||
    '  message      VARCHAR2(4000), '                                          ||
    '  CONSTRAINT pk_app_event_log PRIMARY KEY (event_id) '                    ||
    ') TABLESPACE demo_data_tbs';
EXCEPTION
  WHEN e_already THEN NULL;
END;
/

DECLARE
  e_already EXCEPTION;
  PRAGMA EXCEPTION_INIT (e_already, -955);
BEGIN
  EXECUTE IMMEDIATE
    'CREATE SEQUENCE seq_event_id START WITH 1 INCREMENT BY 1 '                ||
    'CACHE 200 NOORDER NOCYCLE';
EXCEPTION
  WHEN e_already THEN NULL;
END;
/

DECLARE
  e_already EXCEPTION;
  PRAGMA EXCEPTION_INIT (e_already, -955);
BEGIN
  EXECUTE IMMEDIATE
    'CREATE TABLE app_segment_counts ( '                                       ||
    '  segment_code  VARCHAR2(20) NOT NULL, '                                  ||
    '  customer_cnt  NUMBER(10)   DEFAULT 0, '                                 ||
    '  last_refresh  TIMESTAMP(6) DEFAULT SYSTIMESTAMP, '                      ||
    '  CONSTRAINT pk_app_segment_counts PRIMARY KEY (segment_code) '           ||
    ') TABLESPACE demo_data_tbs';
EXCEPTION
  WHEN e_already THEN NULL;
END;
/


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  proc_log_event                                                            ║
-- ║                                                                            ║
-- ║  Append-only event logger.  Defined FIRST because several other procs in   ║
-- ║  this file call it.                                                        ║
-- ║                                                                            ║
-- ║  Demonstrates:                                                             ║
-- ║    • Dynamic SQL via EXECUTE IMMEDIATE … USING bind variables              ║
-- ║    • SUBSTR with explicit char limits to guard VARCHAR2(4000) overflow     ║
-- ║    • Swallow-all OTHERS handler (correct for telemetry: never propagate)   ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating procedure proc_log_event ...

CREATE OR REPLACE PROCEDURE proc_log_event (
  p_level IN VARCHAR2,
  p_proc  IN VARCHAR2,
  p_msg   IN VARCHAR2
) AS
  v_sql VARCHAR2(4000);
BEGIN
  v_sql :=
    'INSERT INTO app_event_log '                                               ||
    '(event_id, event_level, source_proc, message) '                           ||
    'VALUES (seq_event_id.NEXTVAL, :lvl, :prc, :msg)';

  EXECUTE IMMEDIATE v_sql
    USING UPPER(NVL(p_level, 'INFO')),
          NVL(p_proc,  'unknown'),
          SUBSTR(NVL(p_msg, '<empty>'), 1, 4000);
  COMMIT;
EXCEPTION
  WHEN OTHERS THEN
    -- Event-log writes must never propagate; swallow and continue.
    NULL;
END proc_log_event;
/
SHOW ERRORS PROCEDURE proc_log_event


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  proc_update_customer_segment                                              ║
-- ║                                                                            ║
-- ║  Move a customer to a new marketing segment.  Demonstrates:                ║
-- ║    • IN parameters with DEFAULT                                            ║
-- ║    • Inline IF input validation + RAISE_APPLICATION_ERROR                  ║
-- ║    • SELECT-INTO with NO_DATA_FOUND exception handling                     ║
-- ║    • CASE expression inside SET clause                                     ║
-- ║    • Calling another standalone procedure (proc_log_event)                 ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating procedure proc_update_customer_segment ...

CREATE OR REPLACE PROCEDURE proc_update_customer_segment (
  p_customer_sk  IN NUMBER,
  p_segment_code IN VARCHAR2,
  p_reason       IN VARCHAR2 DEFAULT 'manual_change'
) AS
  v_old_flag VARCHAR2(1);
BEGIN
  IF p_customer_sk IS NULL THEN
    RAISE_APPLICATION_ERROR(-20200,
      'proc_update_customer_segment: customer_sk is required');
  END IF;
  IF p_segment_code NOT IN ('PREMIUM', 'STANDARD', 'BASIC', 'CHURN_RISK') THEN
    RAISE_APPLICATION_ERROR(-20201,
      'proc_update_customer_segment: unknown segment_code "' || p_segment_code || '"');
  END IF;

  BEGIN
    SELECT NVL(c_preferred_cust_flag, 'N')
      INTO v_old_flag
      FROM customer
     WHERE c_customer_sk = p_customer_sk;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RAISE_APPLICATION_ERROR(-20202,
        'proc_update_customer_segment: customer ' || p_customer_sk || ' not found');
  END;

  UPDATE customer
     SET c_preferred_cust_flag = CASE p_segment_code
                                   WHEN 'PREMIUM' THEN 'Y'
                                   ELSE 'N'
                                 END
   WHERE c_customer_sk = p_customer_sk;

  proc_log_event(
    p_level => 'INFO',
    p_proc  => 'proc_update_customer_segment',
    p_msg   => 'cust=' || p_customer_sk ||
               ' old_flag=' || v_old_flag ||
               ' new_segment=' || p_segment_code ||
               ' reason=' || p_reason
  );

  COMMIT;
EXCEPTION
  WHEN OTHERS THEN
    ROLLBACK;
    RAISE;
END proc_update_customer_segment;
/
SHOW ERRORS PROCEDURE proc_update_customer_segment


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  proc_archive_audit_logs                                                   ║
-- ║                                                                            ║
-- ║  Demonstrates:                                                             ║
-- ║    • PRAGMA AUTONOMOUS_TRANSACTION — Oracle-specific.  The transpiler      ║
-- ║      must either model this or emit a clear "cannot auto-convert" note.    ║
-- ║    • OUT parameter to surface SQL%ROWCOUNT after DELETE                    ║
-- ║    • Date-surrogate arithmetic ((SYSDATE - p_days_old) - 1900-01-01)       ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating procedure proc_archive_audit_logs ...

CREATE OR REPLACE PROCEDURE proc_archive_audit_logs (
  p_days_old      IN  NUMBER,
  p_archived_rows OUT NUMBER
) AS
  PRAGMA AUTONOMOUS_TRANSACTION;
  v_cutoff_sk NUMBER;
BEGIN
  v_cutoff_sk := TRUNC(SYSDATE - p_days_old) - DATE '1900-01-01';

  DELETE FROM sales_audit
   WHERE audit_action = 'M'
     AND ss_ticket_number < v_cutoff_sk;

  p_archived_rows := SQL%ROWCOUNT;
  COMMIT;       -- autonomous: independent of any outer transaction
EXCEPTION
  WHEN OTHERS THEN
    ROLLBACK;
    p_archived_rows := -1;
    proc_log_event('ERROR', 'proc_archive_audit_logs', SQLERRM);
END proc_archive_audit_logs;
/
SHOW ERRORS PROCEDURE proc_archive_audit_logs


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  proc_create_audit_partition                                               ║
-- ║                                                                            ║
-- ║  Adds a new range partition to sales_audit at fiscal-year boundary.        ║
-- ║                                                                            ║
-- ║  Demonstrates:                                                             ║
-- ║    • Dynamic DDL via EXECUTE IMMEDIATE (DDL cannot use bind vars)          ║
-- ║    • Identifier interpolation by concatenation                             ║
-- ║    • EXCEPTION trap for "partition already exists" (-14501)                ║
-- ║                                                                            ║
-- ║  NB: sales_audit must be created PARTITIONED in 02_ddl_tables.sql for      ║
-- ║      this to succeed; otherwise ALTER … ADD PARTITION raises ORA-14501.    ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating procedure proc_create_audit_partition ...

CREATE OR REPLACE PROCEDURE proc_create_audit_partition (
  p_fiscal_year IN NUMBER
) AS
  v_partition VARCHAR2(30);
  v_high_sk   NUMBER;
  v_sql       VARCHAR2(500);
  e_already   EXCEPTION;
  PRAGMA EXCEPTION_INIT (e_already, -14501);
BEGIN
  v_partition := 'p_fy_' || p_fiscal_year;
  v_high_sk   := TRUNC(TO_DATE((p_fiscal_year + 1) || '-01-01', 'YYYY-MM-DD')
                       - DATE '1900-01-01');

  v_sql :=
    'ALTER TABLE sales_audit ADD PARTITION ' || v_partition ||
    ' VALUES LESS THAN (' || v_high_sk || ')';

  EXECUTE IMMEDIATE v_sql;
  proc_log_event('INFO', 'proc_create_audit_partition',
                 'created ' || v_partition);
EXCEPTION
  WHEN e_already THEN
    proc_log_event('WARN', 'proc_create_audit_partition',
                   v_partition || ' already exists; skipped');
  WHEN OTHERS THEN
    proc_log_event('ERROR', 'proc_create_audit_partition', SQLERRM);
    RAISE;
END proc_create_audit_partition;
/
SHOW ERRORS PROCEDURE proc_create_audit_partition


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  proc_recalc_segment_counts                                                ║
-- ║                                                                            ║
-- ║  Refreshes a small denormalised segment-count cache from the customer      ║
-- ║  table.  Demonstrates:                                                     ║
-- ║    • Cursor FOR-LOOP over a SELECT-from-DUAL constant list                 ║
-- ║    • Conditional aggregation in WHERE                                      ║
-- ║    • MERGE INTO … USING … WHEN MATCHED / WHEN NOT MATCHED                  ║
-- ║      (transpiler converts to PG INSERT … ON CONFLICT DO UPDATE)            ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating procedure proc_recalc_segment_counts ...

CREATE OR REPLACE PROCEDURE proc_recalc_segment_counts AS
  CURSOR c_segments IS
    SELECT 'PREMIUM'    AS code FROM dual UNION ALL
    SELECT 'STANDARD'   AS code FROM dual UNION ALL
    SELECT 'BASIC'      AS code FROM dual UNION ALL
    SELECT 'CHURN_RISK' AS code FROM dual;
  v_cnt NUMBER;
BEGIN
  FOR rec IN c_segments LOOP
    SELECT COUNT(*) INTO v_cnt
      FROM customer
     WHERE (rec.code = 'PREMIUM'    AND c_preferred_cust_flag = 'Y')
        OR (rec.code = 'STANDARD'   AND c_preferred_cust_flag = 'N')
        OR (rec.code = 'BASIC'      AND c_preferred_cust_flag IS NULL)
        OR (rec.code = 'CHURN_RISK' AND c_preferred_cust_flag = 'N'
                                   AND c_last_review_date_sk IS NULL);

    MERGE INTO app_segment_counts t
    USING (SELECT rec.code AS segment_code, v_cnt AS customer_cnt FROM dual) s
       ON (t.segment_code = s.segment_code)
     WHEN MATCHED THEN
       UPDATE SET t.customer_cnt = s.customer_cnt,
                  t.last_refresh = SYSTIMESTAMP
     WHEN NOT MATCHED THEN
       INSERT (segment_code, customer_cnt, last_refresh)
       VALUES (s.segment_code, s.customer_cnt, SYSTIMESTAMP);
  END LOOP;

  COMMIT;
  proc_log_event('INFO', 'proc_recalc_segment_counts', 'cache refreshed');
END proc_recalc_segment_counts;
/
SHOW ERRORS PROCEDURE proc_recalc_segment_counts


PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  Five standalone procedures compiled.
PROMPT
PROMPT  Smoke tests (after data is loaded):
PROMPT    EXEC proc_log_event('INFO', 'smoke', 'hello from sqlplus');
PROMPT    DECLARE n NUMBER; BEGIN proc_archive_audit_logs(365, n);
PROMPT      DBMS_OUTPUT.PUT_LINE('archived ' || n || ' rows'); END;
PROMPT    /
PROMPT ─────────────────────────────────────────────────────────────────────────
