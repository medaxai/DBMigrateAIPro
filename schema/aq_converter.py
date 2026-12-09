"""Oracle Advanced Queuing definitions → the compatibility pack's dbms_aq.

Converted PL/SQL keeps calling DBMS_AQ.ENQUEUE / DEQUEUE (as dbms_aq.*), so
the queues must exist on the target under the same names. This reads the
queue tables, queues and subscribers of the migrated schemas from the
dictionary (DBA_QUEUE_TABLES, DBA_QUEUES, DBA_QUEUE_SUBSCRIBERS) and writes
the dbms_aqadm calls that recreate them, started or stopped as in Oracle,
with their ENQUEUE/DEQUEUE grants. Names stay qualified by owner
('SCOTT.ORDERS_Q'); each owner is mapped to its PostgreSQL schema
(dbms_aq.schema_aliases), so queues of different schemas never collide and
converted code that names 'SCOTT.ORDERS_Q' finds the queue in dbm_scott.
The script starts with the dbms_aq runtime itself (idempotent), so it runs
on its own. Exception queues are recreated but nothing moves expired
messages into them.

Messages still waiting in Oracle are counted, not copied: drain the queues
(or stop the producers and let the consumers finish) before cutover.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional


def _lit(v) -> str:
    return "NULL" if v is None else "'" + str(v).replace("'", "''") + "'"


@dataclass
class QueueScript:
    statements: list = field(default_factory=list)
    manual: list = field(default_factory=list)
    queues: int = 0

    def render(self, include_runtime: bool = True) -> str:
        head = ["-- Oracle Advanced Queuing definitions for PostgreSQL (DBMigrateAIPro).",
                "-- Re-runnable: the runtime, queues, subscribers and grants are created or updated in place.",
                ""]
        runtime = []
        if include_runtime and self.statements:
            from schema.compat_pack import AQ_SQL
            runtime = ["-- dbms_aq / dbms_aqadm runtime"] + [st + ";" for st in AQ_SQL] + ["", "-- queues"]
        tail = ([""] + [f"-- needs attention: {m}" for m in self.manual]) if self.manual else []
        return "\n".join(head + runtime + [s + ";" for s in self.statements] + tail) + "\n"


def extract_queue_ddl(conn, schemas: Iterable[str], schema_map: Optional[dict] = None) -> QueueScript:
    owners = [s.upper() for s in schemas]
    smap = {k.upper(): v for k, v in (schema_map or {}).items()}
    binds = {f"o{i}": o for i, o in enumerate(owners)}
    inl = ", ".join(f":{k}" for k in binds)
    out = QueueScript()
    cur = conn.cursor()
    try:
        cur.execute(f"SELECT owner, queue_table, object_type, sort_order, recipients FROM dba_queue_tables "
                    f"WHERE owner IN ({inl}) ORDER BY owner, queue_table", binds)
        tables = cur.fetchall()
        cur.execute(f"SELECT owner, name, queue_table, queue_type, max_retries, retry_delay, retention, "
                    f"TRIM(enqueue_enabled), TRIM(dequeue_enabled) FROM dba_queues "
                    f"WHERE owner IN ({inl}) ORDER BY owner, name", binds)
        queues = cur.fetchall()
        cur.execute(f"SELECT owner, queue_name, consumer_name FROM dba_queue_subscribers "
                    f"WHERE owner IN ({inl}) AND consumer_name IS NOT NULL ORDER BY 1, 2, 3", binds)
        subs = cur.fetchall()
    except Exception as exc:
        out.manual.append(f"queues not read ({str(exc).splitlines()[0]}): grant SELECT_CATALOG_ROLE")
        return out
    for owner in sorted({t[0] for t in tables} | {q[0] for q in queues}):
        out.statements.append(
            f"INSERT INTO dbms_aq.schema_aliases (owner, pg_schema) VALUES ({_lit(owner.lower())}, "
            f"{_lit(smap.get(owner, owner.lower()))}) ON CONFLICT (owner) DO UPDATE SET pg_schema = EXCLUDED.pg_schema")
    for owner, qt, otype, sort, recipients in tables:
        # DBA_QUEUE_TABLES says "PRIORITY, ENQUEUE_TIME"; CREATE_QUEUE_TABLE takes ENQ_TIME.
        sort_list = (sort or "ENQ_TIME").replace(" ", "").upper().replace("ENQUEUE_TIME", "ENQ_TIME")
        multi = "true" if (recipients or "").upper() == "MULTIPLE" else "false"
        out.statements.append(
            f"SELECT dbms_aqadm.create_queue_table(queue_table => {_lit(owner + '.' + qt)}, "
            f"queue_payload_type => {_lit((otype or '').split('.')[-1])}, sort_list => {_lit(sort_list)}, "
            f"multiple_consumers => {multi})")
    for owner, name, qt, qtype, retries, delay, retention, enq, deq in queues:
        exc_q = "EXCEPTION" in (qtype or "")
        out.statements.append(
            f"SELECT dbms_aqadm.create_queue(queue_name => {_lit(owner + '.' + name)}, "
            f"queue_table => {_lit(owner + '.' + qt)}, "
            f"queue_type => {1 if exc_q else 0}, max_retries => {int(retries or 0)}, "
            f"retry_delay => {int(delay or 0)}, retention_time => {int(float(retention or 0))})")
        if not exc_q and (enq == "YES" or deq == "YES"):
            out.statements.append(
                f"SELECT dbms_aqadm.start_queue(queue_name => {_lit(owner + '.' + name)}, "
                f"enqueue => {'true' if enq == 'YES' else 'false'}, dequeue => {'true' if deq == 'YES' else 'false'})")
        out.queues += 0 if exc_q else 1
    for owner, qname, consumer in subs:
        out.statements.append(f"SELECT dbms_aqadm.add_subscriber(queue_name => {_lit(owner + '.' + qname)}, "
                              f"subscriber => {_lit(consumer)})")
    # Who may use each queue: the owner (all, as in Oracle) and every
    # ENQUEUE / DEQUEUE grant. Without a grant a role sees no messages
    # (row-level security on the shared message table). A grant to a role
    # that security-ddl has not created yet is skipped by the WHERE.
    normal = [(o, n) for o, n, _, qtype, *_ in queues if "EXCEPTION" not in (qtype or "")]
    grants = []
    for owner, name in normal:
        grants.append(("ALL", f"{owner}.{name}", owner, False))
    if normal:
        qb = {f"q{i}": n for i, (_, n) in enumerate(normal)}
        qin = ", ".join(f":{k}" for k in qb)
        try:
            cur.execute(f"SELECT privilege, owner || '.' || table_name, grantee, grantable FROM dba_tab_privs "
                        f"WHERE owner IN ({inl}) AND table_name IN ({qin}) AND privilege IN ('ENQUEUE', 'DEQUEUE') "
                        f"ORDER BY table_name, grantee, privilege", {**binds, **qb})
            grants += [(p, t, g, gr == "YES") for p, t, g, gr in cur.fetchall()]
        except Exception as exc:
            out.manual.append(f"queue grants not read ({str(exc).splitlines()[0]})")
    for priv, name, grantee, grantable in grants:
        role = "public" if grantee == "PUBLIC" else grantee.lower()
        exists = "" if role == "public" else f" WHERE EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_lit(role)})"
        out.statements.append(
            f"SELECT dbms_aqadm.grant_queue_privilege({_lit(priv)}, {_lit(name)}, {_lit(role)}, "
            f"{'true' if grantable else 'false'}){exists}")
    if normal:
        out.manual.append("queue access follows Oracle's ENQUEUE/DEQUEUE grants; run security-ddl first so "
                          "the roles exist (grants to missing roles are skipped)")
    for owner, qt, *_ in tables:
        try:
            cur.execute(f'SELECT COUNT(*) FROM "{owner}"."{qt}" WHERE state = 0')
            n = cur.fetchone()[0]
            if n:
                out.manual.append(f"{owner}.{qt} holds {n} ready message(s): drain it before cutover "
                                  f"(messages are not copied)")
        except Exception:
            pass
    cur.close()
    return out
