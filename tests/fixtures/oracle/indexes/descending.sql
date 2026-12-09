-- Oracle DESC index (PG supports DESC natively)
CREATE INDEX idx_orders_date_desc ON orders (order_date DESC);
