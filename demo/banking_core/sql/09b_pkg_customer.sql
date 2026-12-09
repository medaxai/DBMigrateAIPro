-- Customer, KYC and AML packages.

CREATE OR REPLACE PACKAGE pkg_customer AS
  TYPE t_customer_cur IS REF CURSOR RETURN customer%ROWTYPE;
  TYPE t_search_rec IS RECORD (customer_id customer.customer_id%TYPE, customer_no customer.customer_no%TYPE,
                               display_name VARCHAR2(400), risk_rating customer.risk_rating%TYPE);
  TYPE t_search_tab IS TABLE OF t_search_rec;
  FUNCTION onboard_individual (p_first VARCHAR2, p_last VARCHAR2, p_birth DATE, p_branch_code VARCHAR2,
                               p_country CHAR, p_address address_t, p_mobile VARCHAR2, p_email VARCHAR2 DEFAULT NULL)
    RETURN customer.customer_no%TYPE;
  FUNCTION onboard_corporate (p_name VARCHAR2, p_reg_no VARCHAR2, p_isic VARCHAR2, p_branch_code VARCHAR2,
                              p_country CHAR) RETURN customer.customer_no%TYPE;
  PROCEDURE recalc_risk (p_customer_id NUMBER);
  PROCEDURE change_status (p_customer_id NUMBER, p_new_status VARCHAR2, p_reason VARCHAR2 DEFAULT NULL);
  PROCEDURE merge_duplicate (p_keep_id NUMBER, p_drop_id NUMBER);
  FUNCTION open_cursor (p_branch_code VARCHAR2) RETURN t_customer_cur;
  FUNCTION search (p_name VARCHAR2 DEFAULT NULL, p_status VARCHAR2 DEFAULT NULL, p_risk VARCHAR2 DEFAULT NULL,
                   p_max_rows PLS_INTEGER DEFAULT 100) RETURN t_search_tab PIPELINED;
  FUNCTION next_customer_no (p_branch_code VARCHAR2) RETURN VARCHAR2;
END pkg_customer;
/

