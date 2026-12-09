-- Oracle HASH partitioning into 4 parts
CREATE TABLE orders (
  order_id    NUMBER PRIMARY KEY,
  customer_id NUMBER NOT NULL,
  amount      NUMBER(15,2)
)
PARTITION BY HASH (customer_id) PARTITIONS 4;
