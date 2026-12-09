CREATE OR REPLACE FUNCTION billing_window (p_start IN DATE) RETURN VARCHAR2 IS
  v_end     DATE;
  v_months  NUMBER;
  v_label   VARCHAR2(100);
BEGIN
  v_end    := p_start + 30;
  v_months := MONTHS_BETWEEN(v_end, p_start);
  v_label  := TO_CHAR(TRUNC(p_start, 'MM'), 'DD-MON-RR')
              || ' to ' || TO_CHAR(LAST_DAY(v_end), 'DD-MON-RR');

  IF ADD_MONTHS(p_start, 1) > SYSDATE THEN
    v_label := v_label || ' (current)';
  END IF;
  RETURN v_label;
END billing_window;
