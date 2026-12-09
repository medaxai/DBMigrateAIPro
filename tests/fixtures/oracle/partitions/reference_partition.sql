-- Oracle REFERENCE partitioning (child inherits parent's partitioning)
CREATE TABLE order_items (
  item_id  NUMBER PRIMARY KEY,
  order_id NUMBER NOT NULL,
  qty      NUMBER,
  CONSTRAINT fk_order FOREIGN KEY (order_id) REFERENCES orders(order_id)
)
PARTITION BY REFERENCE (fk_order);
