"""CDC LOB lookup: large LOB values (SEL_LOB_LOCATOR + LOB_WRITE in the redo)
are re-read from the source at the commit SCN and emitted as an UPDATE.

The redo shapes below are copied from a live Oracle 19c LogMiner session."""

from __future__ import annotations

from datetime import datetime

from cdc.logminer import CDCOperation, LogMinerReader

SEL_LOB = ('DECLARE \n loc_c CLOB; \n buf_c VARCHAR2(6162); \n loc_b BLOB; \n buf_b RAW(6162); \n'
           ' loc_nc NCLOB; \n buf_nc NVARCHAR2(6162); \nBEGIN\n select "DOC" into loc_c from '
           '"ERAS"."DBM_LOB_PROBE" where "ID" = \'2\' and "NOTE" = \'big\' for update; \n'
           ' buf_c := \'BBBB\';\n  dbms_lob.write(loc_c, 4, 1, buf_c);\nEND;')


class _Cur:
    def __init__(self, conn): self.conn, self.row = conn, None
    def execute(self, sql, params=None, **kw):
        params = params if params is not None else kw
        self.conn.calls.append((" ".join(sql.split()), params))
        if "ALL_CONSTRAINTS" in sql:
            self.rows = [(c,) for c in self.conn.pk]
            return
        if "AS OF SCN" in sql and self.conn.flashback_error:
            raise RuntimeError(self.conn.flashback_error)
        self.rows = [] if self.conn.value is self.conn.MISSING else [(self.conn.value,)]
    def fetchall(self): return self.rows
    def fetchone(self): return self.rows[0] if self.rows else None


class _Conn:
    MISSING = object()
    def __init__(self, value="B" * 10000, pk=("ID",), flashback_error=None):
        self.value, self.pk, self.flashback_error, self.calls = value, list(pk), flashback_error, []
    def cursor(self): return _Cur(self)


def _event(conn, commit_scn=900):
    return LogMinerReader(config={})._lob_refresh_event(
        conn, 800, commit_scn, datetime(2026, 10, 19), "ERAS", "DBM_LOB_PROBE", SEL_LOB, "XID1")


def test_large_clob_becomes_an_update_with_the_committed_value():
    conn = _Conn()
    ev = _event(conn)
    assert ev.operation is CDCOperation.UPDATE
    assert ev.row_data == {"DOC": "B" * 10000}
    assert ev.old_data == {"ID": "2", "NOTE": "big"}          # applier keys on target PK
    assert ev.commit_scn == 900 and ev.tx_id == "XID1"
    sql, params = conn.calls[-1]
    assert 'SELECT "DOC" FROM "ERAS"."DBM_LOB_PROBE" AS OF SCN :scn WHERE "ID" = :k0' == sql
    assert params == {"scn": 900, "k0": "2"}                    # PK only, not NOTE


def test_without_a_pk_the_whole_before_image_keys_the_read():
    conn = _Conn(pk=())
    _event(conn)
    sql, params = conn.calls[-1]
    assert '"ID" = :k0 AND "NOTE" = :k1' in sql and params["k1"] == "big"


def test_flashback_unavailable_falls_back_to_current_value():
    conn = _Conn(flashback_error="ORA-01555: snapshot too old")
    ev = _event(conn)
    assert ev.row_data == {"DOC": "B" * 10000}
    assert "AS OF" not in conn.calls[-1][0]


def test_other_errors_are_not_swallowed():
    conn = _Conn(flashback_error="ORA-00942: table or view does not exist")
    try:
        _event(conn)
    except RuntimeError as e:
        assert "ORA-00942" in str(e)
    else:
        raise AssertionError("expected the error to propagate")


def test_row_deleted_later_in_the_transaction_yields_no_event():
    assert _event(_Conn(value=_Conn.MISSING)) is None


def test_lob_locator_value_is_read():
    class Lob:
        def read(self): return "from locator"
    assert _event(_Conn(value=Lob())).row_data == {"DOC": "from locator"}


def test_same_row_same_commit_is_read_once():
    conn = _Conn()
    r = LogMinerReader(config={})
    for _ in range(3):
        r._lob_refresh_event(conn, 800, 900, None, "ERAS", "DBM_LOB_PROBE", SEL_LOB, "X")
    assert sum("SELECT \"DOC\"" in s for s, _ in conn.calls) == 1


def test_empty_lob_placeholders_are_empty_not_text():
    r = LogMinerReader(config={})
    ins = r._parse_sql_values('insert into "ERAS"."T"\n values\n "ID" = 1,\n "DOC" = EMPTY_CLOB();',
                              CDCOperation.INSERT)
    assert ins == {"ID": 1, "DOC": ""}
    assert r._coerce_value("EMPTY_BLOB()") == b""


def test_changes_are_mined_in_redo_order_within_a_transaction():
    """Same-SCN changes have no defined order by SCN alone; live, an INSERT
    and its follow-up UPDATE came back reversed. The redo byte address is the
    write order."""
    sql = " ".join(LogMinerReader._CONTENTS_SQL.split())
    assert "ORDER BY COMMIT_SCN, XID, SCN, RBASQN, RBABLK, RBABYTE" in sql
    assert "'SEL_LOB_LOCATOR'" in sql


def test_poll_routes_sel_lob_locator_to_the_lookup():
    class PollConn(_Conn):
        def cursor(self):
            outer = self
            class C(_Cur):
                arraysize = 0
                def fetchmany(self, n):
                    out, self.rows = self.rows[:n], self.rows[n:]
                    return out
                def execute(self, sql, params=None, **kw):
                    if "V$LOGMNR_CONTENTS" in sql:
                        self.rows = [
                            (800, 900, datetime(2026, 10, 19), "INSERT", "ERAS", "DBM_LOB_PROBE", None,
                             'insert into "ERAS"."DBM_LOB_PROBE"\n values\n "ID" = 2,\n "NOTE" = \'big\',\n'
                             ' "DOC" = EMPTY_CLOB();', None, "X"),
                            (801, 900, datetime(2026, 10, 19), "SEL_LOB_LOCATOR", "ERAS", "DBM_LOB_PROBE",
                             None, SEL_LOB, None, "X"),
                        ]
                        return
                    super().execute(sql, params, **kw)
            return C(outer)
    r = LogMinerReader(config={}, tables=["ERAS.DBM_LOB_PROBE"])
    evs = r._poll(PollConn(), 0)
    assert [e.operation for e in evs] == [CDCOperation.INSERT, CDCOperation.UPDATE]
    assert evs[0].row_data["DOC"] == "" and evs[1].row_data == {"DOC": "B" * 10000}
