-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  02_ddl_tables.sql                                                         ║
-- ║                                                                            ║
-- ║  16 tables modelled on the TPC-DS schema (decision-support benchmark).     ║
-- ║  Includes Oracle-specific features that DBMigrateAIPro converts in the     ║
-- ║  demo: range + list partitioning, XMLTYPE, CLOB, FK chains, check          ║
-- ║  constraints, identity columns, sequence-backed inserts.                   ║
-- ║                                                                            ║
-- ║  Indexes are NOT created here — they live in 03_ddl_indexes.sql and run    ║
-- ║  AFTER bulk load (orders of magnitude faster than incremental indexing).   ║
-- ║                                                                            ║
-- ║  Run AS demo_src.                                                          ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

SET ECHO ON
SET FEEDBACK ON
SET SERVEROUTPUT ON SIZE 1000000

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  Sequences (3) — used by triggers and audit
PROMPT ─────────────────────────────────────────────────────────────────────────

CREATE SEQUENCE seq_audit_id    START WITH 1 INCREMENT BY 1 CACHE 100 NOORDER NOCYCLE;
CREATE SEQUENCE seq_alert_id    START WITH 1 INCREMENT BY 1 CACHE 100 NOORDER NOCYCLE;
CREATE SEQUENCE seq_customer_id START WITH 1000000 INCREMENT BY 1 CACHE 1000 NOORDER NOCYCLE;

