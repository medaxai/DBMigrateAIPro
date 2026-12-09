CREATE OR REPLACE FUNCTION top_customer RETURN VARCHAR2 IS
  v_name VARCHAR2(100);
BEGIN
  SELECT name INTO v_name
    FROM (SELECT name FROM customers ORDER BY lifetime_value DESC)
   WHERE ROWNUM = 1;
  RETURN v_name;
END top_customer;