CREATE OR REPLACE PACKAGE BODY pkg_customer AS
  g_no_seq PLS_INTEGER := 0;

  FUNCTION next_customer_no (p_branch_code VARCHAR2) RETURN VARCHAR2 IS
  BEGIN
    g_no_seq := g_no_seq + 1;
    RETURN 'C' || p_branch_code || TO_CHAR(SYSTIMESTAMP, 'YYMMDDHH24MISSFF3') || LPAD(MOD(g_no_seq, 1000), 3, '0');
  END next_customer_no;

  FUNCTION branch_id_of (p_code VARCHAR2) RETURN NUMBER IS
    l_id branch.branch_id%TYPE;
  BEGIN
    SELECT branch_id INTO l_id FROM branch WHERE branch_code = p_code;
    RETURN l_id;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RAISE_APPLICATION_ERROR(-20110, 'Unknown branch ' || p_code);
  END branch_id_of;

  FUNCTION country_id_of (p_iso2 CHAR) RETURN NUMBER IS
    l_id country.country_id%TYPE;
  BEGIN
    SELECT country_id INTO l_id FROM country WHERE iso2 = p_iso2;
    RETURN l_id;
  END country_id_of;

  FUNCTION onboard_individual (p_first VARCHAR2, p_last VARCHAR2, p_birth DATE, p_branch_code VARCHAR2,
                               p_country CHAR, p_address address_t, p_mobile VARCHAR2, p_email VARCHAR2 DEFAULT NULL)
    RETURN customer.customer_no%TYPE IS
    l_party_id    party.party_id%TYPE;
    l_customer_id customer.customer_id%TYPE;
    l_no          customer.customer_no%TYPE := next_customer_no(p_branch_code);
    l_country     NUMBER := country_id_of(p_country);
    l_branch      NUMBER := branch_id_of(p_branch_code);
  BEGIN
    IF MONTHS_BETWEEN(SYSDATE, p_birth) < 0 THEN
      RAISE_APPLICATION_ERROR(-20111, 'Birth date in the future');
    END IF;
    SAVEPOINT before_onboard;
    INSERT INTO party (party_ref, party_kind, display_name, legal_name, home_address, phones, country_id, onboarded_at)
    VALUES (party_t.make_ref('P', TO_NUMBER(TO_CHAR(SYSTIMESTAMP, 'YYMMDDHH24MISSFF3'))), 'INDIVIDUAL',
            p_first || ' ' || p_last, p_first || ' ' || p_last, p_address,
            phone_list_t(phone_t('MOBILE', '+91', p_mobile)), l_country, LOCALTIMESTAMP)
    RETURNING party_id INTO l_party_id;

    INSERT INTO customer (customer_no, party_id, home_branch_id, customer_status, kyc_status, risk_rating, relationship_since)
    VALUES (l_no, l_party_id, l_branch, 'PROSPECT', 'PENDING', 'MEDIUM', TRUNC(SYSDATE))
    RETURNING customer_id INTO l_customer_id;

    INSERT INTO customer_individual (customer_id, first_name, last_name, birth_date, nationality_id, is_minor, is_pep)
    VALUES (l_customer_id, p_first, p_last, p_birth, l_country,
            CASE WHEN MONTHS_BETWEEN(SYSDATE, p_birth) < 216 THEN 'Y' ELSE 'N' END, 'N');

    INSERT INTO customer_address (customer_id, address_type, address, valid_from, is_verified)
    VALUES (l_customer_id, 'HOME', p_address, TRUNC(SYSDATE), 'N');

    INSERT ALL
      WHEN p_mobile IS NOT NULL THEN
        INTO customer_contact (customer_id, contact_type, contact_value, is_primary) VALUES (cid, 'MOBILE', p_mobile, 'Y')
      WHEN p_email IS NOT NULL THEN
        INTO customer_contact (customer_id, contact_type, contact_value, is_primary) VALUES (cid, 'EMAIL', p_email, 'Y')
    SELECT l_customer_id AS cid FROM dual;

    pkg_kyc.open_case(l_customer_id, 'ONBOARDING');
    pkg_audit.log_event('CUSTOMER_ONBOARDED', 'CUSTOMER', l_no,
                        JSON_OBJECT('branch' VALUE p_branch_code, 'kind' VALUE 'INDIVIDUAL'));
    RETURN l_no;
  EXCEPTION
    WHEN DUP_VAL_ON_INDEX THEN
      ROLLBACK TO before_onboard;
      pkg_errors.log_error('pkg_customer.onboard_individual', l_no);
      RAISE;
  END onboard_individual;

  FUNCTION onboard_corporate (p_name VARCHAR2, p_reg_no VARCHAR2, p_isic VARCHAR2, p_branch_code VARCHAR2,
                              p_country CHAR) RETURN customer.customer_no%TYPE IS
    l_party_id    NUMBER;
    l_customer_id NUMBER;
    l_industry    industry_code.industry_code_id%TYPE;
    l_no          customer.customer_no%TYPE := next_customer_no(p_branch_code);
    l_country     NUMBER := country_id_of(p_country);
    l_branch      NUMBER := branch_id_of(p_branch_code);
  BEGIN
    SELECT industry_code_id INTO l_industry FROM industry_code WHERE isic_code = p_isic;
    INSERT INTO party (party_ref, party_kind, display_name, legal_name, country_id)
    VALUES (party_t.make_ref('K', TO_NUMBER(TO_CHAR(SYSTIMESTAMP, 'YYMMDDHH24MISSFF3'))), 'CORPORATE', p_name, p_name,
            l_country)
    RETURNING party_id INTO l_party_id;
    INSERT INTO customer (customer_no, party_id, home_branch_id, customer_status, kyc_status, risk_rating, relationship_since)
    VALUES (l_no, l_party_id, l_branch, 'PROSPECT', 'PENDING', 'HIGH', TRUNC(SYSDATE))
    RETURNING customer_id INTO l_customer_id;
    INSERT INTO customer_corporate (customer_id, registration_no, industry_code_id, legal_form)
    VALUES (l_customer_id, p_reg_no, l_industry, 'LLC');
    pkg_kyc.open_case(l_customer_id, 'ONBOARDING');
    RETURN l_no;
  END onboard_corporate;

  PROCEDURE recalc_risk (p_customer_id NUMBER) IS
    l_factors risk_factor_list_t := risk_factor_list_t();
    l_score   NUMBER := 0;
    l_band    customer.risk_rating%TYPE;
    l_pep     customer_individual.is_pep%TYPE;
    l_country country.fatf_risk%TYPE;
    l_cash    NUMBER;
  BEGIN
    SELECT NVL(ci.is_pep, 'N'), NVL(co.fatf_risk, 'LOW')
      INTO l_pep, l_country
      FROM customer c
      JOIN party p ON p.party_id = c.party_id
      LEFT JOIN country co ON co.country_id = p.country_id
      LEFT JOIN customer_individual ci ON ci.customer_id = c.customer_id
     WHERE c.customer_id = p_customer_id;

    SELECT NVL(SUM(l.amount), 0) INTO l_cash
      FROM txn_leg l
      JOIN account a ON a.account_id = l.account_id
      JOIN txn_header h ON h.txn_header_id = l.txn_header_id
      JOIN txn_code tc ON tc.txn_code_id = h.txn_code_id
     WHERE a.customer_id = p_customer_id
       AND tc.txn_code LIKE 'CASH%'
       AND h.posting_date >= ADD_MONTHS(TRUNC(SYSDATE), -3);

    l_factors.EXTEND(3);
    l_factors(1) := risk_factor_t('PEP', 0.40, CASE l_pep WHEN 'Y' THEN 100 ELSE 0 END);
    l_factors(2) := risk_factor_t('GEOGRAPHY', 0.35, CASE l_country WHEN 'HIGH' THEN 100 WHEN 'MEDIUM' THEN 50 ELSE 10 END);
    l_factors(3) := risk_factor_t('CASH_INTENSITY', 0.25, LEAST(100, l_cash / 100000));
    FOR i IN 1 .. l_factors.COUNT LOOP
      l_score := l_score + l_factors(i).weighted();
    END LOOP;
    l_band := CASE WHEN l_score >= 70 THEN 'VERY_HIGH' WHEN l_score >= 45 THEN 'HIGH'
                   WHEN l_score >= 20 THEN 'MEDIUM' ELSE 'LOW' END;

    MERGE INTO customer_risk_profile rp
    USING (SELECT p_customer_id AS customer_id FROM dual) s
    ON (rp.customer_id = s.customer_id)
    WHEN MATCHED THEN UPDATE SET overall_score = l_score, score_band = l_band, last_reviewed = SYSTIMESTAMP,
                                 next_review = ADD_MONTHS(TRUNC(SYSDATE), CASE l_band WHEN 'VERY_HIGH' THEN 6 WHEN 'HIGH' THEN 12 ELSE 24 END)
    WHEN NOT MATCHED THEN INSERT (customer_id, overall_score, score_band, last_reviewed, next_review)
                          VALUES (p_customer_id, l_score, l_band, SYSTIMESTAMP, ADD_MONTHS(TRUNC(SYSDATE), 12));

    UPDATE customer SET risk_rating = l_band WHERE customer_id = p_customer_id AND risk_rating <> l_band;
    UPDATE customer_profile SET risk_factors = l_factors WHERE customer_id = p_customer_id;
    IF SQL%ROWCOUNT = 0 THEN
      INSERT INTO customer_profile (customer_id, risk_factors, interest_tags) VALUES (p_customer_id, l_factors, tag_list_t());
    END IF;
  END recalc_risk;

  PROCEDURE change_status (p_customer_id NUMBER, p_new_status VARCHAR2, p_reason VARCHAR2 DEFAULT NULL) IS
    l_old customer.customer_status%TYPE;
    l_open_accounts PLS_INTEGER;
  BEGIN
    SELECT customer_status INTO l_old FROM customer WHERE customer_id = p_customer_id FOR UPDATE;
    IF p_new_status = 'CLOSED' THEN
      SELECT COUNT(*) INTO l_open_accounts FROM account WHERE customer_id = p_customer_id AND account_status <> 'CLOSED';
      IF l_open_accounts > 0 THEN
        RAISE_APPLICATION_ERROR(-20112, l_open_accounts || ' account(s) still open');
      END IF;
    END IF;
    CASE
      WHEN l_old = p_new_status THEN
        RETURN;
      WHEN l_old = 'CLOSED' THEN
        RAISE_APPLICATION_ERROR(-20113, 'Closed customers cannot be reopened');
      ELSE
        UPDATE customer SET customer_status = p_new_status WHERE customer_id = p_customer_id;
    END CASE;
    pkg_audit.log_event('CUSTOMER_STATUS', 'CUSTOMER', TO_CHAR(p_customer_id),
                        JSON_OBJECT('from' VALUE l_old, 'to' VALUE p_new_status, 'reason' VALUE p_reason));
  END change_status;

  PROCEDURE merge_duplicate (p_keep_id NUMBER, p_drop_id NUMBER) IS
    TYPE t_tables IS TABLE OF VARCHAR2(128);
    l_tables t_tables := t_tables('ACCOUNT', 'CUSTOMER_CONTACT', 'CUSTOMER_ADDRESS', 'CUSTOMER_NOTE', 'CUSTOMER_DOCUMENT',
                                  'KYC_CASE', 'AML_ALERT', 'CARD', 'LOAN_APPLICATION', 'BENEFICIARY', 'NOTIFICATION');
    l_moved PLS_INTEGER := 0;
  BEGIN
    IF p_keep_id = p_drop_id THEN
      RAISE_APPLICATION_ERROR(-20114, 'Cannot merge a customer into itself');
    END IF;
    FOR i IN 1 .. l_tables.COUNT LOOP
      EXECUTE IMMEDIATE 'UPDATE ' || DBMS_ASSERT.SIMPLE_SQL_NAME(l_tables(i))
                        || ' SET customer_id = :keep WHERE customer_id = :drop'
        USING p_keep_id, p_drop_id;
      l_moved := l_moved + SQL%ROWCOUNT;
    END LOOP;
    UPDATE customer SET customer_status = 'CLOSED' WHERE customer_id = p_drop_id;
    pkg_audit.log_event('CUSTOMER_MERGED', 'CUSTOMER', p_drop_id || '->' || p_keep_id,
                        JSON_OBJECT('rowsMoved' VALUE l_moved));
  END merge_duplicate;

  FUNCTION open_cursor (p_branch_code VARCHAR2) RETURN t_customer_cur IS
    l_cur t_customer_cur;
  BEGIN
    OPEN l_cur FOR
      SELECT c.* FROM customer c JOIN branch b ON b.branch_id = c.home_branch_id
      WHERE b.branch_code = p_branch_code ORDER BY c.customer_no;
    RETURN l_cur;
  END open_cursor;

  FUNCTION search (p_name VARCHAR2 DEFAULT NULL, p_status VARCHAR2 DEFAULT NULL, p_risk VARCHAR2 DEFAULT NULL,
                   p_max_rows PLS_INTEGER DEFAULT 100) RETURN t_search_tab PIPELINED IS
    l_sql VARCHAR2(4000) := 'SELECT c.customer_id, c.customer_no, TO_CHAR(p.display_name), c.risk_rating '
                         || 'FROM customer c JOIN party p ON p.party_id = c.party_id WHERE 1 = 1';
    l_cur SYS_REFCURSOR;
    l_rec t_search_rec;
    l_n   PLS_INTEGER := 0;
  BEGIN
    l_sql := l_sql || CASE WHEN p_name IS NOT NULL THEN ' AND UPPER(p.display_name) LIKE UPPER(:n)' ELSE ' AND (1 = 1 OR :n IS NULL)' END
                   || CASE WHEN p_status IS NOT NULL THEN ' AND c.customer_status = :s' ELSE ' AND (1 = 1 OR :s IS NULL)' END
                   || CASE WHEN p_risk IS NOT NULL THEN ' AND c.risk_rating = :r' ELSE ' AND (1 = 1 OR :r IS NULL)' END
                   || ' ORDER BY c.customer_no FETCH FIRST :m ROWS ONLY';
    OPEN l_cur FOR l_sql USING '%' || p_name || '%', p_status, p_risk, p_max_rows;
    LOOP
      FETCH l_cur INTO l_rec;
      EXIT WHEN l_cur%NOTFOUND;
      l_n := l_n + 1;
      PIPE ROW (l_rec);
    END LOOP;
    CLOSE l_cur;
    RETURN;
  EXCEPTION
    WHEN NO_DATA_NEEDED THEN
      IF l_cur%ISOPEN THEN
        CLOSE l_cur;
      END IF;
  END search;
