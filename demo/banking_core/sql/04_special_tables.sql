-- Hand-written tables: every Oracle table organisation and partitioning method.

CREATE SEQUENCE seq_account_no START WITH 1 INCREMENT BY 1 CACHE 100;
CREATE SEQUENCE seq_lc_no START WITH 1 INCREMENT BY 1 NOCACHE CYCLE MAXVALUE 99999999;

-- Range-interval partitioned transaction header (monthly), virtual + invisible columns
CREATE SEQUENCE seq_txn_header START WITH 1000000 INCREMENT BY 1 CACHE 1000;
CREATE TABLE txn_header (
  txn_header_id   NUMBER(18) DEFAULT seq_txn_header.NEXTVAL NOT NULL,
  txn_ref         VARCHAR2(40 CHAR) NOT NULL,
  txn_batch_id    NUMBER(18),
  txn_code_id     NUMBER(18) NOT NULL,
  branch_id       NUMBER(18) NOT NULL,
  channel_id      NUMBER(18),
  value_date      DATE NOT NULL,
  posting_date    DATE NOT NULL,
  posted_ts       TIMESTAMP(6) WITH TIME ZONE DEFAULT SYSTIMESTAMP NOT NULL,
  txn_amount      NUMBER(20,4) NOT NULL,
  currency_id     NUMBER(18) NOT NULL,
  lcy_amount      NUMBER(20,4),
  narrative       VARCHAR2(400 CHAR),
  txn_status      VARCHAR2(12) DEFAULT 'POSTED' NOT NULL,
  is_reversal     CHAR(1) DEFAULT 'N' NOT NULL,
  maker_id        VARCHAR2(30 CHAR),
  checker_id      VARCHAR2(30 CHAR),
  external_ref    VARCHAR2(60 CHAR) INVISIBLE,
  txn_month       VARCHAR2(7) GENERATED ALWAYS AS (TO_CHAR(posting_date, 'YYYY-MM')) VIRTUAL,
  amount_band     VARCHAR2(6) GENERATED ALWAYS AS (
                    CASE WHEN txn_amount >= 1000000 THEN 'XL' WHEN txn_amount >= 10000 THEN 'L'
                         WHEN txn_amount >= 100 THEN 'M' ELSE 'S' END) VIRTUAL,
  created_by      VARCHAR2(30 CHAR) DEFAULT USER NOT NULL,
  created_at      TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,
  updated_by      VARCHAR2(30 CHAR),
  updated_at      TIMESTAMP(6),
  row_version     NUMBER(10) DEFAULT 0 NOT NULL,
  CONSTRAINT pk_txn_header PRIMARY KEY (txn_header_id),
  CONSTRAINT uk_txn_header_ref UNIQUE (txn_ref),
  CONSTRAINT ck_txn_header_status CHECK (txn_status IN ('PENDING','POSTED','REVERSED','FAILED')),
  CONSTRAINT ck_txn_header_rev CHECK (is_reversal IN ('Y','N')),
  CONSTRAINT ck_txn_header_dates CHECK (value_date >= posting_date - 30)
)
PARTITION BY RANGE (posting_date) INTERVAL (NUMTOYMINTERVAL(1, 'MONTH'))
( PARTITION p_txn_2024 VALUES LESS THAN (DATE '2025-01-01'),
  PARTITION p_txn_2025h1 VALUES LESS THAN (DATE '2025-07-01') )
ENABLE ROW MOVEMENT;

