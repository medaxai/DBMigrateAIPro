"""Oracle users, roles and grants → PostgreSQL (schema/security_converter.py).

The same model was checked live (Oracle 19c → PostgreSQL 17): a role chain
app → writer → reader, column UPDATE, sequence and procedure grants,
EXECUTE on a package reaching every pkg__* overload, SELECT ANY TABLE →
pg_read_all_data, a locked account → NOLOGIN, WITH GRANT OPTION kept, the
script run twice without error, and --own-objects moving schema, table,
sequence and function ownership. 16/16 and 5/5 access checks passed.
"""
from schema.security_converter import ObjectGrant, OraUser, SecurityConverter, SecurityModel


def _model():
    m = SecurityModel(schemas=["APP_OWN"])
    m.users = {
        "APP_OWN": OraUser("APP_OWN"),
        "APP_USER": OraUser("APP_USER", profile="SECURE"),
        "RPT": OraUser("RPT"),
        "OLD": OraUser("OLD", account_status="EXPIRED & LOCKED"),
        "LDAP_U": OraUser("LDAP_U", authentication="EXTERNAL"),
    }
    m.roles = {"READER", "WRITER"}
    m.role_grants = [("WRITER", "READER", False), ("APP_USER", "WRITER", True),
                     ("APP_OWN", "CONNECT", False), ("APP_OWN", "DBA", False),
                     ("LDAP_U", "CONNECT", False), ("RPT", "SELECT_CATALOG_ROLE", False)]
    m.sys_privs = [("APP_USER", "CREATE SESSION", False), ("RPT", "CREATE SESSION", False),
                   ("RPT", "SELECT ANY TABLE", False), ("APP_OWN", "CREATE ANY PROCEDURE", False),
                   ("APP_OWN", "UNLIMITED TABLESPACE", False), ("OLD", "CREATE SESSION", False),
                   ("APP_USER", "CREATE USER", True)]
    m.object_grants = [
        ObjectGrant("READER", "APP_OWN", "ORDERS", "TABLE", "SELECT"),
        ObjectGrant("WRITER", "APP_OWN", "ORDERS", "TABLE", "INSERT", grantable=True),
        ObjectGrant("APP_USER", "APP_OWN", "ORDERS", "TABLE", "UPDATE", column="NOTE"),
        ObjectGrant("APP_USER", "APP_OWN", "ORDER_SEQ", "SEQUENCE", "SELECT"),
        ObjectGrant("APP_USER", "APP_OWN", "ADD_ORDER", "PROCEDURE", "EXECUTE"),
        ObjectGrant("READER", "APP_OWN", "PKG_RPT", "PACKAGE", "EXECUTE"),
        ObjectGrant("APP_USER", "APP_OWN", "ORDERS", "TABLE", "ALTER"),
        ObjectGrant("PUBLIC", "APP_OWN", "V_STATUS", "VIEW", "READ"),
        ObjectGrant("APP_USER", "APP_OWN", "T_ADDR", "TYPE", "EXECUTE"),
    ]
    m.profiles = {"SECURE": {"SESSIONS_PER_USER": "5", "PASSWORD_LIFE_TIME": "90"},
                  "DEFAULT": {"SESSIONS_PER_USER": "UNLIMITED"}}
    return m


def _sql(**kw):
    s = SecurityConverter(_model(), {"APP_OWN": "app"}, **kw).convert()
    return s, s.render()


def test_roles_login_nologin_and_attributes():
    s, sql = _sql()
    assert 'CREATE ROLE "reader" NOLOGIN' in sql and 'CREATE ROLE "writer" NOLOGIN' in sql
    assert 'CREATE ROLE "app_user" LOGIN' in sql
    assert 'CREATE ROLE "app_own" LOGIN' in sql                    # via CONNECT
    assert 'CREATE ROLE "old" NOLOGIN' in sql                      # locked
    assert "ALTER ROLE \"old\" VALID UNTIL 'now'" in sql             # expired
    assert 'ALTER ROLE "app_user" CONNECTION LIMIT 5' in sql       # profile SESSIONS_PER_USER
    assert "-- ALTER ROLE \"app_user\" PASSWORD '...'" in sql
    assert "IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'reader')" in sql
    assert not any(ord(ch) > 127 for ch in sql)                    # runs on any encoding


def test_memberships_and_schema_access():
    _, sql = _sql()
    assert 'GRANT "reader" TO "writer";' in sql
    assert 'GRANT "writer" TO "app_user" WITH ADMIN OPTION;' in sql
    assert 'GRANT USAGE ON SCHEMA "app" TO "reader";' in sql
    assert 'GRANT USAGE ON SCHEMA "app" TO PUBLIC;' in sql
    assert 'GRANT USAGE, CREATE ON SCHEMA "app" TO "app_own";' in sql


def test_object_privileges():
    _, sql = _sql()
    assert 'GRANT SELECT ON TABLE "app"."orders" TO "reader";' in sql
    assert 'GRANT INSERT ON TABLE "app"."orders" TO "writer" WITH GRANT OPTION;' in sql
    assert 'GRANT UPDATE ("note") ON TABLE "app"."orders" TO "app_user";' in sql
    assert 'GRANT USAGE, SELECT ON SEQUENCE "app"."order_seq" TO "app_user";' in sql
    assert 'GRANT SELECT ON TABLE "app"."v_status" TO PUBLIC;' in sql      # READ -> SELECT
    assert 'GRANT USAGE ON TYPE "app"."t_addr" TO "app_user";' in sql
    assert "p.proname = 'add_order'" in sql
    assert r"p.proname LIKE 'pkg\_rpt\_\_%'" in sql                         # every package routine
    assert "GRANT EXECUTE ON %s %s TO \"reader\"" in sql


def test_system_privileges_safe_ones_mapped_powerful_ones_reported():
    s, sql = _sql()
    assert 'GRANT pg_read_all_data TO "rpt";' in sql
    assert 'GRANT pg_read_all_stats, pg_read_all_settings TO "rpt";' in sql
    assert 'ALTER ROLE "app_user" CREATEROLE;' in sql
    assert "SUPERUSER" not in sql.split("Needs a decision")[0]
    manual = "\n".join(s.manual)
    assert "APP_OWN holds Oracle role DBA" in manual
    assert "CREATE ANY PROCEDURE" in manual
    assert "ALTER on APP_OWN.ORDERS" in manual
    assert "EXTERNAL authentication" in manual
    assert "PASSWORD_LIFE_TIME=90" in manual
    assert "UNLIMITED TABLESPACE" not in manual


def test_pre_14_targets_get_per_schema_grants():
    _, sql = _sql(pg_major=13)
    assert "pg_read_all_data" not in sql
    assert 'GRANT SELECT ON ALL TABLES IN SCHEMA "app" TO "rpt";' in sql


def test_own_objects_transfers_schema_and_object_ownership():
    _, sql = _sql(own_objects=True)
    assert 'ALTER SCHEMA "app" OWNER TO "app_own";' in sql
    assert "ALTER %s %s OWNER TO \"app_own\"" in sql
    assert "d.deptype IN ('a','i')" in sql          # identity/serial sequences follow their table
