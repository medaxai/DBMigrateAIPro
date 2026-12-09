CREATE OR REPLACE FUNCTION emp_names_pipelined RETURN sys.odcivarchar2list PIPELINED IS
BEGIN
  FOR rec IN (SELECT first_name FROM employees) LOOP
    PIPE ROW(rec.first_name);
  END LOOP;
  RETURN;
END;