-- Reference-partitioned legs (inherit txn_header partitioning through the FK)
CREATE SEQUENCE seq_txn_leg START WITH 1000000 CACHE 1000;
CREATE TABLE txn_leg (
  txn_leg_id      NUMBER(18) DEFAULT seq_txn_leg.NEXTVAL NOT NULL,
  txn_header_id   NUMBER(18) NOT NULL,
  leg_no          NUMBER(5) NOT NULL,
  account_id      NUMBER(18),
  gl_account_id   NUMBER(18),
  dr_cr           CHAR(1) NOT NULL,
  amount          NUMBER(20,4) NOT NULL,
  currency_id     NUMBER(18) NOT NULL,
  fx_rate         NUMBER(18,10) DEFAULT 1,
  lcy_amount      NUMBER(20,4),
  balance_after   NUMBER(20,4),
  created_by      VARCHAR2(30 CHAR) DEFAULT USER NOT NULL,
  created_at      TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,
  updated_by      VARCHAR2(30 CHAR),
  updated_at      TIMESTAMP(6),
  row_version     NUMBER(10) DEFAULT 0 NOT NULL,
  CONSTRAINT pk_txn_leg PRIMARY KEY (txn_leg_id),
  CONSTRAINT uk_txn_leg UNIQUE (txn_header_id, leg_no),
  CONSTRAINT ck_txn_leg_drcr CHECK (dr_cr IN ('D','C')),
  CONSTRAINT ck_txn_leg_amt CHECK (amount > 0),
  CONSTRAINT ck_txn_leg_target CHECK ((account_id IS NOT NULL AND gl_account_id IS NULL)
                                   OR (account_id IS NULL AND gl_account_id IS NOT NULL)),
  CONSTRAINT fk_txn_leg_header FOREIGN KEY (txn_header_id) REFERENCES txn_header (txn_header_id) ON DELETE CASCADE
)
PARTITION BY REFERENCE (fk_txn_leg_header)
ENABLE ROW MOVEMENT;

-- Composite range-hash partitioned daily balance history, compressed
CREATE TABLE account_balance_hist (
  account_id       NUMBER(18) NOT NULL,
  balance_date     DATE NOT NULL,
  ledger_balance   NUMBER(20,4) NOT NULL,
  available_balance NUMBER(20,4),
  accrued_interest NUMBER(20,4) DEFAULT 0,
  min_balance_day  NUMBER(20,4),
  max_balance_day  NUMBER(20,4),
  txn_count        NUMBER(10) DEFAULT 0,
  created_by       VARCHAR2(30 CHAR) DEFAULT USER NOT NULL,
  created_at       TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,
  updated_by       VARCHAR2(30 CHAR),
  updated_at       TIMESTAMP(6),
  row_version      NUMBER(10) DEFAULT 0 NOT NULL,
  CONSTRAINT pk_account_balance_hist PRIMARY KEY (account_id, balance_date)
)
COMPRESS
PARTITION BY RANGE (balance_date) SUBPARTITION BY HASH (account_id) SUBPARTITIONS 4
( PARTITION p_bal_2024 VALUES LESS THAN (DATE '2025-01-01'),
  PARTITION p_bal_2025 VALUES LESS THAN (DATE '2026-01-01'),
  PARTITION p_bal_2026 VALUES LESS THAN (DATE '2027-01-01'),
  PARTITION p_bal_max  VALUES LESS THAN (MAXVALUE) );

-- Hash partitioned accruals
CREATE SEQUENCE seq_interest_accrual START WITH 1000 CACHE 500;
CREATE TABLE interest_accrual (
  interest_accrual_id NUMBER(18) DEFAULT seq_interest_accrual.NEXTVAL NOT NULL,
  account_id       NUMBER(18) NOT NULL,
  accrual_date     DATE NOT NULL,
  balance_basis    NUMBER(20,4) NOT NULL,
  rate_applied     NUMBER(12,8) NOT NULL,
  day_count_basis  NUMBER(3) DEFAULT 365 NOT NULL,
  accrued_amount   NUMBER(20,6) NOT NULL,
  cumulative_accrued NUMBER(20,6),
  is_capitalized   CHAR(1) DEFAULT 'N' NOT NULL,
  created_by       VARCHAR2(30 CHAR) DEFAULT USER NOT NULL,
  created_at       TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,
  updated_by       VARCHAR2(30 CHAR),
  updated_at       TIMESTAMP(6),
  row_version      NUMBER(10) DEFAULT 0 NOT NULL,
  CONSTRAINT pk_interest_accrual PRIMARY KEY (interest_accrual_id),
  CONSTRAINT uk_interest_accrual UNIQUE (account_id, accrual_date),
  CONSTRAINT ck_interest_accrual_cap CHECK (is_capitalized IN ('Y','N')),
  CONSTRAINT ck_interest_accrual_dcb CHECK (day_count_basis IN (360, 365, 366))
)
PARTITION BY HASH (account_id) PARTITIONS 8;

