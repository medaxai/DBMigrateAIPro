-- Oracle materialized view built on a prebuilt table, NEVER refresh
CREATE MATERIALIZED VIEW historical_sales_mv
  ON PREBUILT TABLE
  REFRESH NEVER
AS
  SELECT * FROM historical_sales;
