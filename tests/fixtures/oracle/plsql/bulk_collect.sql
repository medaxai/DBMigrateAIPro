CREATE OR REPLACE PROCEDURE bulk_load IS
  TYPE id_array IS TABLE OF NUMBER;
  v_ids id_array;
BEGIN
  SELECT employee_id BULK COLLECT INTO v_ids FROM employees;
  FORALL i IN 1 .. v_ids.COUNT
    UPDATE employees SET salary = salary * 1.1 WHERE employee_id = v_ids(i);
END;