-- List partitioned (with DEFAULT) card authorisations, composite list-range
CREATE SEQUENCE seq_card_authorization START WITH 1000 CACHE 1000;
CREATE TABLE card_authorization (
  card_authorization_id NUMBER(18) DEFAULT seq_card_authorization.NEXTVAL NOT NULL,
  card_id          NUMBER(18) NOT NULL,
  merchant_terminal_id NUMBER(18),
  auth_code        VARCHAR2(6),
  stan             VARCHAR2(12),
  rrn              VARCHAR2(12),
  auth_ts          TIMESTAMP(6) WITH TIME ZONE NOT NULL,
  auth_date        DATE NOT NULL,
  channel          VARCHAR2(12) NOT NULL,
  amount           NUMBER(20,4) NOT NULL,
  currency_id      NUMBER(18) NOT NULL,
  response_code    CHAR(2) NOT NULL,
  is_approved      CHAR(1) GENERATED ALWAYS AS (CASE WHEN response_code = '00' THEN 'Y' ELSE 'N' END) VIRTUAL,
  emv_data         RAW(512),
  risk_score       BINARY_FLOAT,
  iso_message      CLOB,
  created_by       VARCHAR2(30 CHAR) DEFAULT USER NOT NULL,
  created_at       TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,
  updated_by       VARCHAR2(30 CHAR),
  updated_at       TIMESTAMP(6),
  row_version      NUMBER(10) DEFAULT 0 NOT NULL,
  CONSTRAINT pk_card_authorization PRIMARY KEY (card_authorization_id),
  CONSTRAINT ck_card_auth_channel CHECK (channel IN ('ATM','POS','ECOM','CONTACTLESS','MOTO'))
)
PARTITION BY LIST (channel) SUBPARTITION BY RANGE (auth_date)
SUBPARTITION TEMPLATE (
  SUBPARTITION sp_2025 VALUES LESS THAN (DATE '2026-01-01'),
  SUBPARTITION sp_max  VALUES LESS THAN (MAXVALUE) )
( PARTITION p_atm  VALUES ('ATM'),
  PARTITION p_pos  VALUES ('POS', 'CONTACTLESS'),
  PARTITION p_ecom VALUES ('ECOM', 'MOTO'),
  PARTITION p_other VALUES (DEFAULT) );

-- Interval partitioned (daily) audit log with automatic list? no: daily interval
CREATE SEQUENCE seq_audit_log START WITH 1 CACHE 1000;
CREATE TABLE audit_log (
  audit_log_id     NUMBER(18) DEFAULT seq_audit_log.NEXTVAL NOT NULL,
  event_ts         TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,
  event_type       VARCHAR2(40 CHAR) NOT NULL,
  actor            VARCHAR2(60 CHAR) DEFAULT USER NOT NULL,
  object_name      VARCHAR2(128 CHAR),
  object_key       VARCHAR2(200 CHAR),
  session_info     VARCHAR2(400 CHAR),
  ip_address       VARCHAR2(45),
  details          CLOB,
  details_hash     RAW(32),
  CONSTRAINT pk_audit_log PRIMARY KEY (audit_log_id, event_ts),
  CONSTRAINT ck_audit_log_details CHECK (details IS JSON)
)
PARTITION BY RANGE (event_ts) INTERVAL (NUMTODSINTERVAL(1, 'DAY'))
( PARTITION p_audit_start VALUES LESS THAN (TIMESTAMP '2025-01-01 00:00:00') );

