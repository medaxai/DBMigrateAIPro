-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  04b_plsql_functions.sql                                                   ║
-- ║                                                                            ║
-- ║  Standalone (non-packaged) PL/SQL functions.  Variety chosen so the        ║
-- ║  DBMigrateAIPro transpiler exercises every common conversion path:         ║
-- ║                                                                            ║
-- ║    fn_discount_for_quantity  • DETERMINISTIC scalar, CASE expression       ║
-- ║                                  → PG immutable function                   ║
-- ║    fn_fiscal_quarter         • DATE → VARCHAR2 with EXTRACT + TO_CHAR      ║
-- ║                                  → PG date_part + to_char                  ║
-- ║    fn_email_domain           • String slicing via INSTR + SUBSTR           ║
-- ║                                  → PG split_part / position                ║
-- ║    fn_full_name              • Multi-arg NULL-safe concatenation           ║
-- ║                                  → PG concat_ws or COALESCE chain          ║
-- ║    fn_top_items_pipelined    • PIPELINED table function (Oracle-specific)  ║
-- ║                                  → PG SETOF function with RETURN NEXT      ║
-- ║                                                                            ║
-- ║  Run AS demo_src after 02_ddl_tables.sql.                                  ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

SET ECHO ON
SET FEEDBACK ON
SET SERVEROUTPUT ON SIZE 1000000


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  fn_discount_for_quantity                                                  ║
-- ║                                                                            ║
-- ║  Returns the discount percentage applied to an order of `p_qty` units.     ║
-- ║                                                                            ║
-- ║  • DETERMINISTIC: same input always returns same output → enables          ║
-- ║    function-based index usage and PG IMMUTABLE marker.                     ║
-- ║  • Pure expression: no SELECT, no SYSDATE, no side effects.                ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating function fn_discount_for_quantity ...

CREATE OR REPLACE FUNCTION fn_discount_for_quantity (
  p_qty IN NUMBER
) RETURN NUMBER
DETERMINISTIC
AS
BEGIN
  RETURN CASE
           WHEN p_qty IS NULL OR p_qty <= 0 THEN 0
           WHEN p_qty <    10 THEN 0
           WHEN p_qty <    50 THEN 0.05
           WHEN p_qty <   100 THEN 0.08
           WHEN p_qty <   500 THEN 0.12
           WHEN p_qty < 1_000 THEN 0.15
           ELSE                    0.20
         END;
END fn_discount_for_quantity;
/
SHOW ERRORS FUNCTION fn_discount_for_quantity


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  fn_fiscal_quarter                                                         ║
-- ║                                                                            ║
-- ║  Returns 'FY2024-Q3' for a given DATE, where fiscal year starts April 1.   ║
-- ║                                                                            ║
-- ║  Demonstrates EXTRACT(MONTH FROM date), arithmetic on calendar parts,      ║
-- ║  and TO_CHAR(num, fmt) — three common idioms for the transpiler.           ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating function fn_fiscal_quarter ...

CREATE OR REPLACE FUNCTION fn_fiscal_quarter (
  p_date IN DATE
) RETURN VARCHAR2
DETERMINISTIC
AS
  v_cal_year   NUMBER;
  v_cal_month  NUMBER;
  v_fy_year    NUMBER;
  v_fy_quarter NUMBER;
BEGIN
  IF p_date IS NULL THEN
    RETURN NULL;
  END IF;

  v_cal_year  := EXTRACT(YEAR  FROM p_date);
  v_cal_month := EXTRACT(MONTH FROM p_date);

  -- Fiscal year starts April 1: Apr–Mar → FY = calendar year of April
  IF v_cal_month >= 4 THEN
    v_fy_year    := v_cal_year;
    v_fy_quarter := CEIL((v_cal_month - 3) / 3);
  ELSE
    v_fy_year    := v_cal_year - 1;
    v_fy_quarter := CEIL((v_cal_month + 9) / 3);
  END IF;

  RETURN 'FY' || TO_CHAR(v_fy_year, 'FM0000') ||
         '-Q' || TO_CHAR(v_fy_quarter);
END fn_fiscal_quarter;
/
SHOW ERRORS FUNCTION fn_fiscal_quarter


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  fn_email_domain                                                           ║
-- ║                                                                            ║
-- ║  Extracts the domain portion of an email address.  Returns NULL on any    ║
-- ║  malformed input.  Demonstrates:                                           ║
-- ║    • INSTR / SUBSTR for substring extraction                               ║
-- ║    • REGEXP_LIKE for input validation                                      ║
-- ║    • Defensive NULL/empty handling                                         ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating function fn_email_domain ...

CREATE OR REPLACE FUNCTION fn_email_domain (
  p_email IN VARCHAR2
) RETURN VARCHAR2
DETERMINISTIC
AS
  v_at_pos NUMBER;
BEGIN
  IF p_email IS NULL OR LENGTH(p_email) = 0 THEN
    RETURN NULL;
  END IF;
  IF NOT REGEXP_LIKE(p_email, '^[^@]+@[^@]+\.[^@]+$') THEN
    RETURN NULL;
  END IF;

  v_at_pos := INSTR(p_email, '@');
  RETURN LOWER(SUBSTR(p_email, v_at_pos + 1));
