CREATE OR REPLACE PROCEDURE archive_old_orders (p_cutoff IN DATE) IS
  CURSOR c_orders IS
    SELECT order_id, customer_id, order_total
      FROM orders
     WHERE order_date < p_cutoff;

  v_order_id    NUMBER;
  v_customer_id NUMBER;
  v_total       NUMBER(12,2);
  v_count       PLS_INTEGER := 0;
BEGIN
  OPEN c_orders;
  LOOP
    FETCH c_orders INTO v_order_id, v_customer_id, v_total;
    EXIT WHEN c_orders%NOTFOUND;

    INSERT INTO orders_archive (order_id, customer_id, order_total, archived_on)
    VALUES (v_order_id, v_customer_id, v_total, SYSDATE);

    DELETE FROM orders WHERE order_id = v_order_id;
    v_count := v_count + 1;
  END LOOP;
  CLOSE c_orders;

  DBMS_OUTPUT.PUT_LINE('Archived ' || v_count || ' orders');
  COMMIT;
END archive_old_orders;
