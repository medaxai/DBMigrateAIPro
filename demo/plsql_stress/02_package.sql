-- SQL*Plus ends a PL/SQL statement at the first blank line unless told
-- otherwise, which chops every routine below off at its first paragraph break
-- and reports the remainder as SP2-0734 "unknown command". Keep this line
-- first when running the file with @ or pasting it into a session.
SET SQLBLANKLINES ON
SET DEFINE OFF

-- A package that uses the constructs transpilers actually struggle with:
-- package state, overloading, collection types, a pipelined function,
-- BULK COLLECT + FORALL SAVE EXCEPTIONS, an autonomous transaction, dynamic
-- SQL with RETURNING INTO, a REF CURSOR out-parameter, hierarchical query,
-- MERGE, and user-defined exceptions bound with PRAGMA EXCEPTION_INIT.

CREATE OR REPLACE PACKAGE PKG_ACCOUNT_ENGINE AS

  -- Package state: survives for the session. PostgreSQL has no equivalent,
  -- which is the point of including it.
  g_call_count   PLS_INTEGER := 0;
  g_last_actor   VARCHAR2(60);

  TYPE t_balance_row IS RECORD (
    account_id  PS_ACCOUNT.ACCOUNT_ID%TYPE,
    name        PS_ACCOUNT.NAME%TYPE,
    balance     PS_ACCOUNT.BALANCE%TYPE,
    depth       NUMBER          -- not PLS_INTEGER: a pipelined
                                -- collection's element type must
                                -- be SQL-compatible (PLS-00630)
  );
  TYPE t_balance_tab  IS TABLE OF t_balance_row;
  TYPE t_id_map       IS TABLE OF NUMBER INDEX BY VARCHAR2(40);
  TYPE t_amount_arr   IS VARRAY(500) OF NUMBER(16,2);
  TYPE t_acct_cursor  IS REF CURSOR RETURN PS_ACCOUNT%ROWTYPE;

  e_frozen_account EXCEPTION;
  PRAGMA EXCEPTION_INIT(e_frozen_account, -20010);

  e_deadlock EXCEPTION;
  PRAGMA EXCEPTION_INIT(e_deadlock, -60);

  -- Overloaded: by id, and by name.
  FUNCTION balance_of (p_account_id IN NUMBER) RETURN NUMBER;
  FUNCTION balance_of (p_name IN VARCHAR2) RETURN NUMBER;

  FUNCTION tree_from (p_root IN NUMBER) RETURN t_balance_tab PIPELINED;

  PROCEDURE post_batch (p_account_id IN NUMBER,
                        p_amounts    IN t_amount_arr,
                        p_kind       IN VARCHAR2 DEFAULT 'CREDIT',
                        p_posted     OUT PLS_INTEGER,
                        p_rejected   OUT PLS_INTEGER);

  PROCEDURE audit_now (p_tbl IN VARCHAR2, p_op IN VARCHAR2,
                       p_detail IN VARCHAR2);

  PROCEDURE open_accounts (p_status IN VARCHAR2, p_cur OUT t_acct_cursor);

  FUNCTION rollup_and_report (p_root IN NUMBER) RETURN CLOB;

END PKG_ACCOUNT_ENGINE;
/

