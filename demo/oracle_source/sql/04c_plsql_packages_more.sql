-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  04c_plsql_packages_more.sql                                               ║
-- ║                                                                            ║
-- ║  pkg_customer_utils — second demo package.                                 ║
-- ║                                                                            ║
-- ║  Where 04_plsql_packages.pkg_sales_analytics is heavyweight analytics,    ║
-- ║  this package is utility-grade: small helpers most customer-facing apps    ║
-- ║  end up writing.  Together they ensure the transpiler exercises:           ║
-- ║                                                                            ║
-- ║    • Package-level state (private session-scoped variables)                ║
-- ║    • Overloaded procedure signatures                                       ║
-- ║    • Public types declared in the spec, used externally in SQL             ║
-- ║    • Constants in the spec (CONSTANT keyword)                              ║
-- ║    • Initializer block (BEGIN … END at end of package body)                ║
-- ║    • CROSS-package call: this package references pkg_sales_analytics        ║
-- ║      so the transpiler must resolve cross-package dependencies during      ║
-- ║      conversion.                                                           ║
-- ║                                                                            ║
-- ║  Run AS demo_src after 02_ddl_tables.sql + 04_plsql_packages.sql.          ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

SET ECHO ON
SET FEEDBACK ON
SET SERVEROUTPUT ON SIZE 1000000


PROMPT Creating package specification pkg_customer_utils ...

CREATE OR REPLACE PACKAGE pkg_customer_utils AS

  -- ── Constants ─────────────────────────────────────────────────────────────
  -- Maximum length to which a customer email may be truncated in audit logs
  -- before storing — keeps GDPR-safe excerpts.
  c_email_excerpt_len  CONSTANT NUMBER := 30;

  -- Marker placed in last_review_date_sk when a customer has been anonymized
  -- (chose a value that is clearly out-of-range for real surrogate keys).
  c_anonymized_marker  CONSTANT NUMBER := -1;

  -- ── Public types ──────────────────────────────────────────────────────────
  TYPE customer_summary_rec IS RECORD (
    customer_sk  NUMBER,
    full_name    VARCHAR2(120),
    email_domain VARCHAR2(60),
    is_premium   VARCHAR2(3)       -- 'Yes'/'No' for human-readable reports
  );

  TYPE customer_summary_tab IS TABLE OF customer_summary_rec
    INDEX BY PLS_INTEGER;

  -- ── Public procedures + functions ─────────────────────────────────────────

  -- Single-row summary by customer_sk.  Throws NO_DATA_FOUND if missing.
  FUNCTION get_summary (p_customer_sk IN NUMBER)
    RETURN customer_summary_rec;

  -- Multi-row summary for a sequence of customer_sk values.  Useful when
  -- the caller already has a small list of IDs and wants one round-trip.
  PROCEDURE get_summaries (
    p_customer_sks IN  SYS.ODCINUMBERLIST,
    p_results      OUT customer_summary_tab
  );

  -- Overloaded: convenience wrappers around proc_anonymize_customer
  -- (in the sister package) so callers can pass any of three identifiers.
  PROCEDURE anonymize (p_customer_sk IN NUMBER);
  PROCEDURE anonymize (p_customer_id IN VARCHAR2);
  PROCEDURE anonymize (p_email       IN VARCHAR2, p_match_full IN BOOLEAN);

  -- Returns 'Y' if any customer in c_birth_country=p_country was created in
  -- the current session (uses package-level state — see body).
  FUNCTION any_new_customer_in_country (p_country IN VARCHAR2)
    RETURN VARCHAR2;

  -- Resets the package-level state.  Useful in tests.
  PROCEDURE reset_session_state;

END pkg_customer_utils;
/
SHOW ERRORS PACKAGE pkg_customer_utils


PROMPT
PROMPT Creating package body pkg_customer_utils ...

