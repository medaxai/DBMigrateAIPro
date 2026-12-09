-- Accounts: posting engine (double entry), accounts, interest, fees, limits, statements, deposits.

CREATE OR REPLACE PACKAGE pkg_posting AS
  TYPE t_leg IS RECORD (
    account_id    txn_leg.account_id%TYPE,
    gl_account_id txn_leg.gl_account_id%TYPE,
    dr_cr         txn_leg.dr_cr%TYPE,
    amount        txn_leg.amount%TYPE,
    currency_id   txn_leg.currency_id%TYPE);
  TYPE t_legs IS TABLE OF t_leg INDEX BY PLS_INTEGER;
  FUNCTION post (p_txn_ref VARCHAR2, p_txn_code VARCHAR2, p_branch_id NUMBER, p_value_date DATE,
                 p_legs t_legs, p_narrative VARCHAR2 DEFAULT NULL, p_channel_id NUMBER DEFAULT NULL) RETURN NUMBER;
  FUNCTION transfer (p_from_account VARCHAR2, p_to_account VARCHAR2, p_amount NUMBER, p_narrative VARCHAR2,
                     p_txn_ref VARCHAR2 DEFAULT NULL) RETURN NUMBER;
  FUNCTION reverse (p_txn_header_id NUMBER, p_reason_code VARCHAR2) RETURN NUMBER;
  FUNCTION post_staged (p_txn_ref VARCHAR2, p_txn_code VARCHAR2, p_branch_id NUMBER) RETURN NUMBER;
  FUNCTION fx_rate (p_from NUMBER, p_to NUMBER, p_date DATE DEFAULT TRUNC(SYSDATE), p_type VARCHAR2 DEFAULT 'MID') RETURN NUMBER;
  FUNCTION lcy_currency_id RETURN NUMBER;
END pkg_posting;
/

