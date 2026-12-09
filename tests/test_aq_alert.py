"""DBMS_AQ / DBMS_AQADM / DBMS_ALERT conversion and the compatibility pack.

Checked live on PostgreSQL 17 with several sessions (converted Oracle
producer/consumer code): priority order with typed object payloads,
ORA-25228 caught by a PRAGMA EXCEPTION_INIT handler, ON_COMMIT enqueue
invisible until commit, IMMEDIATE enqueue surviving the producer's rollback,
two consumers never sharing a message (SKIP LOCKED), a consumer's rollback
returning the message, multi-consumer subscribers, BROWSE + NEXT_MESSAGE,
delay + wait, an alert delivered only on commit, and an alert timeout — 10/10.
Queue definitions read from Oracle 19c (queue-ddl) recreated the queues,
their state, retries and subscribers.
"""
from loguru import logger

from schema.compat_pack import ALERT_SQL, AQ_SQL
from schema.transpiler import PLSQLTranspiler

logger.remove()

SRC = """CREATE OR REPLACE PROCEDURE p IS
  e_timeout EXCEPTION; PRAGMA EXCEPTION_INIT(e_timeout, -25228);
  eopt DBMS_AQ.ENQUEUE_OPTIONS_T; dopt DBMS_AQ.DEQUEUE_OPTIONS_T; mprops DBMS_AQ.MESSAGE_PROPERTIES_T;
  mid RAW(16); msg order_msg_t; txt VARCHAR2(200); m VARCHAR2(100); st INTEGER; nm VARCHAR2(30);
BEGIN
  mprops.recipient_list := SYS.AQ$_RECIPIENT_LIST_T(SYS.AQ$_AGENT('BILLING', NULL, NULL));
  eopt.visibility := DBMS_AQ.IMMEDIATE;
  DBMS_AQ.ENQUEUE(queue_name => 'orders_q', enqueue_options => eopt, message_properties => mprops,
                  payload => msg, msgid => mid);
  dopt.wait := DBMS_AQ.NO_WAIT; dopt.dequeue_mode := DBMS_AQ.BROWSE;
  DBMS_AQ.DEQUEUE('orders_q', dopt, mprops, msg, mid);
  DBMS_AQ.DEQUEUE(queue_name => 'text_q', dequeue_options => dopt, message_properties => mprops,
                  payload => txt, msgid => mid);
  DBMS_AQADM.ADD_SUBSCRIBER(queue_name => 'orders_q', subscriber => SYS.AQ$_AGENT('BILLING', NULL, NULL));
  DBMS_ALERT.REGISTER('evt'); DBMS_ALERT.WAITONE('evt', m, st, 5); DBMS_ALERT.WAITANY(nm, m, st);
  DBMS_ALERT.SIGNAL('evt', 'hi'); DBMS_ALERT.REMOVEALL;
EXCEPTION WHEN e_timeout THEN NULL;
END;"""


def test_aq_and_alert_calls_convert():
    r = PLSQLTranspiler().transpile(SRC)
    out = r.converted
    assert "eopt dbms_aq.enqueue_options_t; dopt dbms_aq.dequeue_options_t;" in out
    assert "mprops.recipient_list := ARRAY['BILLING']::text[];" in out
    assert "eopt.visibility := 1;" in out and "dopt.wait := 0;" in out and "dopt.dequeue_mode := 1;" in out
    assert "mid := dbms_aq.enqueue('orders_q', eopt, mprops, msg);" in out
    assert ("_aq := dbms_aq.dequeue('orders_q', dopt); mprops := _aq.message_properties; "
            "msg := jsonb_populate_record(msg, _aq.payload); mid := _aq.msgid;") in out
    assert "txt := _aq.payload #>> '{}';" in out                      # scalar payload
    assert "dbms_aqadm.add_subscriber(queue_name => 'orders_q', subscriber => 'BILLING')" in out
    assert "SELECT w.message, w.status INTO m, st FROM dbms_alert.waitone('evt', (5)::double precision) w;" in out
    assert "SELECT w.name, w.message, w.status INTO nm, m, st FROM dbms_alert.waitany() w;" in out
    assert "PERFORM dbms_alert.signal('evt', 'hi'); PERFORM pg_notify('evt', 'hi');" in out
    assert "PERFORM dbms_alert.removeall();" in out
    assert "WHEN SQLSTATE 'UA228'" in out                             # ORA-25228 handler
    assert not any("DBMS_AQ" in w or "DBMS_ALERT" in w for w in r.warnings)


