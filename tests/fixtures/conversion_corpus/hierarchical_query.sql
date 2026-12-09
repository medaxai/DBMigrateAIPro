CREATE OR REPLACE FUNCTION org_depth (p_employee_id IN NUMBER) RETURN NUMBER IS
  v_depth NUMBER;
BEGIN
  SELECT MAX(LEVEL) INTO v_depth
    FROM employees
   START WITH employee_id = p_employee_id
 CONNECT BY PRIOR employee_id = manager_id;
  RETURN v_depth;
END org_depth;
