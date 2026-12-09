-- Views: joins, (+) outer joins, analytics, hierarchies, PIVOT/UNPIVOT, MODEL,
-- MATCH_RECOGNIZE, JSON_TABLE, XMLTABLE, object views, collections, check option.

CREATE OR REPLACE VIEW v_customer_360 AS
SELECT c.customer_id, c.customer_no, p.party_ref, p.display_name, p.party_kind,
       c.customer_status, c.kyc_status, c.risk_rating, s.segment_name, b.branch_code, b.branch_name,
       ci.first_name, ci.last_name, ci.birth_date,
       TRUNC(MONTHS_BETWEEN(SYSDATE, ci.birth_date) / 12) AS age_years,
       cc.registration_no, cc.annual_turnover,
       NVL(acc.account_count, 0) AS account_count, NVL(acc.total_balance, 0) AS total_balance,
       p.home_address.city AS home_city, p.home_address.country_code AS home_country,
       DECODE(c.risk_rating, 'LOW', 1, 'MEDIUM', 2, 'HIGH', 3, 'VERY_HIGH', 4, 0) AS risk_rank
FROM customer c
JOIN party p ON p.party_id = c.party_id
JOIN branch b ON b.branch_id = c.home_branch_id
LEFT JOIN segment s ON s.segment_id = c.segment_id
LEFT JOIN customer_individual ci ON ci.customer_id = c.customer_id
LEFT JOIN customer_corporate cc ON cc.customer_id = c.customer_id
LEFT JOIN (SELECT customer_id, COUNT(*) AS account_count, SUM(ledger_balance) AS total_balance
             FROM account WHERE account_status <> 'CLOSED' GROUP BY customer_id) acc
       ON acc.customer_id = c.customer_id;

CREATE OR REPLACE VIEW v_account_summary AS
SELECT a.account_id, a.account_no, a.iban, c.customer_no, pr.product_code, pr.product_name,
       cu.iso_code AS currency, a.account_status, a.opened_on, a.ledger_balance, a.available_balance,
       a.ledger_balance - a.available_balance AS blocked_amount,
       (SELECT NVL(SUM(l.lien_amount), 0) FROM account_lien l
         WHERE l.account_id = a.account_id AND l.lien_status = 'ACTIVE') AS lien_total,
       a.balance_money.to_text() AS balance_text,
       CASE WHEN a.closed_on IS NOT NULL THEN 'CLOSED'
            WHEN d.dormant_since IS NOT NULL AND d.reactivated_on IS NULL THEN 'DORMANT'
            ELSE 'LIVE' END AS lifecycle
FROM account a, customer c, product pr, currency cu, dormancy_track d
WHERE c.customer_id = a.customer_id
  AND pr.product_id = a.product_id
  AND cu.currency_id = a.currency_id
  AND d.account_id (+) = a.account_id;

CREATE OR REPLACE VIEW v_active_accounts AS
SELECT account_id, account_no, customer_id, product_id, branch_id, currency_id, account_status,
       opened_on, ledger_balance, available_balance
FROM account
WHERE account_status IN ('ACTIVE', 'DORMANT')
WITH CHECK OPTION CONSTRAINT ck_v_active_accounts;

CREATE OR REPLACE VIEW v_branch_hierarchy AS
SELECT br.branch_region_id, br.region_code, br.region_name, LEVEL AS depth,
       SYS_CONNECT_BY_PATH(br.region_code, '/') AS region_path,
       CONNECT_BY_ROOT br.region_code AS root_region,
       CONNECT_BY_ISLEAF AS is_leaf
FROM branch_region br
START WITH br.parent_region_id IS NULL
CONNECT BY NOCYCLE PRIOR br.branch_region_id = br.parent_region_id
ORDER SIBLINGS BY br.region_code;

CREATE OR REPLACE VIEW v_gl_tree AS
WITH gl_tree (gl_chart_id, gl_code, gl_name, parent_gl_chart_id, gl_type, lvl, path) AS (
  SELECT gl_chart_id, gl_code, gl_name, parent_gl_chart_id, gl_type, 1, CAST(gl_code AS VARCHAR2(4000))
  FROM gl_chart WHERE parent_gl_chart_id IS NULL
  UNION ALL
  SELECT g.gl_chart_id, g.gl_code, g.gl_name, g.parent_gl_chart_id, g.gl_type, t.lvl + 1, t.path || ' > ' || g.gl_code
  FROM gl_chart g JOIN gl_tree t ON g.parent_gl_chart_id = t.gl_chart_id
)
SEARCH DEPTH FIRST BY gl_code SET sort_order
CYCLE gl_chart_id SET is_cycle TO 'Y' DEFAULT 'N'
SELECT gl_chart_id, gl_code, gl_name, parent_gl_chart_id, gl_type, lvl, path, sort_order FROM gl_tree;