-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  DIMENSION TABLES (small, ~few MB each)                                    ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  date_dim — calendar dimension (~73k rows)
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE date_dim (
  d_date_sk          NUMBER(10)   NOT NULL,
  d_date_id          CHAR(16)     NOT NULL,
  d_date             DATE,
  d_month_seq        NUMBER(10),
  d_week_seq         NUMBER(10),
  d_quarter_seq      NUMBER(10),
  d_year             NUMBER(4),
  d_dow              NUMBER(1),
  d_moy              NUMBER(2),
  d_dom              NUMBER(2),
  d_qoy              NUMBER(1),
  d_fy_year          NUMBER(4),
  d_fy_quarter_seq   NUMBER(10),
  d_fy_week_seq      NUMBER(10),
  d_day_name         VARCHAR2(9),
  d_quarter_name     VARCHAR2(6),
  d_holiday          CHAR(1),
  d_weekend          CHAR(1),
  d_following_holiday CHAR(1),
  d_first_dom        NUMBER(10),
  d_last_dom         NUMBER(10),
  CONSTRAINT pk_date_dim PRIMARY KEY (d_date_sk)
) TABLESPACE demo_data_tbs;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  time_dim — time-of-day dimension (~86k rows, one per second)
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE time_dim (
  t_time_sk    NUMBER(10) NOT NULL,
  t_time_id    CHAR(16)   NOT NULL,
  t_time       NUMBER(10),
  t_hour       NUMBER(2),
  t_minute     NUMBER(2),
  t_second     NUMBER(2),
  t_am_pm      CHAR(2),
  t_shift      CHAR(20),
  t_sub_shift  CHAR(20),
  t_meal_time  CHAR(20),
  CONSTRAINT pk_time_dim PRIMARY KEY (t_time_sk)
) TABLESPACE demo_data_tbs;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  customer_address — ~250k rows
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE customer_address (
  ca_address_sk     NUMBER(10) NOT NULL,
  ca_address_id     CHAR(16)   NOT NULL,
  ca_street_number  CHAR(10),
  ca_street_name    VARCHAR2(60),
  ca_street_type    CHAR(15),
  ca_suite_number   CHAR(10),
  ca_city           VARCHAR2(60),
  ca_county         VARCHAR2(30),
  ca_state          CHAR(2),
  ca_zip            CHAR(10),
  ca_country        VARCHAR2(20),
  ca_gmt_offset     NUMBER(5,2),
  ca_location_type  CHAR(20),
  CONSTRAINT pk_customer_address PRIMARY KEY (ca_address_sk)
) TABLESPACE demo_data_tbs;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  customer_demographics — ~1.9M rows
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE customer_demographics (
  cd_demo_sk            NUMBER(10) NOT NULL,
  cd_gender             CHAR(1),
  cd_marital_status     CHAR(1),
  cd_education_status   CHAR(20),
  cd_purchase_estimate  NUMBER(10),
  cd_credit_rating      CHAR(10),
  cd_dep_count          NUMBER(2),
  cd_dep_employed_count NUMBER(2),
  cd_dep_college_count  NUMBER(2),
  CONSTRAINT pk_customer_demographics PRIMARY KEY (cd_demo_sk)
) TABLESPACE demo_data_tbs;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  customer — ~500k rows
PROMPT     LIST-PARTITIONED by c_birth_country (top 5 countries get their own
PROMPT     partition; everything else falls through to p_other).
PROMPT     XMLTYPE column 'c_preferences_xml' is the demo's XMLTYPE → JSONB
PROMPT     test case.
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE customer (
  c_customer_sk         NUMBER(10) NOT NULL,
  c_customer_id         CHAR(16)   NOT NULL,
  c_current_cdemo_sk    NUMBER(10),
  c_current_hdemo_sk    NUMBER(10),
  c_current_addr_sk     NUMBER(10),
  c_first_shipto_date_sk NUMBER(10),
  c_first_sales_date_sk NUMBER(10),
  c_salutation          CHAR(10),
  c_first_name          VARCHAR2(20),
  c_last_name           VARCHAR2(30),
  c_preferred_cust_flag CHAR(1),
  c_birth_day           NUMBER(2),
  c_birth_month         NUMBER(2),
  c_birth_year          NUMBER(4),
  c_birth_country       VARCHAR2(20) NOT NULL,
  c_login               VARCHAR2(13),
  c_email_address       VARCHAR2(50),
  c_last_review_date_sk NUMBER(10),
  c_preferences_xml     XMLTYPE,                                  -- XMLTYPE demo
  CONSTRAINT pk_customer       PRIMARY KEY (c_customer_sk),
  CONSTRAINT fk_customer_addr  FOREIGN KEY (c_current_addr_sk)  REFERENCES customer_address(ca_address_sk),
  CONSTRAINT fk_customer_cdemo FOREIGN KEY (c_current_cdemo_sk) REFERENCES customer_demographics(cd_demo_sk),
  CONSTRAINT chk_customer_birth_year CHECK (c_birth_year BETWEEN 1900 AND 2010)
)
  TABLESPACE demo_data_tbs
  PARTITION BY LIST (c_birth_country) (
    PARTITION p_us      VALUES ('UNITED STATES'),
    PARTITION p_uk      VALUES ('UNITED KINGDOM'),
    PARTITION p_de      VALUES ('GERMANY'),
    PARTITION p_fr      VALUES ('FRANCE'),
    PARTITION p_in      VALUES ('INDIA'),
    PARTITION p_other   VALUES (DEFAULT)
  );

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  item — ~50k rows. CLOB column for the type-mapping demo.
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE item (
  i_item_sk           NUMBER(10) NOT NULL,
  i_item_id           CHAR(16)   NOT NULL,
  i_rec_start_date    DATE,
  i_rec_end_date      DATE,
  i_item_desc         VARCHAR2(200),
  i_long_description  CLOB,                                       -- CLOB demo
  i_current_price     NUMBER(7,2),
  i_wholesale_cost    NUMBER(7,2),
  i_brand_id          NUMBER(10),
  i_brand             CHAR(50),
  i_class_id          NUMBER(10),
  i_class             CHAR(50),
  i_category_id       NUMBER(10),
  i_category          CHAR(50),
  i_manufact_id       NUMBER(10),
  i_manufact          CHAR(50),
  i_size              CHAR(20),
  i_formulation       CHAR(20),
  i_color             CHAR(20),
  i_units             CHAR(10),
  i_container         CHAR(10),
  i_manager_id        NUMBER(10),
  i_product_name      CHAR(50),
  CONSTRAINT pk_item PRIMARY KEY (i_item_sk),
  CONSTRAINT chk_item_price CHECK (i_current_price >= 0 AND i_wholesale_cost >= 0)
) TABLESPACE demo_data_tbs LOB (i_long_description) STORE AS SECUREFILE;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  store — ~500 rows
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE store (
  s_store_sk          NUMBER(10) NOT NULL,
  s_store_id          CHAR(16)   NOT NULL,
  s_rec_start_date    DATE,
  s_rec_end_date      DATE,
  s_closed_date_sk    NUMBER(10),
  s_store_name        VARCHAR2(50),
  s_number_employees  NUMBER(10),
  s_floor_space       NUMBER(10),
  s_hours             CHAR(20),
  s_manager           VARCHAR2(40),
  s_market_id         NUMBER(10),
  s_geography_class   VARCHAR2(100),
  s_market_desc       VARCHAR2(100),
  s_market_manager    VARCHAR2(40),
  s_division_id       NUMBER(10),
  s_division_name     VARCHAR2(50),
  s_company_id        NUMBER(10),
  s_company_name      VARCHAR2(50),
  s_street_number     VARCHAR2(10),
  s_street_name       VARCHAR2(60),
  s_street_type       CHAR(15),
  s_suite_number      CHAR(10),
  s_city              VARCHAR2(60),
  s_county            VARCHAR2(30),
  s_state             CHAR(2),
  s_zip               CHAR(10),
  s_country           VARCHAR2(20),
  s_gmt_offset        NUMBER(5,2),
  s_tax_precentage    NUMBER(5,2),
  CONSTRAINT pk_store PRIMARY KEY (s_store_sk)
) TABLESPACE demo_data_tbs;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  warehouse — ~20 rows
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE warehouse (
  w_warehouse_sk      NUMBER(10) NOT NULL,
  w_warehouse_id      CHAR(16)   NOT NULL,
  w_warehouse_name    VARCHAR2(20),
  w_warehouse_sq_ft   NUMBER(10),
  w_street_number     CHAR(10),
  w_street_name       VARCHAR2(60),
  w_street_type       CHAR(15),
  w_suite_number      CHAR(10),
  w_city              VARCHAR2(60),
  w_county            VARCHAR2(30),
  w_state             CHAR(2),
  w_zip               CHAR(10),
  w_country           VARCHAR2(20),
  w_gmt_offset        NUMBER(5,2),
  CONSTRAINT pk_warehouse PRIMARY KEY (w_warehouse_sk)
) TABLESPACE demo_data_tbs;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  promotion — ~1k rows
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE promotion (
  p_promo_sk          NUMBER(10) NOT NULL,
  p_promo_id          CHAR(16)   NOT NULL,
  p_start_date_sk     NUMBER(10),
  p_end_date_sk       NUMBER(10),
  p_item_sk           NUMBER(10),
  p_cost              NUMBER(15,2),
  p_response_target   NUMBER(10),
  p_promo_name        CHAR(50),
  p_channel_dmail     CHAR(1),
  p_channel_email     CHAR(1),
  p_channel_catalog   CHAR(1),
  p_channel_tv        CHAR(1),
  p_channel_radio     CHAR(1),
  p_channel_press     CHAR(1),
  p_channel_event     CHAR(1),
  p_channel_demo      CHAR(1),
  p_channel_details   VARCHAR2(100),
  p_purpose           CHAR(15),
  p_discount_active   CHAR(1),
  CONSTRAINT pk_promotion PRIMARY KEY (p_promo_sk),
  CONSTRAINT fk_promo_item FOREIGN KEY (p_item_sk) REFERENCES item(i_item_sk)
) TABLESPACE demo_data_tbs;

