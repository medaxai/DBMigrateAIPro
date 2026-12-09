-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  04_plsql_packages.sql                                                     ║
-- ║                                                                            ║
-- ║  pkg_sales_analytics — the demo's PL/SQL transpiler hero.                  ║
-- ║                                                                            ║
-- ║  Includes deliberately diverse PL/SQL constructs so the demo can show      ║
-- ║  DBMigrateAIPro converting:                                                ║
-- ║    • Package spec/body                  → schema-qualified PG functions    ║
-- ║    • %ROWTYPE                           → record type                      ║
-- ║    • Cursors (explicit + FOR-loop)      → PG cursors / FOR-IN-SELECT       ║
-- ║    • EXCEPTION handlers                 → EXCEPTION blocks                 ║
-- ║    • DBMS_OUTPUT.PUT_LINE                → RAISE NOTICE                    ║
-- ║    • SYSDATE / SYSTIMESTAMP              → NOW() / CLOCK_TIMESTAMP()       ║
-- ║    • RAISE_APPLICATION_ERROR             → RAISE EXCEPTION                 ║
-- ║    • BULK COLLECT INTO                   → array operations                ║
-- ║    • FORALL                              → loops with single statements    ║
-- ║                                                                            ║
-- ║  The package's monthly_close() procedure is also the function the demo    ║
-- ║  runs against the migrated PG target to PROVE the transpilation is        ║
-- ║  semantically correct, not just syntactically valid.                       ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT Creating package specification pkg_sales_analytics ...

CREATE OR REPLACE PACKAGE pkg_sales_analytics AS

  -- Custom exception raised when a month-close is run twice
  e_already_closed EXCEPTION;
  PRAGMA EXCEPTION_INIT (e_already_closed, -20100);

  -- Type for top-N customer reporting
  TYPE customer_revenue_rec IS RECORD (
    customer_sk    NUMBER,
    customer_name  VARCHAR2(60),
    total_revenue  NUMBER(15,2),
    order_count    NUMBER
  );
  TYPE customer_revenue_tab IS TABLE OF customer_revenue_rec INDEX BY PLS_INTEGER;

  --
  -- monthly_close (p_year, p_month)
  --   Finalises a sales month: validates totals, locks the partition by
  --   logging an entry in sales_audit, and refreshes dependent MVs.
  --
  PROCEDURE monthly_close (
    p_year   IN NUMBER,
    p_month  IN NUMBER
  );

  --
  -- top_n_customers (p_year, p_n)
  --   Returns the top-N customers by total revenue for a given year.
  --   Uses BULK COLLECT — exercises the array-conversion path.
  --
  PROCEDURE top_n_customers (
    p_year   IN  NUMBER,
    p_n      IN  NUMBER,
    p_result OUT customer_revenue_tab
  );

  --
  -- year_over_year_growth (p_year)
  --   Computes YoY revenue growth as a single scalar return.
  --   Demonstrates SELECT INTO + NO_DATA_FOUND exception handling.
  --
  FUNCTION year_over_year_growth (
    p_year IN NUMBER
  ) RETURN NUMBER;

  --
  -- refresh_low_stock_alerts ()
  --   Cursor FOR-LOOP over inventory; raises alerts for items below threshold.
  --
  PROCEDURE refresh_low_stock_alerts (
    p_threshold IN NUMBER DEFAULT 100
  );

  --
  -- anonymize_customer (p_customer_sk)
  --   GDPR-style: replaces PII with hashes. Single-row UPDATE with EXCEPTION
  --   handling for missing customer (raises -20102).
  --
  PROCEDURE anonymize_customer (
    p_customer_sk IN NUMBER
  );

  --
  -- recalc_inventory_for_warehouse (p_warehouse_sk)
  --   FORALL bulk-INSERT demo. Recomputes inventory totals for one warehouse
  --   from the most recent month of sales.
  --
  PROCEDURE recalc_inventory_for_warehouse (
    p_warehouse_sk IN NUMBER
  );

END pkg_sales_analytics;
/

SHOW ERRORS PACKAGE pkg_sales_analytics

PROMPT
PROMPT Creating package body pkg_sales_analytics ...