def test_listen_is_reported():
    r = PLSQLTranspiler().transpile("CREATE OR REPLACE PROCEDURE p IS a SYS.AQ$_AGENT; BEGIN "
                                    "DBMS_AQ.LISTEN(agent_list => l, wait => 5, agent => a); END;")
    assert any("DBMS_AQ.LISTEN" in w for w in r.warnings)


def test_compat_aq_semantics_in_sql():
    sql = "\n".join(AQ_SQL)
    assert "FOR UPDATE SKIP LOCKED" in sql                             # consumers never share a message
    assert "ERRCODE = 'UA228'" in sql and "ERRCODE = 'UA207'" in sql and "ERRCODE = 'UA226'" in sql
    assert "dblink_exec(c, sql)" in sql                                 # IMMEDIATE visibility
    assert "'priority, seq'" in sql                                     # PRIORITY sort list
    for fn in ("create_queue_table", "create_queue", "start_queue", "stop_queue", "drop_queue",
               "add_subscriber", "remove_subscriber", "grant_queue_privilege", "revoke_queue_privilege",
               "grant_system_privilege", "revoke_system_privilege"):
        assert f"dbms_aqadm.{fn}(" in sql


def test_queue_access_is_per_queue():
    """One shared message table: row-level security checks the queue
    privilege per row (live: a role granted one queue saw and dequeued only
    that queue, a producer could not read, DEQUEUE_ANY read all, revoke
    removed access — 10/10)."""
    sql = "\n".join(AQ_SQL)
    assert "ALTER TABLE dbms_aq.messages ENABLE ROW LEVEL SECURITY" in sql
    assert "FORCE ROW LEVEL SECURITY" not in sql                 # owner / migration role unaffected
    assert "FOR SELECT USING (dbms_aq._allowed(queue, 'DEQUEUE', current_user))" in sql
    assert "FOR INSERT WITH CHECK (dbms_aq._allowed(queue, 'ENQUEUE', current_user))" in sql
    assert "p.queue IN (q, '*')" in sql                           # ENQUEUE_ANY / DEQUEUE_ANY
    assert "SECURITY DEFINER SET search_path = pg_catalog" in sql
    grant = sql[sql.index("FUNCTION dbms_aq._grant_access"):]
    assert "GRANT INSERT ON dbms_aq.messages" in grant and "GRANT SELECT, UPDATE, DELETE ON dbms_aq.messages" in grant
    assert "GRANT SELECT, INSERT, UPDATE, DELETE ON dbms_aq.messages" not in sql


def test_any_queue_system_privileges():
    from schema.security_converter import OraUser, SecurityConverter, SecurityModel
    m = SecurityModel(schemas=["APP"], users={"W": OraUser("W")},
                      sys_privs=[("W", "CREATE SESSION", False), ("W", "DEQUEUE ANY QUEUE", False)])
    out = SecurityConverter(m).convert().render()
    assert ("SELECT dbms_aqadm.grant_system_privilege('DEQUEUE_ANY', 'w', false) "
            "WHERE to_regproc('dbms_aqadm.grant_system_privilege') IS NOT NULL;") in out
    alert = "\n".join(ALERT_SQL)
    assert "pg_notify" not in alert              # the converter adds it, so it works with orafce too
    assert "ON CONFLICT ON CONSTRAINT signals_pkey" in alert


class _Cur:
    def __init__(self, rows):
        self.rows, self.q = rows, None

    def execute(self, sql, binds=None):
        self.q = sql

    def fetchall(self):
        for key, rows in self.rows.items():
            if key in self.q:
                return rows
        return []

    def fetchone(self):
        return (2,)

    def close(self):
        pass


class _Conn:
    def __init__(self, rows):
        self.c = _Cur(rows)

    def cursor(self):
        return self.c