-- Automatic list partitioning (12.2+) by API client
CREATE SEQUENCE seq_api_call_log START WITH 1 CACHE 1000;
CREATE TABLE api_call_log (
  api_call_log_id  NUMBER(18) DEFAULT seq_api_call_log.NEXTVAL NOT NULL,
  client_code      VARCHAR2(64) NOT NULL,
  endpoint         VARCHAR2(400 CHAR) NOT NULL,
  http_method      VARCHAR2(8) NOT NULL,
  http_status      NUMBER(3),
  request_ts       TIMESTAMP(6) WITH TIME ZONE NOT NULL,
  latency          INTERVAL DAY(0) TO SECOND(6),
  request_body     CLOB,
  response_body    CLOB,
  correlation_id   RAW(16) DEFAULT SYS_GUID() NOT NULL,
  CONSTRAINT pk_api_call_log PRIMARY KEY (api_call_log_id),
  CONSTRAINT ck_api_call_method CHECK (http_method IN ('GET','POST','PUT','PATCH','DELETE')),
  CONSTRAINT ck_api_call_req CHECK (request_body IS JSON),
  CONSTRAINT ck_api_call_resp CHECK (response_body IS JSON)
)
PARTITION BY LIST (client_code) AUTOMATIC
( PARTITION p_internal VALUES ('INTERNAL') );

-- Range partitioned FX rates with a global partitioned index later
CREATE SEQUENCE seq_exchange_rate START WITH 1000 CACHE 100;
CREATE TABLE exchange_rate (
  exchange_rate_id NUMBER(18) DEFAULT seq_exchange_rate.NEXTVAL NOT NULL,
  from_currency_id NUMBER(18) NOT NULL,
  to_currency_id   NUMBER(18) NOT NULL,
  rate_date        DATE NOT NULL,
  rate_type        VARCHAR2(10) DEFAULT 'MID' NOT NULL,
  rate_value       NUMBER(18,10) NOT NULL,
  inverse_rate     NUMBER(18,10) GENERATED ALWAYS AS (ROUND(1 / rate_value, 10)) VIRTUAL,
  source_system    VARCHAR2(20),
  created_by       VARCHAR2(30 CHAR) DEFAULT USER NOT NULL,
  created_at       TIMESTAMP(6) DEFAULT SYSTIMESTAMP NOT NULL,
  updated_by       VARCHAR2(30 CHAR),
  updated_at       TIMESTAMP(6),
  row_version      NUMBER(10) DEFAULT 0 NOT NULL,
  CONSTRAINT pk_exchange_rate PRIMARY KEY (exchange_rate_id),
  CONSTRAINT uk_exchange_rate UNIQUE (from_currency_id, to_currency_id, rate_date, rate_type),
  CONSTRAINT ck_exchange_rate_type CHECK (rate_type IN ('BUY','SELL','MID','TT','CASH')),
  CONSTRAINT ck_exchange_rate_pos CHECK (rate_value > 0),
  CONSTRAINT ck_exchange_rate_pair CHECK (from_currency_id <> to_currency_id)
)
PARTITION BY RANGE (rate_date)
( PARTITION p_fx_2024 VALUES LESS THAN (DATE '2025-01-01'),
  PARTITION p_fx_2025 VALUES LESS THAN (DATE '2026-01-01'),
  PARTITION p_fx_max  VALUES LESS THAN (MAXVALUE) );

-- Index-organised tables
CREATE TABLE account_lookup_iot (
  account_no   VARCHAR2(34 CHAR) NOT NULL,
  account_id   NUMBER(18) NOT NULL,
  customer_id  NUMBER(18) NOT NULL,
  branch_code  VARCHAR2(10 CHAR),
  CONSTRAINT pk_account_lookup_iot PRIMARY KEY (account_no)
) ORGANIZATION INDEX PCTTHRESHOLD 20 OVERFLOW;

