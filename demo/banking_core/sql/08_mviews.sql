-- Materialized view logs and materialized views: fast refresh on commit,
-- complete on demand, scheduled refresh, query rewrite, nested and partitioned.

CREATE MATERIALIZED VIEW LOG ON txn_leg WITH ROWID, SEQUENCE (account_id, dr_cr, amount, currency_id) INCLUDING NEW VALUES;
CREATE MATERIALIZED VIEW LOG ON account WITH ROWID, PRIMARY KEY, SEQUENCE (branch_id, product_id, currency_id, ledger_balance, account_status) INCLUDING NEW VALUES;
CREATE MATERIALIZED VIEW LOG ON loan_account WITH ROWID, PRIMARY KEY, SEQUENCE (asset_class, principal_outstanding) INCLUDING NEW VALUES;
CREATE MATERIALIZED VIEW LOG ON customer WITH ROWID, PRIMARY KEY INCLUDING NEW VALUES;
CREATE MATERIALIZED VIEW LOG ON branch WITH ROWID, PRIMARY KEY INCLUDING NEW VALUES;

CREATE MATERIALIZED VIEW mv_account_turnover
  BUILD IMMEDIATE
  REFRESH FAST ON COMMIT
  ENABLE QUERY REWRITE
AS
SELECT account_id, dr_cr, currency_id, SUM(amount) AS total_amount, COUNT(amount) AS amount_count, COUNT(*) AS leg_count
FROM txn_leg
GROUP BY account_id, dr_cr, currency_id;

CREATE MATERIALIZED VIEW mv_branch_balances
  BUILD IMMEDIATE
  REFRESH FAST ON DEMAND
  ENABLE QUERY REWRITE
AS
SELECT branch_id, product_id, currency_id, SUM(ledger_balance) AS total_balance,
       COUNT(ledger_balance) AS bal_count, COUNT(*) AS account_count
FROM account
GROUP BY branch_id, product_id, currency_id;

CREATE MATERIALIZED VIEW mv_asset_quality
  BUILD IMMEDIATE
  REFRESH FAST ON COMMIT
AS
SELECT asset_class, SUM(principal_outstanding) AS principal, COUNT(principal_outstanding) AS p_count, COUNT(*) AS loan_count
FROM loan_account
GROUP BY asset_class;

CREATE MATERIALIZED VIEW mv_customer_branch_join
  BUILD IMMEDIATE
  REFRESH FAST ON DEMAND
AS
SELECT c.ROWID AS c_rid, b.ROWID AS b_rid, c.customer_id, c.customer_no, c.customer_status, b.branch_code, b.branch_name
FROM customer c, branch b
WHERE b.branch_id = c.home_branch_id;

CREATE MATERIALIZED VIEW mv_daily_gl_summary
  PARTITION BY RANGE (posting_date)
  ( PARTITION p_2025 VALUES LESS THAN (DATE '2026-01-01'),
    PARTITION p_max VALUES LESS THAN (MAXVALUE) )
  BUILD DEFERRED
  REFRESH COMPLETE ON DEMAND
  START WITH TRUNC(SYSDATE) + 1 + 2/24 NEXT TRUNC(SYSDATE) + 1 + 2/24
AS
SELECT h.posting_date, l.gl_account_id, l.dr_cr, SUM(l.lcy_amount) AS lcy_total, COUNT(*) AS legs
FROM txn_header h JOIN txn_leg l ON l.txn_header_id = h.txn_header_id
WHERE l.gl_account_id IS NOT NULL
GROUP BY h.posting_date, l.gl_account_id, l.dr_cr;

CREATE MATERIALIZED VIEW mv_customer_value
  BUILD IMMEDIATE
  REFRESH COMPLETE ON DEMAND
  DISABLE QUERY REWRITE
AS
SELECT c.customer_id, c.customer_no, s.segment_code,
       SUM(a.ledger_balance) AS deposits,
       SUM(la.principal_outstanding) AS loans,
       COUNT(DISTINCT cd.card_id) AS cards,
       CASE WHEN SUM(a.ledger_balance) > 1000000 THEN 'PRIVATE'
            WHEN SUM(a.ledger_balance) > 100000 THEN 'AFFLUENT' ELSE 'MASS' END AS value_band
FROM customer c
LEFT JOIN segment s ON s.segment_id = c.segment_id
LEFT JOIN account a ON a.customer_id = c.customer_id
LEFT JOIN loan_account la ON la.account_id = a.account_id
LEFT JOIN card cd ON cd.customer_id = c.customer_id
GROUP BY c.customer_id, c.customer_no, s.segment_code;

-- Nested MV on top of an MV
CREATE MATERIALIZED VIEW mv_segment_value
  BUILD IMMEDIATE
  REFRESH COMPLETE ON DEMAND
AS
SELECT segment_code, value_band, COUNT(*) AS customers, SUM(deposits) AS deposits, SUM(loans) AS loans
FROM mv_customer_value
GROUP BY segment_code, value_band;

CREATE MATERIALIZED VIEW mv_fx_rate_matrix
  BUILD IMMEDIATE
  REFRESH COMPLETE ON DEMAND
AS
SELECT * FROM (
  SELECT f.iso_code AS from_ccy, t.iso_code AS to_ccy, er.rate_value
  FROM exchange_rate er
  JOIN currency f ON f.currency_id = er.from_currency_id
  JOIN currency t ON t.currency_id = er.to_currency_id
  WHERE er.rate_type = 'MID'
    AND er.rate_date = (SELECT MAX(rate_date) FROM exchange_rate)
)
PIVOT (MAX(rate_value) FOR to_ccy IN ('USD' AS usd, 'EUR' AS eur, 'GBP' AS gbp, 'INR' AS inr, 'JPY' AS jpy, 'AED' AS aed));

CREATE INDEX ix_mv_customer_value_band ON mv_customer_value (value_band);
