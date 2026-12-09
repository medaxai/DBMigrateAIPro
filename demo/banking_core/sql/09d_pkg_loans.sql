-- Lending: origination, schedule, repayment waterfall, rate reset, NPA, ECL provisioning, collateral, collections.

CREATE OR REPLACE PACKAGE pkg_loan AS
  FUNCTION emi (p_principal NUMBER, p_annual_rate NUMBER, p_months PLS_INTEGER) RETURN NUMBER DETERMINISTIC;
  FUNCTION schedule (p_principal NUMBER, p_annual_rate NUMBER, p_months PLS_INTEGER, p_first_due DATE)
    RETURN schedule_tab_t PIPELINED;
  FUNCTION apply (p_customer_no VARCHAR2, p_product_code VARCHAR2, p_amount NUMBER, p_months PLS_INTEGER,
                  p_application_data CLOB) RETURN VARCHAR2;
  PROCEDURE underwrite (p_application_no VARCHAR2);
  PROCEDURE sanction (p_application_no VARCHAR2, p_amount NUMBER, p_rate NUMBER);
  FUNCTION disburse (p_application_no VARCHAR2, p_branch_code VARCHAR2, p_payee_account VARCHAR2) RETURN NUMBER;
  PROCEDURE receive_payment (p_loan_account_id NUMBER, p_amount NUMBER, p_mode VARCHAR2 DEFAULT 'TRANSFER');
  PROCEDURE reset_rate (p_benchmark_code VARCHAR2, p_effective DATE);
  PROCEDURE prepay (p_loan_account_id NUMBER, p_amount NUMBER, p_option VARCHAR2 DEFAULT 'REDUCE_TENURE');
END pkg_loan;
/

