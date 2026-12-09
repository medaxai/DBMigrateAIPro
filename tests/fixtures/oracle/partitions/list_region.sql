-- Oracle LIST partitioning by region
CREATE TABLE customers (
  customer_id NUMBER PRIMARY KEY,
  region      VARCHAR2(10),
  name        VARCHAR2(200)
)
PARTITION BY LIST (region) (
  PARTITION p_north VALUES ('N','NW','NE'),
  PARTITION p_south VALUES ('S','SW','SE'),
  PARTITION p_other VALUES (DEFAULT)
);