CREATE TABLE currency_pair_iot (
  base_ccy   CHAR(3) NOT NULL,
  quote_ccy  CHAR(3) NOT NULL,
  spot_days  NUMBER(2) DEFAULT 2 NOT NULL,
  pip_size   NUMBER(12,10),
  CONSTRAINT pk_currency_pair_iot PRIMARY KEY (base_ccy, quote_ccy)
) ORGANIZATION INDEX;

-- Index cluster: branch cash position tables stored together
CREATE CLUSTER branch_cash_cluster (branch_id NUMBER(18)) SIZE 1024;
CREATE INDEX ix_branch_cash_cluster ON CLUSTER branch_cash_cluster;
CREATE TABLE branch_cash_position (
  branch_id     NUMBER(18) NOT NULL,
  position_date DATE NOT NULL,
  currency_id   NUMBER(18) NOT NULL,
  opening_cash  NUMBER(20,4),
  cash_in       NUMBER(20,4),
  cash_out      NUMBER(20,4),
  closing_cash  NUMBER(20,4),
  CONSTRAINT pk_branch_cash_position PRIMARY KEY (branch_id, position_date, currency_id)
) CLUSTER branch_cash_cluster (branch_id);
CREATE TABLE branch_vault_denomination (
  branch_id     NUMBER(18) NOT NULL,
  denomination  NUMBER(10,2) NOT NULL,
  note_count    NUMBER(10) DEFAULT 0 NOT NULL,
  soiled_count  NUMBER(10) DEFAULT 0,
  CONSTRAINT pk_branch_vault_denom PRIMARY KEY (branch_id, denomination)
) CLUSTER branch_cash_cluster (branch_id);

-- Hash cluster for fast product-parameter lookups
CREATE CLUSTER rate_card_cluster (rate_card_code VARCHAR2(20)) SIZE 512 HASHKEYS 1000;
CREATE TABLE rate_card (
  rate_card_code VARCHAR2(20) NOT NULL,
  tenor_from     NUMBER(5) NOT NULL,
  tenor_to       NUMBER(5) NOT NULL,
  rate           NUMBER(12,8) NOT NULL,
  senior_bonus   NUMBER(12,8) DEFAULT 0,
  CONSTRAINT pk_rate_card PRIMARY KEY (rate_card_code, tenor_from)
) CLUSTER rate_card_cluster (rate_card_code);

-- Global temporary tables
CREATE GLOBAL TEMPORARY TABLE gtt_posting_stage (
  stage_seq      NUMBER(10) NOT NULL,
  account_id     NUMBER(18),
  gl_account_id  NUMBER(18),
  dr_cr          CHAR(1) NOT NULL,
  amount         NUMBER(20,4) NOT NULL,
  currency_id    NUMBER(18) NOT NULL,
  narrative      VARCHAR2(400 CHAR)
) ON COMMIT DELETE ROWS;

CREATE GLOBAL TEMPORARY TABLE gtt_report_work (
  report_key     VARCHAR2(60) NOT NULL,
  dim1           VARCHAR2(100),
  dim2           VARCHAR2(100),
  measure1       NUMBER,
  measure2       NUMBER,
  payload        CLOB
) ON COMMIT PRESERVE ROWS;

-- Private temporary tables are session-only (18c+) and cannot be persisted, so they appear in PL/SQL only.

-- Object table with OIDs, and a table of the type hierarchy
CREATE TABLE party_registry OF party_t (
  CONSTRAINT pk_party_registry PRIMARY KEY (party_ref)
) OBJECT IDENTIFIER IS PRIMARY KEY;

