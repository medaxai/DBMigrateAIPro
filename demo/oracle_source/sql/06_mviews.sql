-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  06_mviews.sql                                                             ║
-- ║                                                                            ║
-- ║  One materialized view, configured for fast (incremental) refresh.         ║
-- ║                                                                            ║
-- ║  This is intentionally Oracle-specific — PostgreSQL has no built-in fast   ║
-- ║  refresh. DBMigrateAIPro should flag this with a high-severity risk and   ║
-- ║  suggest either:                                                           ║
-- ║    (a) Convert to a plain MV with REFRESH MATERIALIZED VIEW (slower), or   ║
-- ║    (b) Use the pg_ivm extension (community, incremental view maintenance)  ║
-- ║                                                                            ║
-- ║  The demo's value is the RISK FLAG and the recommended fix — not silently  ║
-- ║  converting and breaking semantics.                                        ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT Creating materialized view log on store_sales (required for FAST refresh) ...

-- Fast-refresh MVs require an MV log on the base table to track changes.
CREATE MATERIALIZED VIEW LOG ON store_sales
  WITH SEQUENCE, ROWID (
    ss_sold_date_sk, ss_item_sk, ss_quantity, ss_net_paid
  )
  INCLUDING NEW VALUES;

PROMPT Creating MV mv_daily_sales (fast-refresh on commit) ...

CREATE MATERIALIZED VIEW mv_daily_sales
  TABLESPACE demo_data_tbs
  BUILD IMMEDIATE
  REFRESH FAST ON COMMIT
  ENABLE QUERY REWRITE
AS
  SELECT
    ss_sold_date_sk                      AS date_sk,
    COUNT(*)                             AS line_count,
    SUM(ss_quantity)                     AS total_qty,
    SUM(ss_net_paid)                     AS total_revenue
  FROM store_sales
  GROUP BY ss_sold_date_sk;

PROMPT MV created. The transpiler should flag REFRESH FAST ON COMMIT as
PROMPT a high-severity risk during migration assessment.