-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  FACT TABLES (large, ~50 GB total)                                         ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  store_sales — ~144M rows, ~24 GB
PROMPT     RANGE-PARTITIONED by ss_sold_date_sk (one partition per month over
PROMPT     5 years, 2020-01 through 2024-12). 60 partitions total.
PROMPT     This is the demo's hero "look at the tool convert Oracle partition
PROMPT     syntax to PG declarative partitioning" moment.
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE store_sales (
  ss_sold_date_sk      NUMBER(10),
  ss_sold_time_sk      NUMBER(10),
  ss_item_sk           NUMBER(10) NOT NULL,
  ss_customer_sk       NUMBER(10),
  ss_cdemo_sk          NUMBER(10),
  ss_hdemo_sk          NUMBER(10),
  ss_addr_sk           NUMBER(10),
  ss_store_sk          NUMBER(10),
  ss_promo_sk          NUMBER(10),
  ss_ticket_number     NUMBER(10) NOT NULL,
  ss_quantity          NUMBER(10),
  ss_wholesale_cost    NUMBER(7,2),
  ss_list_price        NUMBER(7,2),
  ss_sales_price       NUMBER(7,2),
  ss_ext_discount_amt  NUMBER(7,2),
  ss_ext_sales_price   NUMBER(7,2),
  ss_ext_wholesale_cost NUMBER(7,2),
  ss_ext_list_price    NUMBER(7,2),
  ss_ext_tax           NUMBER(7,2),
  ss_coupon_amt        NUMBER(7,2),
  ss_net_paid          NUMBER(7,2),
  ss_net_paid_inc_tax  NUMBER(7,2),
  ss_net_profit        NUMBER(7,2),
  CONSTRAINT pk_store_sales PRIMARY KEY (ss_item_sk, ss_ticket_number)
)
  TABLESPACE demo_data_tbs
  PARTITION BY RANGE (ss_sold_date_sk) (
    -- Date surrogate keys: ss_sold_date_sk = days since 1900-01-01.
    -- 2020-01-01 = 43831, 2020-02-01 = 43862, ... 2025-01-01 = 45658
    PARTITION p_2020_01 VALUES LESS THAN (43862),
    PARTITION p_2020_02 VALUES LESS THAN (43891),
    PARTITION p_2020_03 VALUES LESS THAN (43922),
    PARTITION p_2020_04 VALUES LESS THAN (43952),
    PARTITION p_2020_05 VALUES LESS THAN (43983),
    PARTITION p_2020_06 VALUES LESS THAN (44013),
    PARTITION p_2020_07 VALUES LESS THAN (44044),
    PARTITION p_2020_08 VALUES LESS THAN (44075),
    PARTITION p_2020_09 VALUES LESS THAN (44105),
    PARTITION p_2020_10 VALUES LESS THAN (44136),
    PARTITION p_2020_11 VALUES LESS THAN (44166),
    PARTITION p_2020_12 VALUES LESS THAN (44197),
    PARTITION p_2021_01 VALUES LESS THAN (44228),
    PARTITION p_2021_02 VALUES LESS THAN (44256),
    PARTITION p_2021_03 VALUES LESS THAN (44287),
    PARTITION p_2021_04 VALUES LESS THAN (44317),
    PARTITION p_2021_05 VALUES LESS THAN (44348),
    PARTITION p_2021_06 VALUES LESS THAN (44378),
    PARTITION p_2021_07 VALUES LESS THAN (44409),
    PARTITION p_2021_08 VALUES LESS THAN (44440),
    PARTITION p_2021_09 VALUES LESS THAN (44470),
    PARTITION p_2021_10 VALUES LESS THAN (44501),
    PARTITION p_2021_11 VALUES LESS THAN (44531),
    PARTITION p_2021_12 VALUES LESS THAN (44562),
    PARTITION p_2022_01 VALUES LESS THAN (44593),
    PARTITION p_2022_02 VALUES LESS THAN (44621),
    PARTITION p_2022_03 VALUES LESS THAN (44652),
    PARTITION p_2022_04 VALUES LESS THAN (44682),
    PARTITION p_2022_05 VALUES LESS THAN (44713),
    PARTITION p_2022_06 VALUES LESS THAN (44743),
    PARTITION p_2022_07 VALUES LESS THAN (44774),
    PARTITION p_2022_08 VALUES LESS THAN (44805),
    PARTITION p_2022_09 VALUES LESS THAN (44835),
    PARTITION p_2022_10 VALUES LESS THAN (44866),
    PARTITION p_2022_11 VALUES LESS THAN (44896),
    PARTITION p_2022_12 VALUES LESS THAN (44927),
    PARTITION p_2023_01 VALUES LESS THAN (44958),
    PARTITION p_2023_02 VALUES LESS THAN (44986),
    PARTITION p_2023_03 VALUES LESS THAN (45017),
    PARTITION p_2023_04 VALUES LESS THAN (45047),
    PARTITION p_2023_05 VALUES LESS THAN (45078),
    PARTITION p_2023_06 VALUES LESS THAN (45108),
    PARTITION p_2023_07 VALUES LESS THAN (45139),
    PARTITION p_2023_08 VALUES LESS THAN (45170),
    PARTITION p_2023_09 VALUES LESS THAN (45200),
    PARTITION p_2023_10 VALUES LESS THAN (45231),
    PARTITION p_2023_11 VALUES LESS THAN (45261),
    PARTITION p_2023_12 VALUES LESS THAN (45292),
    PARTITION p_2024_01 VALUES LESS THAN (45323),
    PARTITION p_2024_02 VALUES LESS THAN (45352),
    PARTITION p_2024_03 VALUES LESS THAN (45383),
    PARTITION p_2024_04 VALUES LESS THAN (45413),
    PARTITION p_2024_05 VALUES LESS THAN (45444),
    PARTITION p_2024_06 VALUES LESS THAN (45474),
    PARTITION p_2024_07 VALUES LESS THAN (45505),
    PARTITION p_2024_08 VALUES LESS THAN (45536),
    PARTITION p_2024_09 VALUES LESS THAN (45566),
    PARTITION p_2024_10 VALUES LESS THAN (45597),
    PARTITION p_2024_11 VALUES LESS THAN (45627),
    PARTITION p_2024_12 VALUES LESS THAN (45658),
    PARTITION p_future  VALUES LESS THAN (MAXVALUE)
  );

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  catalog_sales — ~72M rows, ~12 GB (range-partitioned by year for brevity)
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE catalog_sales (
  cs_sold_date_sk        NUMBER(10),
  cs_sold_time_sk        NUMBER(10),
  cs_ship_date_sk        NUMBER(10),
  cs_bill_customer_sk    NUMBER(10),
  cs_bill_cdemo_sk       NUMBER(10),
  cs_bill_hdemo_sk       NUMBER(10),
  cs_bill_addr_sk        NUMBER(10),
  cs_ship_customer_sk    NUMBER(10),
  cs_ship_cdemo_sk       NUMBER(10),
  cs_ship_hdemo_sk       NUMBER(10),
  cs_ship_addr_sk        NUMBER(10),
  cs_call_center_sk      NUMBER(10),
  cs_catalog_page_sk     NUMBER(10),
  cs_ship_mode_sk        NUMBER(10),
  cs_warehouse_sk        NUMBER(10),
  cs_item_sk             NUMBER(10) NOT NULL,
  cs_promo_sk            NUMBER(10),
  cs_order_number        NUMBER(10) NOT NULL,
  cs_quantity            NUMBER(10),
  cs_wholesale_cost      NUMBER(7,2),
  cs_list_price          NUMBER(7,2),
  cs_sales_price         NUMBER(7,2),
  cs_ext_discount_amt    NUMBER(7,2),
  cs_ext_sales_price     NUMBER(7,2),
  cs_ext_wholesale_cost  NUMBER(7,2),
  cs_ext_list_price      NUMBER(7,2),
  cs_ext_tax             NUMBER(7,2),
  cs_coupon_amt          NUMBER(7,2),
  cs_ext_ship_cost       NUMBER(7,2),
  cs_net_paid            NUMBER(7,2),
  cs_net_paid_inc_tax    NUMBER(7,2),
  cs_net_paid_inc_ship   NUMBER(7,2),
  cs_net_paid_inc_ship_tax NUMBER(7,2),
  cs_net_profit          NUMBER(7,2),
  CONSTRAINT pk_catalog_sales PRIMARY KEY (cs_item_sk, cs_order_number)
)
  TABLESPACE demo_data_tbs
  PARTITION BY RANGE (cs_sold_date_sk) (
    PARTITION p_2020 VALUES LESS THAN (44197),
    PARTITION p_2021 VALUES LESS THAN (44562),
    PARTITION p_2022 VALUES LESS THAN (44927),
    PARTITION p_2023 VALUES LESS THAN (45292),
    PARTITION p_2024 VALUES LESS THAN (45658),
    PARTITION p_future VALUES LESS THAN (MAXVALUE)
  );

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  web_sales — ~36M rows, ~6 GB
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE web_sales (
  ws_sold_date_sk         NUMBER(10),
  ws_sold_time_sk         NUMBER(10),
  ws_ship_date_sk         NUMBER(10),
  ws_item_sk              NUMBER(10) NOT NULL,
  ws_bill_customer_sk     NUMBER(10),
  ws_bill_cdemo_sk        NUMBER(10),
  ws_bill_hdemo_sk        NUMBER(10),
  ws_bill_addr_sk         NUMBER(10),
  ws_ship_customer_sk     NUMBER(10),
  ws_ship_cdemo_sk        NUMBER(10),
  ws_ship_hdemo_sk        NUMBER(10),
  ws_ship_addr_sk         NUMBER(10),
  ws_web_page_sk          NUMBER(10),
  ws_web_site_sk          NUMBER(10),
  ws_ship_mode_sk         NUMBER(10),
  ws_warehouse_sk         NUMBER(10),
  ws_promo_sk             NUMBER(10),
  ws_order_number         NUMBER(10) NOT NULL,
  ws_quantity             NUMBER(10),
  ws_wholesale_cost       NUMBER(7,2),
  ws_list_price           NUMBER(7,2),
  ws_sales_price          NUMBER(7,2),
  ws_ext_discount_amt     NUMBER(7,2),
  ws_ext_sales_price      NUMBER(7,2),
  ws_ext_wholesale_cost   NUMBER(7,2),
  ws_ext_list_price       NUMBER(7,2),
  ws_ext_tax              NUMBER(7,2),
  ws_coupon_amt           NUMBER(7,2),
  ws_ext_ship_cost        NUMBER(7,2),
  ws_net_paid             NUMBER(7,2),
  ws_net_paid_inc_tax     NUMBER(7,2),
  ws_net_paid_inc_ship    NUMBER(7,2),
  ws_net_paid_inc_ship_tax NUMBER(7,2),
  ws_net_profit           NUMBER(7,2),
  CONSTRAINT pk_web_sales PRIMARY KEY (ws_item_sk, ws_order_number)
) TABLESPACE demo_data_tbs;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  inventory — ~400M rows, ~5 GB (slim schema, lots of rows)
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE inventory (
  inv_date_sk          NUMBER(10) NOT NULL,
  inv_item_sk          NUMBER(10) NOT NULL,
  inv_warehouse_sk     NUMBER(10) NOT NULL,
  inv_quantity_on_hand NUMBER(10),
  CONSTRAINT pk_inventory PRIMARY KEY (inv_date_sk, inv_item_sk, inv_warehouse_sk)
) TABLESPACE demo_data_tbs;