END fn_email_domain;
/
SHOW ERRORS FUNCTION fn_email_domain


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  fn_full_name                                                              ║
-- ║                                                                            ║
-- ║  Concatenates first + middle + last, skipping any NULL parts.              ║
-- ║  Returns NULL only when ALL parts are NULL.                                ║
-- ║                                                                            ║
-- ║  Common cross-DB conversion target — every dialect has a different rule    ║
-- ║  for NULL concatenation:                                                   ║
-- ║    Oracle:   'A' || NULL = 'A'        (NULL treated as empty string)       ║
-- ║    Postgres: 'A' || NULL = NULL       (any NULL operand poisons the whole) ║
-- ║  Transpiler must use COALESCE / CONCAT_WS on the PG side.                  ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating function fn_full_name ...

CREATE OR REPLACE FUNCTION fn_full_name (
  p_first  IN VARCHAR2,
  p_middle IN VARCHAR2 DEFAULT NULL,
  p_last   IN VARCHAR2 DEFAULT NULL
) RETURN VARCHAR2
DETERMINISTIC
AS
  v_parts VARCHAR2(200) := '';
  v_sep   VARCHAR2(1)   := '';

  PROCEDURE append_part (p_part VARCHAR2) IS
  BEGIN
    IF p_part IS NOT NULL AND LENGTH(TRIM(p_part)) > 0 THEN
      v_parts := v_parts || v_sep || TRIM(p_part);
      v_sep   := ' ';
    END IF;
  END append_part;

BEGIN
  append_part(p_first);
  append_part(p_middle);
  append_part(p_last);
  RETURN CASE WHEN LENGTH(v_parts) = 0 THEN NULL ELSE v_parts END;
END fn_full_name;
/
SHOW ERRORS FUNCTION fn_full_name


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  Pipelined function support — types must exist at SQL level.              ║
-- ║  These are SQL object types, not PL/SQL types, so they can be referenced  ║
-- ║  in SQL: SELECT * FROM TABLE(fn_top_items_pipelined(2024, 10));            ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating object types for pipelined function ...

-- Object type re-creation; CREATE OR REPLACE handles re-runs.
CREATE OR REPLACE TYPE top_item_row AS OBJECT (
  item_sk         NUMBER,
  item_desc       VARCHAR2(200),
  units_sold      NUMBER,
  revenue         NUMBER(15,2)
);
/

CREATE OR REPLACE TYPE top_item_tab AS TABLE OF top_item_row;
/


-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  fn_top_items_pipelined                                                    ║
-- ║                                                                            ║
-- ║  Returns the top-N items by revenue for a given year, streaming rows out  ║
-- ║  via PIPE ROW().  This is Oracle's idiomatic way to write a               ║
-- ║  table-returning function without buffering the full result.              ║
-- ║                                                                            ║
-- ║  Transpiler target: PostgreSQL                                             ║
-- ║      CREATE FUNCTION ... RETURNS SETOF top_item_row AS $$                  ║
-- ║        ... FOR row IN <query> LOOP RETURN NEXT row; END LOOP; ...          ║
-- ║      $$ LANGUAGE plpgsql;                                                  ║
-- ╚════════════════════════════════════════════════════════════════════════════╝
PROMPT Creating function fn_top_items_pipelined ...

CREATE OR REPLACE FUNCTION fn_top_items_pipelined (
  p_year IN NUMBER,
  p_n    IN NUMBER
) RETURN top_item_tab PIPELINED
AS
  v_start_sk NUMBER;
  v_end_sk   NUMBER;
BEGIN
  v_start_sk := TRUNC(TO_DATE(p_year       || '-01-01', 'YYYY-MM-DD')
                      - DATE '1900-01-01');
  v_end_sk   := TRUNC(TO_DATE((p_year + 1) || '-01-01', 'YYYY-MM-DD')
                      - DATE '1900-01-01');

  FOR rec IN (
    SELECT i.i_item_sk,
           i.i_item_desc,
           SUM(ss.ss_quantity)  AS units_sold,
           SUM(ss.ss_net_paid)  AS revenue
      FROM store_sales ss
      JOIN item i ON i.i_item_sk = ss.ss_item_sk
     WHERE ss.ss_sold_date_sk >= v_start_sk
       AND ss.ss_sold_date_sk <  v_end_sk
     GROUP BY i.i_item_sk, i.i_item_desc
     ORDER BY SUM(ss.ss_net_paid) DESC
     FETCH FIRST p_n ROWS ONLY
  ) LOOP
    PIPE ROW (top_item_row(
      rec.i_item_sk,
      rec.i_item_desc,
      rec.units_sold,
      rec.revenue
    ));
  END LOOP;
  RETURN;
END fn_top_items_pipelined;
/
SHOW ERRORS FUNCTION fn_top_items_pipelined


PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  Five standalone functions compiled.
PROMPT
PROMPT  Smoke tests:
PROMPT    SELECT fn_discount_for_quantity(150)   FROM dual;     -- expect 0.12
PROMPT    SELECT fn_fiscal_quarter(DATE '2024-05-15') FROM dual; -- FY2024-Q1
PROMPT    SELECT fn_email_domain('a@example.com')  FROM dual;    -- example.com
PROMPT    SELECT fn_full_name('Ada', NULL, 'Lovelace') FROM dual;-- Ada Lovelace
PROMPT    SELECT * FROM TABLE(fn_top_items_pipelined(2024, 5));
PROMPT ─────────────────────────────────────────────────────────────────────────
