-- Standalone procedures and functions, a user-defined aggregate, and a Java stored procedure.

CREATE OR REPLACE FUNCTION fn_account_balance (p_account_no VARCHAR2) RETURN NUMBER IS
  l_bal account.ledger_balance%TYPE;
BEGIN
  SELECT ledger_balance INTO l_bal FROM account WHERE account_no = p_account_no;
  RETURN l_bal;
EXCEPTION
  WHEN NO_DATA_FOUND THEN
    RETURN NULL;
  WHEN TOO_MANY_ROWS THEN
    RAISE_APPLICATION_ERROR(-20300, 'Duplicate account number ' || p_account_no);
END fn_account_balance;
/

CREATE OR REPLACE FUNCTION fn_customer_age (p_customer_id NUMBER) RETURN NUMBER RESULT_CACHE IS
  l_age NUMBER;
BEGIN
  SELECT TRUNC(MONTHS_BETWEEN(SYSDATE, birth_date) / 12) INTO l_age FROM customer_individual WHERE customer_id = p_customer_id;
  RETURN l_age;
EXCEPTION
  WHEN NO_DATA_FOUND THEN
    RETURN NULL;
END fn_customer_age;
/

CREATE OR REPLACE FUNCTION fn_is_weekend (p_date DATE) RETURN CHAR DETERMINISTIC IS
BEGIN
  RETURN CASE WHEN TO_CHAR(p_date, 'DY', 'NLS_DATE_LANGUAGE=AMERICAN') IN ('SAT', 'SUN') THEN 'Y' ELSE 'N' END;
END fn_is_weekend;
/

CREATE OR REPLACE FUNCTION fn_mask_pan (p_pan VARCHAR2) RETURN VARCHAR2 DETERMINISTIC PARALLEL_ENABLE IS
BEGIN
  RETURN REGEXP_REPLACE(p_pan, '^(\d{6})\d+(\d{4})$', '\1******\2');
END fn_mask_pan;
/

CREATE OR REPLACE FUNCTION fn_format_iban (p_iban VARCHAR2) RETURN VARCHAR2 DETERMINISTIC IS
  l_clean VARCHAR2(64) := UPPER(REPLACE(p_iban, ' '));
  l_out   VARCHAR2(80);
BEGIN
  FOR i IN 0 .. CEIL(LENGTH(l_clean) / 4) - 1 LOOP
    l_out := l_out || CASE WHEN i > 0 THEN ' ' END || SUBSTR(l_clean, i * 4 + 1, 4);
  END LOOP;
  RETURN l_out;
END fn_format_iban;
/

CREATE OR REPLACE FUNCTION fn_validate_email (p_email VARCHAR2) RETURN NUMBER DETERMINISTIC IS
BEGIN
  RETURN CASE WHEN REGEXP_LIKE(p_email, '^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$') THEN 1 ELSE 0 END;
END fn_validate_email;
/

CREATE OR REPLACE FUNCTION fn_validate_tax_id (p_tax_id VARCHAR2, p_country CHAR DEFAULT 'IN') RETURN BOOLEAN IS
BEGIN
  RETURN CASE p_country
           WHEN 'IN' THEN REGEXP_LIKE(p_tax_id, '^[A-Z]{5}[0-9]{4}[A-Z]$')
           WHEN 'US' THEN REGEXP_LIKE(p_tax_id, '^\d{3}-?\d{2}-?\d{4}$')
           WHEN 'GB' THEN REGEXP_LIKE(p_tax_id, '^[A-CEGHJ-PR-TW-Z]{2}\d{6}[A-D]$')
           ELSE p_tax_id IS NOT NULL
         END;
END fn_validate_tax_id;
/

CREATE OR REPLACE FUNCTION fn_risk_band (p_score NUMBER) RETURN VARCHAR2 DETERMINISTIC IS
BEGIN
  RETURN CASE WHEN p_score IS NULL THEN 'UNRATED' WHEN p_score >= 70 THEN 'VERY_HIGH' WHEN p_score >= 45 THEN 'HIGH'
              WHEN p_score >= 20 THEN 'MEDIUM' ELSE 'LOW' END;
END fn_risk_band;
/

CREATE OR REPLACE FUNCTION fn_npa_class (p_dpd NUMBER) RETURN VARCHAR2 DETERMINISTIC IS
BEGIN
  RETURN CASE WHEN p_dpd <= 0 THEN 'STANDARD' WHEN p_dpd <= 30 THEN 'SMA0' WHEN p_dpd <= 60 THEN 'SMA1'
              WHEN p_dpd <= 90 THEN 'SMA2' WHEN p_dpd <= 455 THEN 'SUBSTANDARD' WHEN p_dpd <= 1185 THEN 'DOUBTFUL'
              ELSE 'LOSS' END;