CREATE OR REPLACE PACKAGE BODY pkg_customer_utils AS

  -- ── Private package-level state ───────────────────────────────────────────
  -- Set of countries that have seen a new-customer insert in the current
  -- session.  Survives across calls within the session; reset only by
  -- reset_session_state() or the session ending.  Demonstrates Oracle's
  -- package-level memory model — PG has no exact equivalent; the
  -- transpiler typically maps this to a TEMP TABLE or session GUC.
  TYPE country_set IS TABLE OF VARCHAR2(20) INDEX BY VARCHAR2(20);
  g_new_countries country_set;

  -- ── Private helpers ───────────────────────────────────────────────────────
  FUNCTION fmt_premium (p_flag VARCHAR2) RETURN VARCHAR2 IS
  BEGIN
    RETURN CASE NVL(p_flag, 'N') WHEN 'Y' THEN 'Yes' ELSE 'No' END;
  END fmt_premium;

  FUNCTION email_domain (p_email VARCHAR2) RETURN VARCHAR2 IS
    v_at NUMBER;
  BEGIN
    IF p_email IS NULL THEN RETURN NULL; END IF;
    v_at := INSTR(p_email, '@');
    IF v_at = 0 THEN RETURN NULL; END IF;
    RETURN LOWER(SUBSTR(p_email, v_at + 1));
  END email_domain;

  -- ── Public: get_summary ───────────────────────────────────────────────────
  FUNCTION get_summary (p_customer_sk IN NUMBER)
    RETURN customer_summary_rec IS
    v_result customer_summary_rec;
  BEGIN
    SELECT c_customer_sk,
           fn_full_name(c_first_name, NULL, c_last_name),
           email_domain(c_email_address),
           fmt_premium(c_preferred_cust_flag)
      INTO v_result.customer_sk,
           v_result.full_name,
           v_result.email_domain,
           v_result.is_premium
      FROM customer
     WHERE c_customer_sk = p_customer_sk;
    RETURN v_result;
  END get_summary;

  -- ── Public: get_summaries ─────────────────────────────────────────────────
  PROCEDURE get_summaries (
    p_customer_sks IN  SYS.ODCINUMBERLIST,
    p_results      OUT customer_summary_tab
  ) IS
  BEGIN
    IF p_customer_sks IS NULL OR p_customer_sks.COUNT = 0 THEN
      RETURN;
    END IF;

    FOR i IN 1 .. p_customer_sks.COUNT LOOP
      BEGIN
        p_results(i) := get_summary(p_customer_sks(i));
      EXCEPTION
        WHEN NO_DATA_FOUND THEN
          -- Skip silently — caller's array index reflects which IDs landed.
          NULL;
      END;
    END LOOP;
  END get_summaries;

  -- ── Public: anonymize (3 overloads) ───────────────────────────────────────

  -- Overload 1: by surrogate key — delegates to the sister package.
  PROCEDURE anonymize (p_customer_sk IN NUMBER) IS
  BEGIN
    pkg_sales_analytics.anonymize_customer(p_customer_sk);
  END anonymize;

  -- Overload 2: by business key (customer_id varchar)
  PROCEDURE anonymize (p_customer_id IN VARCHAR2) IS
    v_sk NUMBER;
  BEGIN
    SELECT c_customer_sk INTO v_sk
      FROM customer
     WHERE c_customer_id = p_customer_id;
    pkg_sales_analytics.anonymize_customer(v_sk);
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RAISE_APPLICATION_ERROR(-20301,
        'pkg_customer_utils.anonymize: no customer with id "' || p_customer_id || '"');
  END anonymize;

  -- Overload 3: by email (optionally matching full address or domain).
  PROCEDURE anonymize (p_email IN VARCHAR2, p_match_full IN BOOLEAN) IS
    v_sks SYS.ODCINUMBERLIST;
  BEGIN
    IF p_match_full THEN
      SELECT c_customer_sk
        BULK COLLECT INTO v_sks
        FROM customer
       WHERE LOWER(c_email_address) = LOWER(p_email);
    ELSE
      -- match by domain only
      SELECT c_customer_sk
        BULK COLLECT INTO v_sks
        FROM customer
       WHERE email_domain(c_email_address) = LOWER(p_email);
    END IF;

    FOR i IN 1 .. v_sks.COUNT LOOP
      pkg_sales_analytics.anonymize_customer(v_sks(i));
    END LOOP;
  END anonymize;

  -- ── Public: session-state functions ───────────────────────────────────────

  FUNCTION any_new_customer_in_country (p_country IN VARCHAR2)
    RETURN VARCHAR2 IS
  BEGIN
    IF p_country IS NULL THEN
      RETURN 'N';
    END IF;
    RETURN CASE WHEN g_new_countries.EXISTS(UPPER(p_country))
                THEN 'Y' ELSE 'N' END;
  END any_new_customer_in_country;

  PROCEDURE reset_session_state IS
  BEGIN
    g_new_countries.DELETE;
  END reset_session_state;

-- ── Package initializer ─────────────────────────────────────────────────────
-- Runs once per session, the first time any package symbol is referenced.
-- Useful in PG only via custom on-connect logic; transpiler may map this to
-- a PG SECURITY DEFINER function called from app start-up.
BEGIN
  g_new_countries.DELETE;
END pkg_customer_utils;
/
SHOW ERRORS PACKAGE BODY pkg_customer_utils


PROMPT
PROMPT Package pkg_customer_utils compiled.
PROMPT
PROMPT Smoke tests:
PROMPT   SET SERVEROUTPUT ON
PROMPT   DECLARE r pkg_customer_utils.customer_summary_rec;
PROMPT   BEGIN
PROMPT     r := pkg_customer_utils.get_summary(1000123);
PROMPT     DBMS_OUTPUT.PUT_LINE('name=' || r.full_name || ' domain=' || r.email_domain);
PROMPT   END;
PROMPT   /
