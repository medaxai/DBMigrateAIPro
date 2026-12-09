-- Object types, collections, type hierarchy and type bodies.

CREATE OR REPLACE TYPE address_t AS OBJECT (
  line1        VARCHAR2(120),
  line2        VARCHAR2(120),
  city         VARCHAR2(80),
  state_code   VARCHAR2(10),
  postal_code  VARCHAR2(12),
  country_code CHAR(2),
  MEMBER FUNCTION formatted RETURN VARCHAR2,
  MEMBER FUNCTION is_domestic (p_home CHAR) RETURN NUMBER
);
/
CREATE OR REPLACE TYPE BODY address_t AS
  MEMBER FUNCTION formatted RETURN VARCHAR2 IS
  BEGIN
    RETURN line1 || CASE WHEN line2 IS NOT NULL THEN ', ' || line2 END
           || ', ' || city || ' ' || postal_code || ', ' || country_code;
  END formatted;
  MEMBER FUNCTION is_domestic (p_home CHAR) RETURN NUMBER IS
  BEGIN
    RETURN CASE WHEN country_code = p_home THEN 1 ELSE 0 END;
  END is_domestic;
END;
/
CREATE OR REPLACE TYPE money_t AS OBJECT (
  amount        NUMBER(20,4),
  currency_code CHAR(3),
  MEMBER FUNCTION add_to (p money_t) RETURN money_t,
  MEMBER FUNCTION to_text RETURN VARCHAR2,
  MAP MEMBER FUNCTION sort_key RETURN NUMBER
);
/
CREATE OR REPLACE TYPE BODY money_t AS
  MEMBER FUNCTION add_to (p money_t) RETURN money_t IS
  BEGIN
    IF p.currency_code <> currency_code THEN
      RAISE_APPLICATION_ERROR(-20901, 'currency mismatch ' || currency_code || '/' || p.currency_code);
    END IF;
    RETURN money_t(amount + p.amount, currency_code);
  END add_to;
  MEMBER FUNCTION to_text RETURN VARCHAR2 IS
  BEGIN
    RETURN currency_code || ' ' || TO_CHAR(amount, 'FM999G999G999G990D00');
  END to_text;
  MAP MEMBER FUNCTION sort_key RETURN NUMBER IS
  BEGIN
    RETURN amount;
  END sort_key;
END;
/
CREATE OR REPLACE TYPE phone_t AS OBJECT (
  phone_type   VARCHAR2(10),
  country_dial VARCHAR2(5),
  phone_number VARCHAR2(20)
);
/
CREATE OR REPLACE TYPE phone_list_t AS VARRAY(5) OF phone_t;
/
CREATE OR REPLACE TYPE tag_list_t AS TABLE OF VARCHAR2(40);
/
CREATE OR REPLACE TYPE number_tab_t AS TABLE OF NUMBER;
/
CREATE OR REPLACE TYPE varchar_tab_t AS TABLE OF VARCHAR2(4000);
/
CREATE OR REPLACE TYPE party_t AS OBJECT (
  party_ref     VARCHAR2(30),
  display_name  VARCHAR2(200),
  home_address  address_t,
  phones        phone_list_t,
  onboarded_on  DATE,
  MEMBER FUNCTION age_in_days RETURN NUMBER,
  MEMBER FUNCTION describe RETURN VARCHAR2,
  STATIC FUNCTION make_ref (p_prefix VARCHAR2, p_seq NUMBER) RETURN VARCHAR2
) NOT FINAL NOT INSTANTIABLE;
/
CREATE OR REPLACE TYPE BODY party_t AS
  MEMBER FUNCTION age_in_days RETURN NUMBER IS
  BEGIN
    RETURN TRUNC(SYSDATE) - TRUNC(onboarded_on);
  END age_in_days;
  MEMBER FUNCTION describe RETURN VARCHAR2 IS
  BEGIN
    RETURN party_ref || ' ' || display_name;
  END describe;
  STATIC FUNCTION make_ref (p_prefix VARCHAR2, p_seq NUMBER) RETURN VARCHAR2 IS
  BEGIN
    RETURN p_prefix || LPAD(TO_CHAR(p_seq), 12, '0');
  END make_ref;
END;
/
CREATE OR REPLACE TYPE individual_t UNDER party_t (
  birth_date  DATE,
  national_id VARCHAR2(30),
  OVERRIDING MEMBER FUNCTION describe RETURN VARCHAR2,
  MEMBER FUNCTION age_years RETURN NUMBER
) FINAL;
/
CREATE OR REPLACE TYPE BODY individual_t AS
  OVERRIDING MEMBER FUNCTION describe RETURN VARCHAR2 IS
  BEGIN
    RETURN 'Individual ' || party_ref || ' ' || display_name || ' (' || age_years || 'y)';
  END describe;
  MEMBER FUNCTION age_years RETURN NUMBER IS
  BEGIN
    RETURN TRUNC(MONTHS_BETWEEN(SYSDATE, birth_date) / 12);
  END age_years;
END;
/
CREATE OR REPLACE TYPE corporate_t UNDER party_t (
  registration_no VARCHAR2(40),
  incorporated_on DATE,
  OVERRIDING MEMBER FUNCTION describe RETURN VARCHAR2
) FINAL;
/
CREATE OR REPLACE TYPE BODY corporate_t AS
  OVERRIDING MEMBER FUNCTION describe RETURN VARCHAR2 IS
  BEGIN
    RETURN 'Corporate ' || party_ref || ' ' || display_name || ' reg ' || registration_no;
  END describe;
END;
/
CREATE OR REPLACE TYPE schedule_row_t AS OBJECT (
  installment_no NUMBER(5),
  due_date       DATE,
  opening_bal    NUMBER(20,4),
  principal      NUMBER(20,4),
  interest       NUMBER(20,4),
  emi            NUMBER(20,4),
  closing_bal    NUMBER(20,4)
);
/
CREATE OR REPLACE TYPE schedule_tab_t AS TABLE OF schedule_row_t;
/
CREATE OR REPLACE TYPE txn_msg_t AS OBJECT (
  txn_ref      VARCHAR2(40),
  account_no   VARCHAR2(34),
  amount       NUMBER(20,4),
  currency     CHAR(3),
  event_type   VARCHAR2(30),
  event_ts     TIMESTAMP(6)
);
/
CREATE OR REPLACE TYPE risk_factor_t AS OBJECT (
  factor_code  VARCHAR2(30),
  weight       NUMBER(7,4),
  raw_score    NUMBER(9,4),
  MEMBER FUNCTION weighted RETURN NUMBER,
  ORDER MEMBER FUNCTION compare_to (p risk_factor_t) RETURN INTEGER
);
/
CREATE OR REPLACE TYPE BODY risk_factor_t AS
  MEMBER FUNCTION weighted RETURN NUMBER IS
  BEGIN
    RETURN ROUND(weight * raw_score, 4);
  END weighted;
  ORDER MEMBER FUNCTION compare_to (p risk_factor_t) RETURN INTEGER IS
  BEGIN
    RETURN SIGN(SELF.weighted() - p.weighted());
  END compare_to;
END;
/
CREATE OR REPLACE TYPE risk_factor_list_t AS TABLE OF risk_factor_t;
/
CREATE OR REPLACE TYPE kv_t AS OBJECT (k VARCHAR2(100), v VARCHAR2(4000));
/
CREATE OR REPLACE TYPE kv_list_t AS TABLE OF kv_t;
/
