-- Core framework packages: constants, errors, utilities, audit, security, JSON API, context.

CREATE OR REPLACE PACKAGE pkg_constants AS
  c_home_country   CONSTANT CHAR(2) := 'IN';
  c_lcy            CONSTANT CHAR(3) := 'INR';
  c_day_count      CONSTANT PLS_INTEGER := 365;
  c_max_retries    CONSTANT PLS_INTEGER := 3;
  c_ctr_threshold  CONSTANT NUMBER := 1000000;
  c_yes            CONSTANT CHAR(1) := 'Y';
  c_no             CONSTANT CHAR(1) := 'N';
  c_status_active  CONSTANT VARCHAR2(10) := 'ACTIVE';
  c_status_closed  CONSTANT VARCHAR2(10) := 'CLOSED';
  c_epoch          CONSTANT DATE := DATE '1970-01-01';
  SUBTYPE t_amount  IS NUMBER(20,4);
  SUBTYPE t_rate    IS NUMBER(12,8);
  SUBTYPE t_flag    IS CHAR(1);
  SUBTYPE t_id      IS NUMBER(18);
  SUBTYPE t_name    IS VARCHAR2(200 CHAR);
  g_batch_mode BOOLEAN := FALSE;
END pkg_constants;
/

CREATE OR REPLACE PACKAGE pkg_errors AS
  e_insufficient_funds  EXCEPTION;
  e_account_not_active  EXCEPTION;
  e_limit_exceeded      EXCEPTION;
  e_duplicate_txn       EXCEPTION;
  e_unbalanced_entry    EXCEPTION;
  e_kyc_not_verified    EXCEPTION;
  e_sanction_hit        EXCEPTION;
  e_period_closed       EXCEPTION;
  e_resource_busy       EXCEPTION;
  e_snapshot_too_old    EXCEPTION;
  PRAGMA EXCEPTION_INIT(e_insufficient_funds, -20101);
  PRAGMA EXCEPTION_INIT(e_account_not_active, -20102);
  PRAGMA EXCEPTION_INIT(e_limit_exceeded, -20103);
  PRAGMA EXCEPTION_INIT(e_duplicate_txn, -20104);
  PRAGMA EXCEPTION_INIT(e_unbalanced_entry, -20105);
  PRAGMA EXCEPTION_INIT(e_kyc_not_verified, -20106);
  PRAGMA EXCEPTION_INIT(e_sanction_hit, -20107);
  PRAGMA EXCEPTION_INIT(e_period_closed, -20108);
  PRAGMA EXCEPTION_INIT(e_resource_busy, -54);
  PRAGMA EXCEPTION_INIT(e_snapshot_too_old, -1555);
  PROCEDURE raise_error (p_code PLS_INTEGER, p_text VARCHAR2);
  PROCEDURE log_error (p_module VARCHAR2, p_context VARCHAR2 DEFAULT NULL);
  FUNCTION error_text (p_code PLS_INTEGER) RETURN VARCHAR2;
END pkg_errors;
/

CREATE OR REPLACE PACKAGE BODY pkg_errors AS
  TYPE t_msg_map IS TABLE OF VARCHAR2(200) INDEX BY PLS_INTEGER;
  g_messages t_msg_map;

  PROCEDURE raise_error (p_code PLS_INTEGER, p_text VARCHAR2) IS
  BEGIN
    RAISE_APPLICATION_ERROR(p_code, error_text(p_code) || CASE WHEN p_text IS NOT NULL THEN ': ' || p_text END, TRUE);
  END raise_error;

  PROCEDURE log_error (p_module VARCHAR2, p_context VARCHAR2 DEFAULT NULL) IS
    PRAGMA AUTONOMOUS_TRANSACTION;
    l_code NUMBER := SQLCODE;
    l_msg  VARCHAR2(4000) := SUBSTR(SQLERRM, 1, 4000);
  BEGIN
    INSERT INTO error_log (error_ts, error_code, error_message, error_stack, backtrace, module, context_info)
    VALUES (SYSTIMESTAMP, l_code, l_msg, DBMS_UTILITY.FORMAT_ERROR_STACK, DBMS_UTILITY.FORMAT_ERROR_BACKTRACE,
            p_module, CASE WHEN p_context IS NOT NULL THEN JSON_OBJECT('context' VALUE p_context) END);
    COMMIT;
  EXCEPTION
    WHEN OTHERS THEN
      ROLLBACK;
  END log_error;

  FUNCTION error_text (p_code PLS_INTEGER) RETURN VARCHAR2 IS
  BEGIN
    IF g_messages.EXISTS(p_code) THEN
      RETURN g_messages(p_code);
    END IF;
    RETURN 'Application error ' || p_code;
  END error_text;