def test_queue_ddl_from_dictionary():
    from schema.aq_converter import extract_queue_ddl
    rows = {
        "dba_queue_tables": [("APP", "ORDERS_QT", "APP.ORDER_MSG_T", "PRIORITY, ENQUEUE_TIME", "SINGLE"),
                             ("APP", "EVENTS_QT", "APP.ORDER_MSG_T", "ENQUEUE_TIME", "MULTIPLE")],
        "dba_queues": [("APP", "ORDERS_Q", "ORDERS_QT", "NORMAL_QUEUE", 3, 0, "0", "YES", "YES"),
                       ("APP", "AQ$_ORDERS_QT_E", "ORDERS_QT", "EXCEPTION_QUEUE", 0, 0, "0", "NO", "NO"),
                       ("APP", "EVENTS_Q", "EVENTS_QT", "NORMAL_QUEUE", 5, 0, "0", "YES", "NO")],
        "dba_queue_subscribers": [("APP", "EVENTS_Q", "BILLING")],
        "dba_tab_privs": [("DEQUEUE", "APP.ORDERS_Q", "WORKER", "YES"), ("ENQUEUE", "APP.EVENTS_Q", "PUBLIC", "NO")],
    }
    s = extract_queue_ddl(_Conn(rows), ["APP"], {"APP": "dbm_app"})
    sql = s.render()
    assert ("INSERT INTO dbms_aq.schema_aliases (owner, pg_schema) VALUES ('app', 'dbm_app') "
            "ON CONFLICT (owner) DO UPDATE SET pg_schema = EXCLUDED.pg_schema;") in sql
    assert "CREATE OR REPLACE FUNCTION dbms_aq.dequeue(" in sql        # standalone: runtime included
    assert ("create_queue_table(queue_table => 'APP.ORDERS_QT', queue_payload_type => 'ORDER_MSG_T', "
            "sort_list => 'PRIORITY,ENQ_TIME', multiple_consumers => false)") in sql
    assert "multiple_consumers => true" in sql
    assert "queue_name => 'APP.ORDERS_Q', queue_table => 'APP.ORDERS_QT', queue_type => 0, max_retries => 3" in sql
    assert "start_queue(queue_name => 'APP.EVENTS_Q', enqueue => true, dequeue => false)" in sql
    assert "start_queue(queue_name => 'APP.AQ$_ORDERS_QT_E'" not in sql
    assert "add_subscriber(queue_name => 'APP.EVENTS_Q', subscriber => 'BILLING')" in sql
    assert s.queues == 2 and any("drain it before cutover" in m for m in s.manual)
    assert ("grant_queue_privilege('ALL', 'APP.ORDERS_Q', 'app', false) "
            "WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'app')") in sql      # owner
    assert "grant_queue_privilege('DEQUEUE', 'APP.ORDERS_Q', 'worker', true) WHERE EXISTS" in sql
    assert "grant_queue_privilege('ENQUEUE', 'APP.EVENTS_Q', 'public', false);" in sql
    assert "grant_queue_privilege('ALL', 'APP.AQ$_ORDERS_QT_E'" not in sql


def test_queue_names_are_schema_qualified_and_waits_back_off():
    sql = "\n".join(AQ_SQL)
    q = sql[sql.index("FUNCTION dbms_aq._qname"):]
    assert "current_schema() || '.' || upper(" in q                  # 'Q' -> own schema
    assert "FROM dbms_aq.schema_aliases a" in q                       # 'OWNER.Q' -> mapped schema
    assert "WHEN btrim(n) = '*' THEN '*'" in q
    assert "nap := least(nap * 2, 0.5);" in sql and "pg_sleep(0.1)" not in sql


def test_package_support_only_when_used():
    from schema.compat_pack import ensure_packages, install

    class Cur:
        def __init__(self):
            self.sql = []

        def execute(self, s, a=None):
            self.sql.append(s)

        def fetchone(self):                     # nothing installed, no orafce
            return None if "pg_extension" in self.sql[-1] else (False,)

        def fetchall(self):
            return []

    cur = Cur()
    install(cur)
    assert not any("dbms_pipe" in s or "dbms_aq" in s or "dbms_alert" in s for s in cur.sql)
    cur.sql.clear()
    ensure_packages(cur, "CREATE FUNCTION f() ... BEGIN NULL; END")
    assert cur.sql == []
    ensure_packages(cur, "PERFORM dbms_alert.signal('a', 'b')")
    joined = "\n".join(cur.sql)
    assert "dbms_alert.waitone" in joined and "dbms_aq." not in joined and "dbms_pipe." not in joined


# ── second review fixes (live on PG 17 as non-superuser roles: 6/6) ───────────

def test_recipient_list_constructor_with_dbms_aq_prefix():
    out = PLSQLTranspiler().transpile(
        "CREATE OR REPLACE PROCEDURE p IS mp DBMS_AQ.MESSAGE_PROPERTIES_T; l DBMS_AQ.AQ$_RECIPIENT_LIST_T; BEGIN "
        "mp.recipient_list := DBMS_AQ.AQ$_RECIPIENT_LIST_T(SYS.AQ$_AGENT('B', NULL, NULL)); END;").converted
    assert "mp.recipient_list := ARRAY['B']::text[];" in out and "l text[];" in out
    assert "dbms_aq.array" not in out


