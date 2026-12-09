-- Oracle function-based index
CREATE INDEX idx_emp_upper_name ON employees (UPPER(last_name));
