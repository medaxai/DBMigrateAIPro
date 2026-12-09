-- SQL*Plus ends a PL/SQL statement at the first blank line unless told
-- otherwise, which chops every routine below off at its first paragraph break
-- and reports the remainder as SP2-0734 "unknown command". Keep this line
-- first when running the file with @ or pasting it into a session.
SET SQLBLANKLINES ON
SET DEFINE OFF

SET SERVEROUTPUT ON

-- Anonymous blocks.
--
-- PostgreSQL has DO $$ ... $$, so the shape maps — but a DO block cannot take
-- parameters, cannot return a value, and cannot declare the collection types
-- used here at block level. These exercise nested blocks, bulk binds,
-- dynamic SQL and a REF CURSOR consumed by the caller.


-- 1. BULK COLLECT into a collection, then a bulk update.
DECLARE
  TYPE t_ids  IS TABLE OF PS_ACCOUNT.ACCOUNT_ID%TYPE;
  TYPE t_bals IS TABLE OF PS_ACCOUNT.BALANCE%TYPE;
  l_ids  t_ids;
  l_bals t_bals;
  l_cnt  PLS_INTEGER;
BEGIN
  SELECT ACCOUNT_ID, BALANCE
    BULK COLLECT INTO l_ids, l_bals
    FROM PS_ACCOUNT
   WHERE STATUS = 'OPEN'
   ORDER BY ACCOUNT_ID;

  DBMS_OUTPUT.PUT_LINE('collected ' || l_ids.COUNT || ' open account(s)');

  FORALL i IN INDICES OF l_ids
    UPDATE PS_ACCOUNT
       SET BALANCE = ROUND(l_bals(i), 2)
     WHERE ACCOUNT_ID = l_ids(i);

  l_cnt := SQL%ROWCOUNT;
  DBMS_OUTPUT.PUT_LINE('normalised ' || l_cnt || ' row(s)');
  ROLLBACK;
END;
/

-- 2. Nested blocks, a declared exception, and re-raise after logging.
DECLARE
  e_too_deep EXCEPTION;
  l_depth    PLS_INTEGER := 0;
BEGIN
  <<walk>>
  FOR r IN (SELECT ACCOUNT_ID, LEVEL AS lvl
              FROM PS_ACCOUNT
             START WITH PARENT_ID IS NULL
           CONNECT BY PRIOR ACCOUNT_ID = PARENT_ID) LOOP
    BEGIN
      l_depth := GREATEST(l_depth, r.lvl);
      IF r.lvl > 10 THEN
        RAISE e_too_deep;
      END IF;
    EXCEPTION
      WHEN e_too_deep THEN
        DBMS_OUTPUT.PUT_LINE('hierarchy deeper than 10 at ' || r.ACCOUNT_ID);
        RAISE;
    END;
  END LOOP walk;
  DBMS_OUTPUT.PUT_LINE('max depth ' || l_depth);
END;
/

-- 3. Dynamic SQL built at runtime — the case static analysis cannot resolve,
--    because the statement does not exist until the block runs.
DECLARE
  l_table  VARCHAR2(30) := 'PS_ACCOUNT';
  l_col    VARCHAR2(30) := 'BALANCE';
  l_sql    VARCHAR2(1000);
  l_total  NUMBER;
  l_cur    SYS_REFCURSOR;
  l_id     NUMBER;
  l_name   VARCHAR2(80);
BEGIN
  l_sql := 'SELECT SUM(' || DBMS_ASSERT.SIMPLE_SQL_NAME(l_col) || ') FROM '
        || DBMS_ASSERT.SIMPLE_SQL_NAME(l_table)
        || ' WHERE STATUS = :s';
  EXECUTE IMMEDIATE l_sql INTO l_total USING 'OPEN';
  DBMS_OUTPUT.PUT_LINE('dynamic total = ' || NVL(TO_CHAR(l_total), 'null'));

  OPEN l_cur FOR
    'SELECT ACCOUNT_ID, NAME FROM PS_ACCOUNT WHERE BALANCE > :b ORDER BY 1'
    USING 0;
  LOOP
    FETCH l_cur INTO l_id, l_name;
    EXIT WHEN l_cur%NOTFOUND;
    DBMS_OUTPUT.PUT_LINE('  ' || l_id || ' ' || l_name);
  END LOOP;
  CLOSE l_cur;
EXCEPTION
  WHEN OTHERS THEN
    IF l_cur%ISOPEN THEN
      CLOSE l_cur;
    END IF;
    RAISE;
END;
/

-- 4. Calls the package: pipelined table function, overload resolution,
--    a VARRAY argument and OUT parameters.
DECLARE
  l_amounts  PKG_ACCOUNT_ENGINE.t_amount_arr := PKG_ACCOUNT_ENGINE.t_amount_arr(10.5, 20.25, 30);
  l_posted   PLS_INTEGER;
  l_rejected PLS_INTEGER;
  l_report   CLOB;
  l_scanned  PLS_INTEGER := 0;
  l_closed   PLS_INTEGER;
BEGIN
  FOR t IN (SELECT * FROM TABLE(PKG_ACCOUNT_ENGINE.tree_from(1))) LOOP
    DBMS_OUTPUT.PUT_LINE(LPAD(' ', t.depth * 2) || t.name ||
                         ' = ' || t.balance);
  END LOOP;

  DBMS_OUTPUT.PUT_LINE('by id   : ' || PKG_ACCOUNT_ENGINE.balance_of(1));
  DBMS_OUTPUT.PUT_LINE('by name : ' || PKG_ACCOUNT_ENGINE.balance_of('Europe'));

  PKG_ACCOUNT_ENGINE.post_batch(
    p_account_id => 2, p_amounts => l_amounts, p_kind => 'CR',
    p_posted => l_posted, p_rejected => l_rejected);
  DBMS_OUTPUT.PUT_LINE('posted=' || l_posted || ' rejected=' || l_rejected);

  l_report := PKG_ACCOUNT_ENGINE.rollup_and_report(1);
  DBMS_OUTPUT.PUT_LINE(DBMS_LOB.SUBSTR(l_report, 400, 1));

  SP_REBUILD_SUMMARY(p_root => 1, p_scanned => l_scanned,
                     p_closed => l_closed, p_dry_run => TRUE);
  DBMS_OUTPUT.PUT_LINE('scanned=' || l_scanned || ' closed=' || l_closed);
  ROLLBACK;
END;
/