CREATE OR REPLACE VIEW v_trial_balance AS
SELECT p.period_code, gc.gl_type, gc.gl_code, gc.gl_name, b.branch_code, cu.iso_code AS currency,
       SUM(gb.opening_balance) AS opening_balance, SUM(gb.period_debits) AS debits,
       SUM(gb.period_credits) AS credits, SUM(gb.closing_balance) AS closing_balance,
       GROUPING(b.branch_code) AS is_all_branches
FROM gl_balance gb
JOIN gl_account ga ON ga.gl_account_id = gb.gl_account_id
JOIN gl_chart gc ON gc.gl_chart_id = ga.gl_chart_id
JOIN gl_period p ON p.gl_period_id = gb.gl_period_id
JOIN branch b ON b.branch_id = ga.branch_id
JOIN currency cu ON cu.currency_id = ga.currency_id
GROUP BY p.period_code, gc.gl_type, gc.gl_code, gc.gl_name, cu.iso_code, ROLLUP (b.branch_code);

CREATE OR REPLACE VIEW v_txn_ledger AS
SELECT h.txn_header_id, h.txn_ref, h.posting_date, h.value_date, tc.txn_code, l.leg_no, l.dr_cr,
       a.account_no, l.amount, cu.iso_code AS currency,
       SUM(CASE l.dr_cr WHEN 'C' THEN l.amount ELSE -l.amount END)
         OVER (PARTITION BY l.account_id ORDER BY h.posting_date, h.txn_header_id, l.leg_no
               ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running_balance,
       ROW_NUMBER() OVER (PARTITION BY l.account_id ORDER BY h.posted_ts DESC) AS recency_rank,
       LAG(l.amount) OVER (PARTITION BY l.account_id ORDER BY h.posted_ts) AS prev_amount,
       h.narrative
FROM txn_header h
JOIN txn_leg l ON l.txn_header_id = h.txn_header_id
JOIN txn_code tc ON tc.txn_code_id = h.txn_code_id
JOIN currency cu ON cu.currency_id = l.currency_id
LEFT JOIN account a ON a.account_id = l.account_id
WHERE h.txn_status = 'POSTED';

CREATE OR REPLACE VIEW v_unbalanced_txn AS
SELECT h.txn_header_id, h.txn_ref, h.posting_date,
       SUM(DECODE(l.dr_cr, 'D', l.lcy_amount, 0)) AS total_dr,
       SUM(DECODE(l.dr_cr, 'C', l.lcy_amount, 0)) AS total_cr
FROM txn_header h JOIN txn_leg l ON l.txn_header_id = h.txn_header_id
GROUP BY h.txn_header_id, h.txn_ref, h.posting_date
HAVING SUM(DECODE(l.dr_cr, 'D', l.lcy_amount, 0)) <> SUM(DECODE(l.dr_cr, 'C', l.lcy_amount, 0));

CREATE OR REPLACE VIEW v_loan_portfolio AS
SELECT la.loan_account_id, a.account_no, c.customer_no, lp.loan_kind, la.asset_class, la.days_past_due,
       la.principal_outstanding, la.interest_outstanding,
       la.principal_outstanding + la.interest_outstanding + la.penal_outstanding AS total_exposure,
       NTILE(10) OVER (ORDER BY la.principal_outstanding DESC) AS exposure_decile,
       RATIO_TO_REPORT(la.principal_outstanding) OVER (PARTITION BY lp.loan_kind) AS share_in_kind,
       NVL2(lw.loan_write_off_id, 'WRITTEN_OFF', 'ON_BOOK') AS book_status,
       (SELECT SUM(cl.allocated_value) FROM collateral_link cl WHERE cl.loan_account_id = la.loan_account_id) AS collateral_value
FROM loan_account la
JOIN account a ON a.account_id = la.account_id
JOIN customer c ON c.customer_id = a.customer_id
JOIN loan_application lap ON lap.loan_application_id = la.loan_application_id
JOIN loan_product lp ON lp.loan_product_id = lap.loan_product_id
LEFT JOIN loan_write_off lw ON lw.loan_account_id = la.loan_account_id;

CREATE OR REPLACE VIEW v_loan_overdue AS
SELECT ls.loan_account_id, ls.installment_no, ls.due_date, ls.emi_due,
       ls.emi_due - (ls.principal_paid + ls.interest_paid) AS shortfall,
       TRUNC(SYSDATE) - ls.due_date AS days_overdue,
       CASE WHEN TRUNC(SYSDATE) - ls.due_date > 90 THEN 'NPA'
            WHEN TRUNC(SYSDATE) - ls.due_date > 60 THEN 'SMA2'
            WHEN TRUNC(SYSDATE) - ls.due_date > 30 THEN 'SMA1'
            ELSE 'SMA0' END AS bucket
FROM loan_schedule ls
WHERE ls.due_date < TRUNC(SYSDATE)
  AND ls.installment_status IN ('DUE', 'PARTIAL', 'OVERDUE');

CREATE OR REPLACE VIEW v_npa_by_class AS
SELECT * FROM (
  SELECT lp.loan_kind, la.asset_class, la.principal_outstanding
  FROM loan_account la
  JOIN loan_application lap ON lap.loan_application_id = la.loan_application_id
  JOIN loan_product lp ON lp.loan_product_id = lap.loan_product_id
)
PIVOT (SUM(principal_outstanding) AS amt, COUNT(*) AS cnt
       FOR asset_class IN ('STANDARD' AS std, 'SMA0' AS sma0, 'SMA1' AS sma1, 'SMA2' AS sma2,
                           'SUBSTANDARD' AS sub, 'DOUBTFUL' AS dbt, 'LOSS' AS loss));

CREATE OR REPLACE VIEW v_capital_components AS
SELECT reporting_date, component, amount
FROM capital_adequacy
UNPIVOT INCLUDE NULLS (amount FOR component IN (cet1_capital AS 'CET1', tier1_capital AS 'TIER1',
                                                total_capital AS 'TOTAL', rwa_credit AS 'RWA_CREDIT',
                                                rwa_market AS 'RWA_MARKET', rwa_operational AS 'RWA_OPS'));

CREATE OR REPLACE VIEW v_deposit_projection AS
SELECT account_id, yr, projected_balance
FROM (SELECT td.account_id, td.principal, td.interest_rate, 0 AS yr, td.principal AS projected_balance
      FROM term_deposit td)
MODEL
  PARTITION BY (account_id)
  DIMENSION BY (yr)
  MEASURES (projected_balance, interest_rate)
  RULES ITERATE (5) (
    projected_balance[ITERATION_NUMBER + 1] =
      projected_balance[ITERATION_NUMBER] * (1 + interest_rate[0] / 100),
    interest_rate[ITERATION_NUMBER + 1] = interest_rate[0]
  );

CREATE OR REPLACE VIEW v_structuring_pattern AS
SELECT *
FROM (SELECT l.account_id, h.posting_date, l.amount
      FROM txn_leg l JOIN txn_header h ON h.txn_header_id = l.txn_header_id
      WHERE l.dr_cr = 'C' AND l.account_id IS NOT NULL)
MATCH_RECOGNIZE (
  PARTITION BY account_id
  ORDER BY posting_date
  MEASURES FIRST(posting_date) AS first_date, LAST(posting_date) AS last_date,
           COUNT(*) AS deposits, SUM(amount) AS total_amount
  ONE ROW PER MATCH
  PATTERN (near_limit{3,})
  DEFINE near_limit AS amount BETWEEN 9000 AND 9999
                   AND posting_date - FIRST(posting_date) <= 7
);

CREATE OR REPLACE VIEW v_loan_application_json AS
SELECT la.loan_application_id, la.application_no, j.employer, j.monthly_income, j.existing_emi,
       j.property_city, j.co_applicants
FROM loan_application la,
     JSON_TABLE(la.application_data, '$'
       COLUMNS (employer       VARCHAR2(200) PATH '$.employment.employer',
                monthly_income NUMBER        PATH '$.income.monthly',
                existing_emi   NUMBER        PATH '$.obligations.emi' DEFAULT 0 ON EMPTY,
                property_city  VARCHAR2(80)  PATH '$.property.city',
                co_applicants  NUMBER        PATH '$.coApplicants.size()')) j
WHERE la.application_data IS JSON;

CREATE OR REPLACE VIEW v_aml_alert_context AS
SELECT a.aml_alert_id, a.customer_id, a.alert_status,
       JSON_VALUE(a.alert_context, '$.rule.threshold' RETURNING NUMBER) AS threshold,
       JSON_VALUE(a.alert_context, '$.window.days' RETURNING NUMBER) AS window_days,
       JSON_QUERY(a.alert_context, '$.transactions' WITH WRAPPER) AS txn_refs,
       CASE WHEN JSON_EXISTS(a.alert_context, '$.override') THEN 'Y' ELSE 'N' END AS has_override
FROM aml_alert a;

CREATE OR REPLACE VIEW v_payment_iso20022 AS
SELECT pm.payment_order_id, pm.message_id, x.instr_id, x.end_to_end_id, x.amount, x.currency, x.creditor_name, x.creditor_iban
FROM payment_message pm,
     XMLTABLE(XMLNAMESPACES(DEFAULT 'urn:iso:std:iso:20022:tech:xsd:pacs.008.001.08'),
              '/Document/FIToFICstmrCdtTrf/CdtTrfTxInf' PASSING pm.message_xml
              COLUMNS instr_id      VARCHAR2(35)  PATH 'PmtId/InstrId',
                      end_to_end_id VARCHAR2(35)  PATH 'PmtId/EndToEndId',
                      amount        NUMBER        PATH 'IntrBkSttlmAmt',
                      currency      VARCHAR2(3)   PATH 'IntrBkSttlmAmt/@Ccy',
                      creditor_name VARCHAR2(140) PATH 'Cdtr/Nm',
                      creditor_iban VARCHAR2(34)  PATH 'CdtrAcct/Id/IBAN') x
WHERE pm.message_type = 'pacs.008';

CREATE OR REPLACE VIEW v_customer_tags AS
SELECT cp.customer_id, t.column_value AS tag
FROM customer_profile cp, TABLE(cp.interest_tags) t;

CREATE OR REPLACE VIEW v_customer_phones AS
SELECT p.party_id, p.party_ref, ph.phone_type, ph.country_dial || ' ' || ph.phone_number AS phone
FROM party p, TABLE(p.phones) ph;

CREATE OR REPLACE VIEW v_customer_risk_factors AS
SELECT cp.customer_id, rf.factor_code, rf.weight, rf.raw_score, rf.weighted() AS weighted_score
FROM customer_profile cp, TABLE(cp.risk_factors) rf;

CREATE OR REPLACE VIEW ov_individual OF individual_t
WITH OBJECT IDENTIFIER (party_ref) AS
SELECT p.party_ref, TO_CHAR(p.display_name), p.home_address, p.phones, c.relationship_since,
       ci.birth_date, TO_CHAR(ci.customer_id)
FROM party p
JOIN customer c ON c.party_id = p.party_id
JOIN customer_individual ci ON ci.customer_id = c.customer_id;

CREATE OR REPLACE VIEW v_customer_contact_pref AS
SELECT customer_id,
       LISTAGG(contact_type || ':' || contact_value, '; ') WITHIN GROUP (ORDER BY is_primary DESC, contact_type) AS contacts,
       MAX(CASE WHEN contact_type = 'EMAIL' AND is_primary = 'Y' THEN contact_value END) AS primary_email,
       MAX(CASE WHEN contact_type = 'MOBILE' AND is_primary = 'Y' THEN contact_value END) AS primary_mobile
FROM customer_contact
WHERE NVL(opted_out, 'N') = 'N'
GROUP BY customer_id;

CREATE OR REPLACE VIEW v_card_spend_by_mcc AS
SELECT ct.card_id, m.mcc, m.mcc_description, TRUNC(ct.posted_on, 'MM') AS spend_month,
       SUM(ct.billing_amount) AS spend, COUNT(*) AS txn_count,
       RANK() OVER (PARTITION BY ct.card_id, TRUNC(ct.posted_on, 'MM') ORDER BY SUM(ct.billing_amount) DESC) AS mcc_rank
FROM card_transaction ct JOIN mcc_code m ON m.mcc_code_id = ct.mcc_code_id
WHERE ct.txn_type = 'PURCHASE'
GROUP BY ct.card_id, m.mcc, m.mcc_description, TRUNC(ct.posted_on, 'MM');

CREATE OR REPLACE VIEW v_card_auth_daily AS
SELECT auth_date, channel, COUNT(*) AS auths,
       SUM(CASE WHEN is_approved = 'Y' THEN 1 ELSE 0 END) AS approved,
       ROUND(100 * SUM(CASE WHEN is_approved = 'Y' THEN 1 ELSE 0 END) / NULLIF(COUNT(*), 0), 2) AS approval_pct,
       MEDIAN(amount) AS median_amount, PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY amount) AS p95_amount