BEGIN
  g_messages(-20101) := 'Insufficient funds';
  g_messages(-20102) := 'Account is not active';
  g_messages(-20103) := 'Limit exceeded';
  g_messages(-20104) := 'Duplicate transaction reference';
  g_messages(-20105) := 'Journal entry is not balanced';
  g_messages(-20106) := 'Customer KYC is not verified';
  g_messages(-20107) := 'Sanctions screening hit';
  g_messages(-20108) := 'Accounting period is closed';
END pkg_errors;
/

CREATE OR REPLACE PACKAGE pkg_util AUTHID DEFINER AS
  TYPE t_str_list IS TABLE OF VARCHAR2(4000);
  FUNCTION split (p_text VARCHAR2, p_delim VARCHAR2 DEFAULT ',') RETURN t_str_list PIPELINED;
  FUNCTION is_business_day (p_date DATE, p_calendar VARCHAR2 DEFAULT 'IN') RETURN BOOLEAN;
  FUNCTION next_business_day (p_date DATE, p_calendar VARCHAR2 DEFAULT 'IN') RETURN DATE;
  FUNCTION add_business_days (p_date DATE, p_days PLS_INTEGER, p_calendar VARCHAR2 DEFAULT 'IN') RETURN DATE;
  FUNCTION mask (p_value VARCHAR2, p_visible PLS_INTEGER DEFAULT 4) RETURN VARCHAR2 DETERMINISTIC;
  FUNCTION iban_check (p_iban VARCHAR2) RETURN BOOLEAN;
  FUNCTION luhn_valid (p_number VARCHAR2) RETURN NUMBER DETERMINISTIC PARALLEL_ENABLE;
  FUNCTION round_currency (p_amount NUMBER, p_currency VARCHAR2) RETURN NUMBER RESULT_CACHE;
  FUNCTION get_param (p_key VARCHAR2, p_default VARCHAR2 DEFAULT NULL) RETURN VARCHAR2 RESULT_CACHE;
  FUNCTION to_words (p_amount NUMBER) RETURN VARCHAR2;
  FUNCTION elapsed_ms (p_start TIMESTAMP) RETURN NUMBER;
  PROCEDURE sleep_ms (p_ms PLS_INTEGER);
END pkg_util;
/

