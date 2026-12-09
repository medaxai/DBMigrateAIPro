CREATE OR REPLACE PROCEDURE upsert_employee (p_row IN employees%ROWTYPE) IS
BEGIN
  UPDATE employees
     SET salary = p_row.salary, department_id = p_row.department_id
   WHERE employee_id = p_row.employee_id;

  IF SQL%ROWCOUNT = 0 THEN
    INSERT INTO employees VALUES p_row;
  END IF;
END upsert_employee;
