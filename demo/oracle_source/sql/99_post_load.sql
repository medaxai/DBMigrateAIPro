-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  99_post_load.sql                                                          ║
-- ║                                                                            ║
-- ║  Run AFTER bulk data + indexes + PL/SQL are in place. Brings the DB to     ║
-- ║  production-ready state for the demo.                                      ║
-- ║                                                                            ║
-- ║    1. Resync sequences past the max surrogate key (so new INSERTs don't    ║
-- ║       collide with bulk-loaded rows)                                       ║
-- ║    2. Enable triggers (they were disabled during bulk load)                ║
-- ║    3. Refresh the materialized view                                        ║
-- ║    4. Gather optimizer stats so query plans are sensible during the demo   ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

SET SERVEROUTPUT ON SIZE 1000000

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  1. Resync sequences past max surrogate key
PROMPT ─────────────────────────────────────────────────────────────────────────

-- Use a tiny anonymous block to advance the sequences without DROPping them
-- (DROP-and-CREATE invalidates triggers that reference the sequence).
DECLARE
  v_max NUMBER;
  v_cur NUMBER;
  v_gap NUMBER;
BEGIN
  -- seq_customer_id should be > MAX(c_customer_sk)
  SELECT NVL(MAX(c_customer_sk), 0) + 1 INTO v_max FROM customer;
  SELECT seq_customer_id.NEXTVAL INTO v_cur FROM dual;
  v_gap := v_max - v_cur;
  IF v_gap > 0 THEN
    EXECUTE IMMEDIATE 'ALTER SEQUENCE seq_customer_id INCREMENT BY ' || v_gap;
    SELECT seq_customer_id.NEXTVAL INTO v_cur FROM dual;
    EXECUTE IMMEDIATE 'ALTER SEQUENCE seq_customer_id INCREMENT BY 1';
  END IF;
  DBMS_OUTPUT.PUT_LINE('seq_customer_id resynced to ' || v_cur);
END;
/

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  2. Enable triggers
PROMPT ─────────────────────────────────────────────────────────────────────────

ALTER TRIGGER trg_audit_orders             ENABLE;
ALTER TRIGGER trg_inventory_lo_threshold   ENABLE;
ALTER TRIGGER trg_customer_anonymize_check ENABLE;

PROMPT All 3 triggers enabled.

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  3. Refresh materialized view
PROMPT ─────────────────────────────────────────────────────────────────────────

EXEC DBMS_MVIEW.REFRESH('mv_daily_sales', 'C');                 -- complete refresh

PROMPT mv_daily_sales refreshed.

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  4. Gather optimizer stats (may take 5-10 min)
PROMPT ─────────────────────────────────────────────────────────────────────────

EXEC DBMS_STATS.gather_schema_stats( -
       ownname => USER, -
       cascade => TRUE, -
       degree => 4, -
       options => 'GATHER' -
     );

PROMPT
PROMPT ═════════════════════════════════════════════════════════════════════════
PROMPT  Demo database ready.
PROMPT
PROMPT  Smoke test:
PROMPT    SELECT COUNT(*) FROM store_sales;                    -- ~144M
PROMPT    SELECT COUNT(*) FROM customer;                       -- ~500k
PROMPT    SELECT pkg_sales_analytics.year_over_year_growth(2024) FROM dual;
PROMPT    EXEC pkg_sales_analytics.monthly_close(2024, 12);
PROMPT
PROMPT  Connection string for DBMigrateAIPro:
PROMPT    Host:     localhost
PROMPT    Port:     1521
PROMPT    Service:  FREEPDB1
PROMPT    User:     demo_src
PROMPT    Password: DemoSrc#2026
PROMPT ═════════════════════════════════════════════════════════════════════════
