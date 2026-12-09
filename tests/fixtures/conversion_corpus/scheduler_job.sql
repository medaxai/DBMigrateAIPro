CREATE OR REPLACE PROCEDURE schedule_nightly_rollup IS
BEGIN
  DBMS_SCHEDULER.CREATE_JOB(
    job_name        => 'NIGHTLY_ROLLUP',
    job_type        => 'STORED_PROCEDURE',
    job_action      => 'SYNC_CUSTOMER_TOTALS',
    start_date      => SYSTIMESTAMP,
    repeat_interval => 'FREQ=DAILY; BYHOUR=2',
    enabled         => TRUE);
END schedule_nightly_rollup;
