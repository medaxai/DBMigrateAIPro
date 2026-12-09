-- Oracle BITMAP index — low-cardinality column, no PG equivalent
CREATE BITMAP INDEX idx_customers_status ON customers (status);