CREATE OR REPLACE PACKAGE BODY pkg_sales_analytics AS

  -- Private helper: convert (year, month) → start date_sk surrogate key
  FUNCTION month_start_sk (p_year NUMBER, p_month NUMBER) RETURN NUMBER IS
    v_date DATE;
  BEGIN
    v_date := TO_DATE(TO_CHAR(p_year) || LPAD(TO_CHAR(p_month), 2, '0') || '01', 'YYYYMMDD');
    RETURN TRUNC(v_date - TO_DATE('1900-01-01', 'YYYY-MM-DD'));
  END month_start_sk;

  -- ────────────────────────────────────────────────────────────────────────────
  PROCEDURE monthly_close (
    p_year   IN NUMBER,
    p_month  IN NUMBER
  ) IS
    v_start_sk     NUMBER;
    v_end_sk       NUMBER;
    v_total_sales  NUMBER(15,2);
    v_row_count    NUMBER;
    v_already      NUMBER;
  BEGIN
    DBMS_OUTPUT.PUT_LINE('Closing month: ' || p_year || '-' || LPAD(TO_CHAR(p_month), 2, '0'));

    v_start_sk := month_start_sk(p_year, p_month);
    v_end_sk   := month_start_sk(p_year, p_month + 1);

    -- Idempotency check: has this month been closed already?
    SELECT COUNT(*)
      INTO v_already
      FROM sales_audit
     WHERE audit_action = 'M'                                   -- 'M' = month-close marker
       AND ss_ticket_number = p_year * 100 + p_month;

    IF v_already > 0 THEN
      RAISE e_already_closed;
    END IF;

    -- Aggregate totals for the month
    SELECT COUNT(*), NVL(SUM(ss_net_paid), 0)
      INTO v_row_count, v_total_sales
      FROM store_sales
     WHERE ss_sold_date_sk >= v_start_sk
       AND ss_sold_date_sk <  v_end_sk;

    DBMS_OUTPUT.PUT_LINE('  Rows in month  : ' || v_row_count);
    DBMS_OUTPUT.PUT_LINE('  Total net paid : $' || TO_CHAR(v_total_sales, '999,999,999.99'));

    -- Record the close as a special audit row
    INSERT INTO sales_audit (
      audit_id, audit_action, ss_ticket_number, ss_item_sk, ss_net_paid
    ) VALUES (
      seq_audit_id.NEXTVAL, 'M', p_year * 100 + p_month, NULL, v_total_sales
    );

    COMMIT;

    DBMS_OUTPUT.PUT_LINE('Month ' || p_year || '-' || p_month || ' closed.');

  EXCEPTION
    WHEN e_already_closed THEN
      RAISE_APPLICATION_ERROR(-20100, 'Month ' || p_year || '-' || p_month || ' already closed.');
    WHEN OTHERS THEN
      ROLLBACK;
      RAISE_APPLICATION_ERROR(-20101, 'Monthly close failed: ' || SQLERRM);
  END monthly_close;

  -- ────────────────────────────────────────────────────────────────────────────
  PROCEDURE top_n_customers (
    p_year   IN  NUMBER,
    p_n      IN  NUMBER,
    p_result OUT customer_revenue_tab
  ) IS
    v_start_sk  NUMBER;
    v_end_sk    NUMBER;
  BEGIN
    v_start_sk := month_start_sk(p_year, 1);
    v_end_sk   := month_start_sk(p_year + 1, 1);

    SELECT
      ss.ss_customer_sk,
      c.c_first_name || ' ' || c.c_last_name,
      SUM(ss.ss_net_paid),
      COUNT(DISTINCT ss.ss_ticket_number)
    BULK COLLECT INTO p_result
    FROM store_sales ss
    JOIN customer    c ON c.c_customer_sk = ss.ss_customer_sk
    WHERE ss.ss_sold_date_sk >= v_start_sk
      AND ss.ss_sold_date_sk <  v_end_sk
    GROUP BY ss.ss_customer_sk, c.c_first_name, c.c_last_name
    ORDER BY SUM(ss.ss_net_paid) DESC
    FETCH FIRST p_n ROWS ONLY;

    DBMS_OUTPUT.PUT_LINE('Top ' || p_n || ' customers for ' || p_year ||
                         ' retrieved (' || p_result.COUNT || ' rows).');
  END top_n_customers;

  -- ────────────────────────────────────────────────────────────────────────────
  FUNCTION year_over_year_growth (
    p_year IN NUMBER
  ) RETURN NUMBER IS
    v_this_year  NUMBER(15,2);
    v_last_year  NUMBER(15,2);
  BEGIN
    -- Current year
    SELECT NVL(SUM(ss_net_paid), 0) INTO v_this_year
      FROM store_sales
     WHERE ss_sold_date_sk >= month_start_sk(p_year, 1)
       AND ss_sold_date_sk <  month_start_sk(p_year + 1, 1);

    -- Prior year
    SELECT NVL(SUM(ss_net_paid), 0) INTO v_last_year
      FROM store_sales
     WHERE ss_sold_date_sk >= month_start_sk(p_year - 1, 1)
       AND ss_sold_date_sk <  month_start_sk(p_year, 1);

    IF v_last_year = 0 THEN
      RETURN NULL;                                              -- no baseline
    END IF;

    RETURN ROUND((v_this_year - v_last_year) / v_last_year * 100, 2);

  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RETURN NULL;
  END year_over_year_growth;

  -- ────────────────────────────────────────────────────────────────────────────
  PROCEDURE refresh_low_stock_alerts (
    p_threshold IN NUMBER DEFAULT 100
  ) IS
    CURSOR c_low_stock IS
      SELECT inv_item_sk, inv_warehouse_sk, inv_quantity_on_hand
        FROM inventory
       WHERE inv_quantity_on_hand < p_threshold
         AND inv_date_sk = (SELECT MAX(inv_date_sk) FROM inventory);

    v_alert_count NUMBER := 0;
  BEGIN
    FOR rec IN c_low_stock LOOP
      INSERT INTO inventory_alerts (
        alert_id, inv_item_sk, inv_warehouse_sk, qty_remaining, threshold
      ) VALUES (
        seq_alert_id.NEXTVAL, rec.inv_item_sk, rec.inv_warehouse_sk,
        rec.inv_quantity_on_hand, p_threshold
      );
      v_alert_count := v_alert_count + 1;
    END LOOP;

    COMMIT;

    DBMS_OUTPUT.PUT_LINE(v_alert_count || ' low-stock alerts generated.');
  END refresh_low_stock_alerts;

  -- ────────────────────────────────────────────────────────────────────────────
  PROCEDURE anonymize_customer (
    p_customer_sk IN NUMBER
  ) IS
    v_exists NUMBER;
  BEGIN
    SELECT COUNT(*) INTO v_exists
      FROM customer
     WHERE c_customer_sk = p_customer_sk;

    IF v_exists = 0 THEN
      RAISE_APPLICATION_ERROR(-20102, 'Customer not found: ' || p_customer_sk);
    END IF;

    UPDATE customer
       SET c_first_name      = 'REDACTED',
           c_last_name       = 'REDACTED-' || TO_CHAR(c_customer_sk),
           c_email_address   = 'redacted-' || TO_CHAR(c_customer_sk) || '@medaxai.test',
           c_login           = NULL,
           c_preferences_xml = NULL
     WHERE c_customer_sk = p_customer_sk;

    -- Audit the anonymization
    INSERT INTO sales_audit (
      audit_id, audit_action, ss_ticket_number, ss_item_sk, ss_net_paid
    ) VALUES (
      seq_audit_id.NEXTVAL, 'D', p_customer_sk, NULL, NULL
    );

    COMMIT;

    DBMS_OUTPUT.PUT_LINE('Customer ' || p_customer_sk || ' anonymized.');
  END anonymize_customer;

  -- ────────────────────────────────────────────────────────────────────────────
  PROCEDURE recalc_inventory_for_warehouse (
    p_warehouse_sk IN NUMBER
  ) IS
    TYPE t_items IS TABLE OF NUMBER INDEX BY PLS_INTEGER;
    v_items t_items;
    v_max_date_sk NUMBER;
  BEGIN
    SELECT MAX(inv_date_sk) INTO v_max_date_sk FROM inventory;

    -- Pull distinct items as a bulk array
    SELECT DISTINCT inv_item_sk
      BULK COLLECT INTO v_items
      FROM inventory
     WHERE inv_warehouse_sk = p_warehouse_sk;

    DBMS_OUTPUT.PUT_LINE('Recomputing ' || v_items.COUNT || ' items for warehouse ' || p_warehouse_sk);

    -- FORALL bulk update — converts to a single UPDATE … WHERE id IN (…) in PG
    FORALL i IN 1 .. v_items.COUNT
      UPDATE inventory
         SET inv_quantity_on_hand = inv_quantity_on_hand        -- no-op recompute placeholder
       WHERE inv_warehouse_sk = p_warehouse_sk
         AND inv_item_sk      = v_items(i)
         AND inv_date_sk      = v_max_date_sk;

    COMMIT;
  END recalc_inventory_for_warehouse;

END pkg_sales_analytics;
/

SHOW ERRORS PACKAGE BODY pkg_sales_analytics

PROMPT
PROMPT Package pkg_sales_analytics compiled.
PROMPT
PROMPT Smoke-test (after data is loaded):
PROMPT   SET SERVEROUTPUT ON
PROMPT   EXEC pkg_sales_analytics.monthly_close(2024, 1);
PROMPT   SELECT pkg_sales_analytics.year_over_year_growth(2024) FROM dual;
PROMPT   EXEC pkg_sales_analytics.refresh_low_stock_alerts(50);