CREATE OR REPLACE PACKAGE BODY pkg_loan AS
  FUNCTION emi (p_principal NUMBER, p_annual_rate NUMBER, p_months PLS_INTEGER) RETURN NUMBER DETERMINISTIC IS
    r NUMBER := p_annual_rate / 1200;
  BEGIN
    IF r = 0 THEN
      RETURN ROUND(p_principal / p_months, 2);
    END IF;
    RETURN ROUND(p_principal * r * POWER(1 + r, p_months) / (POWER(1 + r, p_months) - 1), 2);
  END emi;

  FUNCTION schedule (p_principal NUMBER, p_annual_rate NUMBER, p_months PLS_INTEGER, p_first_due DATE)
    RETURN schedule_tab_t PIPELINED IS
    l_emi  NUMBER := emi(p_principal, p_annual_rate, p_months);
    l_bal  NUMBER := p_principal;
    l_int  NUMBER;
    l_prin NUMBER;
  BEGIN
    FOR n IN 1 .. p_months LOOP
      l_int := ROUND(l_bal * p_annual_rate / 1200, 2);
      l_prin := CASE WHEN n = p_months THEN l_bal ELSE l_emi - l_int END;
      PIPE ROW (schedule_row_t(n, ADD_MONTHS(p_first_due, n - 1), l_bal, l_prin, l_int, l_prin + l_int, l_bal - l_prin));
      l_bal := l_bal - l_prin;
    END LOOP;
    RETURN;
  END schedule;

  FUNCTION apply (p_customer_no VARCHAR2, p_product_code VARCHAR2, p_amount NUMBER, p_months PLS_INTEGER,
                  p_application_data CLOB) RETURN VARCHAR2 IS
    l_lp   loan_product%ROWTYPE;
    l_cust customer.customer_id%TYPE;
    l_no   loan_application.application_no%TYPE := 'LA' || TO_CHAR(SYSTIMESTAMP, 'YYMMDDHH24MISSFF3');
  BEGIN
    SELECT lp.* INTO l_lp FROM loan_product lp JOIN product p ON p.product_id = lp.product_id WHERE p.product_code = p_product_code;
    SELECT customer_id INTO l_cust FROM customer WHERE customer_no = p_customer_no AND kyc_status = 'VERIFIED';
    IF p_amount NOT BETWEEN l_lp.min_amount AND l_lp.max_amount THEN
      RAISE_APPLICATION_ERROR(-20150, 'Amount outside product range ' || l_lp.min_amount || '-' || l_lp.max_amount);
    END IF;
    IF NUMTOYMINTERVAL(p_months, 'MONTH') NOT BETWEEN l_lp.min_tenure AND l_lp.max_tenure THEN
      RAISE_APPLICATION_ERROR(-20151, 'Tenure outside product range');
    END IF;
    INSERT INTO loan_application (application_no, customer_id, loan_product_id, requested_amount, requested_tenure,
                                  app_status, submitted_at, application_data)
    VALUES (l_no, l_cust, l_lp.loan_product_id, p_amount, NUMTOYMINTERVAL(p_months, 'MONTH'), 'SUBMITTED',
            SYSTIMESTAMP, p_application_data);
    INSERT INTO loan_applicant (loan_application_id, customer_id, applicant_role)
    SELECT loan_application_id, l_cust, 'PRIMARY' FROM loan_application WHERE application_no = l_no;
    RETURN l_no;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RAISE pkg_errors.e_kyc_not_verified;
  END apply;

  PROCEDURE underwrite (p_application_no VARCHAR2) IS
    l_app    loan_application%ROWTYPE;
    l_lp     loan_product%ROWTYPE;
    l_income NUMBER;
    l_emi_ex NUMBER;
    l_score  credit_score.score%TYPE;
    l_months PLS_INTEGER;
    l_new    NUMBER;
    l_foir   NUMBER;
    l_coll   NUMBER;
    l_ltv    NUMBER;
    l_dec    loan_underwriting.decision%TYPE;
    l_grade  VARCHAR2(5);
  BEGIN
    SELECT * INTO l_app FROM loan_application WHERE application_no = p_application_no FOR UPDATE;
    SELECT * INTO l_lp FROM loan_product WHERE loan_product_id = l_app.loan_product_id;
    l_months := EXTRACT(YEAR FROM l_app.requested_tenure) * 12 + EXTRACT(MONTH FROM l_app.requested_tenure);
    SELECT NVL(MAX(net_income) KEEP (DENSE_RANK LAST ORDER BY income_year), 0) / 12 INTO l_income
      FROM customer_income WHERE customer_id = l_app.customer_id AND verified = 'Y';
    l_emi_ex := NVL(JSON_VALUE(l_app.application_data, '$.obligations.emi' RETURNING NUMBER NULL ON ERROR), 0);
    SELECT MAX(score) KEEP (DENSE_RANK LAST ORDER BY pulled_at) INTO l_score
      FROM credit_score WHERE customer_id = l_app.customer_id AND (valid_until IS NULL OR valid_until >= SYSDATE);
    l_new := emi(l_app.requested_amount, 10.5, l_months);
    l_foir := CASE WHEN l_income > 0 THEN ROUND(100 * (l_emi_ex + l_new) / l_income, 2) ELSE 100 END;
    l_coll := NVL(JSON_VALUE(l_app.application_data, '$.property.value' RETURNING NUMBER NULL ON ERROR), 0);
    l_ltv := CASE WHEN l_coll > 0 THEN ROUND(100 * l_app.requested_amount / l_coll, 2) END;
    l_grade := CASE WHEN l_score >= 780 THEN 'A1' WHEN l_score >= 740 THEN 'A2' WHEN l_score >= 700 THEN 'B1'
                    WHEN l_score >= 650 THEN 'B2' WHEN l_score IS NULL THEN 'NTC' ELSE 'C' END;
    l_dec := CASE
               WHEN l_score < 600 OR l_foir > 70 THEN 'DECLINE'
               WHEN l_ltv > l_lp.max_ltv_pct THEN 'COUNTER'
               WHEN l_grade IN ('A1', 'A2') AND l_foir <= 50 THEN 'APPROVE'
               ELSE 'REFER'
             END;
    MERGE INTO loan_underwriting u
    USING (SELECT l_app.loan_application_id AS id FROM dual) s ON (u.loan_application_id = s.id)
    WHEN MATCHED THEN UPDATE SET foir_pct = LEAST(l_foir, 100), ltv_pct = l_ltv, risk_grade = l_grade, decision = l_dec,
                                 decided_at = SYSTIMESTAMP, decided_by = 'AUTO'
    WHEN NOT MATCHED THEN INSERT (loan_application_id, foir_pct, ltv_pct, risk_grade, decision, decided_by, decided_at, scorecard)
      VALUES (l_app.loan_application_id, LEAST(l_foir, 100), l_ltv, l_grade, l_dec, 'AUTO', SYSTIMESTAMP,
              JSON_OBJECT('score' VALUE l_score, 'income' VALUE l_income, 'existingEmi' VALUE l_emi_ex, 'newEmi' VALUE l_new));
    UPDATE loan_application SET app_status = CASE l_dec WHEN 'APPROVE' THEN 'APPROVED' WHEN 'DECLINE' THEN 'REJECTED' ELSE 'UNDERWRITING' END
     WHERE loan_application_id = l_app.loan_application_id;
  END underwrite;

  PROCEDURE sanction (p_application_no VARCHAR2, p_amount NUMBER, p_rate NUMBER) IS
    l_app loan_application%ROWTYPE;
  BEGIN
    SELECT * INTO l_app FROM loan_application WHERE application_no = p_application_no AND app_status IN ('APPROVED', 'UNDERWRITING');
    INSERT INTO loan_sanction (loan_application_id, sanctioned_amount, sanctioned_rate, sanctioned_tenure, valid_until)
    VALUES (l_app.loan_application_id, p_amount, p_rate, l_app.requested_tenure, ADD_MONTHS(TRUNC(SYSDATE), 3));
    UPDATE loan_application SET app_status = 'APPROVED' WHERE loan_application_id = l_app.loan_application_id;
  END sanction;

  FUNCTION disburse (p_application_no VARCHAR2, p_branch_code VARCHAR2, p_payee_account VARCHAR2) RETURN NUMBER IS
    l_app      loan_application%ROWTYPE;
    l_sanction loan_sanction%ROWTYPE;
    l_cust_no  customer.customer_no%TYPE;
    l_prod     product.product_code%TYPE;
    l_acc_no   account.account_no%TYPE;
    l_acc_id   account.account_id%TYPE;
    l_loan_id  loan_account.loan_account_id%TYPE;
    l_months   PLS_INTEGER;
    l_txn      NUMBER;
  BEGIN
    SELECT * INTO l_app FROM loan_application WHERE application_no = p_application_no FOR UPDATE;
    SELECT * INTO l_sanction FROM loan_sanction WHERE loan_application_id = l_app.loan_application_id;
    IF l_sanction.valid_until < TRUNC(SYSDATE) THEN
      RAISE_APPLICATION_ERROR(-20152, 'Sanction has expired');
    END IF;
    SELECT c.customer_no, p.product_code INTO l_cust_no, l_prod
      FROM customer c, loan_product lp, product p
     WHERE c.customer_id = l_app.customer_id AND lp.loan_product_id = l_app.loan_product_id AND p.product_id = lp.product_id;
    l_acc_no := pkg_account.open_account(l_cust_no, l_prod, p_branch_code);
    SELECT account_id INTO l_acc_id FROM account WHERE account_no = l_acc_no;
    UPDATE account SET overdraft_allowed = 'Y' WHERE account_id = l_acc_id;
    INSERT INTO overdraft_facility (account_id, sanctioned_limit, drawing_power, interest_rate, secured)
    VALUES (l_acc_id, l_sanction.sanctioned_amount, l_sanction.sanctioned_amount, l_sanction.sanctioned_rate, 'Y');
    l_months := EXTRACT(YEAR FROM l_sanction.sanctioned_tenure) * 12 + EXTRACT(MONTH FROM l_sanction.sanctioned_tenure);
    INSERT INTO loan_account (account_id, loan_application_id, principal_outstanding, interest_outstanding, penal_outstanding,
                              emi_amount, next_due_date, days_past_due, asset_class, disbursed_amount, maturity_date)
    VALUES (l_acc_id, l_app.loan_application_id, l_sanction.sanctioned_amount, 0, 0,
            emi(l_sanction.sanctioned_amount, l_sanction.sanctioned_rate, l_months), ADD_MONTHS(TRUNC(SYSDATE), 1), 0,
            'STANDARD', l_sanction.sanctioned_amount, ADD_MONTHS(TRUNC(SYSDATE), l_months))
    RETURNING loan_account_id INTO l_loan_id;
    INSERT INTO loan_schedule (loan_account_id, installment_no, due_date, principal_due, interest_due, emi_due, installment_status)
    SELECT l_loan_id, s.installment_no, s.due_date, s.principal, s.interest, s.emi, 'DUE'
      FROM TABLE(schedule(l_sanction.sanctioned_amount, l_sanction.sanctioned_rate, l_months, ADD_MONTHS(TRUNC(SYSDATE), 1))) s;
    l_txn := pkg_posting.transfer(l_acc_no, p_payee_account, l_sanction.sanctioned_amount, 'Loan disbursement ' || p_application_no);
    INSERT INTO loan_disbursement (loan_account_id, tranche_no, amount, disbursed_on, payee_account_no, txn_header_id)
    VALUES (l_loan_id, 1, l_sanction.sanctioned_amount, TRUNC(SYSDATE), p_payee_account, l_txn);
    UPDATE loan_application SET app_status = 'DISBURSED' WHERE loan_application_id = l_app.loan_application_id;
    RETURN l_loan_id;
  END disburse;

  PROCEDURE receive_payment (p_loan_account_id NUMBER, p_amount NUMBER, p_mode VARCHAR2 DEFAULT 'TRANSFER') IS
    l_left   NUMBER := p_amount;
    l_rep_id loan_repayment.loan_repayment_id%TYPE;
    l_take   NUMBER;
    l_la     loan_account%ROWTYPE;
  BEGIN
    SELECT * INTO l_la FROM loan_account WHERE loan_account_id = p_loan_account_id FOR UPDATE;
    INSERT INTO loan_repayment (loan_account_id, received_on, amount, repayment_mode)
    VALUES (p_loan_account_id, TRUNC(SYSDATE), p_amount, p_mode)
    RETURNING loan_repayment_id INTO l_rep_id;
    -- waterfall: penal -> interest -> principal, oldest installment first
    IF l_la.penal_outstanding > 0 THEN
      l_take := LEAST(l_left, l_la.penal_outstanding);
      UPDATE loan_account SET penal_outstanding = penal_outstanding - l_take WHERE loan_account_id = p_loan_account_id;
      l_left := l_left - l_take;
    END IF;
    <<installments>>
    FOR s IN (SELECT * FROM loan_schedule
               WHERE loan_account_id = p_loan_account_id AND installment_status IN ('DUE', 'PARTIAL', 'OVERDUE')
               ORDER BY installment_no FOR UPDATE)
    LOOP
      EXIT installments WHEN l_left <= 0;
      l_take := LEAST(l_left, s.interest_due - s.interest_paid);
      IF l_take > 0 THEN
        UPDATE loan_schedule SET interest_paid = interest_paid + l_take WHERE loan_schedule_id = s.loan_schedule_id;
        INSERT INTO loan_repayment_alloc (loan_repayment_id, loan_schedule_id, component, allocated_amount)
        VALUES (l_rep_id, s.loan_schedule_id, 'INTEREST', l_take);
        l_left := l_left - l_take;
      END IF;
      l_take := LEAST(l_left, s.principal_due - s.principal_paid);
      IF l_take > 0 THEN
        UPDATE loan_schedule SET principal_paid = principal_paid + l_take WHERE loan_schedule_id = s.loan_schedule_id;
        INSERT INTO loan_repayment_alloc (loan_repayment_id, loan_schedule_id, component, allocated_amount)
        VALUES (l_rep_id, s.loan_schedule_id, 'PRINCIPAL', l_take);
        UPDATE loan_account SET principal_outstanding = principal_outstanding - l_take WHERE loan_account_id = p_loan_account_id;
        l_left := l_left - l_take;
      END IF;
      UPDATE loan_schedule
         SET installment_status = CASE WHEN principal_paid + interest_paid >= emi_due THEN 'PAID' ELSE 'PARTIAL' END,
             paid_on = CASE WHEN principal_paid + interest_paid >= emi_due THEN TRUNC(SYSDATE) END
       WHERE loan_schedule_id = s.loan_schedule_id;
    END LOOP installments;
    UPDATE loan_account la
       SET next_due_date = (SELECT MIN(due_date) FROM loan_schedule ls
                             WHERE ls.loan_account_id = la.loan_account_id AND ls.installment_status <> 'PAID'),
           days_past_due = GREATEST(0, TRUNC(SYSDATE) - NVL((SELECT MIN(due_date) FROM loan_schedule ls
                                                             WHERE ls.loan_account_id = la.loan_account_id
                                                               AND ls.installment_status <> 'PAID'), TRUNC(SYSDATE)))
     WHERE la.loan_account_id = p_loan_account_id;
    IF l_left > 0 THEN
      prepay(p_loan_account_id, l_left);
    END IF;
  END receive_payment;

  PROCEDURE reset_rate (p_benchmark_code VARCHAR2, p_effective DATE) IS
    l_bench_rate NUMBER;
    l_bench_id   benchmark_rate.benchmark_rate_id%TYPE;
    l_months     PLS_INTEGER;
  BEGIN
    SELECT b.benchmark_rate_id, h.rate_value INTO l_bench_id, l_bench_rate
      FROM benchmark_rate b JOIN benchmark_rate_hist h ON h.benchmark_rate_id = b.benchmark_rate_id
     WHERE b.benchmark_code = p_benchmark_code
       AND h.rate_date = (SELECT MAX(rate_date) FROM benchmark_rate_hist x WHERE x.benchmark_rate_id = b.benchmark_rate_id AND x.rate_date <= p_effective);
    FOR la IN (SELECT l.*, o.interest_rate AS current_rate
                 FROM loan_account l JOIN overdraft_facility o ON o.account_id = l.account_id
                WHERE l.benchmark_rate_id = l_bench_id AND l.principal_outstanding > 0)
    LOOP
      SELECT COUNT(*) INTO l_months FROM loan_schedule
       WHERE loan_account_id = la.loan_account_id AND installment_status <> 'PAID';
      CONTINUE WHEN l_months = 0;
      INSERT INTO loan_rate_reset (loan_account_id, reset_on, old_rate, new_rate, new_emi, reset_reason)
      VALUES (la.loan_account_id, p_effective, la.current_rate, l_bench_rate + la.spread_bps / 100,
              emi(la.principal_outstanding, l_bench_rate + la.spread_bps / 100, l_months), p_benchmark_code || ' reset');
      UPDATE overdraft_facility SET interest_rate = l_bench_rate + la.spread_bps / 100 WHERE account_id = la.account_id;
      UPDATE loan_account SET emi_amount = emi(la.principal_outstanding, l_bench_rate + la.spread_bps / 100, l_months)
       WHERE loan_account_id = la.loan_account_id;
    END LOOP;
  END reset_rate;

  PROCEDURE prepay (p_loan_account_id NUMBER, p_amount NUMBER, p_option VARCHAR2 DEFAULT 'REDUCE_TENURE') IS
    l_la      loan_account%ROWTYPE;
    l_rate    NUMBER;
    l_left    PLS_INTEGER;
    l_full    BOOLEAN;
    l_new_bal NUMBER;
    l_kind    loan_prepayment.prepayment_type%TYPE;
  BEGIN
    SELECT * INTO l_la FROM loan_account WHERE loan_account_id = p_loan_account_id FOR UPDATE;
    l_full := p_amount >= l_la.principal_outstanding;
    l_new_bal := GREATEST(l_la.principal_outstanding - p_amount, 0);
    l_kind := CASE WHEN l_full THEN 'FULL' ELSE 'PART' END;
    INSERT INTO loan_prepayment (loan_account_id, prepaid_on, amount, penalty, prepayment_type, option_chosen)
    VALUES (p_loan_account_id, TRUNC(SYSDATE), p_amount, 0, l_kind, p_option);
    UPDATE loan_account SET principal_outstanding = l_new_bal WHERE loan_account_id = p_loan_account_id;
    DELETE FROM loan_schedule WHERE loan_account_id = p_loan_account_id AND installment_status = 'DUE' AND due_date > TRUNC(SYSDATE);
    IF NOT l_full THEN
      SELECT interest_rate INTO l_rate FROM overdraft_facility WHERE account_id = l_la.account_id;
      l_left := CASE p_option
                  WHEN 'REDUCE_EMI' THEN MONTHS_BETWEEN(l_la.maturity_date, TRUNC(SYSDATE))
                  ELSE CEIL(LN(l_la.emi_amount / (l_la.emi_amount - l_new_bal * l_rate / 1200)) / LN(1 + l_rate / 1200))
                END;
      INSERT INTO loan_schedule (loan_account_id, installment_no, due_date, principal_due, interest_due, emi_due, installment_status)
      SELECT p_loan_account_id, 1000 + s.installment_no, s.due_date, s.principal, s.interest, s.emi, 'DUE'
        FROM TABLE(schedule(l_new_bal, l_rate, l_left, l_la.next_due_date)) s;
    ELSE
      pkg_account.change_status(l_la.account_id, 'CLOSED', 'FORECLOSED');
    END IF;
  END prepay;