FROM card_authorization
GROUP BY auth_date, channel;

CREATE OR REPLACE VIEW v_payment_pipeline AS
SELECT po.payment_ref, po.amount, cu.iso_code AS currency, pn.network_code, po.pay_status, po.created_ts,
       EXTRACT(DAY FROM (SYSTIMESTAMP - po.created_ts)) * 24 * 60
         + EXTRACT(HOUR FROM (SYSTIMESTAMP - po.created_ts)) * 60
         + EXTRACT(MINUTE FROM (SYSTIMESTAMP - po.created_ts)) AS age_minutes,
       b.beneficiary_name, bb.swift_bic
FROM payment_order po
JOIN currency cu ON cu.currency_id = po.currency_id
JOIN payment_network pn ON pn.payment_network_id = po.payment_network_id
LEFT JOIN beneficiary b ON b.beneficiary_id = po.beneficiary_id
LEFT JOIN beneficiary_bank bb ON bb.beneficiary_bank_id = b.beneficiary_bank_id
WHERE po.pay_status NOT IN ('SETTLED', 'REJECTED', 'RETURNED');

CREATE OR REPLACE VIEW v_fx_latest_rate AS
SELECT fc.iso_code AS from_ccy, tc.iso_code AS to_ccy, er.rate_type, er.rate_date, er.rate_value, er.inverse_rate
FROM (SELECT x.*, ROW_NUMBER() OVER (PARTITION BY from_currency_id, to_currency_id, rate_type ORDER BY rate_date DESC) AS rn
        FROM exchange_rate x) er
