-- Oracle materialized view, FAST refresh on commit (requires MV log)
CREATE MATERIALIZED VIEW LOG ON orders WITH PRIMARY KEY, ROWID, SEQUENCE;

CREATE MATERIALIZED VIEW orders_by_customer_mv
  REFRESH FAST ON COMMIT
  ENABLE QUERY REWRITE
AS
  SELECT customer_id, COUNT(*) AS order_count, SUM(amount) AS total
    FROM orders
   GROUP BY customer_id;
