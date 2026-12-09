"""DBMS_PIPE, SYS_CONTEXT, TO_DATE with a time, and Oracle VPD → PostgreSQL RLS.

Checked live on PostgreSQL 17:
* DBMS_PIPE (compatibility pack, two sessions): a message is received while
  the sender's transaction is still open and survives its rollback; items
  come back typed (NUMBER 6 / VARCHAR2 9, DATE with its time); an empty pipe
  times out after the requested second; a received message stays gone when
  the receiver rolls back.
* VPD (Oracle 19c DBMS_RLS policies → security-ddl → PostgreSQL, queried as
  a non-superuser): clerk/manager/admin contexts, an ANDed second policy, no
  context → no rows, INSERT outside the predicate refused (update_check),
  UPDATE limited to visible rows, a query-based policy function fail-closed,
  EXEMPT ACCESS POLICY → BYPASSRLS. 10/10.
"""
from loguru import logger

from schema.compat_pack import PIPE_SQL
from schema.transpiler import PLSQLTranspiler, sys_context_sql
from schema.vpd_converter import Unsupported, VpdPolicy, convert_policies, evaluate_function

logger.remove()


def _conv(body: str) -> str:
    return PLSQLTranspiler().transpile(f"CREATE OR REPLACE PROCEDURE p IS {body} END;").converted


# ── DBMS_PIPE ──────────────────────────────────────────────────────────────

def test_pipe_calls_become_typed_pg_calls():
    out = _conv("v VARCHAR2(30); n NUMBER; d DATE; r RAW(8); w NUMBER := 5; BEGIN "
                "DBMS_PIPE.RESET_BUFFER; DBMS_PIPE.PACK_MESSAGE(v); n := DBMS_PIPE.SEND_MESSAGE('p', w); "
                "n := DBMS_PIPE.RECEIVE_MESSAGE('p', 10); IF DBMS_PIPE.NEXT_ITEM_TYPE = 9 THEN "
                "DBMS_PIPE.UNPACK_MESSAGE(v); END IF; DBMS_PIPE.UNPACK_MESSAGE(n); DBMS_PIPE.UNPACK_MESSAGE(d); "
                "DBMS_PIPE.UNPACK_MESSAGE(r); DBMS_PIPE.PURGE('p');")
    assert "PERFORM dbms_pipe.reset_buffer();" in out
    assert "PERFORM dbms_pipe.pack_message(v);" in out
    assert "n := dbms_pipe.send_message('p', (w)::integer);" in out
    assert "n := dbms_pipe.receive_message('p', 10);" in out
    assert "dbms_pipe.next_item_type() = 9" in out
    assert "v := dbms_pipe.unpack_message_text();" in out
    assert "n := dbms_pipe.unpack_message_number();" in out
    assert "d := dbms_pipe.unpack_message_timestamp();" in out
    assert "r := dbms_pipe.unpack_message_bytea();" in out
    assert "DBMS_PIPE" not in out


def test_pipe_no_longer_reported_as_redesign():
    r = PLSQLTranspiler().transpile("CREATE OR REPLACE PROCEDURE p IS BEGIN DBMS_PIPE.PACK_MESSAGE('x'); END;")
    assert not any("DBMS_PIPE" in w for w in r.warnings)


def test_compat_pipe_is_non_transactional_and_typed():
    sql = "\n".join(PIPE_SQL)
    assert "dblink_exec(c, format('INSERT INTO dbms_pipe.queue" in sql       # send in its own session
    assert "FOR UPDATE SKIP LOCKED) RETURNING items" in sql                   # receive takes one message
    assert "ORA-06556" in sql
    for fn in ("unpack_message_text", "unpack_message_number", "unpack_message_timestamp",
               "unpack_message_bytea", "next_item_type", "purge", "remove_pipe", "unique_session_name"):
        assert f"dbms_pipe.{fn}(" in sql


# ── SYS_CONTEXT / TO_DATE ──────────────────────────────────────────────────

def test_sys_context_mapping():
    assert sys_context_sql("'APP_CTX'", "'DEPT_ID'") == "NULLIF(current_setting('app_ctx.dept_id', true), '')"
    assert sys_context_sql("'userenv'", "'session_user'") == "session_user::text"
    assert sys_context_sql("'USERENV'", "'IP_ADDRESS'") == "host(inet_client_addr())"
    assert "lower(ns)" in sys_context_sql("ns", "'X'")
    out = _conv("v VARCHAR2(30); BEGIN v := SYS_CONTEXT('USERENV', 'CLIENT_IDENTIFIER', 64);")
    assert "current_setting('dbmigrate.client_identifier', true)" in out


def test_to_date_keeps_the_time():
    out = _conv("d DATE; BEGIN d := TO_DATE('2026-11-18 10:30', 'YYYY-MM-DD HH24:MI'); "
                "d := TO_DATE('2026-11-18', 'YYYY-MM-DD');")
    assert "TO_TIMESTAMP('2026-11-18 10:30', 'YYYY-MM-DD HH24:MI')::timestamp" in out
    assert "TO_DATE('2026-11-18', 'YYYY-MM-DD')" in out                       # date-only format unchanged


# ── VPD ────────────────────────────────────────────────────────────────────

PRED = """CREATE OR REPLACE FUNCTION orders_pred(p_schema VARCHAR2, p_obj VARCHAR2) RETURN VARCHAR2 IS
  v_pred VARCHAR2(400);
BEGIN
  IF SYS_CONTEXT('APP_CTX', 'ROLE') = 'ADMIN' THEN
    RETURN NULL;
  ELSIF SYS_CONTEXT('APP_CTX', 'ROLE') IN ('MGR', 'LEAD') THEN
    v_pred := 'region = ''' || SYS_CONTEXT('APP_CTX', 'REGION') || '''';
    RETURN v_pred;
  END IF;
  RETURN 'dept_id = ' || SYS_CONTEXT('APP_CTX', 'DEPT_ID') || ' AND status <> ''X''';
END;"""


