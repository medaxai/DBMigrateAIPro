CREATE OR REPLACE PROCEDURE bulk_adjust_prices (p_factor IN NUMBER) IS
  TYPE id_list IS TABLE OF NUMBER INDEX BY PLS_INTEGER;
  v_ids id_list;
BEGIN
  SELECT product_id BULK COLLECT INTO v_ids
    FROM products WHERE discontinued = 'N';

  FORALL i IN 1 .. v_ids.COUNT
    UPDATE products SET price = price * p_factor WHERE product_id = v_ids(i);

  COMMIT;
END bulk_adjust_prices;