END pkg_loan;
/

CREATE OR REPLACE PACKAGE pkg_provisioning AS
  PROCEDURE classify_assets (p_as_of DATE DEFAULT TRUNC(SYSDATE));
  PROCEDURE compute_ecl (p_as_of DATE DEFAULT LAST_DAY(ADD_MONTHS(TRUNC(SYSDATE), -1)));
  PROCEDURE write_off (p_loan_account_id NUMBER, p_approver VARCHAR2);
  FUNCTION stage_of (p_dpd NUMBER, p_class VARCHAR2) RETURN PLS_INTEGER DETERMINISTIC;
END pkg_provisioning;
/

CREATE OR REPLACE PACKAGE BODY pkg_provisioning AS
  FUNCTION stage_of (p_dpd NUMBER, p_class VARCHAR2) RETURN PLS_INTEGER DETERMINISTIC IS
  BEGIN
    RETURN CASE WHEN p_class IN ('SUBSTANDARD', 'DOUBTFUL', 'LOSS') OR p_dpd > 90 THEN 3
                WHEN p_dpd > 30 THEN 2 ELSE 1 END;
  END stage_of;

  PROCEDURE classify_assets (p_as_of DATE DEFAULT TRUNC(SYSDATE)) IS
    TYPE t_rows IS TABLE OF loan_account%ROWTYPE;
    l_rows t_rows;
    l_new  loan_account.asset_class%TYPE;
    l_dpd  PLS_INTEGER;
  BEGIN
    SELECT * BULK COLLECT INTO l_rows FROM loan_account WHERE principal_outstanding > 0;
    FOR i IN 1 .. l_rows.COUNT LOOP
      l_dpd := GREATEST(0, p_as_of - NVL(l_rows(i).next_due_date, p_as_of));
      l_new := CASE
                 WHEN l_dpd = 0 THEN 'STANDARD'
                 WHEN l_dpd <= 30 THEN 'SMA0'
                 WHEN l_dpd <= 60 THEN 'SMA1'
                 WHEN l_dpd <= 90 THEN 'SMA2'
                 WHEN l_dpd <= 455 THEN 'SUBSTANDARD'
                 WHEN l_dpd <= 1185 THEN 'DOUBTFUL'
                 ELSE 'LOSS'
               END;
      -- an NPA is upgraded only once all arrears are cleared
      IF l_rows(i).asset_class IN ('SUBSTANDARD', 'DOUBTFUL', 'LOSS') AND l_new NOT IN ('SUBSTANDARD', 'DOUBTFUL', 'LOSS') AND l_dpd > 0 THEN
        l_new := l_rows(i).asset_class;
      END IF;
      IF l_new <> l_rows(i).asset_class THEN
        INSERT INTO loan_npa_classification (loan_account_id, classified_on, old_class, new_class, dpd_at_classification)
        VALUES (l_rows(i).loan_account_id, p_as_of, l_rows(i).asset_class, l_new, l_dpd);
        UPDATE loan_account SET asset_class = l_new, days_past_due = l_dpd WHERE loan_account_id = l_rows(i).loan_account_id;
        IF l_new IN ('SMA2', 'SUBSTANDARD') THEN
          pkg_collections.open_case(l_rows(i).loan_account_id);
        END IF;
      ELSE
        UPDATE loan_account SET days_past_due = l_dpd WHERE loan_account_id = l_rows(i).loan_account_id;
      END IF;
    END LOOP;
  END classify_assets;

  PROCEDURE compute_ecl (p_as_of DATE DEFAULT LAST_DAY(ADD_MONTHS(TRUNC(SYSDATE), -1))) IS
  BEGIN
    DELETE FROM loan_provision WHERE provision_date = p_as_of;
    INSERT INTO loan_provision (loan_account_id, provision_date, provision_pct, provision_amount, ecl_stage, pd_value, lgd_value, ead_value)
    SELECT loan_account_id, p_as_of, ROUND(100 * pd * lgd, 4), ROUND(pd * lgd * ead, 2), stage, pd, lgd, ead
      FROM (SELECT la.loan_account_id,
                   pkg_provisioning.stage_of(la.days_past_due, la.asset_class) AS stage,
                   la.principal_outstanding + la.interest_outstanding AS ead,
                   CAST(CASE pkg_provisioning.stage_of(la.days_past_due, la.asset_class)
                          WHEN 1 THEN 0.01 WHEN 2 THEN 0.15 ELSE 1 END AS BINARY_DOUBLE) AS pd,
                   CAST(GREATEST(0.10, 1 - NVL((SELECT SUM(cl.allocated_value) FROM collateral_link cl
                                               WHERE cl.loan_account_id = la.loan_account_id), 0)
                                          / NULLIF(la.principal_outstanding, 0)) AS BINARY_DOUBLE) AS lgd
              FROM loan_account la
             WHERE la.principal_outstanding > 0);
  END compute_ecl;

  PROCEDURE write_off (p_loan_account_id NUMBER, p_approver VARCHAR2) IS
    l_la loan_account%ROWTYPE;
  BEGIN
    SELECT * INTO l_la FROM loan_account WHERE loan_account_id = p_loan_account_id FOR UPDATE;
    IF l_la.asset_class NOT IN ('DOUBTFUL', 'LOSS') THEN
      RAISE_APPLICATION_ERROR(-20160, 'Only doubtful or loss assets can be written off');
    END IF;
    INSERT INTO loan_write_off (loan_account_id, written_off_on, principal_written_off, interest_written_off, approved_by)
    VALUES (p_loan_account_id, TRUNC(SYSDATE), l_la.principal_outstanding, l_la.interest_outstanding, p_approver);
    UPDATE loan_account SET principal_outstanding = 0, interest_outstanding = 0, asset_class = 'LOSS'
     WHERE loan_account_id = p_loan_account_id;
  END write_off;