END fn_npa_class;
/

CREATE OR REPLACE FUNCTION fn_next_working_day (p_date DATE, p_calendar VARCHAR2 DEFAULT 'IN') RETURN DATE IS
BEGIN
  RETURN pkg_util.next_business_day(p_date, p_calendar);
END fn_next_working_day;
/

CREATE OR REPLACE FUNCTION fn_calc_emi (p_principal NUMBER, p_rate NUMBER, p_months NUMBER) RETURN NUMBER DETERMINISTIC IS
BEGIN
  RETURN pkg_loan.emi(p_principal, p_rate, p_months);
END fn_calc_emi;
/

CREATE OR REPLACE FUNCTION fn_fx_convert (p_amount NUMBER, p_from CHAR, p_to CHAR, p_date DATE DEFAULT TRUNC(SYSDATE)) RETURN NUMBER IS
  l_from NUMBER;
  l_to   NUMBER;
BEGIN
  SELECT MAX(DECODE(iso_code, p_from, currency_id)), MAX(DECODE(iso_code, p_to, currency_id)) INTO l_from, l_to
    FROM currency WHERE iso_code IN (p_from, p_to);
  RETURN ROUND(p_amount * pkg_posting.fx_rate(l_from, l_to, p_date), 4);
END fn_fx_convert;
/

CREATE OR REPLACE FUNCTION fn_xml_escape (p_text VARCHAR2) RETURN VARCHAR2 DETERMINISTIC IS
BEGIN
  RETURN DBMS_XMLGEN.CONVERT(p_text, DBMS_XMLGEN.ENTITY_ENCODE);
END fn_xml_escape;
/

CREATE OR REPLACE FUNCTION fn_json_get (p_doc CLOB, p_path VARCHAR2) RETURN VARCHAR2 IS
  l_val VARCHAR2(4000);
BEGIN
  EXECUTE IMMEDIATE 'SELECT JSON_VALUE(:d, ''' || REPLACE(p_path, '''', '''''') || ''' NULL ON ERROR) FROM dual' INTO l_val USING p_doc;
  RETURN l_val;
END fn_json_get;
/

CREATE OR REPLACE FUNCTION fn_lookup_meaning (p_type VARCHAR2, p_code VARCHAR2) RETURN NVARCHAR2 RESULT_CACHE IS
  l_meaning lookup_value.meaning%TYPE;
BEGIN
  SELECT lv.meaning INTO l_meaning
    FROM lookup_value lv JOIN lookup_type lt ON lt.lookup_type_id = lv.lookup_type_id
   WHERE lt.lookup_type = p_type AND lv.lookup_code = p_code AND lv.enabled = 'Y';
  RETURN l_meaning;
EXCEPTION
  WHEN NO_DATA_FOUND THEN
    RETURN TO_NCHAR(p_code);
END fn_lookup_meaning;
/

CREATE OR REPLACE FUNCTION fn_age_bucket (p_days NUMBER) RETURN VARCHAR2 DETERMINISTIC IS
BEGIN
  RETURN CASE
           WHEN p_days < 0 THEN 'FUTURE'
           WHEN p_days <= 7 THEN '0-7'
           WHEN p_days <= 30 THEN '8-30'
           WHEN p_days <= 90 THEN '31-90'
           WHEN p_days <= 180 THEN '91-180'
           ELSE '180+'
         END;
END fn_age_bucket;
/

CREATE OR REPLACE FUNCTION fn_account_txns (p_account_id NUMBER, p_from DATE, p_to DATE) RETURN schedule_tab_t PIPELINED IS
  l_n PLS_INTEGER := 0;
BEGIN
  FOR r IN (SELECT h.value_date, l.amount, l.dr_cr, l.balance_after
              FROM txn_leg l JOIN txn_header h ON h.txn_header_id = l.txn_header_id
             WHERE l.account_id = p_account_id AND h.posting_date BETWEEN p_from AND p_to
             ORDER BY h.posting_date, l.txn_leg_id)
  LOOP
    l_n := l_n + 1;
    PIPE ROW (schedule_row_t(l_n, r.value_date, NULL,
                             CASE r.dr_cr WHEN 'D' THEN r.amount END, CASE r.dr_cr WHEN 'C' THEN r.amount END,
                             r.amount, r.balance_after));
  END LOOP;
  RETURN;
END fn_account_txns;
/

