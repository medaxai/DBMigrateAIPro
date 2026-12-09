CREATE OR REPLACE FUNCTION calc_tax (p_amount IN NUMBER, p_region IN VARCHAR2)
RETURN NUMBER IS
  v_rate NUMBER(5,4);
BEGIN
  SELECT rate INTO v_rate FROM tax_rates WHERE region = p_region;
  RETURN ROUND(p_amount * v_rate, 2);
EXCEPTION
  WHEN NO_DATA_FOUND THEN
    RETURN 0;
  WHEN TOO_MANY_ROWS THEN
    RAISE_APPLICATION_ERROR(-20010, 'Ambiguous tax region: ' || p_region);
END calc_tax;
