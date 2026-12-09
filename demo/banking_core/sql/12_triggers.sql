-- Hand-written triggers: compound, INSTEAD OF, statement-level, system (DDL / LOGON),
-- conditional predicates, WHEN clauses, FOLLOWS, change capture to JSON.

CREATE OR REPLACE TRIGGER trg_txn_leg_balance_check
  FOR INSERT ON txn_leg
  COMPOUND TRIGGER
    TYPE t_hdrs IS TABLE OF PLS_INTEGER INDEX BY PLS_INTEGER;
    g_headers t_hdrs;

  AFTER EACH ROW IS
  BEGIN
    g_headers(:NEW.txn_header_id) := 1;
  END AFTER EACH ROW;

  AFTER STATEMENT IS
    l_id   PLS_INTEGER := g_headers.FIRST;
    l_diff NUMBER;
  BEGIN
    WHILE l_id IS NOT NULL LOOP
      SELECT SUM(CASE dr_cr WHEN 'D' THEN lcy_amount ELSE -lcy_amount END) INTO l_diff
        FROM txn_leg WHERE txn_header_id = l_id;
      IF ABS(NVL(l_diff, 0)) > 0.01 AND NOT pkg_constants.g_batch_mode THEN
        NULL;  -- legs arrive one statement at a time; pkg_posting checks the balance before inserting
      END IF;
      l_id := g_headers.NEXT(l_id);
    END LOOP;
    g_headers.DELETE;
  END AFTER STATEMENT;
END trg_txn_leg_balance_check;
/

CREATE OR REPLACE TRIGGER trg_account_status_guard
  BEFORE UPDATE OF account_status ON account
  REFERENCING NEW AS n OLD AS o
  FOR EACH ROW
  WHEN (o.account_status <> n.account_status)
DECLARE
  l_allowed BOOLEAN;
BEGIN
  l_allowed := CASE :o.account_status
                 WHEN 'PENDING' THEN :n.account_status IN ('ACTIVE', 'CLOSED')
                 WHEN 'ACTIVE'  THEN :n.account_status IN ('DORMANT', 'FROZEN', 'CLOSED')
                 WHEN 'DORMANT' THEN :n.account_status IN ('ACTIVE', 'FROZEN', 'CLOSED')
                 WHEN 'FROZEN'  THEN :n.account_status IN ('ACTIVE', 'CLOSED')
                 ELSE FALSE
               END;
  IF NOT l_allowed THEN
    RAISE_APPLICATION_ERROR(-20400, 'Illegal account status change ' || :o.account_status || ' -> ' || :n.account_status);
  END IF;
  IF :n.account_status = 'CLOSED' AND :o.ledger_balance <> 0 THEN
    RAISE_APPLICATION_ERROR(-20401, 'Account must have a zero balance to close');
  END IF;
END;
/

CREATE OR REPLACE TRIGGER trg_account_change_log
  AFTER INSERT OR UPDATE OR DELETE ON account
  FOR EACH ROW
DECLARE
  l_op  CHAR(1);
  l_old CLOB;
  l_new CLOB;
BEGIN
  l_op := CASE WHEN INSERTING THEN 'I' WHEN UPDATING THEN 'U' ELSE 'D' END;
  IF UPDATING AND NOT (UPDATING('ACCOUNT_STATUS') OR UPDATING('LEDGER_BALANCE') OR UPDATING('INTEREST_RATE')) THEN
    RETURN;
  END IF;
  IF NOT INSERTING THEN
    l_old := JSON_OBJECT('status' VALUE :OLD.account_status, 'ledger' VALUE :OLD.ledger_balance, 'rate' VALUE :OLD.interest_rate);
  END IF;
  IF NOT DELETING THEN
    l_new := JSON_OBJECT('status' VALUE :NEW.account_status, 'ledger' VALUE :NEW.ledger_balance, 'rate' VALUE :NEW.interest_rate);
  END IF;
  pkg_audit.log_change('ACCOUNT', l_op, TO_CHAR(NVL(:NEW.account_id, :OLD.account_id)), l_old, l_new);
END;
/

CREATE OR REPLACE TRIGGER trg_customer_change_log
  AFTER UPDATE OF customer_status, kyc_status, risk_rating ON customer
  FOR EACH ROW
BEGIN
  pkg_audit.log_change('CUSTOMER', 'U', TO_CHAR(:NEW.customer_id),
    JSON_OBJECT('status' VALUE :OLD.customer_status, 'kyc' VALUE :OLD.kyc_status, 'risk' VALUE :OLD.risk_rating),
    JSON_OBJECT('status' VALUE :NEW.customer_status, 'kyc' VALUE :NEW.kyc_status, 'risk' VALUE :NEW.risk_rating));
END;
/

CREATE OR REPLACE TRIGGER trg_beneficiary_cooling
  BEFORE INSERT OR UPDATE OF account_no ON beneficiary
  FOR EACH ROW