CREATE OR REPLACE FUNCTION fn_parallel_risk (p_cur SYS_REFCURSOR) RETURN risk_factor_list_t PIPELINED
  PARALLEL_ENABLE (PARTITION p_cur BY ANY) IS
  l_id    NUMBER;
  l_score NUMBER;
BEGIN
  LOOP
    FETCH p_cur INTO l_id, l_score;
    EXIT WHEN p_cur%NOTFOUND;
    PIPE ROW (risk_factor_t('CUST_' || l_id, 1, l_score));
  END LOOP;
  CLOSE p_cur;
  RETURN;
END fn_parallel_risk;
/

CREATE OR REPLACE FUNCTION fn_version_banner RETURN VARCHAR2 IS
BEGIN
  $IF DBMS_DB_VERSION.VERSION >= 19 $THEN
    RETURN 'Oracle ' || DBMS_DB_VERSION.VERSION || '.' || DBMS_DB_VERSION.RELEASE || ' (JSON and SQL macros available)';
  $ELSIF DBMS_DB_VERSION.VER_LE_12_2 $THEN
    RETURN 'Oracle 12.2 or older';
  $ELSE
    RETURN 'Oracle 18';
  $END
END fn_version_banner;
/

CREATE OR REPLACE FUNCTION fn_retry_lock (p_account_id NUMBER) RETURN BOOLEAN IS
  l_tries PLS_INTEGER := 0;
  l_dummy NUMBER;
BEGIN
  <<try_again>>
  l_tries := l_tries + 1;
  BEGIN
    SELECT account_id INTO l_dummy FROM account WHERE account_id = p_account_id FOR UPDATE NOWAIT;
    RETURN TRUE;
  EXCEPTION
    WHEN pkg_errors.e_resource_busy THEN
      IF l_tries < pkg_constants.c_max_retries THEN
        pkg_util.sleep_ms(200 * l_tries);
        GOTO try_again;
      END IF;
  END;
  RETURN FALSE;
END fn_retry_lock;
/

CREATE OR REPLACE PROCEDURE run_standing_instructions (p_date DATE DEFAULT TRUNC(SYSDATE)) IS
  l_txn NUMBER;
  l_from account.account_no%TYPE;
  l_to   beneficiary.account_no%TYPE;
  l_err  VARCHAR2(400);
BEGIN
  FOR si IN (SELECT s.*, a.account_no FROM standing_instruction s JOIN account a ON a.account_id = s.account_id
              WHERE s.si_status = 'ACTIVE' AND s.next_run <= p_date AND (s.end_date IS NULL OR s.end_date >= p_date)
              FOR UPDATE OF s.next_run SKIP LOCKED)
  LOOP
    SAVEPOINT si_start;
    BEGIN
      SELECT account_no INTO l_to FROM beneficiary WHERE beneficiary_id = si.beneficiary_id;
      l_txn := pkg_posting.transfer(si.account_no, l_to, si.amount, 'Standing instruction ' || si.standing_instruction_id,
                                    'SI' || si.standing_instruction_id || '-' || TO_CHAR(p_date, 'YYYYMMDD'));
      INSERT INTO standing_instruction_exec (standing_instruction_id, executed_at, exec_status, txn_header_id)
      VALUES (si.standing_instruction_id, SYSTIMESTAMP, 'SUCCESS', l_txn);
      UPDATE standing_instruction
         SET next_run = CASE frequency WHEN 'DAILY' THEN next_run + 1 WHEN 'WEEKLY' THEN next_run + 7
                                       WHEN 'MONTHLY' THEN ADD_MONTHS(next_run, 1) WHEN 'QUARTERLY' THEN ADD_MONTHS(next_run, 3)
                                       ELSE ADD_MONTHS(next_run, 12) END,
             retry_count = 0
       WHERE standing_instruction_id = si.standing_instruction_id;
    EXCEPTION
      WHEN pkg_errors.e_insufficient_funds OR pkg_errors.e_limit_exceeded THEN
        ROLLBACK TO si_start;
        l_err := SUBSTR(SQLERRM, 1, 400);
        INSERT INTO standing_instruction_exec (standing_instruction_id, executed_at, exec_status, failure_reason)
        VALUES (si.standing_instruction_id, SYSTIMESTAMP, 'FAILED', l_err);
        UPDATE standing_instruction
           SET retry_count = retry_count + 1,
               si_status = CASE WHEN retry_count + 1 >= 3 THEN 'PAUSED' ELSE si_status END
         WHERE standing_instruction_id = si.standing_instruction_id;
    END;
  END LOOP;
END run_standing_instructions;
/