def test_predicate_function_becomes_expression():
    expr = evaluate_function(PRED, "orders_pred", "APP", "ORDERS")
    assert expr.startswith("CASE WHEN NULLIF(current_setting('app_ctx.role', true), '') = 'ADMIN' THEN true")
    assert "IN ('MGR', 'LEAD') THEN (region = (NULLIF(current_setting('app_ctx.region', true), '')))" in expr
    assert "ELSE (dept_id = (NULLIF(current_setting('app_ctx.dept_id', true), ''))::numeric AND status <> 'X') END" in expr


def test_predicate_forms():
    q = "CREATE OR REPLACE FUNCTION f(s VARCHAR2, o VARCHAR2) RETURN VARCHAR2 IS BEGIN RETURN {}; END;"
    assert evaluate_function(q.format("'owner = ''' || USER || ''''"), "f") == "owner = (current_user::text)"
    assert evaluate_function(q.format("NULL"), "f") is None
    assert evaluate_function(q.format("('id < 100')"), "f") == "id < 100"
    pkg = ("CREATE OR REPLACE PACKAGE BODY sec AS FUNCTION other RETURN NUMBER IS BEGIN RETURN 1; END; "
           "FUNCTION pred(o VARCHAR2, t VARCHAR2) RETURN VARCHAR2 IS BEGIN "
           "RETURN 'tab = ''' || t || ''''; END pred; END sec;")
    assert evaluate_function(pkg, "pred", "APP", "ORDERS") == "tab = ('ORDERS')"


def test_unevaluable_functions_are_rejected():
    import pytest
    for body in ("v NUMBER; BEGIN SELECT dept INTO v FROM emp; RETURN 'dept = ' || v; END;",
                 "BEGIN RETURN 'x = ' || my_pkg.lookup(USER); END;",
                 "BEGIN IF USER = 'A' THEN IF USER = 'B' THEN RETURN NULL; ELSE RETURN '1=0'; END IF; END IF; "
                 "RETURN '1=1'; END;"):
        with pytest.raises(Unsupported):
            evaluate_function(f"CREATE FUNCTION f(s VARCHAR2, o VARCHAR2) RETURN VARCHAR2 IS {body}", "f")


def test_policies_to_restrictive_rls():
    pols = [VpdPolicy("APP", "ORDERS", "ORDERS_SEC", "APP", None, "ORDERS_PRED", update_check=True, source=PRED),
            VpdPolicy("APP", "ORDERS", "ORDERS_SMALL", "APP", None, "SMALL", insert=False, update=False,
                      delete=False, source="CREATE FUNCTION small(s VARCHAR2, o VARCHAR2) RETURN VARCHAR2 IS "
                                          "BEGIN RETURN 'id < 100'; END;"),
            VpdPolicy("APP", "HIST", "HIST_SEC", "APP", None, "Q",
                      source="CREATE FUNCTION q(s VARCHAR2, o VARCHAR2) RETURN VARCHAR2 IS v NUMBER; BEGIN "
                             "SELECT 1 INTO v FROM dual; RETURN 'a = ' || v; END;"),
            VpdPolicy("APP", "OLD", "OFF", "APP", None, "X", enabled=False)]
    res = convert_policies(pols, {"APP": "app"})
    sql = "\n".join(res.statements)
    assert 'ALTER TABLE "app"."orders" FORCE ROW LEVEL SECURITY' in sql
    assert sql.count('CREATE POLICY dbm_vpd_base ON "app"."orders" AS PERMISSIVE FOR ALL') == 1
    assert 'CREATE POLICY "orders_sec_select" ON "app"."orders" AS RESTRICTIVE FOR SELECT USING (CASE' in sql
    assert 'CREATE POLICY "orders_sec_insert" ON "app"."orders" AS RESTRICTIVE FOR INSERT WITH CHECK (CASE' in sql
    assert '"orders_sec_update" ON "app"."orders" AS RESTRICTIVE FOR UPDATE USING (CASE' in sql and "WITH CHECK" in sql
    assert 'CREATE POLICY "orders_small_select" ON "app"."orders" AS RESTRICTIVE FOR SELECT USING (id < 100)' in sql
    assert "orders_small_insert" not in sql and "orders_small_update" not in sql
    assert 'CREATE POLICY "hist_sec_select" ON "app"."hist" AS RESTRICTIVE FOR SELECT USING (false)' in sql
    assert "hist_sec_insert" not in sql                       # no update_check -> INSERT not restricted
    assert "-- Oracle policy OFF on APP.OLD is disabled" in sql
    assert res.converted == 2 and res.fail_closed == 1
    assert any("fail-closed" in m for m in res.manual) and any("BYPASSRLS" in m for m in res.manual)
    assert not any(ord(ch) > 127 for ch in sql)


def test_exempt_access_policy_is_bypassrls():
    from schema.security_converter import OraUser, SecurityConverter, SecurityModel
    m = SecurityModel(schemas=["APP"], users={"ETL": OraUser("ETL")},
                      sys_privs=[("ETL", "CREATE SESSION", False), ("ETL", "EXEMPT ACCESS POLICY", False)])
    assert 'ALTER ROLE "etl" BYPASSRLS;' in SecurityConverter(m).convert().render()
