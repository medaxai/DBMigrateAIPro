-- SQL*Plus ends a PL/SQL statement at the first blank line unless told
-- otherwise, which chops every routine below off at its first paragraph break
-- and reports the remainder as SP2-0734 "unknown command". Keep this line
-- first when running the file with @ or pasting it into a session.
SET SQLBLANKLINES ON
SET DEFINE OFF

-- Standalone function and procedure.
--
-- The function is DETERMINISTIC and leans on Oracle-specific scalar
-- behaviour: DECODE, NVL2, an analytic in a scalar subquery, number and date
-- format masks, and the fact that '' IS NULL in Oracle but not elsewhere.
--
-- The procedure carries IN OUT parameters, defaults, a labelled nested block,
-- GOTO, and exception handling that reads SQLCODE/SQLERRM.

CREATE OR REPLACE FUNCTION FN_RISK_SCORE (
  p_account_id IN NUMBER,
  p_asof       IN DATE DEFAULT SYSDATE
) RETURN NUMBER DETERMINISTIC IS

  l_balance   PS_ACCOUNT.BALANCE%TYPE;
  l_status    PS_ACCOUNT.STATUS%TYPE;
  l_recent    PLS_INTEGER;
  l_rank      NUMBER;
  l_score     NUMBER := 0;
  l_opened    DATE;
  l_status_weight NUMBER;
  l_balance_weight NUMBER;
BEGIN
  SELECT BALANCE, STATUS, OPENED_ON
    INTO l_balance, l_status, l_opened
    FROM PS_ACCOUNT
   WHERE ACCOUNT_ID = p_account_id;

  SELECT COUNT(*)
    INTO l_recent
    FROM PS_TXN
   WHERE ACCOUNT_ID = p_account_id
     AND TXN_TS >= CAST(p_asof AS TIMESTAMP) - INTERVAL '30' DAY;

  -- Analytic function inside a scalar subquery.
  SELECT NVL(MAX(rnk), 0) INTO l_rank FROM (
    SELECT RANK() OVER (ORDER BY BALANCE DESC) AS rnk
      FROM PS_ACCOUNT
     WHERE ACCOUNT_ID = p_account_id
  );

  -- DECODE and NVL2 are SQL functions and cannot be called from a PL/SQL
  -- expression (PLS-00204 / PLS-00201), so they are evaluated in a query.
  -- Both still have to be converted; this is just where Oracle allows them.
  SELECT DECODE(l_status, 'FROZEN', 40, 'CLOSED', 25, 0),
         NVL2(l_balance, LEAST(GREATEST(ROUND(l_balance / 10000), 0), 30), 15)
    INTO l_status_weight, l_balance_weight
    FROM DUAL;

  l_score :=
      l_status_weight
    + l_balance_weight
    + CASE
        WHEN l_recent > 100 THEN 20
        WHEN l_recent BETWEEN 10 AND 100 THEN 10
        ELSE 0
      END
    + TRUNC(MONTHS_BETWEEN(p_asof, l_opened) / 12)
    + l_rank;

  RETURN LEAST(l_score, 100);
EXCEPTION
  WHEN NO_DATA_FOUND THEN
    RETURN -1;
END FN_RISK_SCORE;
/

CREATE OR REPLACE PROCEDURE SP_REBUILD_SUMMARY (
  p_root        IN     NUMBER,
  p_scanned     IN OUT PLS_INTEGER,
  p_closed      OUT    PLS_INTEGER,
  p_dry_run     IN     BOOLEAN  DEFAULT FALSE,
  p_threshold   IN     NUMBER   DEFAULT 1000
) AS
  l_now      TIMESTAMP(6) := SYSTIMESTAMP;
  l_score    NUMBER;
  l_skip     BOOLEAN := FALSE;
  l_msg      VARCHAR2(400);
BEGIN
  p_scanned := NVL(p_scanned, 0);
  p_closed  := 0;

  <<outer_scan>>
  FOR acct IN (
    SELECT ACCOUNT_ID, NAME, BALANCE, STATUS
      FROM PS_ACCOUNT
     START WITH ACCOUNT_ID = p_root
   CONNECT BY PRIOR ACCOUNT_ID = PARENT_ID
  ) LOOP
    p_scanned := p_scanned + 1;

    <<score_block>>
    DECLARE
      l_local_err VARCHAR2(200);
    BEGIN
      l_score := FN_RISK_SCORE(acct.ACCOUNT_ID);

      IF l_score < 0 THEN
        GOTO next_account;
      END IF;

      IF acct.BALANCE < p_threshold AND acct.STATUS = 'OPEN' THEN
        IF p_dry_run THEN
          DBMS_OUTPUT.PUT_LINE('would close ' || acct.NAME);
        ELSE
          UPDATE PS_ACCOUNT
             SET STATUS = 'CLOSED', CLOSED_AT = l_now
           WHERE ACCOUNT_ID = acct.ACCOUNT_ID;
          p_closed := p_closed + SQL%ROWCOUNT;
        END IF;
      END IF;
    EXCEPTION
      WHEN VALUE_ERROR THEN
        l_local_err := 'value error on ' || acct.ACCOUNT_ID;
        DBMS_OUTPUT.PUT_LINE(l_local_err);
      WHEN OTHERS THEN
        l_msg := 'account ' || acct.ACCOUNT_ID || ' failed: ' ||
                 SQLCODE || ' - ' || SUBSTR(SQLERRM, 1, 200);
        PKG_ACCOUNT_ENGINE.audit_now('PS_ACCOUNT', 'ERROR', l_msg);
        l_skip := TRUE;
    END score_block;

    <<next_account>>
    NULL;
  END LOOP outer_scan;

  IF l_skip THEN
    PKG_ACCOUNT_ENGINE.audit_now('PS_ACCOUNT', 'PARTIAL',
      'scanned=' || p_scanned || ' closed=' || p_closed);
  END IF;

  IF NOT p_dry_run THEN
    COMMIT;
  END IF;
EXCEPTION
  WHEN OTHERS THEN
    ROLLBACK;
    RAISE_APPLICATION_ERROR(-20020,
      'rebuild failed at ' || TO_CHAR(l_now, 'YYYY-MM-DD HH24:MI:SS.FF6') ||
      ': ' || SQLERRM);
END SP_REBUILD_SUMMARY;
/