CREATE OR REPLACE PROCEDURE proc_bulk_rate_update (p_product_code VARCHAR2, p_new_rate NUMBER) IS
  TYPE t_ids IS TABLE OF account.account_id%TYPE INDEX BY PLS_INTEGER;
  TYPE t_rates IS TABLE OF account.interest_rate%TYPE INDEX BY PLS_INTEGER;
  l_ids   t_ids;
  l_rates t_rates;
  e_dml_errors EXCEPTION;
  PRAGMA EXCEPTION_INIT(e_dml_errors, -24381);
BEGIN
  SELECT a.account_id, a.interest_rate BULK COLLECT INTO l_ids, l_rates
    FROM account a JOIN product p ON p.product_id = a.product_id
   WHERE p.product_code = p_product_code AND a.account_status = 'ACTIVE';
  FORALL i IN INDICES OF l_ids SAVE EXCEPTIONS
    UPDATE account SET interest_rate = p_new_rate WHERE account_id = l_ids(i) AND interest_rate <> p_new_rate;
EXCEPTION
  WHEN e_dml_errors THEN
    FOR j IN 1 .. SQL%BULK_EXCEPTIONS.COUNT LOOP
      DBMS_OUTPUT.PUT_LINE('row ' || SQL%BULK_EXCEPTIONS(j).ERROR_INDEX || ': ' || SQLERRM(-SQL%BULK_EXCEPTIONS(j).ERROR_CODE));
    END LOOP;
END proc_bulk_rate_update;
/

CREATE OR REPLACE PROCEDURE proc_rebuild_account_lookup IS
BEGIN
  EXECUTE IMMEDIATE 'TRUNCATE TABLE account_lookup_iot';
  INSERT INTO account_lookup_iot (account_no, account_id, customer_id, branch_code)
  SELECT a.account_no, a.account_id, a.customer_id, b.branch_code
    FROM account a JOIN branch b ON b.branch_id = a.branch_id
   WHERE a.account_status <> 'CLOSED';
  COMMIT;
END proc_rebuild_account_lookup;
/

CREATE OR REPLACE PROCEDURE proc_gather_schema_stats (p_degree PLS_INTEGER DEFAULT 4) AUTHID CURRENT_USER IS
BEGIN
  DBMS_STATS.GATHER_SCHEMA_STATS(ownname => USER, estimate_percent => DBMS_STATS.AUTO_SAMPLE_SIZE,
                                 method_opt => 'FOR ALL COLUMNS SIZE AUTO', degree => p_degree, cascade => TRUE);
END proc_gather_schema_stats;
/

CREATE OR REPLACE PROCEDURE proc_print_branch_report (p_branch_code VARCHAR2) IS
  l_rc      SYS_REFCURSOR := pkg_reporting.branch_report(p_branch_code);
  l_product product.product_code%TYPE;
  l_count   NUMBER;
  l_balance NUMBER;
  l_mtd     NUMBER;
BEGIN
  DBMS_OUTPUT.PUT_LINE(RPAD('Product', 22) || LPAD('Accounts', 10) || LPAD('Balance', 20) || LPAD('MTD', 8));
  LOOP
    FETCH l_rc INTO l_product, l_count, l_balance, l_mtd;
    EXIT WHEN l_rc%NOTFOUND;
    DBMS_OUTPUT.PUT_LINE(RPAD(NVL(l_product, 'TOTAL'), 22) || LPAD(l_count, 10)
                         || LPAD(TO_CHAR(l_balance, 'FM999G999G999G990D00'), 20) || LPAD(l_mtd, 8));
  END LOOP;
  CLOSE l_rc;
END proc_print_branch_report;
/

CREATE OR REPLACE PROCEDURE proc_load_fx_feed IS
BEGIN
  INSERT INTO exchange_rate (from_currency_id, to_currency_id, rate_date, rate_type, rate_value, source_system)
  SELECT f.currency_id, t.currency_id, TO_DATE(e.feed_date, 'YYYY-MM-DD'), 'MID', TO_NUMBER(e.mid_rate), 'FEED'
    FROM ext_fx_rate_feed e
    JOIN currency f ON f.iso_code = e.from_ccy
    JOIN currency t ON t.iso_code = e.to_ccy
  LOG ERRORS INTO err$_exchange_rate ('FX_FEED ' || TO_CHAR(SYSDATE, 'YYYY-MM-DD')) REJECT LIMIT UNLIMITED;
  COMMIT;
END proc_load_fx_feed;
/

CREATE OR REPLACE PROCEDURE proc_send_alert_mail (p_to VARCHAR2, p_subject VARCHAR2, p_body VARCHAR2) IS
  l_conn UTL_SMTP.CONNECTION;
