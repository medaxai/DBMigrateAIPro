CREATE OR REPLACE PROCEDURE sync_customer_totals IS
BEGIN
  MERGE INTO customer_totals t
  USING (SELECT customer_id, SUM(order_total) AS total
           FROM orders GROUP BY customer_id) s
     ON (t.customer_id = s.customer_id)
   WHEN MATCHED THEN
     UPDATE SET t.total = s.total, t.refreshed_on = SYSDATE
   WHEN NOT MATCHED THEN
     INSERT (customer_id, total, refreshed_on)
     VALUES (s.customer_id, s.total, SYSDATE);
  COMMIT;
END sync_customer_totals;