END pkg_provisioning;
/

CREATE OR REPLACE PACKAGE pkg_collateral AS
  FUNCTION register_collateral (p_type_code VARCHAR2, p_owner_party_id NUMBER, p_value NUMBER, p_ccy CHAR) RETURN NUMBER;
  PROCEDURE revalue (p_collateral_id NUMBER, p_amount NUMBER, p_valuer VARCHAR2);
  PROCEDURE link_to_loan (p_collateral_id NUMBER, p_loan_account_id NUMBER, p_rank VARCHAR2 DEFAULT 'FIRST');
  FUNCTION coverage_ratio (p_loan_account_id NUMBER) RETURN NUMBER;
  PROCEDURE flag_due_revaluations;
END pkg_collateral;
/

CREATE OR REPLACE PACKAGE BODY pkg_collateral AS
  FUNCTION register_collateral (p_type_code VARCHAR2, p_owner_party_id NUMBER, p_value NUMBER, p_ccy CHAR) RETURN NUMBER IS
    l_id   collateral.collateral_id%TYPE;
    l_type collateral_type.collateral_type_id%TYPE;
    l_ccy  currency.currency_id%TYPE;
  BEGIN
    SELECT ct.collateral_type_id, cu.currency_id INTO l_type, l_ccy
      FROM collateral_type ct, currency cu
     WHERE ct.collateral_type_code = p_type_code AND cu.iso_code = p_ccy;
    INSERT INTO collateral (collateral_ref, collateral_type_id, owner_party_id, market_value, currency_id, last_valued_on, collateral_status)
    VALUES ('COL' || TO_CHAR(SYSTIMESTAMP, 'YYMMDDHH24MISSFF3'), l_type, p_owner_party_id, p_value, l_ccy, TRUNC(SYSDATE), 'ACTIVE')
    RETURNING collateral_id INTO l_id;
    RETURN l_id;
  END register_collateral;

  PROCEDURE revalue (p_collateral_id NUMBER, p_amount NUMBER, p_valuer VARCHAR2) IS
    l_old collateral.market_value%TYPE;
  BEGIN
    UPDATE collateral SET market_value = p_amount, last_valued_on = TRUNC(SYSDATE)
     WHERE collateral_id = p_collateral_id
    RETURNING market_value INTO l_old;
    INSERT INTO collateral_valuation (collateral_id, valued_on, valuer_name, valuation_amount)
    VALUES (p_collateral_id, TRUNC(SYSDATE), p_valuer, p_amount);
    UPDATE collateral_link cl
       SET allocated_value = ROUND(cl.allocated_value * p_amount / NULLIF(l_old, 0), 2)
     WHERE cl.collateral_id = p_collateral_id;
  END revalue;

  PROCEDURE link_to_loan (p_collateral_id NUMBER, p_loan_account_id NUMBER, p_rank VARCHAR2 DEFAULT 'FIRST') IS
    l_value     NUMBER;
    l_haircut   NUMBER;
    l_allocated NUMBER;
  BEGIN
    SELECT c.market_value, NVL(ct.haircut_pct, 0) INTO l_value, l_haircut
      FROM collateral c JOIN collateral_type ct ON ct.collateral_type_id = c.collateral_type_id
     WHERE c.collateral_id = p_collateral_id;
    SELECT NVL(SUM(allocated_value), 0) INTO l_allocated FROM collateral_link WHERE collateral_id = p_collateral_id;
    INSERT INTO collateral_link (collateral_id, loan_account_id, allocated_value, charge_rank)
    VALUES (p_collateral_id, p_loan_account_id, GREATEST(l_value * (1 - l_haircut / 100) - l_allocated, 0), p_rank);
  END link_to_loan;

  FUNCTION coverage_ratio (p_loan_account_id NUMBER) RETURN NUMBER IS
    l_ratio NUMBER;
  BEGIN
    SELECT ROUND(NVL(SUM(cl.allocated_value), 0) / NULLIF(MAX(la.principal_outstanding), 0), 4)
      INTO l_ratio
      FROM loan_account la LEFT JOIN collateral_link cl ON cl.loan_account_id = la.loan_account_id
     WHERE la.loan_account_id = p_loan_account_id;
    RETURN l_ratio;
  END coverage_ratio;

  PROCEDURE flag_due_revaluations IS
  BEGIN
    FOR r IN (SELECT c.collateral_id, c.collateral_ref
                FROM collateral c JOIN collateral_type ct ON ct.collateral_type_id = c.collateral_type_id
               WHERE c.collateral_status = 'ACTIVE'
                 AND c.last_valued_on + ct.revaluation_frequency < SYSDATE)
    LOOP
      pkg_audit.log_event('REVALUATION_DUE', 'COLLATERAL', r.collateral_ref);
    END LOOP;
  END flag_due_revaluations;