BEGIN
  l_conn := UTL_SMTP.OPEN_CONNECTION(pkg_util.get_param('SMTP_HOST', 'localhost'), 25);
  UTL_SMTP.HELO(l_conn, 'bankcore.local');
  UTL_SMTP.MAIL(l_conn, 'noreply@bankcore.local');
  UTL_SMTP.RCPT(l_conn, p_to);
  UTL_SMTP.OPEN_DATA(l_conn);
  UTL_SMTP.WRITE_DATA(l_conn, 'Subject: ' || p_subject || UTL_TCP.CRLF || UTL_TCP.CRLF || p_body);
  UTL_SMTP.CLOSE_DATA(l_conn);
  UTL_SMTP.QUIT(l_conn);
EXCEPTION
  WHEN UTL_SMTP.TRANSIENT_ERROR OR UTL_SMTP.PERMANENT_ERROR THEN
    BEGIN
      UTL_SMTP.QUIT(l_conn);
    EXCEPTION
      WHEN OTHERS THEN NULL;
    END;
    pkg_errors.log_error('proc_send_alert_mail', p_to);
END proc_send_alert_mail;
/

CREATE OR REPLACE FUNCTION fn_http_callback (p_url VARCHAR2, p_payload CLOB) RETURN PLS_INTEGER IS
  l_req  UTL_HTTP.REQ;
  l_resp UTL_HTTP.RESP;
  l_code PLS_INTEGER;
BEGIN
  l_req := UTL_HTTP.BEGIN_REQUEST(p_url, 'POST', 'HTTP/1.1');
  UTL_HTTP.SET_HEADER(l_req, 'Content-Type', 'application/json');
  UTL_HTTP.SET_HEADER(l_req, 'Content-Length', DBMS_LOB.GETLENGTH(p_payload));
  UTL_HTTP.WRITE_TEXT(l_req, DBMS_LOB.SUBSTR(p_payload, 32767, 1));
  l_resp := UTL_HTTP.GET_RESPONSE(l_req);
  l_code := l_resp.status_code;
  UTL_HTTP.END_RESPONSE(l_resp);
  RETURN l_code;
EXCEPTION
  WHEN UTL_HTTP.END_OF_BODY THEN
    UTL_HTTP.END_RESPONSE(l_resp);
    RETURN l_code;
END fn_http_callback;
/

CREATE OR REPLACE PROCEDURE proc_parallel_accrual (p_date DATE) IS
  l_task VARCHAR2(30) := 'ACCRUAL_' || TO_CHAR(p_date, 'YYYYMMDD');
BEGIN
  DBMS_PARALLEL_EXECUTE.CREATE_TASK(l_task);
  DBMS_PARALLEL_EXECUTE.CREATE_CHUNKS_BY_NUMBER_COL(l_task, USER, 'ACCOUNT', 'ACCOUNT_ID', 10000);
  DBMS_PARALLEL_EXECUTE.RUN_TASK(l_task,
    'UPDATE account SET row_version = row_version WHERE account_id BETWEEN :start_id AND :end_id',
    DBMS_SQL.NATIVE, parallel_level => 4);
  IF DBMS_PARALLEL_EXECUTE.TASK_STATUS(l_task) <> DBMS_PARALLEL_EXECUTE.FINISHED THEN
    DBMS_PARALLEL_EXECUTE.RESUME_TASK(l_task);
  END IF;
  DBMS_PARALLEL_EXECUTE.DROP_TASK(l_task);
END proc_parallel_accrual;
/

CREATE OR REPLACE PROCEDURE proc_sync_contacts (p_customer_id NUMBER, p_contacts kv_list_t) IS
BEGIN
  MERGE INTO customer_contact cc
  USING (SELECT p_customer_id AS customer_id, k AS contact_type, v AS contact_value FROM TABLE(p_contacts)) s
  ON (cc.customer_id = s.customer_id AND cc.contact_type = s.contact_type)
  WHEN MATCHED THEN
    UPDATE SET cc.contact_value = s.contact_value, cc.verified_at = NULL
    DELETE WHERE s.contact_value IS NULL
  WHEN NOT MATCHED THEN
    INSERT (customer_id, contact_type, contact_value, is_primary)
    VALUES (s.customer_id, s.contact_type, s.contact_value, 'N')
    WHERE s.contact_value IS NOT NULL;
END proc_sync_contacts;
/

CREATE OR REPLACE PROCEDURE proc_object_features (p_party_ref VARCHAR2) IS
  l_ref   REF party_t;
  l_party party_t;
  l_ind   individual_t;
