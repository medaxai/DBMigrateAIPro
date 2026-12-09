CREATE OR REPLACE PROCEDURE update_emp(p_emp employees%ROWTYPE) IS
BEGIN
  UPDATE employees
     SET first_name = p_emp.first_name,
         salary     = p_emp.salary
   WHERE employee_id = p_emp.employee_id;
END;