CREATE TABLE party_snapshot (
  snapshot_id   NUMBER(18) GENERATED ALWAYS AS IDENTITY NOT NULL,
  captured_on   DATE DEFAULT SYSDATE NOT NULL,
  party_obj     party_t,
  party_link    REF party_t SCOPE IS party_registry,
  CONSTRAINT pk_party_snapshot PRIMARY KEY (snapshot_id)
);

-- Nested-table and varray columns
CREATE TABLE customer_profile (
  customer_id     NUMBER(18) NOT NULL,
  interest_tags   tag_list_t,
  risk_factors    risk_factor_list_t,
  contact_phones  phone_list_t,
  attributes      kv_list_t,
  CONSTRAINT pk_customer_profile PRIMARY KEY (customer_id)
)
NESTED TABLE interest_tags STORE AS customer_profile_tags_nt
NESTED TABLE risk_factors STORE AS customer_profile_risk_nt
NESTED TABLE attributes STORE AS customer_profile_attr_nt;

-- Legacy types: LONG, LONG RAW, ROWID, UROWID, FLOAT, BINARY_*, NCHAR
CREATE TABLE legacy_account_memo (
  memo_id       NUMBER(18) NOT NULL,
  account_no    VARCHAR2(34 CHAR) NOT NULL,
  memo_text     LONG,
  source_rowid  ROWID,
  source_urowid UROWID(4000),
  memo_flag     NCHAR(1) DEFAULT N'N',
  CONSTRAINT pk_legacy_account_memo PRIMARY KEY (memo_id)
);

CREATE TABLE legacy_signature_image (
  image_id      NUMBER(18) NOT NULL,
  account_no    VARCHAR2(34 CHAR) NOT NULL,
  image_data    LONG RAW,
  CONSTRAINT pk_legacy_signature_image PRIMARY KEY (image_id)
);

CREATE TABLE numeric_type_showcase (
  showcase_id     NUMBER(18) GENERATED ALWAYS AS IDENTITY (START WITH 1 INCREMENT BY 1) NOT NULL,
  n_plain         NUMBER,
  n_int           INTEGER,
  n_smallint      SMALLINT,
  n_decimal       DECIMAL(18,4),
  n_numeric       NUMERIC(12,2),
  n_neg_scale     NUMBER(10,-2),
  n_float         FLOAT,
  n_float_binary  FLOAT(63),
  n_real          REAL,
  n_double        DOUBLE PRECISION,
  n_bin_float     BINARY_FLOAT,
  n_bin_double    BINARY_DOUBLE,
  c_char_byte     CHAR(10 BYTE),
  c_nchar         NCHAR(10),
  c_varchar       VARCHAR(100),
  c_nvarchar      NVARCHAR2(100),
  c_char_varying  CHARACTER VARYING(50),
  r_raw           RAW(2000),
  t_date          DATE,
  t_ts0           TIMESTAMP(0),
  t_ts9           TIMESTAMP(9),
  t_tstz          TIMESTAMP(3) WITH TIME ZONE,
  t_tsltz         TIMESTAMP WITH LOCAL TIME ZONE,
  i_ym            INTERVAL YEAR(9) TO MONTH,
  i_ds            INTERVAL DAY(9) TO SECOND(9),
  j_json_text     VARCHAR2(4000) CONSTRAINT ck_showcase_json CHECK (j_json_text IS JSON (STRICT)),
  x_xml           XMLTYPE,
  l_clob          CLOB,
  l_nclob         NCLOB,
  l_blob          BLOB,
  l_bfile         BFILE,
  g_geom          MDSYS.SDO_GEOMETRY,
  u_any           SYS.ANYDATA,
  CONSTRAINT pk_numeric_type_showcase PRIMARY KEY (showcase_id)
)
XMLTYPE COLUMN x_xml STORE AS SECUREFILE BINARY XML
LOB (l_blob) STORE AS SECUREFILE (DEDUPLICATE COMPRESS MEDIUM);

