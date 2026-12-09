CREATE OR REPLACE FUNCTION normalise_code (p_code IN VARCHAR2) RETURN VARCHAR2 IS
  v_code VARCHAR2(20);
BEGIN
  v_code := TRIM(p_code);
  IF v_code IS NULL THEN
    RETURN 'UNSET';
  END IF;
  RETURN UPPER(v_code);
END normalise_code;
