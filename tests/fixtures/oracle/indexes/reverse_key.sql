-- Oracle REVERSE-key index — no direct PG equivalent
CREATE INDEX idx_seq_reverse ON orders (order_id) REVERSE;