-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  RETURNS FACTS (smaller — ~3.5 GB total)                                   ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  store_returns — ~14M rows
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE store_returns (
  sr_returned_date_sk     NUMBER(10),
  sr_return_time_sk       NUMBER(10),
  sr_item_sk              NUMBER(10) NOT NULL,
  sr_customer_sk          NUMBER(10),
  sr_cdemo_sk             NUMBER(10),
  sr_hdemo_sk             NUMBER(10),
  sr_addr_sk              NUMBER(10),
  sr_store_sk             NUMBER(10),
  sr_reason_sk            NUMBER(10),
  sr_ticket_number        NUMBER(10) NOT NULL,
  sr_return_quantity      NUMBER(10),
  sr_return_amt           NUMBER(7,2),
  sr_return_tax           NUMBER(7,2),
  sr_return_amt_inc_tax   NUMBER(7,2),
  sr_fee                  NUMBER(7,2),
  sr_return_ship_cost     NUMBER(7,2),
  sr_refunded_cash        NUMBER(7,2),
  sr_reversed_charge      NUMBER(7,2),
  sr_store_credit         NUMBER(7,2),
  sr_net_loss             NUMBER(7,2),
  CONSTRAINT pk_store_returns PRIMARY KEY (sr_item_sk, sr_ticket_number)
) TABLESPACE demo_data_tbs;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  catalog_returns — ~7M rows
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE catalog_returns (
  cr_returned_date_sk     NUMBER(10),
  cr_returned_time_sk     NUMBER(10),
  cr_item_sk              NUMBER(10) NOT NULL,
  cr_refunded_customer_sk NUMBER(10),
  cr_refunded_cdemo_sk    NUMBER(10),
  cr_refunded_hdemo_sk    NUMBER(10),
  cr_refunded_addr_sk     NUMBER(10),
  cr_returning_customer_sk NUMBER(10),
  cr_returning_cdemo_sk   NUMBER(10),
  cr_returning_hdemo_sk   NUMBER(10),
  cr_returning_addr_sk    NUMBER(10),
  cr_call_center_sk       NUMBER(10),
  cr_catalog_page_sk      NUMBER(10),
  cr_ship_mode_sk         NUMBER(10),
  cr_warehouse_sk         NUMBER(10),
  cr_reason_sk            NUMBER(10),
  cr_order_number         NUMBER(10) NOT NULL,
  cr_return_quantity      NUMBER(10),
  cr_return_amount        NUMBER(7,2),
  cr_return_tax           NUMBER(7,2),
  cr_return_amt_inc_tax   NUMBER(7,2),
  cr_fee                  NUMBER(7,2),
  cr_return_ship_cost     NUMBER(7,2),
  cr_refunded_cash        NUMBER(7,2),
  cr_reversed_charge      NUMBER(7,2),
  cr_store_credit         NUMBER(7,2),
  cr_net_loss             NUMBER(7,2),
  CONSTRAINT pk_catalog_returns PRIMARY KEY (cr_item_sk, cr_order_number)
) TABLESPACE demo_data_tbs;

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  web_returns — ~3M rows
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE web_returns (
  wr_returned_date_sk     NUMBER(10),
  wr_returned_time_sk     NUMBER(10),
  wr_item_sk              NUMBER(10) NOT NULL,
  wr_refunded_customer_sk NUMBER(10),
  wr_refunded_cdemo_sk    NUMBER(10),
  wr_refunded_hdemo_sk    NUMBER(10),
  wr_refunded_addr_sk     NUMBER(10),
  wr_returning_customer_sk NUMBER(10),
  wr_returning_cdemo_sk   NUMBER(10),
  wr_returning_hdemo_sk   NUMBER(10),
  wr_returning_addr_sk    NUMBER(10),
  wr_web_page_sk          NUMBER(10),
  wr_reason_sk            NUMBER(10),
  wr_order_number         NUMBER(10) NOT NULL,
  wr_return_quantity      NUMBER(10),
  wr_return_amt           NUMBER(7,2),
  wr_return_tax           NUMBER(7,2),
  wr_return_amt_inc_tax   NUMBER(7,2),
  wr_fee                  NUMBER(7,2),
  wr_return_ship_cost     NUMBER(7,2),
  wr_refunded_cash        NUMBER(7,2),
  wr_reversed_charge      NUMBER(7,2),
  wr_account_credit       NUMBER(7,2),
  wr_net_loss             NUMBER(7,2),
  CONSTRAINT pk_web_returns PRIMARY KEY (wr_item_sk, wr_order_number)
) TABLESPACE demo_data_tbs;

