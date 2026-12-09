-- === BLOCK  ===
-- Triggers.
--
-- PostgreSQL has no trigger bodies: a trigger calls a function that RETURNS
-- trigger, and :NEW/:OLD become NEW/OLD. A row trigger that assigns to :NEW
-- has to become a BEFORE trigger returning NEW. A compound trigger has no
-- equivalent at all and has to be decomposed into separate triggers plus
-- somewhere to keep the state its sections shared.

-- 1. BEFORE INSERT OR UPDATE, row level, with a WHEN clause and :NEW writes.

-- === TRIGGER TRG_PS_ACCOUNT_BIU ===
CREATE OR REPLACE FUNCTION TRG_PS_ACCOUNT_BIU_fn()
  RETURNS trigger
  LANGUAGE plpgsql
AS $$
DECLARE
  l_prev PS_ACCOUNT.STATUS%TYPE;
BEGIN
  NEW.NAME := TRIM(NEW.NAME);

  IF INSERTING THEN
    NEW.OPENED_ON := COALESCE(NEW.OPENED_ON, CURRENT_TIMESTAMP);
    NEW.STATUS    := COALESCE(NEW.STATUS, 'OPEN');
  ELSIF UPDATING THEN
    l_prev := OLD.STATUS;
    IF l_prev = 'CLOSED' AND NEW.STATUS <> 'CLOSED' THEN
      RAISE EXCEPTION '%', 'a closed account cannot be reopened';
    END IF;
    IF NEW.STATUS = 'CLOSED' AND OLD.STATUS <> 'CLOSED' THEN
      NEW.CLOSED_AT := CURRENT_TIMESTAMP;
    END IF;
  END IF;

  IF UPDATING('BALANCE') AND NEW.BALANCE < 0 AND NEW.STATUS = 'OPEN' THEN
    NEW.STATUS := 'FROZEN';
  END IF;
END;
/

-- 2. AFTER statement level — fires once per statement, not per row.
  RETURN NEW;
$$;

CREATE TRIGGER TRG_PS_ACCOUNT_BIU
BEFORE INSERT OR UPDATE ON PS_ACCOUNT
FOR EACH ROW
WHEN (NEW.STATUS IS NOT NULL)
EXECUTE FUNCTION TRG_PS_ACCOUNT_BIU_fn();

-- === TRIGGER TRG_PS_ACCOUNT_AS ===
CREATE OR REPLACE FUNCTION TRG_PS_ACCOUNT_AS_fn()
  RETURNS trigger
  LANGUAGE plpgsql
AS $$
DECLARE
  l_op VARCHAR(10);
BEGIN
  l_op := CASE
            WHEN INSERTING THEN 'INSERT'
            WHEN UPDATING  THEN 'UPDATE'
            ELSE 'DELETE'
          END;
  PKG_ACCOUNT_ENGINE.audit_now('PS_ACCOUNT', l_op, 'statement-level');
END;
/

-- 3. Compound trigger. The four sections share state through variables
--    declared once in the trigger's own scope, which is exactly what has no
--    counterpart on the target.
  RETURN NULL;
$$;

CREATE TRIGGER TRG_PS_ACCOUNT_AS
AFTER INSERT OR UPDATE OR DELETE ON PS_ACCOUNT
FOR EACH STATEMENT
EXECUTE FUNCTION TRG_PS_ACCOUNT_AS_fn();

-- === TRIGGER TRG_PS_TXN_COMPOUND ===
CREATE OR REPLACE TRIGGER TRG_PS_TXN_COMPOUND
FOR INSERT OR UPDATE OR DELETE ON PS_TXN
COMPOUND TRIGGER

  TYPE t_touched IS TABLE OF NUMERIC INDEX BY INTEGER;
  g_touched   t_touched;
  g_rowcount  INTEGER := 0;
  g_net       NUMERIC(16,2) := 0;

  BEFORE STATEMENT IS
  BEGIN
    g_touched.DELETE;
    g_rowcount := 0;
    g_net      := 0;
  END BEFORE STATEMENT;

  AFTER EACH ROW IS
  BEGIN
    g_rowcount := g_rowcount + 1;
    IF INSERTING OR UPDATING THEN
      g_touched(g_rowcount) := :NEW.ACCOUNT_ID;
      g_net := g_net + COALESCE(:NEW.AMOUNT, 0);
    ELSE
      g_touched(g_rowcount) := :OLD.ACCOUNT_ID;
      g_net := g_net - COALESCE(:OLD.AMOUNT, 0);
    END IF;
  END AFTER EACH ROW;

  AFTER STATEMENT IS
    l_distinct INTEGER := 0;
  BEGIN
    IF g_touched.COUNT > 0 THEN
      l_distinct := g_touched.COUNT;
    END IF;
    PKG_ACCOUNT_ENGINE.audit_now(
      'PS_TXN', 'COMPOUND',
      'rows=' || g_rowcount || ' touched=' || l_distinct ||
      ' net=' || TO_CHAR(g_net, 'FM999999990D00'));
  END AFTER STATEMENT;

END;
/

-- 4. INSTEAD OF trigger on a view — only legal on a view, and a different
--    shape again on the target.
CREATE OR REPLACE VIEW V_PS_OPEN_ACCOUNT AS
  SELECT ACCOUNT_ID, NAME, BALANCE, STATUS
    FROM PS_ACCOUNT
   WHERE STATUS = 'OPEN';
/

-- === TRIGGER TRG_V_PS_OPEN_IOF ===
CREATE OR REPLACE FUNCTION TRG_V_PS_OPEN_IOF_fn()
  RETURNS trigger
  LANGUAGE plpgsql
AS $$
BEGIN
  INSERT INTO PS_ACCOUNT (ACCOUNT_ID, NAME, BALANCE, STATUS)
  VALUES (NEW.ACCOUNT_ID, NEW.NAME, COALESCE(NEW.BALANCE, 0), 'OPEN');
END;
/
  RETURN NEW;
$$;

CREATE TRIGGER TRG_V_PS_OPEN_IOF
INSTEAD OF INSERT ON V_PS_OPEN_ACCOUNT
FOR EACH ROW
EXECUTE FUNCTION TRG_V_PS_OPEN_IOF_fn();