CREATE OR REPLACE PACKAGE BODY pkg_posting AS
  g_lcy_id NUMBER;

  FUNCTION lcy_currency_id RETURN NUMBER IS
  BEGIN
    IF g_lcy_id IS NULL THEN
      SELECT currency_id INTO g_lcy_id FROM currency WHERE iso_code = pkg_constants.c_lcy;
    END IF;
    RETURN g_lcy_id;
  END lcy_currency_id;

  FUNCTION fx_rate (p_from NUMBER, p_to NUMBER, p_date DATE DEFAULT TRUNC(SYSDATE), p_type VARCHAR2 DEFAULT 'MID') RETURN NUMBER IS
    l_rate exchange_rate.rate_value%TYPE;
  BEGIN
    IF p_from = p_to THEN
      RETURN 1;
    END IF;
    SELECT rate_value INTO l_rate FROM (
      SELECT rate_value FROM exchange_rate
       WHERE from_currency_id = p_from AND to_currency_id = p_to AND rate_type = p_type AND rate_date <= p_date
       ORDER BY rate_date DESC)
    WHERE ROWNUM = 1;
    RETURN l_rate;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      SELECT 1 / rate_value INTO l_rate FROM (
        SELECT rate_value FROM exchange_rate
         WHERE from_currency_id = p_to AND to_currency_id = p_from AND rate_type = p_type AND rate_date <= p_date
         ORDER BY rate_date DESC)
      WHERE ROWNUM = 1;
      RETURN l_rate;
  END fx_rate;

  PROCEDURE check_period_open (p_date DATE) IS
    l_status gl_period.period_status%TYPE;
  BEGIN
    SELECT period_status INTO l_status FROM gl_period WHERE p_date BETWEEN period_start AND period_end;
    IF l_status = 'CLOSED' THEN
      RAISE pkg_errors.e_period_closed;
    END IF;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      NULL;  -- periods not configured: posting allowed
  END check_period_open;

  PROCEDURE apply_to_account (p_account_id NUMBER, p_dr_cr CHAR, p_amount NUMBER, p_balance_after OUT NUMBER) IS
    l_acc  account%ROWTYPE;
    l_od   NUMBER := 0;
    l_hold NUMBER;
  BEGIN
    SELECT * INTO l_acc FROM account WHERE account_id = p_account_id FOR UPDATE WAIT 5;
    IF l_acc.account_status NOT IN ('ACTIVE', 'DORMANT') THEN
      RAISE pkg_errors.e_account_not_active;
    END IF;
    IF p_dr_cr = 'D' THEN
      IF l_acc.overdraft_allowed = 'Y' THEN
        SELECT NVL(MAX(drawing_power), 0) INTO l_od FROM overdraft_facility WHERE account_id = p_account_id;
      END IF;
      SELECT NVL(SUM(hold_amount), 0) INTO l_hold FROM account_hold
       WHERE account_id = p_account_id AND (expires_at IS NULL OR expires_at > SYSTIMESTAMP);
      IF l_acc.available_balance - l_hold + l_od < p_amount THEN
        RAISE pkg_errors.e_insufficient_funds;
      END IF;
    END IF;
    UPDATE account
       SET ledger_balance = ledger_balance + CASE p_dr_cr WHEN 'C' THEN p_amount ELSE -p_amount END,
           available_balance = available_balance + CASE p_dr_cr WHEN 'C' THEN p_amount ELSE -p_amount END,
           balance_money = money_t(ledger_balance + CASE p_dr_cr WHEN 'C' THEN p_amount ELSE -p_amount END,
                                   (SELECT iso_code FROM currency WHERE currency_id = l_acc.currency_id))
     WHERE account_id = p_account_id
    RETURNING ledger_balance INTO p_balance_after;
    IF l_acc.account_status = 'DORMANT' AND p_dr_cr = 'C' THEN
      UPDATE dormancy_track SET reactivated_on = TRUNC(SYSDATE), last_customer_txn = TRUNC(SYSDATE) WHERE account_id = p_account_id;
      UPDATE account SET account_status = 'ACTIVE' WHERE account_id = p_account_id;
    END IF;
  END apply_to_account;

  FUNCTION post (p_txn_ref VARCHAR2, p_txn_code VARCHAR2, p_branch_id NUMBER, p_value_date DATE,
                 p_legs t_legs, p_narrative VARCHAR2 DEFAULT NULL, p_channel_id NUMBER DEFAULT NULL) RETURN NUMBER IS
    l_header_id txn_header.txn_header_id%TYPE;
    l_code_id   txn_code.txn_code_id%TYPE;
    l_dr        NUMBER := 0;
    l_cr        NUMBER := 0;
    l_rate      NUMBER;
    l_bal       NUMBER;
    l_lcy       NUMBER := lcy_currency_id;
    l_total     NUMBER := 0;
    l_ccy       NUMBER;
    i           PLS_INTEGER;
  BEGIN
    IF p_legs.COUNT < 2 THEN
      RAISE_APPLICATION_ERROR(-20130, 'A posting needs at least two legs');
    END IF;
    check_period_open(TRUNC(SYSDATE));
    SELECT txn_code_id INTO l_code_id FROM txn_code WHERE txn_code = p_txn_code;
    i := p_legs.FIRST;
    WHILE i IS NOT NULL LOOP
      l_rate := fx_rate(p_legs(i).currency_id, l_lcy, p_value_date);
      IF p_legs(i).dr_cr = 'D' THEN
        l_dr := l_dr + ROUND(p_legs(i).amount * l_rate, 2);
        l_total := l_total + p_legs(i).amount;
      ELSE
        l_cr := l_cr + ROUND(p_legs(i).amount * l_rate, 2);
      END IF;
      i := p_legs.NEXT(i);
    END LOOP;
    IF l_dr <> l_cr THEN
      RAISE pkg_errors.e_unbalanced_entry;
    END IF;

    l_ccy := p_legs(p_legs.FIRST).currency_id;
    SAVEPOINT sp_post;
    BEGIN
      INSERT INTO txn_header (txn_ref, txn_code_id, branch_id, channel_id, value_date, posting_date, txn_amount,
                              currency_id, lcy_amount, narrative, txn_status, maker_id)
      VALUES (p_txn_ref, l_code_id, p_branch_id, p_channel_id, p_value_date, TRUNC(SYSDATE), l_total,
              l_ccy, l_dr, p_narrative, 'POSTED',
              NVL(SYS_CONTEXT('BANK_CTX', 'APP_USER'), USER))
      RETURNING txn_header_id INTO l_header_id;
    EXCEPTION
      WHEN DUP_VAL_ON_INDEX THEN
        RAISE pkg_errors.e_duplicate_txn;
    END;

    i := p_legs.FIRST;
    WHILE i IS NOT NULL LOOP
      l_bal := NULL;
      IF p_legs(i).account_id IS NOT NULL THEN
        apply_to_account(p_legs(i).account_id, p_legs(i).dr_cr, p_legs(i).amount, l_bal);
      END IF;
      l_rate := fx_rate(p_legs(i).currency_id, l_lcy, p_value_date);
      INSERT INTO txn_leg (txn_header_id, leg_no, account_id, gl_account_id, dr_cr, amount, currency_id, fx_rate,
                           lcy_amount, balance_after)
      VALUES (l_header_id, i, p_legs(i).account_id, p_legs(i).gl_account_id, p_legs(i).dr_cr, p_legs(i).amount,
              p_legs(i).currency_id, l_rate, ROUND(p_legs(i).amount * l_rate, 2), l_bal);
      i := p_legs.NEXT(i);
    END LOOP;
    RETURN l_header_id;
  EXCEPTION
    WHEN pkg_errors.e_insufficient_funds OR pkg_errors.e_account_not_active THEN
      ROLLBACK TO sp_post;
      RAISE;
  END post;

  FUNCTION transfer (p_from_account VARCHAR2, p_to_account VARCHAR2, p_amount NUMBER, p_narrative VARCHAR2,
                     p_txn_ref VARCHAR2 DEFAULT NULL) RETURN NUMBER IS
    l_legs t_legs;
    l_from account%ROWTYPE;
    l_to   account%ROWTYPE;
    l_ref  VARCHAR2(40) := NVL(p_txn_ref, 'TRF' || TO_CHAR(SYSTIMESTAMP, 'YYYYMMDDHH24MISSFF6'));
  BEGIN
    SELECT * INTO l_from FROM account WHERE account_no = p_from_account;
    SELECT * INTO l_to FROM account WHERE account_no = p_to_account;
    IF l_from.currency_id <> l_to.currency_id THEN
      RAISE_APPLICATION_ERROR(-20131, 'Cross-currency transfers go through pkg_fx');
    END IF;
    pkg_limits.consume(l_from.account_id, 'DAILY_TRANSFER', p_amount);
    l_legs(1).account_id := l_from.account_id; l_legs(1).dr_cr := 'D'; l_legs(1).amount := p_amount; l_legs(1).currency_id := l_from.currency_id;
    l_legs(2).account_id := l_to.account_id;   l_legs(2).dr_cr := 'C'; l_legs(2).amount := p_amount; l_legs(2).currency_id := l_to.currency_id;
    RETURN post(l_ref, 'TRF', l_from.branch_id, TRUNC(SYSDATE), l_legs, p_narrative);
  END transfer;

  FUNCTION reverse (p_txn_header_id NUMBER, p_reason_code VARCHAR2) RETURN NUMBER IS
    l_legs   t_legs;
    l_hdr    txn_header%ROWTYPE;
    l_new_id NUMBER;
    l_code   txn_code.txn_code%TYPE;
    l_rev    txn_code.is_reversible%TYPE;
    l_reason reason_code.reason_code_id%TYPE;
  BEGIN
    SELECT * INTO l_hdr FROM txn_header WHERE txn_header_id = p_txn_header_id FOR UPDATE;
    SELECT txn_code, is_reversible INTO l_code, l_rev FROM txn_code WHERE txn_code_id = l_hdr.txn_code_id;
    IF l_hdr.txn_status = 'REVERSED' OR l_rev = 'N' THEN
      RAISE_APPLICATION_ERROR(-20132, 'Transaction ' || l_hdr.txn_ref || ' cannot be reversed');
    END IF;
    SELECT reason_code_id INTO l_reason FROM reason_code WHERE reason_code = p_reason_code AND reason_group = 'REVERSAL';
    FOR r IN (SELECT * FROM txn_leg WHERE txn_header_id = p_txn_header_id ORDER BY leg_no) LOOP
      l_legs(r.leg_no).account_id := r.account_id;
      l_legs(r.leg_no).gl_account_id := r.gl_account_id;
      l_legs(r.leg_no).dr_cr := CASE r.dr_cr WHEN 'D' THEN 'C' ELSE 'D' END;
      l_legs(r.leg_no).amount := r.amount;
      l_legs(r.leg_no).currency_id := r.currency_id;
    END LOOP;
    l_new_id := post('REV-' || l_hdr.txn_ref, l_code, l_hdr.branch_id, TRUNC(SYSDATE), l_legs, 'Reversal of ' || l_hdr.txn_ref);
    UPDATE txn_header SET txn_status = 'REVERSED' WHERE txn_header_id = p_txn_header_id;
    UPDATE txn_header SET is_reversal = 'Y' WHERE txn_header_id = l_new_id;
    INSERT INTO txn_reversal (original_txn_id, reversal_txn_id, reason_code_id, reversed_at, approved_by)
    VALUES (p_txn_header_id, l_new_id, l_reason, SYSTIMESTAMP, SYS_CONTEXT('BANK_CTX', 'APP_USER'));
    RETURN l_new_id;
  END reverse;

  FUNCTION post_staged (p_txn_ref VARCHAR2, p_txn_code VARCHAR2, p_branch_id NUMBER) RETURN NUMBER IS
    l_legs t_legs;
  BEGIN
    FOR r IN (SELECT * FROM gtt_posting_stage ORDER BY stage_seq) LOOP
      l_legs(r.stage_seq).account_id := r.account_id;
      l_legs(r.stage_seq).gl_account_id := r.gl_account_id;
      l_legs(r.stage_seq).dr_cr := r.dr_cr;
      l_legs(r.stage_seq).amount := r.amount;
      l_legs(r.stage_seq).currency_id := r.currency_id;
    END LOOP;
    RETURN post(p_txn_ref, p_txn_code, p_branch_id, TRUNC(SYSDATE), l_legs, 'Staged posting');
  END post_staged;
