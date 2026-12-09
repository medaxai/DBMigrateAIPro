-- Oracle Index-Organized Table (IOT) — PG has no IOT, use CLUSTER
CREATE TABLE sessions (
  session_id  VARCHAR2(64) PRIMARY KEY,
  user_id     NUMBER,
  created_at  TIMESTAMP
)
ORGANIZATION INDEX;