JOIN currency fc ON fc.currency_id = er.from_currency_id
JOIN currency tc ON tc.currency_id = er.to_currency_id
WHERE er.rn = 1;

CREATE OR REPLACE VIEW v_counterparty_exposure AS
SELECT cp.counterparty_id, p.display_name, cl.limit_type, cl.limit_amount, cl.utilized,
       cl.limit_amount - cl.utilized AS headroom,
       ROUND(100 * cl.utilized / NULLIF(cl.limit_amount, 0), 2) AS utilization_pct,
       (SELECT COUNT(*) FROM fx_deal fd WHERE fd.counterparty_id = cp.counterparty_id AND fd.deal_status = 'BOOKED') AS open_fx_deals
FROM counterparty cp
JOIN party p ON p.party_id = cp.party_id
JOIN counterparty_limit cl ON cl.counterparty_id = cp.counterparty_id;

CREATE OR REPLACE VIEW v_lc_expiring AS
SELECT lc.lc_no, c.customer_no, lc.lc_amount, cu.iso_code, lc.expiry_date, lc.expiry_date - TRUNC(SYSDATE) AS days_left
FROM letter_of_credit lc
JOIN customer c ON c.customer_id = lc.applicant_customer_id
JOIN currency cu ON cu.currency_id = lc.currency_id
WHERE lc.lc_status IN ('ISSUED', 'AMENDED')
  AND lc.expiry_date BETWEEN TRUNC(SYSDATE) AND TRUNC(SYSDATE) + 30