END pkg_posting;
/

CREATE OR REPLACE PACKAGE pkg_limits AS
  PROCEDURE consume (p_account_id NUMBER, p_limit_type VARCHAR2, p_amount NUMBER);
  PROCEDURE reset_daily;
  FUNCTION headroom (p_account_id NUMBER, p_limit_type VARCHAR2) RETURN NUMBER;
END pkg_limits;
/

CREATE OR REPLACE PACKAGE BODY pkg_limits AS
  PROCEDURE consume (p_account_id NUMBER, p_limit_type VARCHAR2, p_amount NUMBER) IS
    l_limit account_limit%ROWTYPE;
  BEGIN
    SELECT * INTO l_limit FROM account_limit
     WHERE account_id = p_account_id AND limit_type = p_limit_type FOR UPDATE;
    IF l_limit.used_amount + p_amount > l_limit.limit_amount THEN
      RAISE pkg_errors.e_limit_exceeded;
    END IF;
    UPDATE account_limit SET used_amount = used_amount + p_amount WHERE account_limit_id = l_limit.account_limit_id;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      NULL;  -- no limit configured
  END consume;

  PROCEDURE reset_daily IS
  BEGIN
    UPDATE account_limit SET used_amount = 0 WHERE limit_type LIKE 'DAILY%' AND used_amount <> 0;
    DELETE FROM payment_limit_usage WHERE usage_date < TRUNC(SYSDATE) - 90;
  END reset_daily;

  FUNCTION headroom (p_account_id NUMBER, p_limit_type VARCHAR2) RETURN NUMBER IS
    l_h NUMBER;
  BEGIN
    SELECT limit_amount - used_amount INTO l_h FROM account_limit WHERE account_id = p_account_id AND limit_type = p_limit_type;
    RETURN l_h;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RETURN NULL;
  END headroom;
END pkg_limits;
/

CREATE OR REPLACE PACKAGE pkg_account AS
  FUNCTION open_account (p_customer_no VARCHAR2, p_product_code VARCHAR2, p_branch_code VARCHAR2,
                         p_ownership VARCHAR2 DEFAULT 'SINGLE') RETURN account.account_no%TYPE;
  PROCEDURE add_holder (p_account_no VARCHAR2, p_customer_no VARCHAR2, p_role VARCHAR2);
  PROCEDURE change_status (p_account_id NUMBER, p_status VARCHAR2, p_reason_code VARCHAR2 DEFAULT NULL);
  PROCEDURE place_hold (p_account_id NUMBER, p_type VARCHAR2, p_amount NUMBER, p_expires TIMESTAMP DEFAULT NULL);
  PROCEDURE close_account (p_account_no VARCHAR2, p_payout_account VARCHAR2 DEFAULT NULL);
  PROCEDURE mark_dormant (p_months PLS_INTEGER DEFAULT 24);
  FUNCTION check_digit (p_base VARCHAR2) RETURN CHAR DETERMINISTIC;
  FUNCTION balance_on (p_account_id NUMBER, p_date DATE) RETURN NUMBER;
END pkg_account;
/

