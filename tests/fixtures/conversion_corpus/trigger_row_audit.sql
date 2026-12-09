CREATE OR REPLACE TRIGGER trg_employees_audit
BEFORE UPDATE ON employees
FOR EACH ROW
BEGIN
  IF :NEW.salary <> :OLD.salary THEN
    INSERT INTO salary_history (employee_id, old_salary, new_salary, changed_on)
    VALUES (:OLD.employee_id, :OLD.salary, :NEW.salary, SYSDATE);
  END IF;
  :NEW.last_updated := SYSDATE;
END;
