-- SQL*Plus ends a PL/SQL statement at the first blank line unless told
-- otherwise, which chops every routine below off at its first paragraph break
-- and reports the remainder as SP2-0734 "unknown command". Keep this line
-- first when running the file with @ or pasting it into a session.
SET SQLBLANKLINES ON
SET DEFINE OFF

-- Triggers.
--
-- PostgreSQL has no trigger bodies: a trigger calls a function that RETURNS
-- trigger, and :NEW/:OLD become NEW/OLD. A row trigger that assigns to :NEW
-- has to become a BEFORE trigger returning NEW. A compound trigger has no
-- equivalent at all and has to be decomposed into separate triggers plus
-- somewhere to keep the state its sections shared.

-- 1. BEFORE INSERT OR UPDATE, row level, with a WHEN clause and :NEW writes.
CREATE OR REPLACE TRIGGER TRG_PS_ACCOUNT_BIU
BEFORE INSERT OR UPDATE ON PS_ACCOUNT
FOR EACH ROW
WHEN (NEW.STATUS IS NOT NULL)
DECLARE
  l_prev PS_ACCOUNT.STATUS%TYPE;
BEGIN
  :NEW.NAME := TRIM(:NEW.NAME);

  IF INSERTING THEN
    :NEW.OPENED_ON := NVL(:NEW.OPENED_ON, SYSDATE);
    :NEW.STATUS    := NVL(:NEW.STATUS, 'OPEN');
  ELSIF UPDATING THEN
    l_prev := :OLD.STATUS;
    IF l_prev = 'CLOSED' AND :NEW.STATUS <> 'CLOSED' THEN
      RAISE_APPLICATION_ERROR(-20030, 'a closed account cannot be reopened');
    END IF;
    IF :NEW.STATUS = 'CLOSED' AND :OLD.STATUS <> 'CLOSED' THEN
      :NEW.CLOSED_AT := SYSTIMESTAMP;
    END IF;
  END IF;

  IF UPDATING('BALANCE') AND :NEW.BALANCE < 0 AND :NEW.STATUS = 'OPEN' THEN
    :NEW.STATUS := 'FROZEN';
  END IF;
END;
/

-- 2. AFTER statement level — fires once per statement, not per row.
CREATE OR REPLACE TRIGGER TRG_PS_ACCOUNT_AS
AFTER INSERT OR UPDATE OR DELETE ON PS_ACCOUNT
DECLARE
  l_op VARCHAR2(10);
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
CREATE OR REPLACE TRIGGER TRG_PS_TXN_COMPOUND
FOR INSERT OR UPDATE OR DELETE ON PS_TXN
COMPOUND TRIGGER

  TYPE t_touched IS TABLE OF NUMBER INDEX BY PLS_INTEGER;
  g_touched   t_touched;
  g_rowcount  PLS_INTEGER := 0;
  g_net       NUMBER(16,2) := 0;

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
      g_net := g_net + NVL(:NEW.AMOUNT, 0);
    ELSE
      g_touched(g_rowcount) := :OLD.ACCOUNT_ID;
      g_net := g_net - NVL(:OLD.AMOUNT, 0);
    END IF;
  END AFTER EACH ROW;

  AFTER STATEMENT IS
    l_distinct PLS_INTEGER := 0;
  BEGIN
    IF g_touched.COUNT > 0 THEN
      l_distinct := g_touched.COUNT;
    END IF;
    PKG_ACCOUNT_ENGINE.audit_now(
      'PS_TXN', 'COMPOUND',
      'rows=' || g_rowcount || ' touched=' || l_distinct ||
      ' net=' || TO_CHAR(g_net, 'FM999999990D00'));
  END AFTER STATEMENT;

END TRG_PS_TXN_COMPOUND;
/

-- 4. INSTEAD OF trigger on a view — only legal on a view, and a different
--    shape again on the target.
CREATE OR REPLACE VIEW V_PS_OPEN_ACCOUNT AS
  SELECT ACCOUNT_ID, NAME, BALANCE, STATUS
    FROM PS_ACCOUNT
   WHERE STATUS = 'OPEN';
/

CREATE OR REPLACE TRIGGER TRG_V_PS_OPEN_IOF
INSTEAD OF INSERT ON V_PS_OPEN_ACCOUNT
FOR EACH ROW
BEGIN
  INSERT INTO PS_ACCOUNT (ACCOUNT_ID, NAME, BALANCE, STATUS)
  VALUES (:NEW.ACCOUNT_ID, :NEW.NAME, NVL(:NEW.BALANCE, 0), 'OPEN');
END;
/