CREATE OR REPLACE PACKAGE BODY pkg_account AS
  FUNCTION check_digit (p_base VARCHAR2) RETURN CHAR DETERMINISTIC IS
    l_sum PLS_INTEGER := 0;
  BEGIN
    FOR i IN 1 .. LENGTH(p_base) LOOP
      l_sum := l_sum + MOD(ASCII(SUBSTR(p_base, i, 1)), 10) * (CASE MOD(i, 2) WHEN 0 THEN 3 ELSE 7 END);
    END LOOP;
    RETURN TO_CHAR(MOD(l_sum, 10));
  END check_digit;

  FUNCTION open_account (p_customer_no VARCHAR2, p_product_code VARCHAR2, p_branch_code VARCHAR2,
                         p_ownership VARCHAR2 DEFAULT 'SINGLE') RETURN account.account_no%TYPE IS
    l_cust    customer%ROWTYPE;
    l_prod    product%ROWTYPE;
    l_branch  branch.branch_id%TYPE;
    l_no      account.account_no%TYPE;
    l_id      account.account_id%TYPE;
    l_ccy     currency.iso_code%TYPE;
  BEGIN
    SELECT * INTO l_cust FROM customer WHERE customer_no = p_customer_no;
    IF l_cust.kyc_status <> 'VERIFIED' THEN
      RAISE pkg_errors.e_kyc_not_verified;
    END IF;
    SELECT * INTO l_prod FROM product WHERE product_code = p_product_code
       AND launch_date <= SYSDATE AND (retire_date IS NULL OR retire_date > SYSDATE);
    SELECT branch_id INTO l_branch FROM branch WHERE branch_code = p_branch_code;
    SELECT iso_code INTO l_ccy FROM currency WHERE currency_id = l_prod.currency_id;
    l_no := p_branch_code || LPAD(seq_account_no.NEXTVAL, 10, '0');
    l_no := l_no || check_digit(l_no);
    INSERT INTO account (account_no, customer_id, product_id, branch_id, currency_id, account_status, opened_on,
                         ownership_type, interest_rate, overdraft_allowed, available_balance, ledger_balance, balance_money)
    VALUES (l_no, l_cust.customer_id, l_prod.product_id, l_branch, l_prod.currency_id, 'ACTIVE', TRUNC(SYSDATE),
            p_ownership, JSON_VALUE(l_prod.product_rules, '$.rate' RETURNING NUMBER DEFAULT 0 ON ERROR), 'N', 0, 0,
            money_t(0, l_ccy))
    RETURNING account_id INTO l_id;
    INSERT INTO account_holder (account_id, customer_id, holder_role, holder_seq) VALUES (l_id, l_cust.customer_id, 'PRIMARY', 1);
    INSERT INTO dormancy_track (account_id, last_customer_txn) VALUES (l_id, TRUNC(SYSDATE));
    INSERT INTO account_limit (account_id, limit_type, limit_amount)
    SELECT l_id, lt, amt FROM (SELECT 'DAILY_WITHDRAWAL' lt, 50000 amt FROM dual UNION ALL
                               SELECT 'DAILY_TRANSFER', 200000 FROM dual UNION ALL
                               SELECT 'ONLINE', 500000 FROM dual);
    INSERT INTO account_lookup_iot (account_no, account_id, customer_id, branch_code)
    VALUES (l_no, l_id, l_cust.customer_id, p_branch_code);
    RETURN l_no;
  END open_account;

  PROCEDURE add_holder (p_account_no VARCHAR2, p_customer_no VARCHAR2, p_role VARCHAR2) IS
  BEGIN
    INSERT INTO account_holder (account_id, customer_id, holder_role, holder_seq)
    SELECT a.account_id, c.customer_id, p_role,
           (SELECT NVL(MAX(holder_seq), 0) + 1 FROM account_holder h WHERE h.account_id = a.account_id)
      FROM account a CROSS JOIN customer c
     WHERE a.account_no = p_account_no AND c.customer_no = p_customer_no;
    IF SQL%ROWCOUNT = 0 THEN
      RAISE NO_DATA_FOUND;
    END IF;
    UPDATE account SET ownership_type = 'JOINT_ANY' WHERE account_no = p_account_no AND ownership_type = 'SINGLE';
  END add_holder;

  PROCEDURE change_status (p_account_id NUMBER, p_status VARCHAR2, p_reason_code VARCHAR2 DEFAULT NULL) IS
    l_old account.account_status%TYPE;
  BEGIN
    UPDATE account SET account_status = p_status,
                       closed_on = CASE WHEN p_status = 'CLOSED' THEN TRUNC(SYSDATE) END
     WHERE account_id = p_account_id
    RETURNING account_status INTO l_old;
    INSERT INTO account_status_hist (account_id, old_status, new_status, reason_code_id, changed_at, changed_by)
    VALUES (p_account_id, l_old, p_status,
            (SELECT reason_code_id FROM reason_code WHERE reason_code = p_reason_code), SYSTIMESTAMP, USER);
  END change_status;

  PROCEDURE place_hold (p_account_id NUMBER, p_type VARCHAR2, p_amount NUMBER, p_expires TIMESTAMP DEFAULT NULL) IS
  BEGIN
    INSERT INTO account_hold (account_id, hold_type, hold_amount, placed_at, expires_at, hold_ref)
    VALUES (p_account_id, p_type, p_amount, SYSTIMESTAMP, p_expires, 'H' || TO_CHAR(SYSTIMESTAMP, 'YYMMDDHH24MISSFF3'));
    UPDATE account SET available_balance = available_balance - p_amount WHERE account_id = p_account_id;
  END place_hold;

  PROCEDURE close_account (p_account_no VARCHAR2, p_payout_account VARCHAR2 DEFAULT NULL) IS
    l_acc account%ROWTYPE;
    l_txn NUMBER;
    l_liens PLS_INTEGER;
  BEGIN
    SELECT * INTO l_acc FROM account WHERE account_no = p_account_no FOR UPDATE;
    SELECT COUNT(*) INTO l_liens FROM account_lien WHERE account_id = l_acc.account_id AND lien_status = 'ACTIVE';
    IF l_liens > 0 THEN
      RAISE_APPLICATION_ERROR(-20140, 'Account has active liens');
    END IF;
    IF l_acc.ledger_balance > 0 THEN
      IF p_payout_account IS NULL THEN
        RAISE_APPLICATION_ERROR(-20141, 'Positive balance needs a payout account');
      END IF;
      l_txn := pkg_posting.transfer(p_account_no, p_payout_account, l_acc.ledger_balance, 'Closure payout');
    ELSIF l_acc.ledger_balance < 0 THEN
      RAISE pkg_errors.e_insufficient_funds;
    END IF;
    change_status(l_acc.account_id, 'CLOSED', 'CUST_REQUEST');
    DELETE FROM account_lookup_iot WHERE account_no = p_account_no;
  END close_account;

  PROCEDURE mark_dormant (p_months PLS_INTEGER DEFAULT 24) IS
    CURSOR c_candidates IS
      SELECT a.account_id FROM account a JOIN dormancy_track d ON d.account_id = a.account_id
       WHERE a.account_status = 'ACTIVE' AND d.last_customer_txn < ADD_MONTHS(TRUNC(SYSDATE), -p_months)
       FOR UPDATE OF a.account_status SKIP LOCKED;
    TYPE t_ids IS TABLE OF account.account_id%TYPE;
    l_ids t_ids;
  BEGIN
    OPEN c_candidates;
    LOOP
      FETCH c_candidates BULK COLLECT INTO l_ids LIMIT 500;
      EXIT WHEN l_ids.COUNT = 0;
      FORALL i IN 1 .. l_ids.COUNT SAVE EXCEPTIONS
        UPDATE account SET account_status = 'DORMANT' WHERE account_id = l_ids(i);
      FORALL i IN 1 .. l_ids.COUNT
        UPDATE dormancy_track SET dormant_since = TRUNC(SYSDATE) WHERE account_id = l_ids(i);
    END LOOP;
    CLOSE c_candidates;
  EXCEPTION
    WHEN OTHERS THEN
      IF SQLCODE = -24381 THEN
        FOR j IN 1 .. SQL%BULK_EXCEPTIONS.COUNT LOOP
          pkg_audit.log_event('DORMANCY_FAILED', 'ACCOUNT', TO_CHAR(l_ids(SQL%BULK_EXCEPTIONS(j).ERROR_INDEX)),
                              JSON_OBJECT('ora' VALUE SQL%BULK_EXCEPTIONS(j).ERROR_CODE));
        END LOOP;
      ELSE
        RAISE;
      END IF;
  END mark_dormant;

  FUNCTION balance_on (p_account_id NUMBER, p_date DATE) RETURN NUMBER IS
    l_bal NUMBER;
  BEGIN
    SELECT ledger_balance INTO l_bal FROM account_balance_hist WHERE account_id = p_account_id AND balance_date = p_date;
    RETURN l_bal;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      SELECT a.ledger_balance - NVL(SUM(CASE l.dr_cr WHEN 'C' THEN l.amount ELSE -l.amount END), 0)
        INTO l_bal
        FROM account a
        LEFT JOIN txn_leg l ON l.account_id = a.account_id
        LEFT JOIN txn_header h ON h.txn_header_id = l.txn_header_id AND h.posting_date > p_date
       WHERE a.account_id = p_account_id
       GROUP BY a.ledger_balance;
      RETURN l_bal;
  END balance_on;