END pkg_collateral;
/

CREATE OR REPLACE PACKAGE pkg_collections AS
  PROCEDURE open_case (p_loan_account_id NUMBER);
  PROCEDURE log_action (p_case_id NUMBER, p_type VARCHAR2, p_outcome VARCHAR2, p_promise_amount NUMBER DEFAULT NULL,
                        p_promise_date DATE DEFAULT NULL, p_lat NUMBER DEFAULT NULL, p_lon NUMBER DEFAULT NULL);
  PROCEDURE rebucket;
  PROCEDURE apply_penal_interest (p_as_of DATE DEFAULT TRUNC(SYSDATE));
END pkg_collections;
/

CREATE OR REPLACE PACKAGE BODY pkg_collections AS
  FUNCTION bucket_for (p_dpd NUMBER) RETURN VARCHAR2 IS
  BEGIN
    RETURN CASE WHEN p_dpd <= 30 THEN 'B1' WHEN p_dpd <= 60 THEN 'B2' WHEN p_dpd <= 90 THEN 'B3'
                WHEN p_dpd <= 180 THEN 'B4' ELSE 'B5' END;
  END bucket_for;

  PROCEDURE open_case (p_loan_account_id NUMBER) IS
    l_dpd    loan_account.days_past_due%TYPE;
    l_bucket VARCHAR2(5);
  BEGIN
    SELECT days_past_due INTO l_dpd FROM loan_account WHERE loan_account_id = p_loan_account_id;
    l_bucket := bucket_for(l_dpd);
    MERGE INTO collection_case cc
    USING (SELECT p_loan_account_id AS loan_account_id FROM dual) s
    ON (cc.loan_account_id = s.loan_account_id AND cc.case_status NOT IN ('SETTLED', 'CLOSED'))
    WHEN MATCHED THEN UPDATE SET bucket = l_bucket
    WHEN NOT MATCHED THEN INSERT (loan_account_id, bucket, opened_on, case_status)
                          VALUES (p_loan_account_id, l_bucket, TRUNC(SYSDATE), 'OPEN');
  END open_case;

  PROCEDURE log_action (p_case_id NUMBER, p_type VARCHAR2, p_outcome VARCHAR2, p_promise_amount NUMBER DEFAULT NULL,
                        p_promise_date DATE DEFAULT NULL, p_lat NUMBER DEFAULT NULL, p_lon NUMBER DEFAULT NULL) IS
  BEGIN
    INSERT INTO collection_action (collection_case_id, action_type, action_at, outcome, promise_amount, promise_date, geo_tag)
    VALUES (p_case_id, p_type, SYSTIMESTAMP, p_outcome, p_promise_amount, p_promise_date,
            CASE WHEN p_lat IS NOT NULL THEN MDSYS.SDO_GEOMETRY(2001, 4326, MDSYS.SDO_POINT_TYPE(p_lon, p_lat, NULL), NULL, NULL) END);
    IF p_promise_amount IS NOT NULL THEN
      UPDATE collection_case SET case_status = 'PROMISE' WHERE collection_case_id = p_case_id;
    END IF;
  END log_action;

  PROCEDURE rebucket IS
  BEGIN
    UPDATE collection_case cc
       SET bucket = (SELECT CASE WHEN la.days_past_due <= 30 THEN 'B1' WHEN la.days_past_due <= 60 THEN 'B2'
                                 WHEN la.days_past_due <= 90 THEN 'B3' WHEN la.days_past_due <= 180 THEN 'B4' ELSE 'B5' END
                       FROM loan_account la WHERE la.loan_account_id = cc.loan_account_id),
           case_status = CASE WHEN (SELECT la.days_past_due FROM loan_account la WHERE la.loan_account_id = cc.loan_account_id) = 0
                              THEN 'CLOSED' ELSE cc.case_status END,
           closed_on = CASE WHEN (SELECT la.days_past_due FROM loan_account la WHERE la.loan_account_id = cc.loan_account_id) = 0
                            THEN TRUNC(SYSDATE) END
     WHERE cc.case_status NOT IN ('SETTLED', 'CLOSED');
  END rebucket;

  PROCEDURE apply_penal_interest (p_as_of DATE DEFAULT TRUNC(SYSDATE)) IS
    l_rate CONSTANT NUMBER := 24;  -- % p.a. on overdue instalments
  BEGIN
    MERGE INTO loan_account la
    USING (SELECT loan_account_id, SUM(emi_due - principal_paid - interest_paid) AS overdue
             FROM loan_schedule
            WHERE due_date < p_as_of AND installment_status IN ('DUE', 'PARTIAL', 'OVERDUE')
            GROUP BY loan_account_id) od
    ON (la.loan_account_id = od.loan_account_id)
    WHEN MATCHED THEN UPDATE SET la.penal_outstanding = la.penal_outstanding + ROUND(od.overdue * l_rate / 36500, 2);
    UPDATE loan_schedule SET installment_status = 'OVERDUE'
     WHERE due_date < p_as_of AND installment_status = 'DUE';
  END apply_penal_interest;
END pkg_collections;
/