CREATE OR REPLACE PACKAGE BODY PKG_ACCOUNT_ENGINE AS

  -- Private helper, visible only inside the body.
  FUNCTION norm_kind (p_kind IN VARCHAR2) RETURN VARCHAR2 IS
  BEGIN
    RETURN CASE UPPER(NVL(p_kind, 'CREDIT'))
             WHEN 'CR'     THEN 'CREDIT'
             WHEN 'DR'     THEN 'DEBIT'
             WHEN 'CREDIT' THEN 'CREDIT'
             WHEN 'DEBIT'  THEN 'DEBIT'
             ELSE 'CREDIT'
           END;
  END norm_kind;

  FUNCTION balance_of (p_account_id IN NUMBER) RETURN NUMBER IS
    l_bal PS_ACCOUNT.BALANCE%TYPE;
  BEGIN
    g_call_count := g_call_count + 1;
    SELECT BALANCE INTO l_bal
      FROM PS_ACCOUNT
     WHERE ACCOUNT_ID = p_account_id;
    RETURN l_bal;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RETURN NULL;
    WHEN TOO_MANY_ROWS THEN
      RAISE_APPLICATION_ERROR(-20001, 'ambiguous account ' || p_account_id);
  END balance_of;

  FUNCTION balance_of (p_name IN VARCHAR2) RETURN NUMBER IS
    l_bal PS_ACCOUNT.BALANCE%TYPE;
  BEGIN
    g_call_count := g_call_count + 1;
    SELECT BALANCE INTO l_bal
      FROM PS_ACCOUNT
     WHERE UPPER(NAME) = UPPER(p_name);
    RETURN l_bal;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN RETURN NULL;
    WHEN TOO_MANY_ROWS THEN
      RAISE_APPLICATION_ERROR(-20002, 'ambiguous name ' || p_name);
  END balance_of;

  -- Pipelined over a hierarchical query: two things at once that a converter
  -- has to unpick — PIPE ROW becomes a set-returning function, CONNECT BY
  -- becomes WITH RECURSIVE.
  FUNCTION tree_from (p_root IN NUMBER) RETURN t_balance_tab PIPELINED IS
    l_row t_balance_row;
  BEGIN
    FOR r IN (
      SELECT ACCOUNT_ID, NAME, BALANCE, LEVEL AS lvl
        FROM PS_ACCOUNT
       START WITH ACCOUNT_ID = p_root
     CONNECT BY PRIOR ACCOUNT_ID = PARENT_ID
       ORDER SIBLINGS BY NAME
    ) LOOP
      l_row.account_id := r.ACCOUNT_ID;
      l_row.name       := r.NAME;
      l_row.balance    := r.BALANCE;
      l_row.depth      := r.lvl;
      PIPE ROW (l_row);
    END LOOP;
    RETURN;
  END tree_from;

  PROCEDURE post_batch (p_account_id IN NUMBER,
                        p_amounts    IN t_amount_arr,
                        p_kind       IN VARCHAR2 DEFAULT 'CREDIT',
                        p_posted     OUT PLS_INTEGER,
                        p_rejected   OUT PLS_INTEGER) IS
    l_status  PS_ACCOUNT.STATUS%TYPE;
    l_kind    VARCHAR2(10) := norm_kind(p_kind);
    l_ids     DBMS_SQL.NUMBER_TABLE;
    bulk_errs EXCEPTION;
    PRAGMA EXCEPTION_INIT(bulk_errs, -24381);
  BEGIN
    p_posted   := 0;
    p_rejected := 0;

    SELECT STATUS INTO l_status
      FROM PS_ACCOUNT
     WHERE ACCOUNT_ID = p_account_id
       FOR UPDATE OF BALANCE;

    IF l_status = 'FROZEN' THEN
      RAISE_APPLICATION_ERROR(-20010, 'account ' || p_account_id || ' is frozen');
    END IF;

    -- FORALL with SAVE EXCEPTIONS: the loop keeps going past a failing row
    -- and the failures are read afterwards out of SQL%BULK_EXCEPTIONS.
    BEGIN
      FORALL i IN 1 .. p_amounts.COUNT SAVE EXCEPTIONS
        INSERT INTO PS_TXN (TXN_ID, ACCOUNT_ID, AMOUNT, KIND, NOTE)
        VALUES (PS_TXN_SEQ.NEXTVAL, p_account_id,
                CASE WHEN l_kind = 'DEBIT' THEN -ABS(p_amounts(i))
                     ELSE ABS(p_amounts(i)) END,
                l_kind,
                'batch ' || TO_CHAR(SYSDATE, 'YYYY-MM-DD HH24:MI:SS'));
      p_posted := SQL%ROWCOUNT;
    EXCEPTION
      WHEN bulk_errs THEN
        p_rejected := SQL%BULK_EXCEPTIONS.COUNT;
        p_posted   := p_amounts.COUNT - p_rejected;
        FOR i IN 1 .. SQL%BULK_EXCEPTIONS.COUNT LOOP
          DBMS_OUTPUT.PUT_LINE(
            'row ' || SQL%BULK_EXCEPTIONS(i).ERROR_INDEX ||
            ' failed: ' || SQLERRM(-SQL%BULK_EXCEPTIONS(i).ERROR_CODE));
        END LOOP;
    END;

    UPDATE PS_ACCOUNT
       SET BALANCE = BALANCE + (SELECT NVL(SUM(AMOUNT), 0)
                                  FROM PS_TXN
                                 WHERE ACCOUNT_ID = p_account_id)
     WHERE ACCOUNT_ID = p_account_id;

    audit_now('PS_TXN', 'BATCH',
              'posted=' || p_posted || ' rejected=' || p_rejected);
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RAISE_APPLICATION_ERROR(-20003, 'no such account ' || p_account_id);
    WHEN e_deadlock THEN
      ROLLBACK;
      RAISE;
  END post_batch;

  -- Autonomous transaction: commits independently of the caller, so an audit
  -- row survives a rollback of the work that produced it. No direct
  -- PostgreSQL equivalent.
  PROCEDURE audit_now (p_tbl IN VARCHAR2, p_op IN VARCHAR2,
                       p_detail IN VARCHAR2) IS
    PRAGMA AUTONOMOUS_TRANSACTION;
  BEGIN
    INSERT INTO PS_AUDIT (TBL, OP, DETAIL)
    VALUES (p_tbl, p_op, SUBSTR(p_detail, 1, 400));
    COMMIT;
  EXCEPTION
    WHEN OTHERS THEN
      ROLLBACK;
  END audit_now;

  PROCEDURE open_accounts (p_status IN VARCHAR2, p_cur OUT t_acct_cursor) IS
  BEGIN
    OPEN p_cur FOR
      SELECT * FROM PS_ACCOUNT WHERE STATUS = p_status ORDER BY ACCOUNT_ID;
  END open_accounts;

  FUNCTION rollup_and_report (p_root IN NUMBER) RETURN CLOB IS
    l_out      CLOB;
    l_total    NUMBER(16,2) := 0;
    l_map      t_id_map;
    l_key      VARCHAR2(40);
    l_sql      VARCHAR2(4000);
    l_affected PLS_INTEGER;
    l_name     PS_ACCOUNT.NAME%TYPE;

    CURSOR c_desc (cp_root NUMBER) IS
      SELECT a.ACCOUNT_ID, a.NAME, a.BALANCE, LEVEL AS lvl
        FROM PS_ACCOUNT a
       START WITH a.ACCOUNT_ID = cp_root
     CONNECT BY PRIOR a.ACCOUNT_ID = a.PARENT_ID;

    r_desc c_desc%ROWTYPE;
  BEGIN
    DBMS_LOB.CREATETEMPORARY(l_out, TRUE);
    DBMS_LOB.APPEND(l_out, TO_CLOB('rollup for root ' || p_root || CHR(10)));

    OPEN c_desc(p_root);
    LOOP
      FETCH c_desc INTO r_desc;
      EXIT WHEN c_desc%NOTFOUND;
      l_total := l_total + NVL(r_desc.BALANCE, 0);
      l_map(TO_CHAR(r_desc.ACCOUNT_ID)) := NVL(r_desc.BALANCE, 0);
      DBMS_LOB.APPEND(l_out,
        TO_CLOB(LPAD(' ', r_desc.lvl * 2) || r_desc.NAME || ' = ' ||
                TO_CHAR(r_desc.BALANCE, 'FM999G999G990D00') || CHR(10)));
    END LOOP;
    CLOSE c_desc;

    -- Associative array traversal.
    l_key := l_map.FIRST;
    WHILE l_key IS NOT NULL LOOP
      l_key := l_map.NEXT(l_key);
    END LOOP;

    -- Dynamic SQL with a bind and RETURNING INTO.
    l_sql := 'UPDATE PS_ACCOUNT SET BALANCE = BALANCE WHERE ACCOUNT_ID = :1 '
          || 'RETURNING NAME INTO :2';
    EXECUTE IMMEDIATE l_sql USING p_root RETURNING INTO l_name;
    l_affected := SQL%ROWCOUNT;

    -- MERGE, and an analytic function in the source query.
    MERGE INTO PS_AUDIT t
    USING (SELECT 'PS_ACCOUNT' AS tbl, 'ROLLUP' AS op,
                  'total=' || TO_CHAR(l_total) AS detail
             FROM DUAL) s
       ON (t.TBL = s.tbl AND t.OP = s.op)
     WHEN MATCHED THEN
       UPDATE SET t.DETAIL = s.detail, t.WHEN_TS = SYSTIMESTAMP
     WHEN NOT MATCHED THEN
       INSERT (TBL, OP, DETAIL) VALUES (s.tbl, s.op, s.detail);

    DBMS_LOB.APPEND(l_out, TO_CLOB('total = ' || TO_CHAR(l_total) ||
                                   ' rows=' || l_affected ||
                                   ' root=' || NVL(l_name, '?') || CHR(10)));
    g_last_actor := USER;
    RETURN l_out;
  EXCEPTION
    WHEN OTHERS THEN
      IF c_desc%ISOPEN THEN
        CLOSE c_desc;
      END IF;
      DBMS_OUTPUT.PUT_LINE('rollup failed: ' || SQLCODE || ' ' || SQLERRM);
      RAISE;
  END rollup_and_report;

END PKG_ACCOUNT_ENGINE;
/
