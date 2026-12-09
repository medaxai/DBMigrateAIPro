-- Oracle COMPOSITE partitioning: RANGE on date, sub-partitioned by HASH on customer
CREATE TABLE invoices (
  invoice_id   NUMBER PRIMARY KEY,
  invoice_date DATE NOT NULL,
  customer_id  NUMBER NOT NULL,
  total        NUMBER(15,2)
)
PARTITION BY RANGE (invoice_date)
SUBPARTITION BY HASH (customer_id) SUBPARTITIONS 4 (
  PARTITION p_2024 VALUES LESS THAN (TO_DATE('2025-01-01','YYYY-MM-DD')),
  PARTITION p_2025 VALUES LESS THAN (TO_DATE('2026-01-01','YYYY-MM-DD'))
);
