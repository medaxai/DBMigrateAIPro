-- === BLOCK  ===
-- Anonymous blocks.
--
-- PostgreSQL has DO $$ ... $$, so the shape maps — but a DO block cannot take
-- parameters, cannot return a value, and cannot declare the collection types
-- used here at block level. These exercise nested blocks, bulk binds,
-- dynamic SQL and a REF CURSOR consumed by the caller.

SET SERVEROUTPUT ON

-- 1. BULK COLLECT into a collection, then a bulk update.
DECLARE
  TYPE t_ids  IS TABLE OF PS_ACCOUNT.ACCOUNT_ID%TYPE;
  TYPE t_bals IS TABLE OF PS_ACCOUNT.BALANCE%TYPE;
  l_ids  t_ids;
  l_bals t_bals;
  l_cnt  INTEGER;
BEGIN
  SELECT ACCOUNT_ID, BALANCE
    BULK COLLECT INTO l_ids, l_bals
    FROM PS_ACCOUNT
   WHERE STATUS = 'OPEN'
   ORDER BY ACCOUNT_ID;

  RAISE NOTICE '%', 'collected ' || l_ids.COUNT || ' open account(s)';

  FORALL i IN INDICES OF l_ids
    UPDATE PS_ACCOUNT
       SET BALANCE = ROUND(l_bals(i), 2)
     WHERE ACCOUNT_ID = l_ids(i);

  l_cnt := v_row_count -- use: GET DIAGNOSTICS v_row_count = ROW_COUNT;
  RAISE NOTICE '%', 'normalised ' || l_cnt || ' row(s)';
  ROLLBACK;
END;
/

-- 2. Nested blocks, a declared exception, and re-raise after logging.
DECLARE
  e_too_deep EXCEPTION;
  l_depth    INTEGER := 0;
BEGIN
  <<walk>>
  FOR r IN (SELECT ACCOUNT_ID, LEVEL AS lvl
              FROM PS_ACCOUNT
             START WITH PARENT_ID IS NULL
           CONNECT BY PRIOR ACCOUNT_ID = PARENT_ID) LOOP
    BEGIN
      l_depth := GREATEST(l_depth, r.lvl);
      IF r.lvl > 10 THEN
        RAISE EXCEPTION 'e_too_deep';
      END IF;
    EXCEPTION
      WHEN e_too_deep THEN
        RAISE NOTICE '%', 'hierarchy deeper than 10 at ' || r.ACCOUNT_ID;
        RAISE;
    END;
  END LOOP walk;
  RAISE NOTICE '%', 'max depth ' || l_depth;
END;
/

-- 3. Dynamic SQL built at runtime — the case static analysis cannot resolve,
--    because the statement does not exist until the block runs.
DECLARE
  l_table  VARCHAR(30) := 'PS_ACCOUNT';
  l_col    VARCHAR(30) := 'BALANCE';
  l_sql    VARCHAR(1000);
  l_total  NUMERIC;
  l_cur    SYS_REFCURSOR;
  l_id     NUMERIC;
  l_name   VARCHAR(80);
BEGIN
  l_sql := 'SELECT SUM(' || DBMS_ASSERT.SIMPLE_SQL_NAME(l_col) || ') FROM '
        || DBMS_ASSERT.SIMPLE_SQL_NAME(l_table)
        || ' WHERE STATUS = :s';
  EXECUTE l_sql INTO l_total USING 'OPEN';
  RAISE NOTICE '%', 'dynamic total = ' || COALESCE(TO_CHAR(l_total), 'null');

  OPEN l_cur FOR
    'SELECT ACCOUNT_ID, NAME FROM PS_ACCOUNT WHERE BALANCE > :b ORDER BY 1'
    USING 0;
  LOOP
    FETCH l_cur INTO l_id, l_name;
    EXIT WHEN NOT FOUND;
    RAISE NOTICE '%', '  ' || l_id || ' ' || l_name;
  END LOOP;
  CLOSE l_cur;
EXCEPTION
  WHEN OTHERS THEN
    IF FALSE -- %ISOPEN not supported in PG, check manually THEN
      CLOSE l_cur;
    END IF;
    RAISE;
END;
/

-- 4. Calls the package: pipelined table function, overload resolution,
--    a VARRAY argument and OUT parameters.
DECLARE
  l_amounts  PKG_ACCOUNT_ENGINE.t_amount_arr := PKG_ACCOUNT_ENGINE.t_amount_arr(10.5, 20.25, 30);
  l_posted   INTEGER;
  l_rejected INTEGER;
  l_report   TEXT;
  l_scanned  INTEGER := 0;
  l_closed   INTEGER;
BEGIN
  FOR t IN (SELECT * FROM TABLE(PKG_ACCOUNT_ENGINE.tree_from(1))) LOOP
    RAISE NOTICE '%', LPAD(' ', t.depth * 2) || t.name ||
                         ' = ' || t.balance;
  END LOOP;

  RAISE NOTICE '%', 'by id   : ' || PKG_ACCOUNT_ENGINE.balance_of(1);
  RAISE NOTICE '%', 'by name : ' || PKG_ACCOUNT_ENGINE.balance_of('Europe');

  PKG_ACCOUNT_ENGINE.post_batch(
    p_account_id => 2, p_amounts => l_amounts, p_kind => 'CR',
    p_posted => l_posted, p_rejected => l_rejected);
  RAISE NOTICE '%', 'posted=' || l_posted || ' rejected=' || l_rejected;

  l_report := PKG_ACCOUNT_ENGINE.rollup_and_report(1);
  RAISE NOTICE '%', DBMS_LOB.SUBSTR(l_report, 400, 1);

  SP_REBUILD_SUMMARY(p_root => 1, p_scanned => l_scanned,
                     p_closed => l_closed, p_dry_run => TRUE);
  RAISE NOTICE '%', 'scanned=' || l_scanned || ' closed=' || l_closed;
  ROLLBACK;
END;
/