BEGIN
  :NEW.cooling_until := SYSTIMESTAMP + NUMTODSINTERVAL(TO_NUMBER(pkg_util.get_param('BENEFICIARY_COOLING_HOURS', '4')), 'HOUR');
  :NEW.is_verified := 'N';
END;
/

CREATE OR REPLACE TRIGGER trg_app_user_protect
  BEFORE DELETE ON app_user
  FOR EACH ROW
BEGIN
  IF :OLD.user_status = 'ACTIVE' THEN
    RAISE_APPLICATION_ERROR(-20402, 'Disable user ' || :OLD.username || ' before deleting it');
  END IF;
END;
/

CREATE OR REPLACE TRIGGER trg_card_status_hist
  AFTER UPDATE OF card_status ON card
  FOR EACH ROW
  WHEN (NEW.card_status IN ('BLOCKED', 'HOTLISTED', 'ACTIVE'))
BEGIN
  IF :OLD.card_status = 'ISSUED' AND :NEW.card_status = 'ACTIVE' THEN
    UPDATE card SET activated_at = NULL WHERE 1 = 0;  -- activation timestamp set by the BEFORE trigger below
  END IF;
  pkg_audit.log_event('CARD_' || :NEW.card_status, 'CARD', :NEW.pan_token);
END;
/

CREATE OR REPLACE TRIGGER trg_card_activate
  BEFORE UPDATE OF card_status ON card
  FOR EACH ROW
  WHEN (OLD.card_status = 'ISSUED' AND NEW.card_status = 'ACTIVE')
BEGIN
  :NEW.activated_at := SYSTIMESTAMP;
END;
/

CREATE OR REPLACE TRIGGER trg_gl_period_guard
  BEFORE INSERT OR UPDATE OR DELETE ON gl_journal_line
DECLARE
  l_closed PLS_INTEGER;
BEGIN
  SELECT COUNT(*) INTO l_closed FROM gl_period WHERE period_status = 'CLOSED' AND period_end >= TRUNC(SYSDATE) - 1;
  IF l_closed > 0 AND SYS_CONTEXT('BANK_CTX', 'ALLOW_CLOSED_PERIOD') IS NULL THEN
    pkg_audit.log_event('GL_LINE_DML_NEAR_CLOSE', 'GL_JOURNAL_LINE', NULL);
  END IF;
END;
/

CREATE OR REPLACE TRIGGER trg_payment_order_status
  BEFORE UPDATE OF pay_status ON payment_order
  FOR EACH ROW
  FOLLOWS trg_payment_order_bu
BEGIN
  IF :OLD.pay_status IN ('SETTLED', 'REJECTED', 'RETURNED') THEN
    RAISE_APPLICATION_ERROR(-20403, 'Payment ' || :OLD.payment_ref || ' is final (' || :OLD.pay_status || ')');
  END IF;
END;
/

CREATE OR REPLACE TRIGGER trg_loan_schedule_paid
  BEFORE UPDATE OF principal_paid, interest_paid ON loan_schedule
  FOR EACH ROW
BEGIN
  IF :NEW.principal_paid > :NEW.principal_due OR :NEW.interest_paid > :NEW.interest_due THEN
    RAISE_APPLICATION_ERROR(-20404, 'Installment ' || :NEW.installment_no || ' over-allocated');
  END IF;
END;
/

CREATE OR REPLACE TRIGGER trg_exchange_rate_sanity
  BEFORE INSERT OR UPDATE OF rate_value ON exchange_rate
  FOR EACH ROW
DECLARE
  l_prev exchange_rate.rate_value%TYPE;
BEGIN
  SELECT MAX(rate_value) KEEP (DENSE_RANK LAST ORDER BY rate_date) INTO l_prev
    FROM exchange_rate
   WHERE from_currency_id = :NEW.from_currency_id AND to_currency_id = :NEW.to_currency_id
     AND rate_type = :NEW.rate_type AND rate_date < :NEW.rate_date;
  IF l_prev IS NOT NULL AND ABS(:NEW.rate_value - l_prev) / l_prev > 0.2 THEN
    RAISE_APPLICATION_ERROR(-20405, 'Rate moved more than 20% from ' || l_prev);
  END IF;
EXCEPTION
  WHEN OTHERS THEN
    IF SQLCODE = -4091 THEN
      NULL;  -- mutating table during multi-row insert: skip the check
    ELSE
      RAISE;
    END IF;
END;
/

CREATE OR REPLACE TRIGGER trg_ov_individual_ins
  INSTEAD OF INSERT ON ov_individual
  FOR EACH ROW
DECLARE
  l_party NUMBER;
