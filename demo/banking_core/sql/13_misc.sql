-- Remaining object kinds: synonyms, database link, context, VPD policy, AQ, scheduler,
-- roles and grants, dimension, operator, Oracle Text, spatial, analytic view, external
-- (C) library, special indexes and sequences.

-- Synonyms (private and public)
CREATE OR REPLACE SYNONYM acct FOR account;
CREATE OR REPLACE SYNONYM cust FOR customer;
CREATE OR REPLACE SYNONYM posting_api FOR pkg_posting;
CREATE OR REPLACE SYNONYM txn_seq FOR seq_txn_header;
CREATE OR REPLACE SYNONYM fx_convert FOR fn_fx_convert;
CREATE OR REPLACE PUBLIC SYNONYM bank_fx_convert FOR bankcore.fn_fx_convert;
CREATE OR REPLACE PUBLIC SYNONYM bank_account_summary FOR bankcore.v_account_summary;

-- Context used by pkg_context / VPD / audit triggers
CREATE OR REPLACE CONTEXT bank_ctx USING pkg_context;

-- Loopback database link (DR site stand-in) and objects that use it
CREATE DATABASE LINK bank_dr_link CONNECT TO bankcore IDENTIFIED BY bankcore USING 'localhost:1521/migret';
CREATE OR REPLACE SYNONYM dr_account FOR account@bank_dr_link;
CREATE OR REPLACE VIEW v_dr_balance_check AS
SELECT l.branch_id, l.total AS local_total, r.total AS dr_total, l.total - NVL(r.total, 0) AS difference
FROM (SELECT branch_id, SUM(ledger_balance) AS total FROM account GROUP BY branch_id) l
LEFT JOIN (SELECT branch_id, SUM(ledger_balance) AS total FROM account@bank_dr_link GROUP BY branch_id) r
       ON r.branch_id = l.branch_id;

-- Virtual private database: branch-level row filtering on accounts and customers
BEGIN
  DBMS_RLS.ADD_POLICY(object_schema => 'BANKCORE', object_name => 'ACCOUNT', policy_name => 'ACCOUNT_BRANCH_VPD',
                      function_schema => 'BANKCORE', policy_function => 'PKG_SECURITY.BRANCH_POLICY',
                      statement_types => 'SELECT,UPDATE,DELETE', update_check => TRUE,
                      policy_type => DBMS_RLS.CONTEXT_SENSITIVE);
  DBMS_RLS.ADD_POLICY(object_schema => 'BANKCORE', object_name => 'TXN_HEADER', policy_name => 'TXN_BRANCH_VPD',
                      function_schema => 'BANKCORE', policy_function => 'PKG_SECURITY.BRANCH_POLICY',
                      statement_types => 'SELECT', policy_type => DBMS_RLS.CONTEXT_SENSITIVE);
END;
/

-- Advanced Queuing: payment event queue with an object payload
BEGIN
  DBMS_AQADM.CREATE_QUEUE_TABLE(queue_table => 'BANKCORE.PAYMENT_EVENTS_QT', queue_payload_type => 'BANKCORE.TXN_MSG_T',
                                sort_list => 'PRIORITY,ENQ_TIME', multiple_consumers => FALSE,
                                comment => 'Payment status events');
  DBMS_AQADM.CREATE_QUEUE(queue_name => 'BANKCORE.PAYMENT_EVENTS_Q', queue_table => 'BANKCORE.PAYMENT_EVENTS_QT',
                          max_retries => 5, retry_delay => 30, retention_time => 86400);
  DBMS_AQADM.START_QUEUE(queue_name => 'BANKCORE.PAYMENT_EVENTS_Q');
  DBMS_AQADM.CREATE_QUEUE_TABLE(queue_table => 'BANKCORE.NOTIFY_QT', queue_payload_type => 'SYS.AQ$_JMS_TEXT_MESSAGE',
                                multiple_consumers => TRUE);
  DBMS_AQADM.CREATE_QUEUE(queue_name => 'BANKCORE.NOTIFY_Q', queue_table => 'BANKCORE.NOTIFY_QT');
  DBMS_AQADM.START_QUEUE(queue_name => 'BANKCORE.NOTIFY_Q');
  DBMS_AQADM.ADD_SUBSCRIBER(queue_name => 'BANKCORE.NOTIFY_Q', subscriber => SYS.AQ$_AGENT('SMS_GATEWAY', NULL, NULL));
  DBMS_AQADM.ADD_SUBSCRIBER(queue_name => 'BANKCORE.NOTIFY_Q', subscriber => SYS.AQ$_AGENT('EMAIL_GATEWAY', NULL, NULL));
