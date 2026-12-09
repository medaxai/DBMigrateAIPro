CREATE OR REPLACE FUNCTION customer_order_count (p_customer_id IN NUMBER)
RETURN NUMBER IS
  v_count NUMBER;
BEGIN
  SELECT COUNT(o.order_id) INTO v_count
    FROM customers c, orders o
   WHERE c.customer_id = o.customer_id (+)
     AND c.customer_id = p_customer_id;
  RETURN v_count;
END customer_order_count;