END pkg_account;
/

CREATE OR REPLACE PACKAGE pkg_interest AS
  FUNCTION day_count_factor (p_from DATE, p_to DATE, p_basis VARCHAR2 DEFAULT 'ACT365') RETURN NUMBER DETERMINISTIC;
  FUNCTION slab_rate (p_product_id NUMBER, p_balance NUMBER) RETURN NUMBER;
  PROCEDURE accrue_daily (p_date DATE DEFAULT TRUNC(SYSDATE) - 1);
  PROCEDURE capitalize (p_period_end DATE);
  FUNCTION compound_amount (p_principal NUMBER, p_rate NUMBER, p_years NUMBER, p_freq PLS_INTEGER DEFAULT 4) RETURN NUMBER;
END pkg_interest;
/

CREATE OR REPLACE PACKAGE BODY pkg_interest AS
  FUNCTION day_count_factor (p_from DATE, p_to DATE, p_basis VARCHAR2 DEFAULT 'ACT365') RETURN NUMBER DETERMINISTIC IS
    d1 PLS_INTEGER := LEAST(EXTRACT(DAY FROM p_from), 30);
    d2 PLS_INTEGER := EXTRACT(DAY FROM p_to);
  BEGIN
    RETURN CASE p_basis
             WHEN 'ACT360' THEN (p_to - p_from) / 360
             WHEN 'ACT365' THEN (p_to - p_from) / 365
             WHEN '30_360' THEN ((EXTRACT(YEAR FROM p_to) - EXTRACT(YEAR FROM p_from)) * 360
                                 + (EXTRACT(MONTH FROM p_to) - EXTRACT(MONTH FROM p_from)) * 30
                                 + (CASE WHEN d1 = 30 AND d2 = 31 THEN 30 ELSE d2 END - d1)) / 360
             ELSE (p_to - p_from) / 365
           END;
  END day_count_factor;

  FUNCTION slab_rate (p_product_id NUMBER, p_balance NUMBER) RETURN NUMBER IS
    l_rate NUMBER;
  BEGIN
    SELECT TO_NUMBER(param_value) INTO l_rate FROM (
      SELECT param_value, TO_NUMBER(REGEXP_SUBSTR(param_code, '[0-9]+$')) AS slab_floor
        FROM product_param
       WHERE product_id = p_product_id AND param_code LIKE 'RATE_SLAB_%'
         AND effective_from <= TRUNC(SYSDATE) AND (effective_to IS NULL OR effective_to >= TRUNC(SYSDATE))
       ORDER BY slab_floor DESC)
    WHERE slab_floor <= p_balance AND ROWNUM = 1;
    RETURN l_rate;
  EXCEPTION
    WHEN NO_DATA_FOUND OR VALUE_ERROR THEN
      RETURN 0;
  END slab_rate;

  PROCEDURE accrue_daily (p_date DATE DEFAULT TRUNC(SYSDATE) - 1) IS
    TYPE t_acc IS TABLE OF account%ROWTYPE;
    l_accs   t_acc;
    l_rate   NUMBER;
    l_amt    NUMBER;
    l_basis  PLS_INTEGER := CASE WHEN TO_CHAR(LAST_DAY(TO_DATE(EXTRACT(YEAR FROM p_date) || '-02-01', 'YYYY-MM-DD')), 'DD') = '29'
                                 THEN 366 ELSE 365 END;
    CURSOR c_accounts IS
      SELECT * FROM account WHERE account_status IN ('ACTIVE', 'DORMANT') AND ledger_balance > 0 AND interest_rate > 0;
  BEGIN
    OPEN c_accounts;
    LOOP
      FETCH c_accounts BULK COLLECT INTO l_accs LIMIT 1000;
      EXIT WHEN l_accs.COUNT = 0;
      FOR i IN 1 .. l_accs.COUNT LOOP
        l_rate := GREATEST(l_accs(i).interest_rate, slab_rate(l_accs(i).product_id, l_accs(i).ledger_balance));
        l_amt := ROUND(l_accs(i).ledger_balance * l_rate / 100 / l_basis, 6);
        MERGE INTO interest_accrual ia
        USING (SELECT l_accs(i).account_id AS account_id, p_date AS accrual_date FROM dual) s
        ON (ia.account_id = s.account_id AND ia.accrual_date = s.accrual_date)
        WHEN MATCHED THEN UPDATE SET balance_basis = l_accs(i).ledger_balance, rate_applied = l_rate, accrued_amount = l_amt
        WHEN NOT MATCHED THEN
          INSERT (account_id, accrual_date, balance_basis, rate_applied, day_count_basis, accrued_amount)
          VALUES (l_accs(i).account_id, p_date, l_accs(i).ledger_balance, l_rate, l_basis, l_amt);
      END LOOP;
      COMMIT;
    END LOOP;
    CLOSE c_accounts;
    UPDATE interest_accrual ia
       SET cumulative_accrued = (SELECT SUM(x.accrued_amount) FROM interest_accrual x
                                  WHERE x.account_id = ia.account_id AND x.is_capitalized = 'N' AND x.accrual_date <= ia.accrual_date)
     WHERE ia.accrual_date = p_date;
  END accrue_daily;

  PROCEDURE capitalize (p_period_end DATE) IS
    l_legs  pkg_posting.t_legs;
    l_txn   NUMBER;
    l_tax   NUMBER;
    l_gl    gl_account.gl_account_id%TYPE;
  BEGIN
    FOR r IN (SELECT ia.account_id, a.branch_id, a.currency_id, SUM(ia.accrued_amount) AS total,
                     MIN(ia.accrual_date) AS period_from
                FROM interest_accrual ia JOIN account a ON a.account_id = ia.account_id
               WHERE ia.is_capitalized = 'N' AND ia.accrual_date <= p_period_end
               GROUP BY ia.account_id, a.branch_id, a.currency_id
              HAVING ROUND(SUM(ia.accrued_amount), 2) > 0)
    LOOP
      SELECT ga.gl_account_id INTO l_gl
        FROM gl_account ga JOIN gl_chart gc ON gc.gl_chart_id = ga.gl_chart_id
       WHERE gc.gl_code = 'INT_EXP_SAV' AND ga.branch_id = r.branch_id AND ga.currency_id = r.currency_id;
      l_tax := ROUND(r.total * 0.10, 2);
      l_legs.DELETE;
      l_legs(1).gl_account_id := l_gl; l_legs(1).dr_cr := 'D'; l_legs(1).amount := ROUND(r.total, 2); l_legs(1).currency_id := r.currency_id;
      l_legs(2).account_id := r.account_id; l_legs(2).dr_cr := 'C'; l_legs(2).amount := ROUND(r.total, 2); l_legs(2).currency_id := r.currency_id;
      l_txn := pkg_posting.post('INTCAP-' || r.account_id || '-' || TO_CHAR(p_period_end, 'YYYYMMDD'), 'INTCAP',
                                r.branch_id, p_period_end, l_legs, 'Interest capitalisation');
      INSERT INTO interest_capitalization (account_id, period_from, period_to, capitalized_amount, tax_withheld, txn_header_id)
      VALUES (r.account_id, r.period_from, p_period_end, ROUND(r.total, 2), l_tax, l_txn);
      UPDATE interest_accrual SET is_capitalized = 'Y'
       WHERE account_id = r.account_id AND is_capitalized = 'N' AND accrual_date <= p_period_end;
    END LOOP;
  END capitalize;

  FUNCTION compound_amount (p_principal NUMBER, p_rate NUMBER, p_years NUMBER, p_freq PLS_INTEGER DEFAULT 4) RETURN NUMBER IS
  BEGIN
    RETURN ROUND(p_principal * POWER(1 + p_rate / 100 / p_freq, p_freq * p_years), 2);
  END compound_amount;
