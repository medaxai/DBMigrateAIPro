CREATE OR REPLACE FUNCTION describe_status (p_code IN VARCHAR2, p_note IN VARCHAR2)
RETURN VARCHAR2 IS
  v_label  VARCHAR2(50);
  v_suffix VARCHAR2(10);
  v_pos    NUMBER;
BEGIN
  v_label  := DECODE(p_code, 'A', 'Active', 'I', 'Inactive', 'P', 'Pending', 'Unknown');
  v_pos    := INSTR(p_note, 'urgent');
  v_suffix := SUBSTR(p_note, -3);

  IF v_pos > 0 THEN
    v_label := v_label || ' [URGENT]';
  END IF;
  RETURN NVL(v_label, 'n/a');
END describe_status;
