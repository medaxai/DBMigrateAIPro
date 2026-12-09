-- === BLOCK  ===
-- Standalone function and procedure.
--
-- The function is DETERMINISTIC and leans on Oracle-specific scalar
-- behaviour: DECODE, NVL2, an analytic in a scalar subquery, NUMERIC and TIMESTAMP
-- format masks, and the fact that '' IS NULL in Oracle but not elsewhere.
--
-- The procedure carries IN OUT parameters, defaults, a labelled nested block,
-- GOTO, and exception handling that reads SQLCODE/SQLERRM.

-- === FUNCTION FN_RISK_SCORE ===
CREATE OR REPLACE FUNCTION FN_RISK_SCORE(p_account_id NUMERIC, p_asof TIMESTAMP DEFAULT CURRENT_TIMESTAMP)
  RETURNS NUMERIC
  LANGUAGE plpgsql
  IMMUTABLE
AS $$
DECLARE

  l_balance   PS_ACCOUNT.BALANCE%TYPE;
  l_status    PS_ACCOUNT.STATUS%TYPE;
  l_recent    INTEGER;
  l_rank      NUMERIC;
  l_score     NUMERIC := 0;
  l_opened    TIMESTAMP;
  l_status_weight NUMERIC;
  l_balance_weight NUMERIC;
BEGIN
  SELECT BALANCE, STATUS, OPENED_ON
    INTO STRICT l_balance, l_status, l_opened
    FROM PS_ACCOUNT
   WHERE ACCOUNT_ID = p_account_id;

  SELECT COUNT(*)
    INTO STRICT l_recent
    FROM PS_TXN
   WHERE ACCOUNT_ID = p_account_id
     AND TXN_TS >= CAST(p_asof AS TIMESTAMP) - INTERVAL '30' DAY;

  -- Analytic function inside a scalar subquery.
  SELECT COALESCE(MAX(rnk), 0) INTO STRICT l_rank FROM (
    SELECT RANK() OVER (ORDER BY BALANCE DESC) AS rnk
      FROM PS_ACCOUNT
     WHERE ACCOUNT_ID = p_account_id
  );

  -- DECODE and NVL2 are SQL functions and cannot be called from a PL/SQL
  -- expression (PLS-00204 / PLS-00201), so they are evaluated in a query.
  -- Both still have to be converted; this is just where Oracle allows them.
  SELECT CASE l_status WHEN 'FROZEN' THEN 40 WHEN 'CLOSED' THEN 25 ELSE 0 END,
         CASE WHEN l_balance IS NOT NULL THEN LEAST(GREATEST(ROUND(l_balance / 10000) ELSE 0 END, 30), 15)
    INTO STRICT l_status_weight, l_balance_weight;

  l_score :=
      l_status_weight
    + l_balance_weight
    + CASE
        WHEN l_recent > 100 THEN 20
        WHEN l_recent BETWEEN 10 AND 100 THEN 10
        ELSE 0
      END
    + TRUNC(EXTRACT(YEAR FROM AGE(p_asof, l_opened)) * 12 + EXTRACT(MONTH FROM AGE(p_asof, l_opened)) / 12)
    + l_rank;

  RETURN LEAST(l_score, 100);
EXCEPTION
  WHEN NO_DATA_FOUND THEN
    RETURN -1;
END;
/;
$$;

-- === PROCEDURE SP_REBUILD_SUMMARY ===
CREATE OR REPLACE FUNCTION SP_REBUILD_SUMMARY(p_root NUMERIC, INOUT p_scanned INTEGER, OUT p_closed INTEGER, p_dry_run BOOLEAN DEFAULT FALSE, p_threshold NUMERIC DEFAULT 1000)
  LANGUAGE plpgsql
  VOLATILE
AS $$
DECLARE
  l_now      TIMESTAMP(6) := CURRENT_TIMESTAMP;
  l_score    NUMERIC;
  l_skip     BOOLEAN := FALSE;
  l_msg      VARCHAR(400);
BEGIN
  p_scanned := COALESCE(p_scanned, 0);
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
      l_local_err VARCHAR(200);
    BEGIN
      l_score := FN_RISK_SCORE(acct.ACCOUNT_ID);

      IF l_score < 0 THEN
        GOTO next_account;
      END IF;

      IF acct.BALANCE < p_threshold AND acct.STATUS = 'OPEN' THEN
        IF p_dry_run THEN
          RAISE NOTICE '%', 'would close ' || acct.NAME;
        ELSE
          UPDATE PS_ACCOUNT
             SET STATUS = 'CLOSED', CLOSED_AT = l_now
           WHERE ACCOUNT_ID = acct.ACCOUNT_ID;
          p_closed := p_closed + v_row_count -- use: GET DIAGNOSTICS v_row_count = ROW_COUNT;
        END IF;
      END IF;
    EXCEPTION
      WHEN invalid_text_representation THEN
        l_local_err := 'value error on ' || acct.ACCOUNT_ID;
        RAISE NOTICE '%', l_local_err;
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
    RAISE EXCEPTION '%', 'rebuild failed at ' || TO_CHAR(l_now, 'YYYY-MM-DD HH24:MI:SS.FF6' ||
      ': ' || SQLERRM);
END;
/;
$$;