END;
/

-- Scheduler: programs, schedules, jobs (created disabled), a chain, and a legacy DBMS_JOB
BEGIN
  DBMS_SCHEDULER.CREATE_PROGRAM(program_name => 'PRG_EOD', program_type => 'STORED_PROCEDURE',
                                program_action => 'BANKCORE.PROC_DAILY_CLOSE', number_of_arguments => 0, enabled => TRUE,
                                comments => 'End of day');
  DBMS_SCHEDULER.CREATE_SCHEDULE(schedule_name => 'SCH_WEEKDAY_2300',
                                 repeat_interval => 'FREQ=DAILY;BYDAY=MON,TUE,WED,THU,FRI;BYHOUR=23;BYMINUTE=0;BYSECOND=0',
                                 comments => 'Weekdays 23:00');
  DBMS_SCHEDULER.CREATE_JOB(job_name => 'JOB_EOD', program_name => 'PRG_EOD', schedule_name => 'SCH_WEEKDAY_2300',
                            enabled => FALSE, comments => 'Nightly end of day');
  DBMS_SCHEDULER.CREATE_JOB(job_name => 'JOB_NOTIFY_SEND', job_type => 'PLSQL_BLOCK',
                            job_action => 'BEGIN pkg_notification.send_pending(500); END;',
                            start_date => SYSTIMESTAMP, repeat_interval => 'FREQ=MINUTELY;INTERVAL=5', enabled => FALSE);
  DBMS_SCHEDULER.CREATE_JOB(job_name => 'JOB_MV_REFRESH', job_type => 'PLSQL_BLOCK',
                            job_action => 'BEGIN DBMS_MVIEW.REFRESH(''MV_CUSTOMER_VALUE,MV_SEGMENT_VALUE'', ''CC''); END;',
                            repeat_interval => 'FREQ=DAILY;BYHOUR=3', enabled => FALSE);
  DBMS_SCHEDULER.CREATE_JOB(job_name => 'JOB_MONTH_END_ECL', job_type => 'STORED_PROCEDURE',
                            job_action => 'BANKCORE.PKG_PROVISIONING.COMPUTE_ECL',
                            repeat_interval => 'FREQ=MONTHLY;BYMONTHDAY=-1;BYHOUR=22', enabled => FALSE);
  DBMS_SCHEDULER.CREATE_JOB(job_name => 'JOB_PURGE_API_LOGS', job_type => 'PLSQL_BLOCK',
                            job_action => 'BEGIN pkg_archive.purge_api_logs(90); END;',
                            repeat_interval => 'FREQ=WEEKLY;BYDAY=SUN;BYHOUR=4', enabled => FALSE);

  DBMS_SCHEDULER.CREATE_PROGRAM(program_name => 'PRG_CLEARING', program_type => 'PLSQL_BLOCK',
                                program_action => 'BEGIN pkg_card.settle_clearing(TRUNC(SYSDATE)); END;', enabled => TRUE);
  DBMS_SCHEDULER.CREATE_PROGRAM(program_name => 'PRG_ACCRUAL', program_type => 'PLSQL_BLOCK',
                                program_action => 'BEGIN pkg_interest.accrue_daily(TRUNC(SYSDATE)); END;', enabled => TRUE);
  DBMS_SCHEDULER.CREATE_PROGRAM(program_name => 'PRG_GL', program_type => 'PLSQL_BLOCK',
                                program_action => 'BEGIN pkg_gl.build_journal_from_txns(TRUNC(SYSDATE)); END;', enabled => TRUE);
  DBMS_SCHEDULER.CREATE_CHAIN(chain_name => 'CHN_NIGHTLY', comments => 'Clearing, then accrual, then GL');
  DBMS_SCHEDULER.DEFINE_CHAIN_STEP('CHN_NIGHTLY', 'STEP_CLEARING', 'PRG_CLEARING');
  DBMS_SCHEDULER.DEFINE_CHAIN_STEP('CHN_NIGHTLY', 'STEP_ACCRUAL', 'PRG_ACCRUAL');
  DBMS_SCHEDULER.DEFINE_CHAIN_STEP('CHN_NIGHTLY', 'STEP_GL', 'PRG_GL');
  DBMS_SCHEDULER.DEFINE_CHAIN_RULE('CHN_NIGHTLY', 'TRUE', 'START STEP_CLEARING');
  DBMS_SCHEDULER.DEFINE_CHAIN_RULE('CHN_NIGHTLY', 'STEP_CLEARING SUCCEEDED', 'START STEP_ACCRUAL');
  DBMS_SCHEDULER.DEFINE_CHAIN_RULE('CHN_NIGHTLY', 'STEP_ACCRUAL SUCCEEDED', 'START STEP_GL');
  DBMS_SCHEDULER.DEFINE_CHAIN_RULE('CHN_NIGHTLY', 'STEP_GL COMPLETED', 'END');
  DBMS_SCHEDULER.ENABLE('CHN_NIGHTLY');
  DBMS_SCHEDULER.CREATE_JOB(job_name => 'JOB_NIGHTLY_CHAIN', job_type => 'CHAIN', job_action => 'CHN_NIGHTLY',
                            repeat_interval => 'FREQ=DAILY;BYHOUR=1', enabled => FALSE);
