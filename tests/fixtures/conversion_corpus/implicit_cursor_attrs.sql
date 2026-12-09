CREATE OR REPLACE PROCEDURE deactivate_stale_users (p_days IN NUMBER) IS
  v_affected NUMBER;
BEGIN
  UPDATE users
     SET status = 'I'
   WHERE last_login < SYSDATE - p_days;

  v_affected := SQL%ROWCOUNT;

  IF SQL%NOTFOUND THEN
    DBMS_OUTPUT.PUT_LINE('No users deactivated');
  ELSE
    DBMS_OUTPUT.PUT_LINE('Deactivated ' || v_affected);
  END IF;
END deactivate_stale_users;
