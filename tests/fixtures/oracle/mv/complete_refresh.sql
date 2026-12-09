-- Oracle materialized view, COMPLETE refresh on demand
CREATE MATERIALIZED VIEW sales_summary_mv
  REFRESH COMPLETE ON DEMAND
AS
  SELECT region, SUM(amount) AS total_sales, COUNT(*) AS order_count
    FROM sales
   GROUP BY region;