BEGIN
  SELECT REF(p) INTO l_ref FROM party_registry p WHERE p.party_ref = p_party_ref;
  SELECT DEREF(l_ref) INTO l_party FROM dual;
  IF l_party IS OF (individual_t) THEN
    l_ind := TREAT(l_party AS individual_t);
    DBMS_OUTPUT.PUT_LINE(l_ind.describe() || ' age ' || l_ind.age_years());
  ELSE
    DBMS_OUTPUT.PUT_LINE(l_party.describe());
  END IF;
  INSERT INTO party_snapshot (party_obj, party_link) VALUES (l_party, l_ref);
END proc_object_features;
/

CREATE OR REPLACE PROCEDURE proc_collection_features (p_customer_id NUMBER) IS
  l_tags     tag_list_t;
  l_extra    tag_list_t := tag_list_t('PREMIUM', 'DIGITAL', 'PREMIUM');
  l_all      tag_list_t;
  l_common   tag_list_t;
  l_nums     number_tab_t := number_tab_t(5, 3, 9, 3);
  l_sorted   number_tab_t;
BEGIN
  SELECT interest_tags INTO l_tags FROM customer_profile WHERE customer_id = p_customer_id;
  l_all := l_tags MULTISET UNION DISTINCT l_extra;
  l_common := l_tags MULTISET INTERSECT l_extra;
  l_extra := SET(l_extra);
  IF 'PREMIUM' MEMBER OF l_all AND l_common SUBMULTISET OF l_all AND l_all IS NOT EMPTY THEN
    DBMS_OUTPUT.PUT_LINE(CARDINALITY(l_all) || ' tags');
  END IF;
  SELECT CAST(MULTISET(SELECT column_value FROM TABLE(l_nums) ORDER BY 1) AS number_tab_t) INTO l_sorted FROM dual;
  UPDATE customer_profile SET interest_tags = l_all WHERE customer_id = p_customer_id;
  INSERT INTO TABLE (SELECT interest_tags FROM customer_profile WHERE customer_id = p_customer_id) VALUES ('REVIEWED');
END proc_collection_features;
/

CREATE OR REPLACE PROCEDURE proc_lob_features (p_document_id NUMBER) IS
  l_blob   BLOB;
  l_file   BFILE;
  l_dest   INTEGER := 1;
  l_src    INTEGER := 1;
  l_len    INTEGER;
  l_hash   RAW(32);
BEGIN
  SELECT content INTO l_blob FROM customer_document WHERE customer_document_id = p_document_id FOR UPDATE;
  IF l_blob IS NULL THEN
    UPDATE customer_document SET content = EMPTY_BLOB() WHERE customer_document_id = p_document_id RETURNING content INTO l_blob;
  END IF;
  l_file := BFILENAME('BANK_FEED_DIR', 'doc_' || p_document_id || '.pdf');
  IF DBMS_LOB.FILEEXISTS(l_file) = 1 THEN
    DBMS_LOB.FILEOPEN(l_file, DBMS_LOB.FILE_READONLY);
    l_len := DBMS_LOB.GETLENGTH(l_file);
    DBMS_LOB.LOADBLOBFROMFILE(l_blob, l_file, l_len, l_dest, l_src);
    DBMS_LOB.FILECLOSE(l_file);
  END IF;
  SELECT STANDARD_HASH(DBMS_LOB.SUBSTR(l_blob, 2000, 1), 'SHA256') INTO l_hash FROM dual;
  UPDATE customer_document SET content_sha256 = l_hash, page_count = CEIL(DBMS_LOB.GETLENGTH(l_blob) / 50000)
   WHERE customer_document_id = p_document_id;
END proc_lob_features;
/

CREATE OR REPLACE PROCEDURE proc_flashback_compare (p_account_id NUMBER, p_minutes_ago PLS_INTEGER DEFAULT 10) IS
  l_then NUMBER;
  l_now  NUMBER;
BEGIN
  SELECT ledger_balance INTO l_now FROM account WHERE account_id = p_account_id;
  EXECUTE IMMEDIATE 'SELECT ledger_balance FROM account AS OF TIMESTAMP (SYSTIMESTAMP - NUMTODSINTERVAL(:m, ''MINUTE'')) '
                    || 'WHERE account_id = :a' INTO l_then USING p_minutes_ago, p_account_id;
  DBMS_OUTPUT.PUT_LINE('balance moved by ' || (l_now - l_then) || ' in ' || p_minutes_ago || ' minutes');
