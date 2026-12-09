CREATE OR REPLACE PROCEDURE apply_salary_raise (
  p_employee_id IN  NUMBER,
  p_percent     IN  NUMBER,
  p_new_salary  OUT NUMBER
) IS
  v_current  NUMBER(10,2);
  v_updated  DATE;
BEGIN
  SELECT salary INTO v_current
    FROM employees
   WHERE employee_id = p_employee_id;

  p_new_salary := v_current * (1 + p_percent / 100);
  v_updated    := SYSDATE;

  UPDATE employees
     SET salary       = p_new_salary,
         last_updated = v_updated
   WHERE employee_id  = p_employee_id;
EXCEPTION
  WHEN NO_DATA_FOUND THEN
    RAISE_APPLICATION_ERROR(-20001, 'Employee not found');
END apply_salary_raise;