CREATE OR REPLACE PACKAGE BODY pkg_util AS
  FUNCTION split (p_text VARCHAR2, p_delim VARCHAR2 DEFAULT ',') RETURN t_str_list PIPELINED IS
    l_start PLS_INTEGER := 1;
    l_pos   PLS_INTEGER;
  BEGIN
    IF p_text IS NULL THEN
      RETURN;
    END IF;
    LOOP
      l_pos := INSTR(p_text, p_delim, l_start);
      IF l_pos = 0 THEN
        PIPE ROW (TRIM(SUBSTR(p_text, l_start)));
        EXIT;
      END IF;
      PIPE ROW (TRIM(SUBSTR(p_text, l_start, l_pos - l_start)));
      l_start := l_pos + LENGTH(p_delim);
    END LOOP;
    RETURN;
  END split;

  FUNCTION is_business_day (p_date DATE, p_calendar VARCHAR2 DEFAULT 'IN') RETURN BOOLEAN IS
    l_cnt PLS_INTEGER;
  BEGIN
    IF TO_CHAR(p_date, 'DY', 'NLS_DATE_LANGUAGE=ENGLISH') IN ('SAT', 'SUN') THEN
      RETURN FALSE;
    END IF;
    SELECT COUNT(*) INTO l_cnt
    FROM holiday h JOIN holiday_calendar hc ON hc.holiday_calendar_id = h.holiday_calendar_id
    WHERE hc.calendar_code = p_calendar AND h.holiday_date = TRUNC(p_date) AND NVL(h.is_half_day, 'N') = 'N';
    RETURN l_cnt = 0;
  END is_business_day;

  FUNCTION next_business_day (p_date DATE, p_calendar VARCHAR2 DEFAULT 'IN') RETURN DATE IS
    l_d DATE := TRUNC(p_date) + 1;
  BEGIN
    WHILE NOT is_business_day(l_d, p_calendar) LOOP
      l_d := l_d + 1;
    END LOOP;
    RETURN l_d;
  END next_business_day;

  FUNCTION add_business_days (p_date DATE, p_days PLS_INTEGER, p_calendar VARCHAR2 DEFAULT 'IN') RETURN DATE IS
    l_d DATE := TRUNC(p_date);
  BEGIN
    FOR i IN 1 .. p_days LOOP
      l_d := next_business_day(l_d, p_calendar);
    END LOOP;
    RETURN l_d;
  END add_business_days;

  FUNCTION mask (p_value VARCHAR2, p_visible PLS_INTEGER DEFAULT 4) RETURN VARCHAR2 DETERMINISTIC IS
  BEGIN
    IF p_value IS NULL OR LENGTH(p_value) <= p_visible THEN
      RETURN p_value;
    END IF;
    RETURN LPAD(SUBSTR(p_value, -p_visible), LENGTH(p_value), '*');
  END mask;

  FUNCTION iban_check (p_iban VARCHAR2) RETURN BOOLEAN IS
    l_iban   VARCHAR2(64) := UPPER(REPLACE(p_iban, ' '));
    l_digits VARCHAR2(200);
    l_rem    NUMBER := 0;
    l_ch     CHAR(1);
  BEGIN
    IF NOT REGEXP_LIKE(l_iban, '^[A-Z]{2}[0-9]{2}[A-Z0-9]{10,30}$') THEN
      RETURN FALSE;
    END IF;
    l_iban := SUBSTR(l_iban, 5) || SUBSTR(l_iban, 1, 4);
    FOR i IN 1 .. LENGTH(l_iban) LOOP
      l_ch := SUBSTR(l_iban, i, 1);
      l_digits := l_digits || CASE WHEN l_ch BETWEEN 'A' AND 'Z' THEN TO_CHAR(ASCII(l_ch) - 55) ELSE l_ch END;
    END LOOP;
    FOR i IN 1 .. LENGTH(l_digits) LOOP
      l_rem := MOD(l_rem * 10 + TO_NUMBER(SUBSTR(l_digits, i, 1)), 97);
    END LOOP;
    RETURN l_rem = 1;
  END iban_check;

  FUNCTION luhn_valid (p_number VARCHAR2) RETURN NUMBER DETERMINISTIC PARALLEL_ENABLE IS
    l_sum   PLS_INTEGER := 0;
    l_digit PLS_INTEGER;
    l_alt   BOOLEAN := FALSE;
  BEGIN
    FOR i IN REVERSE 1 .. LENGTH(p_number) LOOP
      l_digit := TO_NUMBER(SUBSTR(p_number, i, 1));
      IF l_alt THEN
        l_digit := l_digit * 2;
        IF l_digit > 9 THEN
          l_digit := l_digit - 9;
        END IF;
      END IF;
      l_sum := l_sum + l_digit;
      l_alt := NOT l_alt;
    END LOOP;
    RETURN CASE WHEN MOD(l_sum, 10) = 0 THEN 1 ELSE 0 END;
  EXCEPTION
    WHEN VALUE_ERROR THEN
      RETURN 0;
  END luhn_valid;

  FUNCTION round_currency (p_amount NUMBER, p_currency VARCHAR2) RETURN NUMBER RESULT_CACHE IS
    l_units currency.minor_units%TYPE;
  BEGIN
    SELECT minor_units INTO l_units FROM currency WHERE iso_code = p_currency;
    RETURN ROUND(p_amount, l_units);
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RETURN ROUND(p_amount, 2);
  END round_currency;

  FUNCTION get_param (p_key VARCHAR2, p_default VARCHAR2 DEFAULT NULL) RETURN VARCHAR2 RESULT_CACHE IS
    l_val system_parameter.param_value%TYPE;
  BEGIN
    SELECT param_value INTO l_val FROM system_parameter WHERE param_key = p_key;
    RETURN NVL(l_val, p_default);
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RETURN p_default;
  END get_param;

  FUNCTION to_words (p_amount NUMBER) RETURN VARCHAR2 IS
    l_int  NUMBER := TRUNC(ABS(p_amount));
    l_frac NUMBER := ROUND((ABS(p_amount) - TRUNC(ABS(p_amount))) * 100);
  BEGIN
    IF l_int = 0 THEN
      RETURN 'Zero';
    ELSIF l_int > 5373484 THEN
      RETURN TO_CHAR(l_int);
    END IF;
    RETURN INITCAP(TO_CHAR(TO_DATE(l_int, 'J'), 'JSP')) ||
           CASE WHEN l_frac > 0 THEN ' and ' || l_frac || '/100' END;
  END to_words;

  FUNCTION elapsed_ms (p_start TIMESTAMP) RETURN NUMBER IS
    l_diff INTERVAL DAY(9) TO SECOND(6) := SYSTIMESTAMP - p_start;
  BEGIN
    RETURN EXTRACT(DAY FROM l_diff) * 86400000 + EXTRACT(HOUR FROM l_diff) * 3600000
         + EXTRACT(MINUTE FROM l_diff) * 60000 + EXTRACT(SECOND FROM l_diff) * 1000;
  END elapsed_ms;

  PROCEDURE sleep_ms (p_ms PLS_INTEGER) IS
  BEGIN
    DBMS_SESSION.SLEEP(p_ms / 1000);
  END sleep_ms;