EXCEPTION
  WHEN pkg_errors.e_snapshot_too_old THEN
    DBMS_OUTPUT.PUT_LINE('undo no longer available');
END proc_flashback_compare;
/

CREATE OR REPLACE PROCEDURE proc_cursor_features (p_branch_code VARCHAR2) IS
  TYPE t_strong IS REF CURSOR RETURN account%ROWTYPE;
  l_strong t_strong;
  l_weak   SYS_REFCURSOR;
  l_acc    account%ROWTYPE;
  l_cust   customer.customer_no%TYPE;
  l_accts  SYS_REFCURSOR;
  CURSOR c_params (cp_status VARCHAR2 DEFAULT 'ACTIVE') IS
    SELECT a.* FROM account a JOIN branch b ON b.branch_id = a.branch_id
     WHERE b.branch_code = p_branch_code AND a.account_status = cp_status;
BEGIN
  OPEN l_strong FOR SELECT * FROM account WHERE ROWNUM <= 5;
  LOOP
    FETCH l_strong INTO l_acc;
    EXIT WHEN l_strong%NOTFOUND OR l_strong%ROWCOUNT > 5;
  END LOOP;
  CLOSE l_strong;
  OPEN l_weak FOR SELECT c.customer_no, CURSOR(SELECT a.account_no FROM account a WHERE a.customer_id = c.customer_id) FROM customer c
                  WHERE ROWNUM <= 3;
  LOOP
    FETCH l_weak INTO l_cust, l_accts;
    EXIT WHEN l_weak%NOTFOUND;
    CLOSE l_accts;
  END LOOP;
  CLOSE l_weak;
  FOR r IN c_params('DORMANT') LOOP
    DBMS_OUTPUT.PUT_LINE(r.account_no);
  END LOOP;
END proc_cursor_features;
/

CREATE OR REPLACE PROCEDURE proc_hierarchy_print IS
BEGIN
  FOR r IN (SELECT LPAD(' ', 2 * (LEVEL - 1)) || gl_code || ' ' || gl_name AS line
              FROM gl_chart START WITH parent_gl_chart_id IS NULL
              CONNECT BY PRIOR gl_chart_id = parent_gl_chart_id ORDER SIBLINGS BY gl_code)
  LOOP
    DBMS_OUTPUT.PUT_LINE(r.line);
  END LOOP;
END proc_hierarchy_print;
/

CREATE OR REPLACE PROCEDURE proc_autonomous_counter (p_name VARCHAR2, p_value OUT NUMBER) IS
  PRAGMA AUTONOMOUS_TRANSACTION;
BEGIN
  UPDATE system_parameter SET param_value = TO_CHAR(TO_NUMBER(param_value) + 1)
   WHERE param_key = 'COUNTER_' || p_name
  RETURNING TO_NUMBER(param_value) INTO p_value;
  IF SQL%ROWCOUNT = 0 THEN
    INSERT INTO system_parameter (param_key, param_value) VALUES ('COUNTER_' || p_name, '1');
    p_value := 1;
  END IF;
  COMMIT;
END proc_autonomous_counter;
/

CREATE OR REPLACE PROCEDURE proc_dequeue_payment_events (p_max PLS_INTEGER DEFAULT 100) IS
  l_count PLS_INTEGER;
BEGIN
  EXECUTE IMMEDIATE q'[
    DECLARE
      l_opts  DBMS_AQ.DEQUEUE_OPTIONS_T;
      l_props DBMS_AQ.MESSAGE_PROPERTIES_T;
      l_msg   txn_msg_t;
      l_id    RAW(16);
      e_empty EXCEPTION;
      PRAGMA EXCEPTION_INIT(e_empty, -25228);
    BEGIN
      :n := 0;
      l_opts.wait := DBMS_AQ.NO_WAIT;
      l_opts.navigation := DBMS_AQ.FIRST_MESSAGE;
      FOR i IN 1 .. :mx LOOP
        DBMS_AQ.DEQUEUE('BANKCORE.PAYMENT_EVENTS_Q', l_opts, l_props, l_msg, l_id);
        :n := :n + 1;
      END LOOP;
    EXCEPTION
      WHEN e_empty THEN NULL;
    END;]' USING OUT l_count, IN p_max;
  DBMS_OUTPUT.PUT_LINE(l_count || ' event(s) consumed');
END proc_dequeue_payment_events;
/

CREATE OR REPLACE PROCEDURE proc_exception_features (p_amount NUMBER) IS
  e_negative EXCEPTION;
  l_ratio NUMBER;