END pkg_customer;
/

CREATE OR REPLACE PACKAGE pkg_kyc AS
  PROCEDURE open_case (p_customer_id NUMBER, p_case_type VARCHAR2);
  PROCEDURE record_check (p_case_id NUMBER, p_check_code VARCHAR2, p_result VARCHAR2, p_evidence CLOB DEFAULT NULL);
  PROCEDURE complete_case (p_case_id NUMBER);
  FUNCTION screen_party (p_party_id NUMBER, p_type VARCHAR2 DEFAULT 'ONBOARDING') RETURN PLS_INTEGER;
  PROCEDURE schedule_periodic_reviews (p_as_of DATE DEFAULT TRUNC(SYSDATE));
  FUNCTION name_similarity (p_a VARCHAR2, p_b VARCHAR2) RETURN NUMBER DETERMINISTIC;
END pkg_kyc;
/

CREATE OR REPLACE PACKAGE BODY pkg_kyc AS
  c_hit_threshold CONSTANT NUMBER := 85;

  FUNCTION name_similarity (p_a VARCHAR2, p_b VARCHAR2) RETURN NUMBER DETERMINISTIC IS
    l_a VARCHAR2(400) := UPPER(REGEXP_REPLACE(p_a, '[^[:alnum:] ]', ''));
    l_b VARCHAR2(400) := UPPER(REGEXP_REPLACE(p_b, '[^[:alnum:] ]', ''));
  BEGIN
    IF l_a IS NULL OR l_b IS NULL THEN
      RETURN 0;
    END IF;
    RETURN GREATEST(UTL_MATCH.JARO_WINKLER_SIMILARITY(l_a, l_b), UTL_MATCH.EDIT_DISTANCE_SIMILARITY(l_a, l_b));
  END name_similarity;

  PROCEDURE open_case (p_customer_id NUMBER, p_case_type VARCHAR2) IS
    l_case_id kyc_case.kyc_case_id%TYPE;
    l_sla     INTERVAL DAY(5) TO SECOND(6) := CASE p_case_type WHEN 'ONBOARDING' THEN INTERVAL '2' DAY
                                                               WHEN 'TRIGGER' THEN INTERVAL '5' DAY
                                                               ELSE INTERVAL '30' DAY END;
  BEGIN
    INSERT INTO kyc_case (customer_id, case_type, case_status, opened_at, due_at, sla_window)
    VALUES (p_customer_id, p_case_type, 'OPEN', SYSTIMESTAMP, SYSTIMESTAMP + l_sla, l_sla)
    RETURNING kyc_case_id INTO l_case_id;
    INSERT INTO kyc_check (kyc_case_id, check_code, check_result)
    SELECT l_case_id, column_value, 'NA'
    FROM TABLE(varchar_tab_t('ID_DOCUMENT', 'ADDRESS_PROOF', 'SANCTIONS', 'PEP', 'ADVERSE_MEDIA'));
  END open_case;

  PROCEDURE record_check (p_case_id NUMBER, p_check_code VARCHAR2, p_result VARCHAR2, p_evidence CLOB DEFAULT NULL) IS
  BEGIN
    UPDATE kyc_check SET check_result = p_result, checked_at = SYSTIMESTAMP, evidence = p_evidence
     WHERE kyc_case_id = p_case_id AND check_code = p_check_code;
    IF SQL%NOTFOUND THEN
      INSERT INTO kyc_check (kyc_case_id, check_code, check_result, checked_at, evidence)
      VALUES (p_case_id, p_check_code, p_result, SYSTIMESTAMP, p_evidence);
    END IF;
    UPDATE kyc_case SET case_status = 'IN_REVIEW' WHERE kyc_case_id = p_case_id AND case_status = 'OPEN';
  END record_check;

  PROCEDURE complete_case (p_case_id NUMBER) IS
    l_fail PLS_INTEGER;
    l_pending PLS_INTEGER;
    l_customer kyc_case.customer_id%TYPE;
  BEGIN
    SELECT customer_id INTO l_customer FROM kyc_case WHERE kyc_case_id = p_case_id FOR UPDATE;
    SELECT COUNT(CASE WHEN check_result = 'FAIL' THEN 1 END), COUNT(CASE WHEN check_result IN ('NA', 'REFER') THEN 1 END)
      INTO l_fail, l_pending
      FROM kyc_check WHERE kyc_case_id = p_case_id;
    IF l_pending > 0 THEN
      RAISE_APPLICATION_ERROR(-20120, l_pending || ' check(s) still pending');
    END IF;
    UPDATE kyc_case SET case_status = CASE WHEN l_fail > 0 THEN 'REJECTED' ELSE 'APPROVED' END, closed_at = SYSTIMESTAMP
     WHERE kyc_case_id = p_case_id;
    UPDATE customer
       SET kyc_status = CASE WHEN l_fail > 0 THEN 'REJECTED' ELSE 'VERIFIED' END,
           customer_status = CASE WHEN l_fail = 0 AND customer_status = 'PROSPECT' THEN 'ACTIVE' ELSE customer_status END
     WHERE customer_id = l_customer;
    pkg_customer.recalc_risk(l_customer);
  END complete_case;

  FUNCTION screen_party (p_party_id NUMBER, p_type VARCHAR2 DEFAULT 'ONBOARDING') RETURN PLS_INTEGER IS
    l_req_id screening_request.screening_request_id%TYPE;
    l_name   party.display_name%TYPE;
    l_hits   PLS_INTEGER := 0;
    TYPE t_entry IS RECORD (id sanction_list_entry.sanction_list_entry_id%TYPE, name VARCHAR2(400));
    TYPE t_entries IS TABLE OF t_entry;
    l_entries t_entries;
    CURSOR c_pep (cp_name VARCHAR2) IS
      SELECT pep_list_id, TO_CHAR(full_name) AS full_name FROM pep_list
      WHERE SOUNDEX(full_name) = SOUNDEX(cp_name);
  BEGIN
    SELECT display_name INTO l_name FROM party WHERE party_id = p_party_id;
    INSERT INTO screening_request (party_id, requested_at, screening_type, request_payload, screening_status)
    VALUES (p_party_id, SYSTIMESTAMP, p_type, JSON_OBJECT('name' VALUE TO_CHAR(l_name)), 'QUEUED')
    RETURNING screening_request_id INTO l_req_id;

    SELECT sanction_list_entry_id, TO_CHAR(entity_name) BULK COLLECT INTO l_entries
      FROM sanction_list_entry
     WHERE SUBSTR(UPPER(entity_name), 1, 1) = SUBSTR(UPPER(l_name), 1, 1);
    FOR i IN 1 .. l_entries.COUNT LOOP
      IF name_similarity(l_name, l_entries(i).name) >= c_hit_threshold THEN
        INSERT INTO screening_hit (screening_request_id, sanction_list_entry_id, match_score, disposition)
        VALUES (l_req_id, l_entries(i).id, name_similarity(l_name, l_entries(i).name), 'OPEN');
        l_hits := l_hits + 1;
      END IF;
    END LOOP;
    FOR r IN c_pep(l_name) LOOP
      INSERT INTO screening_hit (screening_request_id, pep_list_id, match_score, disposition)
      VALUES (l_req_id, r.pep_list_id, name_similarity(l_name, r.full_name), 'OPEN');
      l_hits := l_hits + 1;
    END LOOP;
    UPDATE screening_request SET total_hits = l_hits, screening_status = 'DONE' WHERE screening_request_id = l_req_id;
    RETURN l_hits;
  END screen_party;

  PROCEDURE schedule_periodic_reviews (p_as_of DATE DEFAULT TRUNC(SYSDATE)) IS
    TYPE t_ids IS TABLE OF customer.customer_id%TYPE;
    l_ids t_ids;
  BEGIN
    SELECT rp.customer_id BULK COLLECT INTO l_ids
      FROM customer_risk_profile rp
     WHERE rp.next_review <= p_as_of
       AND NOT EXISTS (SELECT 1 FROM kyc_case k WHERE k.customer_id = rp.customer_id
                         AND k.case_type = 'PERIODIC' AND k.case_status IN ('OPEN', 'IN_REVIEW'));
    FORALL i IN 1 .. l_ids.COUNT
      INSERT INTO kyc_case (customer_id, case_type, case_status, opened_at, due_at)
      VALUES (l_ids(i), 'PERIODIC', 'OPEN', SYSTIMESTAMP, SYSTIMESTAMP + INTERVAL '30' DAY);
    DBMS_OUTPUT.PUT_LINE(SQL%ROWCOUNT || ' periodic review(s) opened');
  END schedule_periodic_reviews;