END pkg_util;
/

CREATE OR REPLACE PACKAGE pkg_audit AS
  PROCEDURE log_event (p_event_type VARCHAR2, p_object VARCHAR2, p_key VARCHAR2, p_details CLOB DEFAULT NULL);
  PROCEDURE log_change (p_table VARCHAR2, p_op CHAR, p_pk VARCHAR2, p_old CLOB, p_new CLOB);
  FUNCTION hash_details (p_details CLOB) RETURN RAW;
  PROCEDURE purge_older_than (p_days PLS_INTEGER);
END pkg_audit;
/

CREATE OR REPLACE PACKAGE BODY pkg_audit AS
  FUNCTION hash_details (p_details CLOB) RETURN RAW IS
    l_raw RAW(32);
  BEGIN
    IF p_details IS NULL THEN
      RETURN NULL;
    END IF;
    SELECT STANDARD_HASH(DBMS_LOB.SUBSTR(p_details, 4000, 1), 'SHA256') INTO l_raw FROM dual;
    RETURN l_raw;
  END hash_details;

  PROCEDURE log_event (p_event_type VARCHAR2, p_object VARCHAR2, p_key VARCHAR2, p_details CLOB DEFAULT NULL) IS
    PRAGMA AUTONOMOUS_TRANSACTION;
  BEGIN
    INSERT INTO audit_log (event_ts, event_type, actor, object_name, object_key, session_info, ip_address, details, details_hash)
    VALUES (SYSTIMESTAMP, p_event_type, NVL(SYS_CONTEXT('BANK_CTX', 'APP_USER'), USER), p_object, p_key,
            SYS_CONTEXT('USERENV', 'MODULE') || '/' || SYS_CONTEXT('USERENV', 'SESSIONID'),
            SYS_CONTEXT('USERENV', 'IP_ADDRESS'), p_details, hash_details(p_details));
    COMMIT;
  END log_event;

  PROCEDURE log_change (p_table VARCHAR2, p_op CHAR, p_pk VARCHAR2, p_old CLOB, p_new CLOB) IS
  BEGIN
    INSERT INTO data_change_log (table_name, operation, pk_value, old_values, new_values, client_info)
    VALUES (p_table, p_op, p_pk, p_old, p_new, SYS_CONTEXT('USERENV', 'CLIENT_INFO'));
  END log_change;

  PROCEDURE purge_older_than (p_days PLS_INTEGER) IS
    l_cutoff TIMESTAMP := SYSTIMESTAMP - NUMTODSINTERVAL(p_days, 'DAY');
    l_rows   PLS_INTEGER;
  BEGIN
    LOOP
      DELETE FROM data_change_log WHERE changed_ts < l_cutoff AND ROWNUM <= 10000;
      l_rows := SQL%ROWCOUNT;
      COMMIT;
      EXIT WHEN l_rows = 0;
    END LOOP;
    FOR p IN (SELECT partition_name, high_value FROM user_tab_partitions
              WHERE table_name = 'AUDIT_LOG' AND partition_position > 1) LOOP
      NULL;  -- high_value is LONG: inspected in pkg_archive.drop_old_partitions
    END LOOP;
  END purge_older_than;
