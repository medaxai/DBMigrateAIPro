"""Oracle users, roles and grants → PostgreSQL roles and GRANTs.

Oracle and PostgreSQL both have roles, but the models differ:

* An Oracle *user* is an account and a schema. In PostgreSQL the account is a
  role with LOGIN; the schema already exists (the tables were migrated into
  it), and the migrated objects are owned by whoever ran the load.
* Oracle needs no grant to see another schema; PostgreSQL also needs
  ``USAGE`` on the schema. Every grantee of an object therefore gets
  ``GRANT USAGE ON SCHEMA``.
* Package, procedure and function names do not identify a PostgreSQL routine
  (overloads, and a package becomes ``pkg__routine`` functions), so EXECUTE is
  granted by a DO block that finds every matching routine in pg_proc.
* System privileges have no one-to-one mapping. The safe ones are mapped
  (``CREATE SESSION`` → LOGIN, ``SELECT ANY TABLE`` → pg_read_all_data,
  ``CREATE USER`` → CREATEROLE, ...); the powerful ones (DBA, ``... ANY``
  DDL, ``GRANT ANY PRIVILEGE``, SYSDBA) are *reported, never granted*: giving
  someone SUPERUSER is a decision for a person, not a converter.
* Passwords are never migrated: Oracle's hashes cannot be used by
  PostgreSQL. Every login role gets a commented ``ALTER ROLE ... PASSWORD``
  line to fill in, or is created for an external identity provider.

The output is a reviewable, re-runnable SQL script: roles are created only
when missing, and GRANT is idempotent.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Iterable, Optional

from schema.identifiers import pg_ident

# Accounts and roles Oracle creates itself (used when the dictionary has no
# ORACLE_MAINTAINED column, i.e. before 12c).
ORACLE_ACCOUNTS = {
    "SYS", "SYSTEM", "SYSBACKUP", "SYSDG", "SYSKM", "SYSRAC", "SYSMAN", "DBSNMP", "OUTLN", "XDB",
    "ANONYMOUS", "CTXSYS", "MDSYS", "ORDSYS", "ORDDATA", "ORDPLUGINS", "SI_INFORMTN_SCHEMA", "OLAPSYS",
    "WMSYS", "EXFSYS", "APPQOSSYS", "GSMADMIN_INTERNAL", "AUDSYS", "OJVMSYS", "LBACSYS", "DVSYS",
    "DVF", "DIP", "ORACLE_OCM", "MDDATA", "SPATIAL_CSW_ADMIN_USR", "SPATIAL_WFS_ADMIN_USR",
    "APEX_PUBLIC_USER", "FLOWS_FILES", "XS$NULL", "REMOTE_SCHEDULER_AGENT", "GGSYS", "GSMCATUSER",
    "GSMUSER", "GSMROOTUSER", "DBSFWUSER", "SYS$UMF", "PDBADMIN", "MGMT_VIEW", "APEX_030200",
}

#: Oracle predefined roles: never created on PostgreSQL, mapped instead.
PREDEFINED_ROLES = {
    "CONNECT": "LOGIN",
    "RESOURCE": "objects are created in the role's own schema (no grant needed)",
    "DBA": "REPORT",
    "SELECT_CATALOG_ROLE": "pg_read_all_stats, pg_read_all_settings",
    "EXECUTE_CATALOG_ROLE": "REPORT",
    "EXP_FULL_DATABASE": "REPORT",
    "IMP_FULL_DATABASE": "REPORT",
    "DATAPUMP_EXP_FULL_DATABASE": "REPORT",
    "DATAPUMP_IMP_FULL_DATABASE": "REPORT",
    "SCHEDULER_ADMIN": "REPORT",
    "AQ_ADMINISTRATOR_ROLE": "REPORT",
    "AQ_USER_ROLE": "REPORT",
    "GATHER_SYSTEM_STATISTICS": "REPORT",
    "PUBLIC": "PUBLIC",
}

# Oracle table privilege → PostgreSQL privilege (None = no equivalent).
_TABLE_PRIVS = {
    "SELECT": "SELECT", "READ": "SELECT", "INSERT": "INSERT", "UPDATE": "UPDATE",
    "DELETE": "DELETE", "REFERENCES": "REFERENCES", "ALTER": None, "INDEX": None,
    "DEBUG": None, "FLASHBACK": None, "ON COMMIT REFRESH": None, "QUERY REWRITE": None,
    "MERGE VIEW": None, "UNDER": None, "INHERIT PRIVILEGES": None, "KEEP SEQUENCE": None,
}
_TABLE_TYPES = {"TABLE", "VIEW", "MATERIALIZED VIEW"}
_ROUTINE_TYPES = {"PROCEDURE", "FUNCTION", "PACKAGE", "PACKAGE BODY"}


@dataclass
class OraUser:
    name: str
    account_status: str = "OPEN"
    profile: str = "DEFAULT"
    authentication: str = "PASSWORD"     # PASSWORD | EXTERNAL | GLOBAL | NONE


@dataclass
class ObjectGrant:
    grantee: str
    owner: str
    name: str
    obj_type: str          # TABLE | VIEW | SEQUENCE | PROCEDURE | FUNCTION | PACKAGE | TYPE | ...
    privilege: str
    grantable: bool = False
    column: Optional[str] = None


@dataclass
class SecurityModel:
    users: dict = field(default_factory=dict)          # name -> OraUser
    roles: set = field(default_factory=set)            # application roles (not predefined)
    role_grants: list = field(default_factory=list)    # (grantee, role, admin_option)
    sys_privs: list = field(default_factory=list)      # (grantee, privilege, admin_option)
    object_grants: list = field(default_factory=list)  # ObjectGrant
    profiles: dict = field(default_factory=dict)       # profile -> {resource: limit}
    schemas: list = field(default_factory=list)        # migrated Oracle owners
    notes: list = field(default_factory=list)


# ── Extraction ──────────────────────────────────────────────────────────────

class OracleSecurityExtractor:
    """Read users, roles and grants for the migrated schemas.

    Needs the DBA_* views (SELECT_CATALOG_ROLE or SELECT ANY DICTIONARY). In
    scope: the migrated schemas, every user or role that holds a privilege
    on their objects, and every role those hold, followed transitively.
    """

    def __init__(self, conn):
        self.conn = conn            # DB-API connection (python-oracledb)

    def _rows(self, sql: str, params: Optional[dict] = None) -> list:
        cur = self.conn.cursor()
        try:
            cur.execute(sql, params or {})
            return cur.fetchall()
        finally:
            cur.close()

    def _oracle_maintained(self) -> set:
        try:
            rows = self._rows("SELECT username FROM dba_users WHERE oracle_maintained = 'Y' "
                              "UNION SELECT role FROM dba_roles WHERE oracle_maintained = 'Y'")
            return {r[0] for r in rows} | set(PREDEFINED_ROLES)
        except Exception:                      # 11g: no ORACLE_MAINTAINED column
            return ORACLE_ACCOUNTS | set(PREDEFINED_ROLES)

    def extract(self, schemas: Iterable[str]) -> SecurityModel:
        owners = [s.upper() for s in schemas]
        model = SecurityModel(schemas=owners)
        builtin = self._oracle_maintained()
        binds = {f"o{i}": o for i, o in enumerate(owners)}
        in_owners = ", ".join(f":{k}" for k in binds)

        # Object privileges on the migrated schemas' objects (+ column grants).
        rows = self._rows(
            f"SELECT p.grantee, p.owner, p.table_name, NVL(o.object_type, 'TABLE'), p.privilege, p.grantable "
            f"FROM dba_tab_privs p LEFT JOIN dba_objects o ON o.owner = p.owner "
            f" AND o.object_name = p.table_name AND o.object_type NOT IN ('PACKAGE BODY', 'TYPE BODY', "
            f" 'INDEX', 'LOB', 'TABLE PARTITION', 'INDEX PARTITION', 'TABLE SUBPARTITION') "
            f"WHERE p.owner IN ({in_owners})", binds)
        for g, o, n, t, p, gr in rows:
            if g not in builtin or g == "PUBLIC":
                model.object_grants.append(ObjectGrant(g, o, n, t, p, gr == "YES"))
        rows = self._rows(
            f"SELECT grantee, owner, table_name, column_name, privilege, grantable FROM dba_col_privs "
            f"WHERE owner IN ({in_owners})", binds)
        for g, o, n, c, p, gr in rows:
            if g not in builtin or g == "PUBLIC":
                model.object_grants.append(ObjectGrant(g, o, n, "TABLE", p, gr == "YES", column=c))

        # Principals in scope, then their roles transitively.
        principals = set(owners) | {g.grantee for g in model.object_grants if g.grantee != "PUBLIC"}
        seen: set = set()
        frontier = set(principals)
        while frontier:
            batch = sorted(frontier - seen)
            seen |= frontier
            frontier = set()
            for i in range(0, len(batch), 500):
                chunk = batch[i:i + 500]
                b = {f"g{j}": v for j, v in enumerate(chunk)}
                inl = ", ".join(f":{k}" for k in b)
                for grantee, role, adm in self._rows(
                        f"SELECT grantee, granted_role, admin_option FROM dba_role_privs "
                        f"WHERE grantee IN ({inl})", b):
                    model.role_grants.append((grantee, role, adm == "YES"))
                    if role not in builtin:
                        frontier.add(role)
                for grantee, priv, adm in self._rows(
                        f"SELECT grantee, privilege, admin_option FROM dba_sys_privs WHERE grantee IN ({inl})", b):
                    model.sys_privs.append((grantee, priv, adm == "YES"))
        all_roles = {r[0] for r in self._rows("SELECT role FROM dba_roles")}
        model.roles = {p for p in seen if p in all_roles and p not in builtin}

        users = [p for p in seen if p not in all_roles and p not in builtin]
        for i in range(0, len(users), 500):
            chunk = users[i:i + 500]
            b = {f"u{j}": v for j, v in enumerate(chunk)}
            inl = ", ".join(f":{k}" for k in b)
            for name, status, profile, auth in self._rows(
                    f"SELECT username, account_status, profile, authentication_type FROM dba_users "
                    f"WHERE username IN ({inl})", b):
                model.users[name] = OraUser(name, status, profile, auth or "PASSWORD")
        profiles = {u.profile for u in model.users.values()}
        if profiles:
            b = {f"p{j}": v for j, v in enumerate(sorted(profiles | {"DEFAULT"}))}
            inl = ", ".join(f":{k}" for k in b)
            for prof, res, lim in self._rows(
                    f"SELECT profile, resource_name, limit FROM dba_profiles WHERE profile IN ({inl})", b):
                model.profiles.setdefault(prof, {})[res] = lim
        return model


# ── Conversion ──────────────────────────────────────────────────────────────

def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _lit(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


@dataclass
class SecurityScript:
    statements: list = field(default_factory=list)   # (section, sql)
    manual: list = field(default_factory=list)       # things a person must decide
    counts: dict = field(default_factory=dict)

    def render(self) -> str:
        out = ["-- Oracle users, roles and grants converted for PostgreSQL by DBMigrateAIPro.",
               "-- Review before running. Re-runnable: roles are created only when missing.",
               "-- Passwords are NOT migrated (Oracle hashes do not work in PostgreSQL).", ""]
        section = None
        for sec, sql in self.statements:
            if sec != section:
                out += ["", f"-- == {sec} " + "-" * max(4, 66 - len(sec))]
                section = sec
            out.append(sql if sql.endswith(";") or sql.startswith("--") else sql + ";")
        if self.manual:
            out += ["", "-- == Needs a decision (not converted) " + "-" * 30]
            out += [f"-- {m}" for m in self.manual]
        return "\n".join(out) + "\n"

    def summary(self) -> str:
        c = self.counts
        return (f"{c.get('login_roles', 0)} login roles, {c.get('group_roles', 0)} group roles, "
                f"{c.get('role_grants', 0)} role memberships, {c.get('object_grants', 0)} object grants, "
                f"{c.get('system_mapped', 0)} system privileges mapped, "
                f"{c.get('vpd_policies', 0)} VPD policies converted"
                + (f" ({c['vpd_fail_closed']} fail-closed)" if c.get("vpd_fail_closed") else "")
                + f", {len(self.manual)} items need a decision")


class SecurityConverter:
    """Turn a :class:`SecurityModel` into a PostgreSQL script.

    ``schema_map`` maps an Oracle owner to its PostgreSQL schema (default:
    the owner name in lower case). ``pg_major`` selects pg_read_all_data /
    pg_write_all_data (PostgreSQL 14+) or per-schema grants before that.
    ``own_objects`` makes each schema's role the owner of its objects (as in
    Oracle, where the schema user owns them).
    """

    def __init__(self, model: SecurityModel, schema_map: Optional[dict] = None, pg_major: int = 17,
                 own_objects: bool = False):
        self.m = model
        self.schema_map = {k.upper(): v for k, v in (schema_map or {}).items()}
        self.pg_major = pg_major
        self.own_objects = own_objects
        self.script = SecurityScript()

    # names
    def role(self, oracle_name: str) -> str:
        return "PUBLIC" if oracle_name == "PUBLIC" else _q(pg_ident(oracle_name.lower()))

    def schema(self, owner: str) -> str:
        return self.schema_map.get(owner.upper(), owner.lower())

    def _add(self, section: str, sql: str):
        self.script.statements.append((section, sql))

    def _manual(self, text: str):
        if text not in self.script.manual:
            self.script.manual.append(text)

    # memberships, resolved through roles
    def _holds(self, principal: str, what: str) -> bool:
        """Does ``principal`` have system privilege or predefined role ``what``,
        directly or through its roles?"""
        seen, stack = set(), [principal]
        while stack:
            p = stack.pop()
            if p in seen:
                continue
            seen.add(p)
            if any(g == p and pr == what for g, pr, _ in self.m.sys_privs):
                return True
            for g, r, _ in self.m.role_grants:
                if g == p:
                    if r == what:
                        return True
                    stack.append(r)
        return False

    def convert(self) -> SecurityScript:
        m, c = self.m, self.script.counts
        app_roles = sorted(m.roles)
        users = sorted(m.users.values(), key=lambda u: u.name)

        # 1. Roles (group roles first: memberships need them).
        for r in app_roles:
            self._create_role(r, login=False)
            c["group_roles"] = c.get("group_roles", 0) + 1
        for u in users:
            # CONNECT and DBA both carry CREATE SESSION (their own privileges
            # are not read: predefined roles are mapped, not copied).
            login = any(self._holds(u.name, p) for p in ("CREATE SESSION", "CONNECT", "DBA"))
            locked = "LOCKED" in (u.account_status or "")
            self._create_role(u.name, login=login and not locked)
            attrs = []
            limit = self._profile_limit(u.profile, "SESSIONS_PER_USER")
            if limit is not None:
                attrs.append(f"CONNECTION LIMIT {limit}")
            if attrs:
                self._add("Roles", f"ALTER ROLE {self.role(u.name)} {' '.join(attrs)}")
            if login and not locked:
                c["login_roles"] = c.get("login_roles", 0) + 1
                if (u.authentication or "PASSWORD").upper() == "PASSWORD":
                    self._add("Roles", f"-- ALTER ROLE {self.role(u.name)} PASSWORD '...';  "
                                       f"-- set a new password (or use your identity provider)")
                else:
                    self._manual(f"{u.name}: {u.authentication} authentication in Oracle - configure "
                                 f"the matching method in pg_hba.conf (ldap, gss, cert)")
            elif locked:
                self._add("Roles", f"-- {u.name} was {u.account_status} in Oracle: created NOLOGIN")
            if "EXPIRED" in (u.account_status or ""):
                self._add("Roles", f"ALTER ROLE {self.role(u.name)} VALID UNTIL 'now'")
            self._profile_notes(u)

        # 2. Role memberships.
        for grantee, role, admin in sorted(set(m.role_grants)):
            if role in PREDEFINED_ROLES or role not in m.roles:
                self._predefined_role(grantee, role)
                continue
            if grantee not in m.roles and grantee not in m.users:
                continue
            self._add("Role memberships", f"GRANT {self.role(role)} TO {self.role(grantee)}"
                                          + (" WITH ADMIN OPTION" if admin else ""))
            c["role_grants"] = c.get("role_grants", 0) + 1

        # 3. Schema access, ownership and object privileges.
        self._schema_access()
        for g in m.object_grants:
            self._object_grant(g)

        # 4. System privileges.
        for grantee, priv, admin in sorted(set(m.sys_privs)):
            if grantee in m.roles or grantee in m.users:
                self._system_priv(grantee, priv, admin)
        return self.script

    # ── pieces ──────────────────────────────────────────────────────────────

    def _create_role(self, name: str, login: bool):
        ident = pg_ident(name.lower())
        self._add("Roles",
                  f"DO $r$ BEGIN\n"
                  f"  IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = {_lit(ident)}) THEN\n"
                  f"    CREATE ROLE {_q(ident)} {'LOGIN' if login else 'NOLOGIN'};\n"
                  f"  END IF;\n"
                  f"END $r$")
        if login:
            self._add("Roles", f"ALTER ROLE {_q(ident)} LOGIN")

    def _profile_limit(self, profile: str, resource: str) -> Optional[int]:
        val = (self.m.profiles.get(profile, {}) or {}).get(resource)
        if val == "DEFAULT":
            val = (self.m.profiles.get("DEFAULT", {}) or {}).get(resource)
        try:
            return int(val)
        except (TypeError, ValueError):
            return None

    def _profile_notes(self, u: OraUser):
        prof = self.m.profiles.get(u.profile) or {}
        wanted = [r for r in ("PASSWORD_LIFE_TIME", "FAILED_LOGIN_ATTEMPTS", "PASSWORD_VERIFY_FUNCTION",
                              "PASSWORD_REUSE_MAX", "IDLE_TIME")
                  if prof.get(r) not in (None, "DEFAULT", "UNLIMITED", "NULL")]
        if wanted:
            self._manual(f"profile {u.profile} ({', '.join(f'{r}={prof[r]}' for r in wanted)}): "
                         f"PostgreSQL has no password profiles - use your identity provider, the "
                         f"passwordcheck/credcheck extensions, VALID UNTIL, and idle_session_timeout")

    def _predefined_role(self, grantee: str, role: str):
        if role in ("CONNECT",):
            return                              # handled as LOGIN
        if role == "RESOURCE":
            return
        if role == "SELECT_CATALOG_ROLE":
            self._add("System privileges", f"GRANT pg_read_all_stats, pg_read_all_settings TO {self.role(grantee)}")
            self.script.counts["system_mapped"] = self.script.counts.get("system_mapped", 0) + 1
            return
        self._manual(f"{grantee} holds Oracle role {role}: not granted. Decide whether it needs "
                     f"SUPERUSER, pg_monitor, or specific grants")

    def _schema_access(self):
        m = self.m
        by_schema: dict = {}
        for g in m.object_grants:
            by_schema.setdefault(g.owner, set()).add(g.grantee)
        for owner in m.schemas:
            s = self.schema(owner)
            if owner in m.users:
                if self.own_objects:
                    self._add("Schema ownership", f"ALTER SCHEMA {_q(s)} OWNER TO {self.role(owner)}")
                    self._add("Schema ownership", self._reassign_objects(s, self.role(owner)))
                else:
                    self._add("Schema ownership", f"GRANT USAGE, CREATE ON SCHEMA {_q(s)} TO {self.role(owner)}")
            for grantee in sorted(by_schema.get(owner, ())):
                self._add("Schema access", f"GRANT USAGE ON SCHEMA {_q(s)} TO {self.role(grantee)}")

    @staticmethod
    def _reassign_objects(schema: str, role: str) -> str:
        return (f"DO $o$ DECLARE r record; BEGIN\n"
                f"  FOR r IN SELECT c.oid::regclass AS obj, c.relkind FROM pg_class c\n"
                f"    JOIN pg_namespace n ON n.oid = c.relnamespace\n"
                f"   WHERE n.nspname = {_lit(schema)} AND c.relkind IN ('r','p','v','m','S','f')\n"
                f"     AND NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.objid = c.oid\n"
                f"                     AND d.classid = 'pg_class'::regclass AND d.deptype IN ('a','i'))\n"
                f"  LOOP\n"
                f"    EXECUTE format('ALTER %s %s OWNER TO {role.replace(chr(39), chr(39) * 2)}',\n"
                f"      CASE r.relkind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW'\n"
                f"        WHEN 'm' THEN 'MATERIALIZED VIEW' WHEN 'f' THEN 'FOREIGN TABLE' ELSE 'TABLE' END, r.obj);\n"
                f"  END LOOP;\n"
                f"  FOR r IN SELECT p.oid::regprocedure AS obj, p.prokind FROM pg_proc p\n"
                f"    JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = {_lit(schema)}\n"
                f"  LOOP\n"
                f"    EXECUTE format('ALTER %s %s OWNER TO {role.replace(chr(39), chr(39) * 2)}',\n"
                f"      CASE r.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END, r.obj);\n"
                f"  END LOOP;\n"
                f"END $o$")

    def _object_grant(self, g: ObjectGrant):
        s = self.schema(g.owner)
        obj = f"{_q(s)}.{_q(pg_ident(g.name.lower()))}"
        to = self.role(g.grantee)
        opt = " WITH GRANT OPTION" if g.grantable else ""
        t = (g.obj_type or "TABLE").upper()
        priv = g.privilege.upper()
        sec = "Object privileges"
        if t in _ROUTINE_TYPES or (t == "TYPE" and priv == "EXECUTE"):
            if priv not in ("EXECUTE",):
                if priv != "DEBUG":
                    self._manual(f"{priv} on {g.owner}.{g.name} to {g.grantee}: no PostgreSQL equivalent")
                return
            if t == "TYPE":
                self._add(sec, f"GRANT USAGE ON TYPE {obj} TO {to}{opt}")
            else:
                self._add(sec, self._grant_routines(s, g.name.lower(), t == "PACKAGE", to, opt))
        elif t == "SEQUENCE":
            if priv == "SELECT":
                self._add(sec, f"GRANT USAGE, SELECT ON SEQUENCE {obj} TO {to}{opt}")
            elif priv == "ALTER":
                self._add(sec, f"GRANT UPDATE ON SEQUENCE {obj} TO {to}{opt}")
            else:
                self._manual(f"{priv} on sequence {g.owner}.{g.name} to {g.grantee}: no PostgreSQL equivalent")
                return
        elif t in _TABLE_TYPES or t == "TABLE":
            pg = _TABLE_PRIVS.get(priv, None)
            if pg is None:
                if priv in ("ALTER", "INDEX"):
                    self._manual(f"{priv} on {g.owner}.{g.name} to {g.grantee}: in PostgreSQL only the owner "
                                 f"(or a member of the owning role) can do this - grant the owning role if needed")
                elif priv not in ("DEBUG", "FLASHBACK", "QUERY REWRITE", "ON COMMIT REFRESH", "MERGE VIEW"):
                    self._manual(f"{priv} on {g.owner}.{g.name} to {g.grantee}: no PostgreSQL equivalent")
                return
            col = f" ({_q(g.column.lower())})" if g.column else ""
            self._add(sec, f"GRANT {pg}{col} ON TABLE {obj} TO {to}{opt}")
        elif t == "DIRECTORY":
            self._manual(f"{priv} on directory {g.name} to {g.grantee}: use pg_read_server_files / "
                         f"pg_write_server_files or move file access out of the database")
            return
        else:
            self._manual(f"{priv} on {t.lower()} {g.owner}.{g.name} to {g.grantee}: not converted")
            return
        self.script.counts["object_grants"] = self.script.counts.get("object_grants", 0) + 1

    @staticmethod
    def _grant_routines(schema: str, name: str, package: bool, to: str, opt: str) -> str:
        """EXECUTE on every PostgreSQL routine that came from this Oracle
        routine or package: all overloads, and ``pkg__*`` for a package."""
        like = (name.replace("\\", "\\\\").replace("_", "\\_").replace("%", "\\%") + "\\_\\_%")
        match = f"p.proname LIKE {_lit(like)}" if package else f"p.proname = {_lit(name)}"
        to_lit = to.replace("'", "''")
        return (f"DO $g$ DECLARE r record; BEGIN\n"
                f"  FOR r IN SELECT p.oid::regprocedure AS sig, p.prokind FROM pg_proc p\n"
                f"    JOIN pg_namespace n ON n.oid = p.pronamespace\n"
                f"   WHERE n.nspname = {_lit(schema)} AND {match}\n"
                f"  LOOP\n"
                f"    EXECUTE format('GRANT EXECUTE ON %s %s TO {to_lit}{opt}',\n"
                f"      CASE r.prokind WHEN 'p' THEN 'PROCEDURE' ELSE 'FUNCTION' END, r.sig);\n"
                f"  END LOOP;\n"
                f"END $g$")

    def _system_priv(self, grantee: str, priv: str, admin: bool):
        to = self.role(grantee)
        sec = "System privileges"
        schemas = [self.schema(o) for o in self.m.schemas]
        mapped = True
        if priv in ("CREATE SESSION", "UNLIMITED TABLESPACE", "ALTER SESSION"):
            return                                   # LOGIN / no quotas / always allowed
        if priv in ("CREATE TABLE", "CREATE VIEW", "CREATE SEQUENCE", "CREATE PROCEDURE", "CREATE TRIGGER",
                    "CREATE TYPE", "CREATE SYNONYM", "CREATE MATERIALIZED VIEW"):
            return                                   # own schema: covered by schema ownership
        if priv in ("SELECT ANY TABLE", "READ ANY TABLE"):
            if self.pg_major >= 14:
                self._add(sec, f"GRANT pg_read_all_data TO {to}")
            else:
                for s in schemas:
                    self._add(sec, f"GRANT USAGE ON SCHEMA {_q(s)} TO {to}")
                    self._add(sec, f"GRANT SELECT ON ALL TABLES IN SCHEMA {_q(s)} TO {to}")
        elif priv in ("INSERT ANY TABLE", "UPDATE ANY TABLE", "DELETE ANY TABLE"):
            if self.pg_major >= 14:
                self._add(sec, f"GRANT pg_write_all_data TO {to}")
                self._manual(f"{grantee} had {priv}: mapped to pg_write_all_data, which also allows the "
                             f"other two of INSERT/UPDATE/DELETE")
            else:
                verb = priv.split()[0]
                for s in schemas:
                    self._add(sec, f"GRANT USAGE ON SCHEMA {_q(s)} TO {to}")
                    self._add(sec, f"GRANT {verb} ON ALL TABLES IN SCHEMA {_q(s)} TO {to}")
        elif priv == "EXECUTE ANY PROCEDURE":
            for s in schemas:
                self._add(sec, f"GRANT USAGE ON SCHEMA {_q(s)} TO {to}")
                self._add(sec, f"GRANT EXECUTE ON ALL ROUTINES IN SCHEMA {_q(s)} TO {to}")
        elif priv == "SELECT ANY SEQUENCE":
            for s in schemas:
                self._add(sec, f"GRANT USAGE ON SCHEMA {_q(s)} TO {to}")
                self._add(sec, f"GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA {_q(s)} TO {to}")
        elif priv == "SELECT ANY DICTIONARY":
            self._add(sec, f"GRANT pg_read_all_stats, pg_read_all_settings TO {to}")
        elif priv in ("CREATE USER", "ALTER USER", "DROP USER", "CREATE ROLE"):
            self._add(sec, f"ALTER ROLE {to} CREATEROLE")
        elif priv == "EXEMPT ACCESS POLICY":
            self._add(sec, f"ALTER ROLE {to} BYPASSRLS")           # not subject to VPD / RLS
        elif priv in ("ENQUEUE ANY QUEUE", "DEQUEUE ANY QUEUE", "MANAGE ANY QUEUE"):
            # Advanced Queuing (compatibility pack's dbms_aq); skipped when it is not installed.
            name = to.strip('"')
            self._add(sec, f"SELECT dbms_aqadm.grant_system_privilege('{priv.replace(' QUEUE', '').replace(' ', '_')}', "
                           f"'{name}', {'true' if admin else 'false'}) "
                           f"WHERE to_regproc('dbms_aqadm.grant_system_privilege') IS NOT NULL")
        else:
            mapped = False
            self._manual(f"{grantee} has system privilege {priv}"
                         + (" WITH ADMIN OPTION" if admin else "")
                         + ": not granted (PostgreSQL has no equivalent short of ownership or SUPERUSER)")
        if mapped:
            self.script.counts["system_mapped"] = self.script.counts.get("system_mapped", 0) + 1
            if admin:
                self._manual(f"{grantee} had {priv} WITH ADMIN OPTION: the PostgreSQL grant is not re-grantable")


def convert_security(conn, schemas: Iterable[str], schema_map: Optional[dict] = None,
                     pg_major: int = 17, own_objects: bool = False, vpd: bool = True) -> SecurityScript:
    schemas = list(schemas)
    model = OracleSecurityExtractor(conn).extract(schemas)
    script = SecurityConverter(model, schema_map, pg_major, own_objects).convert()
    if vpd:
        from schema.vpd_converter import convert_policies, extract_policies
        try:
            policies = extract_policies(conn, schemas)
        except Exception as exc:                       # no access to DBA_POLICIES
            script.manual.append(f"VPD policies not read ({str(exc).splitlines()[0]}): grant "
                                 f"SELECT_CATALOG_ROLE to read DBA_POLICIES")
            policies = []
        res = convert_policies(policies, schema_map)
        for st in res.statements:
            script.statements.append(("Row-level security (Oracle VPD)", st))
        script.manual += res.manual
        script.counts["vpd_policies"] = res.converted
        script.counts["vpd_fail_closed"] = res.fail_closed
    return script