-- External table over a CSV rate feed (directory created in 13_misc.sql is not
-- available yet, so it is created here)
CREATE OR REPLACE DIRECTORY bank_feed_dir AS 'D:\Oracle\app\oracle\admin\migret\dpdump';
CREATE TABLE ext_fx_rate_feed (
  feed_date      VARCHAR2(10),
  from_ccy       VARCHAR2(3),
  to_ccy         VARCHAR2(3),
  mid_rate       VARCHAR2(30)
)
ORGANIZATION EXTERNAL (
  TYPE ORACLE_LOADER
  DEFAULT DIRECTORY bank_feed_dir
  ACCESS PARAMETERS (
    RECORDS DELIMITED BY NEWLINE
    SKIP 1
    FIELDS TERMINATED BY ',' OPTIONALLY ENCLOSED BY '"'
    MISSING FIELD VALUES ARE NULL
  )
  LOCATION ('fx_rates.csv')
)
REJECT LIMIT UNLIMITED;

-- Read-only reference table and a table with a deferrable self-reference
CREATE TABLE regulatory_code_book (
  code_book_id  NUMBER(18) NOT NULL,
  regulator     VARCHAR2(20) NOT NULL,
  code          VARCHAR2(30) NOT NULL,
  description   VARCHAR2(400 CHAR),
  parent_code_book_id NUMBER(18),
  CONSTRAINT pk_regulatory_code_book PRIMARY KEY (code_book_id),
  CONSTRAINT uk_regulatory_code_book UNIQUE (regulator, code),
  CONSTRAINT fk_regulatory_code_book_parent FOREIGN KEY (parent_code_book_id)
    REFERENCES regulatory_code_book (code_book_id) DEFERRABLE INITIALLY IMMEDIATE
);
ALTER TABLE regulatory_code_book READ ONLY;

-- Columns named with PostgreSQL reserved words (legal in Oracle)
CREATE TABLE report_paging_config (
  config_id     NUMBER(18) NOT NULL,
  "LIMIT"       NUMBER(10) DEFAULT 100 NOT NULL,
  "OFFSET"      NUMBER(10) DEFAULT 0 NOT NULL,
  analyse       VARCHAR2(10),
  window        VARCHAR2(20),
  CONSTRAINT pk_report_paging_config PRIMARY KEY (config_id)
);

-- DML error-logging table (LOG ERRORS INTO)
BEGIN
  DBMS_ERRLOG.CREATE_ERROR_LOG(dml_table_name => 'EXCHANGE_RATE', err_log_table_name => 'ERR$_EXCHANGE_RATE');
END;
/

