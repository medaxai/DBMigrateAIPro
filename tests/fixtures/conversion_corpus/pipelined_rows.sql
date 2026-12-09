CREATE OR REPLACE FUNCTION active_products RETURN product_tab PIPELINED IS
BEGIN
  FOR r IN (SELECT product_id, name FROM products WHERE discontinued = 'N') LOOP
    PIPE ROW(product_rec(r.product_id, r.name));
  END LOOP;
  RETURN;
END active_products;
