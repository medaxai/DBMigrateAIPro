CREATE OR REPLACE PROCEDURE retry_payment (p_payment_id IN NUMBER) IS
  v_attempts PLS_INTEGER := 0;
  v_ok       BOOLEAN := FALSE;
BEGIN
  <<retry>>
  v_attempts := v_attempts + 1;

  BEGIN
    UPDATE payments SET status = 'PAID' WHERE payment_id = p_payment_id;
    v_ok := TRUE;
  EXCEPTION
    WHEN OTHERS THEN
      IF v_attempts < 3 THEN
        GOTO retry;
      END IF;
  END;

  IF NOT v_ok THEN
    RAISE_APPLICATION_ERROR(-20030, 'Payment retry exhausted');
  END IF;
END retry_payment;
