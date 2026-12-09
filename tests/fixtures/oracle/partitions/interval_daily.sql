-- Oracle INTERVAL partitioning (auto-create new partitions per day)
CREATE TABLE access_log (
  log_id     NUMBER,
  log_ts     TIMESTAMP,
  message    VARCHAR2(4000)
)
PARTITION BY RANGE (log_ts)
  INTERVAL (NUMTODSINTERVAL(1, 'DAY')) (
    PARTITION p_initial VALUES LESS THAN (TO_DATE('2025-01-01','YYYY-MM-DD'))
  );