END pkg_audit;
/

CREATE OR REPLACE PACKAGE pkg_security AUTHID CURRENT_USER AS
  FUNCTION hash_password (p_password VARCHAR2, p_salt RAW) RETURN RAW;
  FUNCTION new_salt RETURN RAW;
  FUNCTION verify_login (p_username VARCHAR2, p_password VARCHAR2) RETURN BOOLEAN;
  FUNCTION new_otp (p_user_id NUMBER, p_purpose VARCHAR2) RETURN VARCHAR2;
  FUNCTION check_otp (p_user_id NUMBER, p_otp VARCHAR2, p_purpose VARCHAR2) RETURN BOOLEAN;
  FUNCTION branch_policy (p_schema VARCHAR2, p_object VARCHAR2) RETURN VARCHAR2;
  FUNCTION encrypt_pan (p_pan VARCHAR2) RETURN RAW;
  PROCEDURE set_app_user (p_username VARCHAR2);
END pkg_security;
/

CREATE OR REPLACE PACKAGE BODY pkg_security AS
  c_max_failures CONSTANT PLS_INTEGER := 5;

  FUNCTION hash_password (p_password VARCHAR2, p_salt RAW) RETURN RAW IS
    l_hash RAW(64);
  BEGIN
    SELECT STANDARD_HASH(RAWTOHEX(p_salt) || p_password, 'SHA512') INTO l_hash FROM dual;
    FOR i IN 1 .. 999 LOOP
      SELECT STANDARD_HASH(RAWTOHEX(l_hash) || RAWTOHEX(p_salt), 'SHA512') INTO l_hash FROM dual;
    END LOOP;
    RETURN l_hash;
  END hash_password;

  FUNCTION new_salt RETURN RAW IS
  BEGIN
    RETURN UTL_RAW.CAST_TO_RAW(DBMS_RANDOM.STRING('X', 16));
  END new_salt;

  FUNCTION verify_login (p_username VARCHAR2, p_password VARCHAR2) RETURN BOOLEAN IS
    l_user app_user%ROWTYPE;
    l_ok   BOOLEAN;
    l_flag CHAR(1);
    PRAGMA AUTONOMOUS_TRANSACTION;
  BEGIN
    SELECT * INTO l_user FROM app_user WHERE username = p_username FOR UPDATE NOWAIT;
    l_ok := l_user.user_status = 'ACTIVE' AND hash_password(p_password, l_user.password_salt) = l_user.password_hash;
    l_flag := CASE WHEN l_ok THEN 'Y' ELSE 'N' END;
    INSERT INTO login_attempt (username, attempted_ts, ip_address, succeeded, failure_reason)
    VALUES (p_username, SYSTIMESTAMP, SYS_CONTEXT('USERENV', 'IP_ADDRESS'), l_flag,
            CASE WHEN l_flag = 'N' THEN 'BAD_CREDENTIALS' END);
    IF l_ok THEN
      UPDATE app_user SET failed_attempts = 0, last_login_ts = SYSTIMESTAMP WHERE app_user_id = l_user.app_user_id;
    ELSE
      UPDATE app_user
         SET failed_attempts = failed_attempts + 1,
             user_status = CASE WHEN failed_attempts + 1 >= c_max_failures THEN 'LOCKED' ELSE user_status END
       WHERE app_user_id = l_user.app_user_id;
    END IF;
    COMMIT;
    RETURN l_ok;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      ROLLBACK;
      RETURN FALSE;
    WHEN pkg_errors.e_resource_busy THEN
      ROLLBACK;
      RETURN FALSE;
  END verify_login;

  FUNCTION new_otp (p_user_id NUMBER, p_purpose VARCHAR2) RETURN VARCHAR2 IS
    l_otp VARCHAR2(6) := LPAD(TRUNC(DBMS_RANDOM.VALUE(0, 1000000)), 6, '0');
    l_h   RAW(32);
  BEGIN
    SELECT STANDARD_HASH(l_otp || p_user_id, 'SHA256') INTO l_h FROM dual;
    UPDATE otp_request SET consumed = 'Y' WHERE app_user_id = p_user_id AND purpose = p_purpose AND consumed = 'N';
    INSERT INTO otp_request (app_user_id, otp_hash, purpose, created_ts, expires_ts)
    VALUES (p_user_id, l_h, p_purpose, SYSTIMESTAMP, SYSTIMESTAMP + INTERVAL '5' MINUTE);
    RETURN l_otp;
  END new_otp;

  FUNCTION check_otp (p_user_id NUMBER, p_otp VARCHAR2, p_purpose VARCHAR2) RETURN BOOLEAN IS
    l_h   RAW(32);
    l_id  otp_request.otp_request_id%TYPE;
  BEGIN
    SELECT STANDARD_HASH(p_otp || p_user_id, 'SHA256') INTO l_h FROM dual;
    SELECT otp_request_id INTO l_id
    FROM otp_request
    WHERE app_user_id = p_user_id AND purpose = p_purpose AND consumed = 'N'
      AND expires_ts > SYSTIMESTAMP AND otp_hash = l_h AND attempts < 3
    FOR UPDATE SKIP LOCKED;
    UPDATE otp_request SET consumed = 'Y' WHERE otp_request_id = l_id;
    RETURN TRUE;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      UPDATE otp_request SET attempts = attempts + 1
       WHERE app_user_id = p_user_id AND purpose = p_purpose AND consumed = 'N';
      RETURN FALSE;
  END check_otp;

  FUNCTION branch_policy (p_schema VARCHAR2, p_object VARCHAR2) RETURN VARCHAR2 IS
    l_branch VARCHAR2(30) := SYS_CONTEXT('BANK_CTX', 'BRANCH_ID');
  BEGIN
    IF SYS_CONTEXT('BANK_CTX', 'ALL_BRANCHES') = 'Y' OR l_branch IS NULL THEN
      RETURN NULL;
    END IF;
    RETURN 'branch_id = ' || DBMS_ASSERT.ENQUOTE_LITERAL(l_branch);
  END branch_policy;

  FUNCTION encrypt_pan (p_pan VARCHAR2) RETURN RAW IS
    l_out RAW(2000);
  BEGIN
    -- DBMS_CRYPTO needs a direct grant from SYS: called dynamically so the
    -- package compiles without it.
    EXECUTE IMMEDIATE
      'BEGIN :o := DBMS_CRYPTO.ENCRYPT(src => UTL_I18N.STRING_TO_RAW(:p, ''AL32UTF8''), '
      || 'typ => DBMS_CRYPTO.ENCRYPT_AES256 + DBMS_CRYPTO.CHAIN_CBC + DBMS_CRYPTO.PAD_PKCS5, '
      || 'key => UTL_RAW.CAST_TO_RAW(RPAD(:k, 32, ''#''))); END;'
      USING OUT l_out, IN p_pan, IN pkg_util.get_param('PAN_KEY', 'dev-only-key');
    RETURN l_out;
  END encrypt_pan;

  PROCEDURE set_app_user (p_username VARCHAR2) IS
    l_branch employee.branch_id%TYPE;
  BEGIN
    SELECT e.branch_id INTO l_branch
    FROM app_user u JOIN employee e ON e.employee_id = u.employee_id
    WHERE u.username = p_username;
    pkg_context.set_value('APP_USER', p_username);
    pkg_context.set_value('BRANCH_ID', TO_CHAR(l_branch));
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      pkg_context.set_value('APP_USER', p_username);
  END set_app_user;