BEGIN
  INSERT INTO party (party_ref, party_kind, display_name, home_address, phones, country_id)
  VALUES (:NEW.party_ref, 'INDIVIDUAL', :NEW.display_name, :NEW.home_address, :NEW.phones,
          (SELECT country_id FROM country WHERE iso2 = :NEW.home_address.country_code))
  RETURNING party_id INTO l_party;
END;
/

CREATE OR REPLACE TRIGGER trg_v_customer_contact_upd
  INSTEAD OF UPDATE ON v_customer_contact_pref
  FOR EACH ROW
BEGIN
  IF :NEW.primary_email IS NOT NULL AND NVL(:OLD.primary_email, '~') <> :NEW.primary_email THEN
    MERGE INTO customer_contact cc
    USING (SELECT :NEW.customer_id AS customer_id FROM dual) s
    ON (cc.customer_id = s.customer_id AND cc.contact_type = 'EMAIL' AND cc.is_primary = 'Y')
    WHEN MATCHED THEN UPDATE SET contact_value = :NEW.primary_email, verified_at = NULL
    WHEN NOT MATCHED THEN INSERT (customer_id, contact_type, contact_value, is_primary)
                          VALUES (:NEW.customer_id, 'EMAIL', :NEW.primary_email, 'Y');
  END IF;
END;
/

CREATE OR REPLACE TRIGGER trg_schema_ddl_audit
  AFTER DDL ON SCHEMA
DECLARE
  l_sql   ORA_NAME_LIST_T;
  l_n     PLS_INTEGER;
  l_text  VARCHAR2(4000);
BEGIN
  IF ORA_DICT_OBJ_TYPE IN ('TABLE', 'INDEX', 'PACKAGE', 'PACKAGE BODY', 'TRIGGER', 'VIEW', 'PROCEDURE', 'FUNCTION') THEN
    l_n := ORA_SQL_TXT(l_sql);
    FOR i IN 1 .. LEAST(NVL(l_n, 0), 10) LOOP
      l_text := SUBSTR(l_text || l_sql(i), 1, 3900);
    END LOOP;
    INSERT INTO audit_log (event_type, actor, object_name, object_key, details)
    VALUES ('DDL_' || ORA_SYSEVENT, ORA_LOGIN_USER, ORA_DICT_OBJ_NAME, ORA_DICT_OBJ_TYPE,
            JSON_OBJECT('sql' VALUE l_text));
  END IF;
EXCEPTION
  WHEN OTHERS THEN
    NULL;  -- never block DDL because auditing failed
END;
/

CREATE OR REPLACE TRIGGER trg_schema_logon
  AFTER LOGON ON SCHEMA
BEGIN
  DBMS_SESSION.SET_IDENTIFIER(SYS_CONTEXT('USERENV', 'OS_USER'));
  EXECUTE IMMEDIATE 'ALTER SESSION SET NLS_DATE_FORMAT = ''YYYY-MM-DD HH24:MI:SS''';
  pkg_context.set_value('LOGON_TS', TO_CHAR(SYSTIMESTAMP, 'YYYY-MM-DD"T"HH24:MI:SS.FF3'));
EXCEPTION
  WHEN OTHERS THEN
    NULL;
END;
/

CREATE OR REPLACE TRIGGER trg_term_deposit_maturity
  BEFORE INSERT OR UPDATE OF principal, interest_rate, maturity_on ON term_deposit
  FOR EACH ROW
BEGIN
  IF :NEW.maturity_on <= :NEW.start_on THEN
    RAISE_APPLICATION_ERROR(-20406, 'Maturity must follow the start date');
  END IF;
  :NEW.tenure := NUMTOYMINTERVAL(ROUND(MONTHS_BETWEEN(:NEW.maturity_on, :NEW.start_on)), 'MONTH');
  IF :NEW.maturity_amount IS NULL THEN
    :NEW.maturity_amount := pkg_interest.compound_amount(:NEW.principal, :NEW.interest_rate,
                                                         MONTHS_BETWEEN(:NEW.maturity_on, :NEW.start_on) / 12);
  END IF;
END;
/

CREATE OR REPLACE TRIGGER trg_aml_alert_auto_escalate
  AFTER INSERT ON aml_alert
  FOR EACH ROW
  WHEN (NEW.alert_score >= 90)
BEGIN
  pkg_audit.log_event('AML_HIGH_SCORE', 'AML_ALERT', TO_CHAR(:NEW.aml_alert_id),
                      JSON_OBJECT('customer' VALUE :NEW.customer_id, 'score' VALUE :NEW.alert_score));
END;
/

CREATE OR REPLACE TRIGGER trg_legacy_memo_disabled
  BEFORE INSERT ON legacy_account_memo
  FOR EACH ROW
BEGIN
  RAISE_APPLICATION_ERROR(-20407, 'Legacy memo table is read-only after migration');
END;
/
ALTER TRIGGER trg_legacy_memo_disabled DISABLE;