WITH READ ONLY;

CREATE OR REPLACE VIEW v_kyc_overdue AS
SELECT k.kyc_case_id, c.customer_no, k.case_type, k.case_status, k.opened_at, k.due_at,
       CAST(SYSTIMESTAMP AS TIMESTAMP) - k.due_at AS overdue_by
FROM kyc_case k JOIN customer c ON c.customer_id = k.customer_id
WHERE k.case_status IN ('OPEN', 'IN_REVIEW', 'ESCALATED') AND k.due_at < SYSTIMESTAMP;

CREATE OR REPLACE VIEW v_employee_org AS
SELECT e.employee_id, e.employee_no, e.full_name, e.designation,
       PRIOR e.full_name AS manager_name, LEVEL AS org_level,
       SYS_CONNECT_BY_PATH(e.employee_no, '>') AS chain
FROM employee e
START WITH e.manager_employee_id IS NULL
CONNECT BY PRIOR e.employee_id = e.manager_employee_id;

CREATE OR REPLACE VIEW v_branch_proximity AS
SELECT b1.branch_code AS branch_code, b2.branch_code AS nearby_branch,
       SDO_GEOM.SDO_DISTANCE(b1.location, b2.location, 0.005, 'unit=KM') AS distance_km
FROM branch b1 JOIN branch b2 ON b2.branch_id <> b1.branch_id
WHERE b1.location IS NOT NULL AND b2.location IS NOT NULL;

