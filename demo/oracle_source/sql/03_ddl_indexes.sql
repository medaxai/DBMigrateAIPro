-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  03_ddl_indexes.sql                                                        ║
-- ║                                                                            ║
-- ║  Indexes are built AFTER the bulk load completes — this is 5-10× faster    ║
-- ║  than incremental indexing during insert.                                  ║
-- ║                                                                            ║
-- ║  Includes the two indexes that drive specific demo moments:                ║
-- ║    • idx_customer_upper_email  — FUNCTION-BASED index (UPPER expr)         ║
-- ║    • idx_sales_promo_bitmap    — BITMAP index (downgraded to B-tree in PG) ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT Building indexes (this can take 15-30 min depending on hardware) ...

-- ── Foreign-key supporting indexes ────────────────────────────────────────────
-- Best practice: every FK column should have an index to avoid full-scan locks
-- on parent-delete. PG and Oracle both benefit from this.

PROMPT   store_sales — FK indexes
CREATE INDEX idx_ss_customer    ON store_sales (ss_customer_sk)   TABLESPACE demo_index_tbs LOCAL PARALLEL 4;
CREATE INDEX idx_ss_item        ON store_sales (ss_item_sk)       TABLESPACE demo_index_tbs LOCAL PARALLEL 4;
CREATE INDEX idx_ss_store       ON store_sales (ss_store_sk)      TABLESPACE demo_index_tbs LOCAL PARALLEL 4;
CREATE INDEX idx_ss_date        ON store_sales (ss_sold_date_sk)  TABLESPACE demo_index_tbs LOCAL PARALLEL 4;

PROMPT   catalog_sales — FK indexes
CREATE INDEX idx_cs_customer    ON catalog_sales (cs_bill_customer_sk) TABLESPACE demo_index_tbs LOCAL PARALLEL 4;
CREATE INDEX idx_cs_item        ON catalog_sales (cs_item_sk)          TABLESPACE demo_index_tbs LOCAL PARALLEL 4;
CREATE INDEX idx_cs_date        ON catalog_sales (cs_sold_date_sk)     TABLESPACE demo_index_tbs LOCAL PARALLEL 4;

PROMPT   web_sales — FK indexes
CREATE INDEX idx_ws_customer    ON web_sales (ws_bill_customer_sk) TABLESPACE demo_index_tbs PARALLEL 4;
CREATE INDEX idx_ws_item        ON web_sales (ws_item_sk)          TABLESPACE demo_index_tbs PARALLEL 4;

PROMPT   inventory — composite index
CREATE INDEX idx_inv_warehouse  ON inventory (inv_warehouse_sk)    TABLESPACE demo_index_tbs PARALLEL 4;

PROMPT   customer / item — supporting
CREATE INDEX idx_customer_addr  ON customer (c_current_addr_sk)    TABLESPACE demo_index_tbs LOCAL PARALLEL 2;
CREATE INDEX idx_item_category  ON item     (i_category_id)        TABLESPACE demo_index_tbs;
CREATE INDEX idx_item_brand     ON item     (i_brand_id)           TABLESPACE demo_index_tbs;

-- ── Function-based index (demo: index_converter handles it) ────────────────────

PROMPT   idx_customer_upper_email — FUNCTION-BASED index
CREATE INDEX idx_customer_upper_email
  ON customer (UPPER(c_email_address))
  TABLESPACE demo_index_tbs;

-- ── Bitmap index (demo: downgrade to B-tree with risk flag in PG) ─────────────

PROMPT   idx_sales_promo_bitmap — BITMAP index (low-cardinality promo_sk)
CREATE BITMAP INDEX idx_sales_promo_bitmap
  ON store_sales (ss_promo_sk)
  TABLESPACE demo_index_tbs
  LOCAL;

-- ── Returns FKs ───────────────────────────────────────────────────────────────

PROMPT   returns FK indexes
CREATE INDEX idx_sr_customer    ON store_returns   (sr_customer_sk)            TABLESPACE demo_index_tbs;
CREATE INDEX idx_cr_customer    ON catalog_returns (cr_returning_customer_sk)  TABLESPACE demo_index_tbs;
CREATE INDEX idx_wr_customer    ON web_returns     (wr_returning_customer_sk)  TABLESPACE demo_index_tbs;

PROMPT
PROMPT All indexes built. Recommend gathering stats:
PROMPT   EXEC DBMS_STATS.gather_schema_stats(USER, cascade=>TRUE);
PROMPT (Performed by 99_post_load.sql.)