END pkg_security;
/

CREATE OR REPLACE PACKAGE pkg_context AS
  PROCEDURE set_value (p_name VARCHAR2, p_value VARCHAR2);
  PROCEDURE clear_all;
END pkg_context;
/

CREATE OR REPLACE PACKAGE BODY pkg_context AS
  PROCEDURE set_value (p_name VARCHAR2, p_value VARCHAR2) IS
  BEGIN
    DBMS_SESSION.SET_CONTEXT('BANK_CTX', p_name, p_value);
  END set_value;
  PROCEDURE clear_all IS
  BEGIN
    DBMS_SESSION.CLEAR_ALL_CONTEXT('BANK_CTX');
  END clear_all;
END pkg_context;
/

CREATE OR REPLACE PACKAGE pkg_json_api AS
  FUNCTION customer_json (p_customer_id NUMBER) RETURN CLOB;
  FUNCTION account_json (p_account_no VARCHAR2) RETURN CLOB;
  PROCEDURE update_preferences (p_customer_id NUMBER, p_json CLOB);
  FUNCTION merge_attrs (p_base CLOB, p_patch CLOB) RETURN CLOB;
END pkg_json_api;
/

CREATE OR REPLACE PACKAGE BODY pkg_json_api AS
  FUNCTION customer_json (p_customer_id NUMBER) RETURN CLOB IS
    l_doc CLOB;
  BEGIN
    SELECT JSON_OBJECT(
             'customerNo' VALUE c.customer_no,
             'name' VALUE TO_CHAR(p.display_name),
             'status' VALUE c.customer_status,
             'risk' VALUE c.risk_rating,
             'address' VALUE JSON_OBJECT('city' VALUE p.home_address.city, 'country' VALUE p.home_address.country_code),
             'accounts' VALUE (SELECT JSON_ARRAYAGG(JSON_OBJECT('no' VALUE a.account_no, 'balance' VALUE a.ledger_balance,
                                                                'status' VALUE a.account_status) ORDER BY a.account_no RETURNING CLOB)
                               FROM account a WHERE a.customer_id = c.customer_id)
             RETURNING CLOB)
      INTO l_doc
      FROM customer c JOIN party p ON p.party_id = c.party_id
     WHERE c.customer_id = p_customer_id;
    RETURN l_doc;
  END customer_json;

  FUNCTION account_json (p_account_no VARCHAR2) RETURN CLOB IS
    l_obj  JSON_OBJECT_T := JSON_OBJECT_T();
    l_arr  JSON_ARRAY_T := JSON_ARRAY_T();
    l_acc  account%ROWTYPE;
  BEGIN
    SELECT * INTO l_acc FROM account WHERE account_no = p_account_no;
    l_obj.put('accountNo', l_acc.account_no);
    l_obj.put('ledgerBalance', l_acc.ledger_balance);
    l_obj.put('availableBalance', l_acc.available_balance);
    l_obj.put('openedOn', TO_CHAR(l_acc.opened_on, 'YYYY-MM-DD'));
    FOR h IN (SELECT hold_type, hold_amount FROM account_hold WHERE account_id = l_acc.account_id) LOOP
      DECLARE
        l_h JSON_OBJECT_T := JSON_OBJECT_T();
      BEGIN
        l_h.put('type', h.hold_type);
        l_h.put('amount', h.hold_amount);
        l_arr.append(l_h);
      END;
    END LOOP;
    l_obj.put('holds', l_arr);
    RETURN l_obj.to_clob();
  END account_json;

  PROCEDURE update_preferences (p_customer_id NUMBER, p_json CLOB) IS
    l_obj  JSON_OBJECT_T := JSON_OBJECT_T.parse(p_json);
    l_keys JSON_KEY_LIST := l_obj.get_keys();
    l_key  VARCHAR2(4000);
    l_val  VARCHAR2(4000);
  BEGIN
    FOR i IN 1 .. l_keys.COUNT LOOP
      l_key := l_keys(i);
      l_val := l_obj.get_string(l_key);
      MERGE INTO customer_preference cp
      USING (SELECT p_customer_id AS customer_id, l_key AS pref_key, l_val AS pref_value FROM dual) s
      ON (cp.customer_id = s.customer_id AND cp.pref_key = s.pref_key)
      WHEN MATCHED THEN UPDATE SET cp.pref_value = s.pref_value
      WHEN NOT MATCHED THEN INSERT (customer_id, pref_key, pref_value) VALUES (s.customer_id, s.pref_key, s.pref_value);
    END LOOP;
  END update_preferences;

  FUNCTION merge_attrs (p_base CLOB, p_patch CLOB) RETURN CLOB IS
    l_out CLOB;
  BEGIN
    SELECT JSON_MERGEPATCH(NVL(p_base, '{}'), p_patch RETURNING CLOB) INTO l_out FROM dual;
    RETURN l_out;
  END merge_attrs;
END pkg_json_api;
/