CREATE OR REPLACE VIEW v_dormant_candidates AS
SELECT a.account_id, a.account_no, a.customer_id, d.last_customer_txn,
       MONTHS_BETWEEN(SYSDATE, d.last_customer_txn) AS months_inactive,
       ADD_MONTHS(d.last_customer_txn, 24) AS dormancy_due
FROM account a JOIN dormancy_track d ON d.account_id = a.account_id
WHERE a.account_status = 'ACTIVE'
  AND d.last_customer_txn < ADD_MONTHS(TRUNC(SYSDATE), -21);

CREATE OR REPLACE VIEW v_mis_branch_month AS
SELECT b.branch_code, TO_CHAR(m.business_date, 'YYYY-MM') AS month_key,
       SUM(m.total_balance) KEEP (DENSE_RANK LAST ORDER BY m.business_date) AS month_end_balance,
       SUM(m.new_accounts) AS new_accounts, SUM(m.closed_accounts) AS closed_accounts,
       FIRST_VALUE(SUM(m.total_balance)) OVER (PARTITION BY b.branch_code ORDER BY TO_CHAR(m.business_date, 'YYYY-MM')) AS first_month_total
FROM mis_daily_snapshot m JOIN branch b ON b.branch_id = m.branch_id
GROUP BY b.branch_code, TO_CHAR(m.business_date, 'YYYY-MM');

CREATE OR REPLACE VIEW v_reporting_regulator_codes AS
SELECT code_book_id, regulator, code, description, LEVEL AS depth
FROM regulatory_code_book
START WITH parent_code_book_id IS NULL
CONNECT BY PRIOR code_book_id = parent_code_book_id;

CREATE OR REPLACE VIEW v_user_access AS
SELECT u.username, r.role_code, p.permission_code, p.module
FROM app_user u
JOIN app_user_role ur ON ur.app_user_id = u.app_user_id
JOIN app_role r ON r.app_role_id = ur.app_role_id
JOIN app_role_permission rp ON rp.app_role_id = r.app_role_id
JOIN app_permission p ON p.app_permission_id = rp.app_permission_id
WHERE u.user_status = 'ACTIVE';

CREATE OR REPLACE VIEW v_sanction_hits_open AS
SELECT sr.screening_request_id, pa.party_ref, pa.display_name, sh.match_score, sle.entity_name, sl.list_code,
       sh.disposition
FROM screening_hit sh
JOIN screening_request sr ON sr.screening_request_id = sh.screening_request_id
JOIN party pa ON pa.party_id = sr.party_id
LEFT JOIN sanction_list_entry sle ON sle.sanction_list_entry_id = sh.sanction_list_entry_id
LEFT JOIN sanction_list sl ON sl.sanction_list_id = sle.sanction_list_id
WHERE sh.disposition IN ('OPEN', 'ESCALATED');

CREATE OR REPLACE VIEW v_liquidity_ladder AS
SELECT lg.reporting_date, cu.iso_code, ab.bucket_label, ab.from_days, lg.inflows, lg.outflows, lg.gap,
       SUM(lg.gap) OVER (PARTITION BY lg.reporting_date, lg.currency_id ORDER BY ab.from_days) AS running_gap
FROM liquidity_gap lg
JOIN alm_bucket ab ON ab.alm_bucket_id = lg.alm_bucket_id
JOIN currency cu ON cu.currency_id = lg.currency_id;

CREATE OR REPLACE VIEW v_account_balance_trend AS
SELECT account_id, balance_date, ledger_balance,
       AVG(ledger_balance) OVER (PARTITION BY account_id ORDER BY balance_date
                                 RANGE BETWEEN INTERVAL '29' DAY PRECEDING AND CURRENT ROW) AS avg_30d,
       ledger_balance - LAG(ledger_balance, 1, ledger_balance) OVER (PARTITION BY account_id ORDER BY balance_date) AS day_change
FROM account_balance_hist;