END pkg_kyc;
/

CREATE OR REPLACE PACKAGE pkg_aml AS
  PROCEDURE run_rule (p_rule_code VARCHAR2, p_as_of DATE DEFAULT TRUNC(SYSDATE));
  PROCEDURE run_all_rules (p_as_of DATE DEFAULT TRUNC(SYSDATE));
  FUNCTION escalate (p_alert_id NUMBER, p_priority VARCHAR2 DEFAULT 'HIGH') RETURN NUMBER;
  FUNCTION build_sar_xml (p_case_id NUMBER) RETURN XMLTYPE;
  PROCEDURE file_sar (p_case_id NUMBER);
  PROCEDURE build_ctr (p_date DATE);
END pkg_aml;
/

CREATE OR REPLACE PACKAGE BODY pkg_aml AS
  FUNCTION param (p_rule_id NUMBER, p_name VARCHAR2, p_default VARCHAR2) RETURN VARCHAR2 IS
    l_v aml_rule_param.param_value%TYPE;
  BEGIN
    SELECT param_value INTO l_v FROM aml_rule_param WHERE aml_rule_id = p_rule_id AND param_name = p_name;
    RETURN l_v;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RETURN p_default;
  END param;

  PROCEDURE run_rule (p_rule_code VARCHAR2, p_as_of DATE DEFAULT TRUNC(SYSDATE)) IS
    l_rule    aml_rule%ROWTYPE;
    l_cursor  INTEGER;
    l_rows    INTEGER;
    l_cust    NUMBER;
    l_score   NUMBER;
    l_txns    VARCHAR2(4000);
    l_alert   aml_alert.aml_alert_id%TYPE;
    l_days    NUMBER;
    l_thr     VARCHAR2(400);
  BEGIN
    SELECT * INTO l_rule FROM aml_rule WHERE rule_code = p_rule_code AND is_active = 'Y';
    l_days := NVL(EXTRACT(DAY FROM l_rule.lookback), 30);
    l_thr := param(l_rule.aml_rule_id, 'THRESHOLD', '1000000');
    -- rule_sql must select (customer_id, score, txn_id_list) and bind :as_of, :days, :threshold
    l_cursor := DBMS_SQL.OPEN_CURSOR;
    DBMS_SQL.PARSE(l_cursor, l_rule.rule_sql, DBMS_SQL.NATIVE);
    DBMS_SQL.BIND_VARIABLE(l_cursor, ':as_of', p_as_of);
    DBMS_SQL.BIND_VARIABLE(l_cursor, ':days', l_days);
    DBMS_SQL.BIND_VARIABLE(l_cursor, ':threshold', TO_NUMBER(l_thr));
    DBMS_SQL.DEFINE_COLUMN(l_cursor, 1, l_cust);
    DBMS_SQL.DEFINE_COLUMN(l_cursor, 2, l_score);
    DBMS_SQL.DEFINE_COLUMN(l_cursor, 3, l_txns, 4000);
    l_rows := DBMS_SQL.EXECUTE(l_cursor);
    WHILE DBMS_SQL.FETCH_ROWS(l_cursor) > 0 LOOP
      DBMS_SQL.COLUMN_VALUE(l_cursor, 1, l_cust);
      DBMS_SQL.COLUMN_VALUE(l_cursor, 2, l_score);
      DBMS_SQL.COLUMN_VALUE(l_cursor, 3, l_txns);
      INSERT INTO aml_alert (aml_rule_id, customer_id, alert_score, alert_status, generated_at, alert_context)
      VALUES (l_rule.aml_rule_id, l_cust, l_score, 'NEW', SYSTIMESTAMP,
              JSON_OBJECT('rule' VALUE JSON_OBJECT('code' VALUE l_rule.rule_code, 'threshold' VALUE l_thr),
                          'window' VALUE JSON_OBJECT('days' VALUE l_days), 'asOf' VALUE TO_CHAR(p_as_of, 'YYYY-MM-DD')))
      RETURNING aml_alert_id INTO l_alert;
      INSERT INTO aml_alert_txn (aml_alert_id, txn_header_id)
      SELECT l_alert, TO_NUMBER(column_value) FROM TABLE(pkg_util.split(l_txns, ','));
    END LOOP;
    DBMS_SQL.CLOSE_CURSOR(l_cursor);
  EXCEPTION
    WHEN OTHERS THEN
      IF DBMS_SQL.IS_OPEN(l_cursor) THEN
        DBMS_SQL.CLOSE_CURSOR(l_cursor);
      END IF;
      pkg_errors.log_error('pkg_aml.run_rule', p_rule_code);
      RAISE;
  END run_rule;

  PROCEDURE run_all_rules (p_as_of DATE DEFAULT TRUNC(SYSDATE)) IS
  BEGIN
    FOR r IN (SELECT rule_code FROM aml_rule WHERE is_active = 'Y' ORDER BY severity DESC NULLS LAST) LOOP
      BEGIN
        run_rule(r.rule_code, p_as_of);
      EXCEPTION
        WHEN OTHERS THEN
          NULL;  -- logged by run_rule; carry on with the next rule
      END;
    END LOOP;
  END run_all_rules;

  FUNCTION escalate (p_alert_id NUMBER, p_priority VARCHAR2 DEFAULT 'HIGH') RETURN NUMBER IS
    l_case_id aml_case.aml_case_id%TYPE;
    l_alert   aml_alert%ROWTYPE;
  BEGIN
    SELECT * INTO l_alert FROM aml_alert WHERE aml_alert_id = p_alert_id FOR UPDATE;
    BEGIN
      SELECT aml_case_id INTO l_case_id FROM aml_case
       WHERE customer_id = l_alert.customer_id AND case_status IN ('OPEN', 'INVESTIGATING')
       FETCH FIRST 1 ROW ONLY;
    EXCEPTION
      WHEN NO_DATA_FOUND THEN
        INSERT INTO aml_case (case_no, customer_id, case_status, priority, opened_at)
        VALUES ('AML' || TO_CHAR(SYSDATE, 'YYYYMMDD') || LPAD(p_alert_id, 8, '0'), l_alert.customer_id, 'OPEN', p_priority, SYSTIMESTAMP)
        RETURNING aml_case_id INTO l_case_id;
    END;
    UPDATE aml_alert SET alert_status = 'ESCALATED' WHERE aml_alert_id = p_alert_id;
    INSERT INTO aml_case_note (aml_case_id, note_text, note_type)
    VALUES (l_case_id, 'Alert ' || p_alert_id || ' escalated with score ' || l_alert.alert_score, 'ACTION');
    RETURN l_case_id;
  END escalate;

  FUNCTION build_sar_xml (p_case_id NUMBER) RETURN XMLTYPE IS
    l_xml XMLTYPE;
  BEGIN
    SELECT XMLELEMENT("SAR",
             XMLATTRIBUTES('1.2' AS "version", ac.case_no AS "caseNo"),
             XMLELEMENT("FilingInstitution", XMLFOREST('BANKCORE' AS "Name", pkg_constants.c_home_country AS "Country")),
             XMLELEMENT("Subject",
               XMLFOREST(c.customer_no AS "CustomerNo", TO_CHAR(p.display_name) AS "Name", c.risk_rating AS "Risk")),
             XMLELEMENT("Activity",
               XMLAGG(XMLELEMENT("Txn", XMLATTRIBUTES(h.txn_ref AS "ref"),
                        XMLFOREST(TO_CHAR(h.posting_date, 'YYYY-MM-DD') AS "Date", h.txn_amount AS "Amount", h.narrative AS "Narrative"))
                      ORDER BY h.posting_date)),
             XMLELEMENT("Narrative", (SELECT XMLAGG(XMLELEMENT("Note", DBMS_LOB.SUBSTR(n.note_text, 2000, 1)))
                                        FROM aml_case_note n WHERE n.aml_case_id = ac.aml_case_id)))
      INTO l_xml
      FROM aml_case ac
      JOIN customer c ON c.customer_id = ac.customer_id
      JOIN party p ON p.party_id = c.party_id
      LEFT JOIN aml_alert al ON al.customer_id = ac.customer_id AND al.alert_status = 'ESCALATED'
      LEFT JOIN aml_alert_txn alt ON alt.aml_alert_id = al.aml_alert_id
      LEFT JOIN txn_header h ON h.txn_header_id = alt.txn_header_id
     WHERE ac.aml_case_id = p_case_id
     GROUP BY ac.aml_case_id, ac.case_no, c.customer_no, p.display_name, c.risk_rating;
    RETURN l_xml;
  END build_sar_xml;

  PROCEDURE file_sar (p_case_id NUMBER) IS
    l_xml XMLTYPE := build_sar_xml(p_case_id);
    l_ref VARCHAR2(40) := 'SAR-' || TO_CHAR(SYSTIMESTAMP, 'YYYYMMDDHH24MISSFF3');
  BEGIN
    INSERT INTO sar_report (aml_case_id, report_ref, filed_at, report_xml, report_status)
    VALUES (p_case_id, l_ref, SYSTIMESTAMP, l_xml, 'FILED');
    UPDATE aml_case SET case_status = 'REPORTED', closed_at = SYSTIMESTAMP WHERE aml_case_id = p_case_id;
    UPDATE aml_alert SET alert_status = 'SAR_FILED'
     WHERE customer_id = (SELECT customer_id FROM aml_case WHERE aml_case_id = p_case_id) AND alert_status = 'ESCALATED';
  END file_sar;

  PROCEDURE build_ctr (p_date DATE) IS
  BEGIN
    INSERT INTO ctr_report (customer_id, report_date, total_cash_in, total_cash_out, report_payload, filed)
    SELECT a.customer_id, p_date,
           SUM(CASE WHEN l.dr_cr = 'C' THEN l.amount ELSE 0 END),
           SUM(CASE WHEN l.dr_cr = 'D' THEN l.amount ELSE 0 END),
           JSON_OBJECT('txnCount' VALUE COUNT(*), 'accounts' VALUE JSON_ARRAYAGG(DISTINCT a.account_no)),
           'N'
      FROM txn_header h
      JOIN txn_code tc ON tc.txn_code_id = h.txn_code_id
      JOIN txn_leg l ON l.txn_header_id = h.txn_header_id
      JOIN account a ON a.account_id = l.account_id
     WHERE h.posting_date = p_date AND tc.txn_code LIKE 'CASH%'
     GROUP BY a.customer_id
    HAVING SUM(l.amount) >= pkg_constants.c_ctr_threshold;
  END build_ctr;
END pkg_aml;
/