END;
/

DECLARE
  l_job BINARY_INTEGER;
BEGIN
  DBMS_JOB.SUBMIT(job => l_job, what => 'pkg_limits.reset_daily;', next_date => TRUNC(SYSDATE) + 1,
                  interval => 'TRUNC(SYSDATE) + 1');
  DBMS_JOB.BROKEN(l_job, TRUE);
  COMMIT;
END;
/

-- Roles and grants
CREATE ROLE bank_teller;
CREATE ROLE bank_auditor;
CREATE ROLE bank_ops_admin;
GRANT SELECT ON v_account_summary TO bank_teller;
GRANT SELECT ON v_customer_360 TO bank_teller;
GRANT EXECUTE ON pkg_posting TO bank_teller;
GRANT EXECUTE ON pkg_account TO bank_teller;
GRANT SELECT ON audit_log TO bank_auditor;
GRANT SELECT ON data_change_log TO bank_auditor;
GRANT SELECT ON v_trial_balance TO bank_auditor;
GRANT bank_teller, bank_auditor TO bank_ops_admin;
GRANT EXECUTE ON pkg_eod TO bank_ops_admin;
GRANT SELECT ON v_account_summary TO PUBLIC;
GRANT EXECUTE ON fn_fx_convert TO PUBLIC;
GRANT SELECT, INSERT ON payment_order TO eras;
GRANT SELECT ON v_customer_360 TO eras WITH GRANT OPTION;

-- Dimension (for query rewrite)
CREATE DIMENSION dim_branch_geo
  LEVEL branch IS (branch.branch_id)
  LEVEL region IS (branch_region.branch_region_id)
  HIERARCHY geo_rollup (branch CHILD OF region JOIN KEY (branch.branch_region_id) REFERENCES region)
  ATTRIBUTE branch DETERMINES (branch.branch_code, branch.branch_name)
  ATTRIBUTE region DETERMINES (branch_region.region_code, branch_region.region_name);

-- User-defined operator
CREATE OR REPLACE OPERATOR op_risk_band BINDING (NUMBER) RETURN VARCHAR2 USING fn_risk_band;

-- Oracle Text index for sanctions alias search
CREATE INDEX ctx_sanction_aliases ON sanction_list_entry (aliases) INDEXTYPE IS CTXSYS.CONTEXT PARAMETERS ('SYNC (ON COMMIT)');
CREATE INDEX ctx_aml_case_note ON aml_case_note (note_text) INDEXTYPE IS CTXSYS.CONTEXT;