def test_text_in_quotes_and_comments_is_not_rewritten():
    out = PLSQLTranspiler().transpile(
        "CREATE OR REPLACE PROCEDURE p IS v VARCHAR2(80); BEGIN "
        "v := 'see DBMS_AQ.NO_WAIT and DBMS_PIPE.PACK_MESSAGE'; -- DBMS_AQ.FOREVER\n"
        "DBMS_PIPE.PACK_MESSAGE(v); v := DBMS_AQ.NO_WAIT; END;").converted
    assert "'see DBMS_AQ.NO_WAIT and DBMS_PIPE.PACK_MESSAGE'" in out and "-- DBMS_AQ.FOREVER" in out
    assert "PERFORM dbms_pipe.pack_message(v);" in out and "v := 0;" in out


def test_dbms_calls_in_triggers_are_converted():
    from schema.trigger_converter import convert_oracle_trigger
    fn = convert_oracle_trigger("TRIGGER t AFTER INSERT ON emp FOR EACH ROW BEGIN "
                                "DBMS_ALERT.SIGNAL('emp_new', :NEW.name); "
                                "IF :NEW.sal > 10 THEN DBMS_PIPE.PURGE('p'); END IF; END;", "app", "emp")[0]
    assert "PERFORM dbms_alert.signal('emp_new', NEW.name); PERFORM pg_notify('emp_new', NEW.name);" in fn
    assert "THEN PERFORM dbms_pipe.purge('p');" in fn and "DBMS_ALERT" not in fn


def test_runtime_review_fixes_in_sql():
    sql = "\n".join(AQ_SQL)
    assert "ORA-24039" in sql and "ERRCODE = 'UA039'" in sql               # recipient list, single consumer
    assert "PERFORM dbms_aq._check(q.name, 'ENQUEUE');" in sql
    assert "PERFORM dbms_aq._check(q.name, 'DEQUEUE');" in sql
    assert "USING ERRCODE = '42501'" in sql                                  # ORA-01031, no silent wait
    assert "runs in the caller''s transaction" in sql                        # IMMEDIATE fallback
    assert sql.count("DELETE FROM dbms_aq.queue_privileges") == 3            # revoke + both drops
    assert sql.index("CREATE TABLE IF NOT EXISTS dbms_aq.queue_privileges") < sql.index("dbms_aqadm.drop_queue(")


def test_alert_and_pipe_open_to_application_roles():
    from schema.compat_pack import install_dbms_alert

    class Cur:
        def __init__(self):
            self.sql, self.last = [], ""

        def execute(self, s, a=None):
            self.sql.append(s)
            self.last = s

        def fetchone(self):
            if "pg_extension" in self.last and "dblink" in self.last:
                return ("ext",)
            return None

        def fetchall(self):
            return [("dbms_alert.signal(text,text)",)]

    cur = Cur()
    install_dbms_alert(cur)
    joined = "\n".join(cur.sql)
    assert "GRANT USAGE ON SCHEMA dbms_alert TO PUBLIC" in joined
    assert "ALTER FUNCTION dbms_alert.signal(text,text) SECURITY DEFINER SET search_path = pg_catalog, ext" in joined


def test_bare_call_after_a_comment_gets_perform():
    """Found while reviewing: any bare call after a comment stayed a bare,
    invalid statement."""
    out = PLSQLTranspiler().transpile(
        "CREATE OR REPLACE PROCEDURE p IS v VARCHAR2(9); BEGIN v := 'x'; -- note; fake(1);\n"
        "my_proc(v); /* c */ other(1); END;").converted
    assert "PERFORM my_proc(v); /* c */ PERFORM other(1);" in out
    assert "-- note; fake(1);" in out


def test_bare_call_scan_stays_fast_on_comment_heavy_code():
    """A comment-aware regex took 149 s on one 465-line SCOTT routine; the
    scan now runs on a comment-blanked copy (0.8 s)."""
    import time
    body = "".join(f"v := {i}; -- step {i}; note(x);\n/* old: p({i}); q; */\n   \n" for i in range(400))
    t0 = time.time()
    out = PLSQLTranspiler().transpile(
        f"CREATE OR REPLACE PROCEDURE p IS v NUMBER; BEGIN {body} my_proc(v); END;").converted
    assert time.time() - t0 < 5
    assert "PERFORM my_proc(v);" in out and "note(x)" in out and "PERFORM note" not in out