END pkg_interest;
/

CREATE OR REPLACE PACKAGE pkg_fees AS
  FUNCTION calc_fee (p_fee_code VARCHAR2, p_amount NUMBER, p_account_id NUMBER DEFAULT NULL) RETURN NUMBER;
  PROCEDURE charge (p_account_id NUMBER, p_fee_code VARCHAR2, p_base_amount NUMBER, p_txn_header_id NUMBER DEFAULT NULL);
  PROCEDURE monthly_maintenance (p_month DATE DEFAULT TRUNC(SYSDATE, 'MM'));
END pkg_fees;
/

CREATE OR REPLACE PACKAGE BODY pkg_fees AS
  FUNCTION calc_fee (p_fee_code VARCHAR2, p_amount NUMBER, p_account_id NUMBER DEFAULT NULL) RETURN NUMBER IS
    l_fee  fee_type%ROWTYPE;
    l_val  NUMBER;
    l_seg  segment.service_model%TYPE;
  BEGIN
    SELECT * INTO l_fee FROM fee_type WHERE fee_code = p_fee_code;
    IF p_account_id IS NOT NULL THEN
      SELECT MAX(s.service_model) INTO l_seg
        FROM account a JOIN customer c ON c.customer_id = a.customer_id LEFT JOIN segment s ON s.segment_id = c.segment_id
       WHERE a.account_id = p_account_id;
      IF l_seg = 'PRIVATE' THEN
        RETURN 0;  -- private banking: fees waived
      END IF;
    END IF;
    l_val := TO_NUMBER(pkg_util.get_param('FEE_' || p_fee_code, '0'));
    RETURN CASE l_fee.calc_method
             WHEN 'FLAT' THEN l_val
             WHEN 'PERCENT' THEN ROUND(p_amount * l_val / 100, 2)
             WHEN 'SLAB' THEN CASE WHEN p_amount <= 10000 THEN 2.5 WHEN p_amount <= 100000 THEN 5 ELSE 15 END
             ELSE GREATEST(10, LEAST(ROUND(p_amount * 0.001, 2), 500))
           END;
  END calc_fee;

  PROCEDURE charge (p_account_id NUMBER, p_fee_code VARCHAR2, p_base_amount NUMBER, p_txn_header_id NUMBER DEFAULT NULL) IS
    l_amount NUMBER := calc_fee(p_fee_code, p_base_amount, p_account_id);
    l_fee_id fee_type.fee_type_id%TYPE;
  BEGIN
    IF l_amount <= 0 THEN
      RETURN;
    END IF;
    SELECT fee_type_id INTO l_fee_id FROM fee_type WHERE fee_code = p_fee_code;
    IF p_txn_header_id IS NOT NULL THEN
      INSERT INTO txn_fee (txn_header_id, fee_type_id, fee_amount, waived) VALUES (p_txn_header_id, l_fee_id, l_amount, 'N');
    END IF;
    UPDATE account SET ledger_balance = ledger_balance - l_amount, available_balance = available_balance - l_amount
     WHERE account_id = p_account_id;
  END charge;

  PROCEDURE monthly_maintenance (p_month DATE DEFAULT TRUNC(SYSDATE, 'MM')) IS
  BEGIN
    FOR r IN (SELECT a.account_id, a.ledger_balance, p.min_balance
                FROM account a JOIN product p ON p.product_id = a.product_id
               WHERE a.account_status = 'ACTIVE'
                 AND (SELECT AVG(h.ledger_balance) FROM account_balance_hist h
                       WHERE h.account_id = a.account_id AND h.balance_date >= ADD_MONTHS(p_month, -1)
                         AND h.balance_date < p_month) < p.min_balance)
    LOOP
      charge(r.account_id, 'MAB_SHORTFALL', r.min_balance - r.ledger_balance);
    END LOOP;
  END monthly_maintenance;