-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  AUDIT TABLE                                                               ║
-- ║  Populated by trg_audit_orders on every store_sales INSERT.                ║
-- ║  Demos: row-level trigger conversion to PG trigger function.               ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  sales_audit — populated by row-level trigger on store_sales
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE sales_audit (
  audit_id         NUMBER(15) NOT NULL,
  audit_timestamp  TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
  audit_user       VARCHAR2(50) DEFAULT USER NOT NULL,
  audit_action     CHAR(1) NOT NULL,                              -- 'I'/'U'/'D'
  ss_ticket_number NUMBER(10),
  ss_item_sk       NUMBER(10),
  ss_net_paid      NUMBER(7,2),
  CONSTRAINT pk_sales_audit PRIMARY KEY (audit_id),
  CONSTRAINT chk_audit_action CHECK (audit_action IN ('I', 'U', 'D'))
) TABLESPACE demo_data_tbs;

-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  ALERTS TABLE                                                              ║
-- ║  Populated by trg_inventory_lo_threshold when stock falls below threshold. ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  inventory_alerts — populated by inventory trigger
PROMPT ─────────────────────────────────────────────────────────────────────────
CREATE TABLE inventory_alerts (
  alert_id         NUMBER(15) NOT NULL,
  alert_timestamp  TIMESTAMP DEFAULT SYSTIMESTAMP NOT NULL,
  inv_item_sk      NUMBER(10) NOT NULL,
  inv_warehouse_sk NUMBER(10) NOT NULL,
  qty_remaining    NUMBER(10) NOT NULL,
  threshold        NUMBER(10) NOT NULL,
  CONSTRAINT pk_inventory_alerts PRIMARY KEY (alert_id)
) TABLESPACE demo_data_tbs;

PROMPT
PROMPT ═════════════════════════════════════════════════════════════════════════
PROMPT  All 16 base tables + 2 audit tables created.
PROMPT
PROMPT  Next steps (in order):
PROMPT    1. Load lookup data:  @sql\07_data_lookup.sql
PROMPT    2. Load fact data:    @sql\08_data_facts\sales_2020_01.sql ...
PROMPT    3. Build indexes:     @sql\03_ddl_indexes.sql
PROMPT    4. Load PL/SQL:       @sql\04_plsql_packages.sql
PROMPT    5. Load triggers:     @sql\05_plsql_triggers.sql
PROMPT    6. Build MV:          @sql\06_mviews.sql
PROMPT    7. Post-load cleanup: @sql\99_post_load.sql
PROMPT ═════════════════════════════════════════════════════════════════════════