BEGIN
  IF p_amount < 0 THEN
    RAISE e_negative;
  END IF;
  BEGIN
    l_ratio := 100 / p_amount;
  EXCEPTION
    WHEN ZERO_DIVIDE THEN
      l_ratio := NULL;
  END;
  DBMS_OUTPUT.PUT_LINE('ratio ' || NVL(TO_CHAR(l_ratio), 'n/a'));
EXCEPTION
  WHEN e_negative THEN
    RAISE_APPLICATION_ERROR(-20310, 'Negative amount ' || p_amount);
  WHEN VALUE_ERROR OR INVALID_NUMBER THEN
    DBMS_OUTPUT.PUT_LINE(SQLCODE || ' ' || SQLERRM || ' at ' || UTL_CALL_STACK.CONCATENATE_SUBPROGRAM(UTL_CALL_STACK.SUBPROGRAM(1)));
    RAISE;
END proc_exception_features;
/

CREATE OR REPLACE PROCEDURE proc_daily_close (p_date DATE DEFAULT TRUNC(SYSDATE)) IS
BEGIN
  IF NOT pkg_util.is_business_day(p_date) THEN
    DBMS_OUTPUT.PUT_LINE(TO_CHAR(p_date, 'DD-Mon-YYYY') || ' is not a business day');
    RETURN;
  END IF;
  pkg_eod.run(p_date);
END proc_daily_close;
/

-- User-defined aggregate: concatenates distinct values (pre-dates LISTAGG DISTINCT in old code)
CREATE OR REPLACE TYPE distinct_concat_t AS OBJECT (
  vals varchar_tab_t,
  STATIC FUNCTION ODCIAggregateInitialize (ctx IN OUT distinct_concat_t) RETURN NUMBER,
  MEMBER FUNCTION ODCIAggregateIterate (self IN OUT distinct_concat_t, val IN VARCHAR2) RETURN NUMBER,
  MEMBER FUNCTION ODCIAggregateTerminate (self IN distinct_concat_t, result OUT VARCHAR2, flags IN NUMBER) RETURN NUMBER,
  MEMBER FUNCTION ODCIAggregateMerge (self IN OUT distinct_concat_t, ctx2 IN distinct_concat_t) RETURN NUMBER
);
/

CREATE OR REPLACE TYPE BODY distinct_concat_t AS
  STATIC FUNCTION ODCIAggregateInitialize (ctx IN OUT distinct_concat_t) RETURN NUMBER IS
  BEGIN
    ctx := distinct_concat_t(varchar_tab_t());
    RETURN ODCIConst.Success;
  END;
  MEMBER FUNCTION ODCIAggregateIterate (self IN OUT distinct_concat_t, val IN VARCHAR2) RETURN NUMBER IS
  BEGIN
    IF val IS NOT NULL AND val NOT MEMBER OF self.vals THEN
      self.vals.EXTEND;
      self.vals(self.vals.COUNT) := val;
    END IF;
    RETURN ODCIConst.Success;
  END;
  MEMBER FUNCTION ODCIAggregateTerminate (self IN distinct_concat_t, result OUT VARCHAR2, flags IN NUMBER) RETURN NUMBER IS
  BEGIN
    FOR i IN 1 .. self.vals.COUNT LOOP
      result := result || CASE WHEN i > 1 THEN ', ' END || self.vals(i);
    END LOOP;
    RETURN ODCIConst.Success;
  END;
  MEMBER FUNCTION ODCIAggregateMerge (self IN OUT distinct_concat_t, ctx2 IN distinct_concat_t) RETURN NUMBER IS
  BEGIN
    self.vals := self.vals MULTISET UNION DISTINCT ctx2.vals;
    RETURN ODCIConst.Success;
  END;
END;
/

CREATE OR REPLACE FUNCTION distinct_concat (p_value VARCHAR2) RETURN VARCHAR2
  PARALLEL_ENABLE AGGREGATE USING distinct_concat_t;
/

-- Java stored procedure with a PL/SQL call spec
CREATE OR REPLACE AND COMPILE JAVA SOURCE NAMED "BankChecksum" AS
public class BankChecksum {
  public static String mod97(String input) {
    java.math.BigInteger n = new java.math.BigInteger(input.replaceAll("[^0-9]", ""));
    return String.format("%02d", 98 - n.multiply(java.math.BigInteger.valueOf(100)).mod(java.math.BigInteger.valueOf(97)).intValue());
  }
}
/

CREATE OR REPLACE FUNCTION fn_java_mod97 (p_input VARCHAR2) RETURN VARCHAR2
AS LANGUAGE JAVA NAME 'BankChecksum.mod97(java.lang.String) return java.lang.String';
/