END pkg_fees;
/

CREATE OR REPLACE PACKAGE pkg_statement AS
  FUNCTION generate (p_account_id NUMBER, p_from DATE, p_to DATE) RETURN NUMBER;
  FUNCTION render_text (p_statement_id NUMBER) RETURN CLOB;
  PROCEDURE export_file (p_statement_id NUMBER, p_directory VARCHAR2 DEFAULT 'BANK_FEED_DIR');
END pkg_statement;
/

CREATE OR REPLACE PACKAGE BODY pkg_statement AS
  FUNCTION generate (p_account_id NUMBER, p_from DATE, p_to DATE) RETURN NUMBER IS
    l_id      account_statement.account_statement_id%TYPE;
    l_open    NUMBER := pkg_account.balance_on(p_account_id, p_from - 1);
    l_running NUMBER := l_open;
    l_line    PLS_INTEGER := 0;
  BEGIN
    INSERT INTO account_statement (account_id, period_from, period_to, opening_balance, generated_at, delivery_status)
    VALUES (p_account_id, p_from, p_to, l_open, SYSTIMESTAMP, 'PENDING')
    RETURNING account_statement_id INTO l_id;
    FOR r IN (SELECT h.value_date, h.narrative, l.dr_cr, l.amount
                FROM txn_leg l JOIN txn_header h ON h.txn_header_id = l.txn_header_id
               WHERE l.account_id = p_account_id AND h.posting_date BETWEEN p_from AND p_to AND h.txn_status <> 'FAILED'
               ORDER BY h.posting_date, h.txn_header_id, l.leg_no)
    LOOP
      l_line := l_line + 1;
      l_running := l_running + CASE r.dr_cr WHEN 'C' THEN r.amount ELSE -r.amount END;
      INSERT INTO statement_line (account_statement_id, line_no, value_date, narrative, debit_amount, credit_amount, running_balance)
      VALUES (l_id, l_line, r.value_date, r.narrative,
              CASE r.dr_cr WHEN 'D' THEN r.amount END, CASE r.dr_cr WHEN 'C' THEN r.amount END, l_running);
    END LOOP;
    UPDATE account_statement SET closing_balance = l_running, statement_text = render_text(l_id)
     WHERE account_statement_id = l_id;
    RETURN l_id;
  END generate;

  FUNCTION render_text (p_statement_id NUMBER) RETURN CLOB IS
    l_out CLOB;
    l_hdr VARCHAR2(4000);
    PROCEDURE add_line (p_text VARCHAR2) IS
    BEGIN
      DBMS_LOB.WRITEAPPEND(l_out, LENGTH(p_text) + 1, p_text || CHR(10));
    END add_line;
  BEGIN
    DBMS_LOB.CREATETEMPORARY(l_out, TRUE, DBMS_LOB.CALL);
    SELECT 'Statement for ' || a.account_no || ' from ' || TO_CHAR(s.period_from, 'DD-Mon-YYYY')
           || ' to ' || TO_CHAR(s.period_to, 'DD-Mon-YYYY') || ' | opening ' || TO_CHAR(s.opening_balance, 'FM999G999G990D00')
      INTO l_hdr
      FROM account_statement s JOIN account a ON a.account_id = s.account_id
     WHERE s.account_statement_id = p_statement_id;
    add_line(l_hdr);
    add_line(RPAD('-', 100, '-'));
    FOR r IN (SELECT * FROM statement_line WHERE account_statement_id = p_statement_id ORDER BY line_no) LOOP
      add_line(RPAD(TO_CHAR(r.value_date, 'DD-MM-YY'), 10) || RPAD(NVL(SUBSTR(r.narrative, 1, 50), ' '), 52)
               || LPAD(NVL(TO_CHAR(r.debit_amount, 'FM999G999G990D00'), ' '), 14)
               || LPAD(NVL(TO_CHAR(r.credit_amount, 'FM999G999G990D00'), ' '), 14)
               || LPAD(TO_CHAR(r.running_balance, 'FM999G999G990D00'), 16));
    END LOOP;
    RETURN l_out;
  END render_text;

  PROCEDURE export_file (p_statement_id NUMBER, p_directory VARCHAR2 DEFAULT 'BANK_FEED_DIR') IS
    l_file   UTL_FILE.FILE_TYPE;
    l_text   CLOB;
    l_offset PLS_INTEGER := 1;
    l_chunk  VARCHAR2(32767);
    l_amount PLS_INTEGER := 8000;
  BEGIN
    SELECT statement_text INTO l_text FROM account_statement WHERE account_statement_id = p_statement_id;
    l_file := UTL_FILE.FOPEN(p_directory, 'stmt_' || p_statement_id || '.txt', 'w', 32767);
    WHILE l_offset <= DBMS_LOB.GETLENGTH(l_text) LOOP
      DBMS_LOB.READ(l_text, l_amount, l_offset, l_chunk);
      UTL_FILE.PUT(l_file, l_chunk);
      l_offset := l_offset + l_amount;
    END LOOP;
    UTL_FILE.FCLOSE(l_file);
    UPDATE account_statement SET delivery_status = 'SENT' WHERE account_statement_id = p_statement_id;
  EXCEPTION
    WHEN UTL_FILE.INVALID_PATH OR UTL_FILE.WRITE_ERROR THEN
      IF UTL_FILE.IS_OPEN(l_file) THEN
        UTL_FILE.FCLOSE(l_file);
      END IF;
      UPDATE account_statement SET delivery_status = 'FAILED' WHERE account_statement_id = p_statement_id;
  END export_file;
