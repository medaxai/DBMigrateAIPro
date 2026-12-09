CREATE OR REPLACE PACKAGE BODY hr_admin IS

  g_audit_user VARCHAR2(30) := USER;

  PROCEDURE log_action (p_action IN VARCHAR2) IS
  BEGIN
    INSERT INTO hr_audit (action, actor, logged_at)
    VALUES (p_action, g_audit_user, SYSDATE);
  END log_action;

  FUNCTION headcount (p_dept_id IN NUMBER) RETURN NUMBER IS
    v_n NUMBER;
  BEGIN
    SELECT COUNT(*) INTO v_n FROM employees WHERE department_id = p_dept_id;
    log_action('headcount:' || p_dept_id);
    RETURN v_n;
  END headcount;

END hr_admin;