-- Spatial metadata and index
DELETE FROM user_sdo_geom_metadata WHERE table_name IN ('BRANCH', 'MERCHANT');
INSERT INTO user_sdo_geom_metadata (table_name, column_name, diminfo, srid)
VALUES ('BRANCH', 'LOCATION',
        MDSYS.SDO_DIM_ARRAY(MDSYS.SDO_DIM_ELEMENT('LONG', -180, 180, 0.005), MDSYS.SDO_DIM_ELEMENT('LAT', -90, 90, 0.005)), 4326);
INSERT INTO user_sdo_geom_metadata (table_name, column_name, diminfo, srid)
VALUES ('MERCHANT', 'LOCATION',
        MDSYS.SDO_DIM_ARRAY(MDSYS.SDO_DIM_ELEMENT('LONG', -180, 180, 0.005), MDSYS.SDO_DIM_ELEMENT('LAT', -90, 90, 0.005)), 4326);
COMMIT;
CREATE INDEX sx_branch_location ON branch (location) INDEXTYPE IS MDSYS.SPATIAL_INDEX_V2;
CREATE INDEX sx_merchant_location ON merchant (location) INDEXTYPE IS MDSYS.SPATIAL_INDEX_V2;

-- Analytic view over the MIS snapshot
CREATE OR REPLACE ATTRIBUTE DIMENSION ad_branch
  USING branch
  ATTRIBUTES (branch_id, branch_code, branch_name)
  LEVEL branch_lvl KEY branch_id MEMBER NAME branch_code MEMBER CAPTION branch_name;
CREATE OR REPLACE HIERARCHY hier_branch USING ad_branch (branch_lvl);
CREATE OR REPLACE ANALYTIC VIEW av_mis_balances
  USING mis_daily_snapshot
  DIMENSION BY (ad_branch KEY branch_id REFERENCES branch_id HIERARCHIES (hier_branch DEFAULT))
  MEASURES (total_balance FACT total_balance AGGREGATE BY SUM,
            account_count FACT account_count AGGREGATE BY SUM)
  DEFAULT MEASURE total_balance;

-- External C library and call spec (HSM signing stub)
CREATE OR REPLACE LIBRARY bank_hsm_lib AS 'C:\bank\hsm\hsmclient.dll';
/
CREATE OR REPLACE FUNCTION fn_hsm_sign (p_payload VARCHAR2) RETURN VARCHAR2
AS LANGUAGE C LIBRARY bank_hsm_lib NAME "hsm_sign" PARAMETERS (p_payload STRING, RETURN STRING);
/

-- Special indexes and sequences
CREATE INDEX ix_account_opened_desc ON account (branch_id, opened_on DESC);
CREATE INDEX ix_account_invisible ON account (interest_rate, product_id) INVISIBLE;
CREATE INDEX ix_txn_header_band ON txn_header (amount_band, txn_month) LOCAL;
CREATE INDEX fx_loan_app_employer ON loan_application (JSON_VALUE(application_data, '$.employment.employer' RETURNING VARCHAR2(200) ERROR ON ERROR NULL ON EMPTY));
CREATE BITMAP INDEX bjx_account_region ON account (branch_region.region_code)
  FROM account, branch, branch_region
  WHERE account.branch_id = branch.branch_id AND branch.branch_region_id = branch_region.branch_region_id;
CREATE INDEX ix_party_city ON party (home_address.city, home_address.country_code);
CREATE SEQUENCE seq_session_batch START WITH 1 INCREMENT BY 1 SESSION;
CREATE SEQUENCE seq_scaled_ref START WITH 1 INCREMENT BY 1 SCALE EXTEND;
CREATE SEQUENCE seq_reverse_ref START WITH -1 INCREMENT BY -1 MAXVALUE -1 MINVALUE -999999999 NOCACHE;

COMMENT ON MATERIALIZED VIEW mv_customer_value IS 'Customer relationship value bands, refreshed nightly';
COMMENT ON TABLE txn_header IS 'Posted transactions: interval-partitioned by month, legs in txn_leg (reference-partitioned)';
COMMENT ON COLUMN txn_header.amount_band IS 'Virtual column: S/M/L/XL by amount';