-- Foreign keys from hand-written tables
ALTER TABLE txn_header ADD CONSTRAINT fk_txn_header_batch FOREIGN KEY (txn_batch_id) REFERENCES txn_batch (txn_batch_id);
ALTER TABLE txn_header ADD CONSTRAINT fk_txn_header_code FOREIGN KEY (txn_code_id) REFERENCES txn_code (txn_code_id);
ALTER TABLE txn_header ADD CONSTRAINT fk_txn_header_branch FOREIGN KEY (branch_id) REFERENCES branch (branch_id);
ALTER TABLE txn_header ADD CONSTRAINT fk_txn_header_channel FOREIGN KEY (channel_id) REFERENCES channel (channel_id);
ALTER TABLE txn_header ADD CONSTRAINT fk_txn_header_ccy FOREIGN KEY (currency_id) REFERENCES currency (currency_id);
ALTER TABLE txn_leg ADD CONSTRAINT fk_txn_leg_account FOREIGN KEY (account_id) REFERENCES account (account_id);
ALTER TABLE txn_leg ADD CONSTRAINT fk_txn_leg_gl FOREIGN KEY (gl_account_id) REFERENCES gl_account (gl_account_id);
ALTER TABLE txn_leg ADD CONSTRAINT fk_txn_leg_ccy FOREIGN KEY (currency_id) REFERENCES currency (currency_id);
ALTER TABLE account_balance_hist ADD CONSTRAINT fk_abh_account FOREIGN KEY (account_id) REFERENCES account (account_id);
ALTER TABLE interest_accrual ADD CONSTRAINT fk_interest_accrual_account FOREIGN KEY (account_id) REFERENCES account (account_id);
ALTER TABLE card_authorization ADD CONSTRAINT fk_card_auth_card FOREIGN KEY (card_id) REFERENCES card (card_id);
ALTER TABLE card_authorization ADD CONSTRAINT fk_card_auth_terminal FOREIGN KEY (merchant_terminal_id) REFERENCES merchant_terminal (merchant_terminal_id);
ALTER TABLE card_authorization ADD CONSTRAINT fk_card_auth_ccy FOREIGN KEY (currency_id) REFERENCES currency (currency_id);
ALTER TABLE exchange_rate ADD CONSTRAINT fk_exchange_rate_from FOREIGN KEY (from_currency_id) REFERENCES currency (currency_id);
ALTER TABLE exchange_rate ADD CONSTRAINT fk_exchange_rate_to FOREIGN KEY (to_currency_id) REFERENCES currency (currency_id);
ALTER TABLE account_lookup_iot ADD CONSTRAINT fk_account_lookup_account FOREIGN KEY (account_id) REFERENCES account (account_id) ON DELETE CASCADE;
ALTER TABLE branch_cash_position ADD CONSTRAINT fk_branch_cash_branch FOREIGN KEY (branch_id) REFERENCES branch (branch_id);
ALTER TABLE branch_cash_position ADD CONSTRAINT fk_branch_cash_ccy FOREIGN KEY (currency_id) REFERENCES currency (currency_id);
ALTER TABLE branch_vault_denomination ADD CONSTRAINT fk_branch_vault_branch FOREIGN KEY (branch_id) REFERENCES branch (branch_id);
ALTER TABLE customer_profile ADD CONSTRAINT fk_customer_profile_cust FOREIGN KEY (customer_id) REFERENCES customer (customer_id) ON DELETE CASCADE;

-- Partitioned and special indexes
CREATE INDEX ix_txn_header_value_date ON txn_header (value_date) LOCAL;
CREATE INDEX ix_txn_header_branch ON txn_header (branch_id, posting_date) LOCAL COMPRESS 1;
CREATE BITMAP INDEX bx_txn_header_status ON txn_header (txn_status) LOCAL;
CREATE INDEX ix_txn_header_ext ON txn_header (external_ref);
CREATE INDEX ix_txn_leg_account ON txn_leg (account_id, txn_header_id) LOCAL;
CREATE INDEX ix_card_auth_card ON card_authorization (card_id, auth_ts) LOCAL;
CREATE INDEX ix_card_auth_rrn ON card_authorization (rrn) REVERSE;
CREATE INDEX ix_exchange_rate_date ON exchange_rate (rate_date, from_currency_id)
  GLOBAL PARTITION BY RANGE (rate_date)
  ( PARTITION gp_fx_2025 VALUES LESS THAN (DATE '2026-01-01'),
    PARTITION gp_fx_max VALUES LESS THAN (MAXVALUE) );
CREATE INDEX ix_api_call_log_ts ON api_call_log (request_ts) LOCAL;
CREATE INDEX ix_audit_log_object ON audit_log (object_name, object_key) LOCAL;
CREATE UNIQUE INDEX ux_interest_accrual_open ON interest_accrual (CASE WHEN is_capitalized = 'N' THEN account_id END,
                                                                  CASE WHEN is_capitalized = 'N' THEN accrual_date END);
CREATE INDEX ix_party_registry_name ON party_registry (display_name);
CREATE INDEX ix_customer_profile_tags ON customer_profile_tags_nt (column_value);