END pkg_statement;
/

CREATE OR REPLACE PACKAGE pkg_deposit AS
  FUNCTION open_term_deposit (p_customer_no VARCHAR2, p_product_code VARCHAR2, p_branch_code VARCHAR2,
                              p_principal NUMBER, p_months PLS_INTEGER, p_funding_account VARCHAR2) RETURN VARCHAR2;
  PROCEDURE process_maturities (p_date DATE DEFAULT TRUNC(SYSDATE));
  FUNCTION premature_payout (p_account_id NUMBER, p_date DATE DEFAULT TRUNC(SYSDATE)) RETURN NUMBER;
END pkg_deposit;
/

CREATE OR REPLACE PACKAGE BODY pkg_deposit AS
  FUNCTION card_rate (p_months PLS_INTEGER, p_senior BOOLEAN) RETURN NUMBER IS
    l_rate rate_card.rate%TYPE;
    l_bonus rate_card.senior_bonus%TYPE;
  BEGIN
    SELECT rate, senior_bonus INTO l_rate, l_bonus FROM rate_card
     WHERE rate_card_code = 'TD_STD' AND p_months BETWEEN tenor_from AND tenor_to;
    RETURN l_rate + CASE WHEN p_senior THEN l_bonus ELSE 0 END;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RETURN 6.5;
  END card_rate;

  FUNCTION open_term_deposit (p_customer_no VARCHAR2, p_product_code VARCHAR2, p_branch_code VARCHAR2,
                              p_principal NUMBER, p_months PLS_INTEGER, p_funding_account VARCHAR2) RETURN VARCHAR2 IS
    l_no     account.account_no%TYPE;
    l_acc_id account.account_id%TYPE;
    l_age    NUMBER;
    l_rate   NUMBER;
    l_txn    NUMBER;
  BEGIN
    SELECT TRUNC(MONTHS_BETWEEN(SYSDATE, ci.birth_date) / 12) INTO l_age
      FROM customer c LEFT JOIN customer_individual ci ON ci.customer_id = c.customer_id
     WHERE c.customer_no = p_customer_no;
    l_rate := card_rate(p_months, NVL(l_age, 0) >= 60);
    l_no := pkg_account.open_account(p_customer_no, p_product_code, p_branch_code);
    SELECT account_id INTO l_acc_id FROM account WHERE account_no = l_no;
    l_txn := pkg_posting.transfer(p_funding_account, l_no, p_principal, 'Term deposit funding');
    INSERT INTO term_deposit (account_id, principal, interest_rate, start_on, maturity_on, tenure, payout_frequency,
                              maturity_instruction, maturity_amount)
    VALUES (l_acc_id, p_principal, l_rate, TRUNC(SYSDATE), ADD_MONTHS(TRUNC(SYSDATE), p_months),
            NUMTOYMINTERVAL(p_months, 'MONTH'), 'MATURITY', 'CLOSE',
            pkg_interest.compound_amount(p_principal, l_rate, p_months / 12));
    RETURN l_no;
  END open_term_deposit;

  PROCEDURE process_maturities (p_date DATE DEFAULT TRUNC(SYSDATE)) IS
    l_new_rate NUMBER;
  BEGIN
    FOR td IN (SELECT t.*, a.account_no FROM term_deposit t JOIN account a ON a.account_id = t.account_id
                WHERE t.maturity_on <= p_date AND a.account_status = 'ACTIVE' FOR UPDATE OF t.maturity_on)
    LOOP
      CASE td.maturity_instruction
        WHEN 'RENEW_ALL' THEN
          l_new_rate := card_rate(EXTRACT(YEAR FROM td.tenure) * 12 + EXTRACT(MONTH FROM td.tenure), FALSE);
          INSERT INTO term_deposit_rollover (term_deposit_id, rolled_on, old_rate, new_rate, rolled_principal)
          VALUES (td.term_deposit_id, p_date, td.interest_rate, l_new_rate, td.maturity_amount);
          UPDATE term_deposit
             SET principal = td.maturity_amount, start_on = p_date, maturity_on = p_date + (td.maturity_on - td.start_on),
                 maturity_amount = pkg_interest.compound_amount(td.maturity_amount, td.interest_rate, (td.maturity_on - td.start_on) / 365)
           WHERE term_deposit_id = td.term_deposit_id;
        WHEN 'RENEW_PRINCIPAL' THEN
          UPDATE term_deposit SET start_on = p_date, maturity_on = p_date + (td.maturity_on - td.start_on)
           WHERE term_deposit_id = td.term_deposit_id;
        ELSE
          pkg_account.change_status(td.account_id, 'CLOSED', 'MATURED');
      END CASE;
    END LOOP;
  END process_maturities;

  FUNCTION premature_payout (p_account_id NUMBER, p_date DATE DEFAULT TRUNC(SYSDATE)) RETURN NUMBER IS
    l_td term_deposit%ROWTYPE;
    l_penalty CONSTANT NUMBER := 1;
  BEGIN
    SELECT * INTO l_td FROM term_deposit WHERE account_id = p_account_id;
    RETURN pkg_interest.compound_amount(l_td.principal, GREATEST(l_td.interest_rate - l_penalty, 0), (p_date - l_td.start_on) / 365);
  END premature_payout;
END pkg_deposit;
/
