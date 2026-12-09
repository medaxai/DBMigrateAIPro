"""OracleApplier — CDC into an Oracle target (Oracle → Oracle replication)."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

from cdc.chain import OracleApplier
from cdc.logminer import CDCEvent, CDCOperation


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._rows = []
        self._batch_errors = []

    def execute(self, sql, params=None):
        self.conn.log.append(("execute", " ".join(sql.split()), list(params or [])))
        if "all_cons_columns" in sql:
            self._rows = [("ID",)]
        elif "all_tab_cols" in sql:
            self._rows = [("ID", "NUMBER"), ("NAME", "VARCHAR2"), ("AT", "TIMESTAMP(6)")]
        else:
            self._rows = []

    def executemany(self, sql, seq, batcherrors=False):
        seq = list(seq)
        self.conn.log.append(("executemany", " ".join(sql.split()), seq))
        self._batch_errors = [SimpleNamespace(offset=i, code=1, message="unique constraint")
                              for i, p in enumerate(seq) if p[0] in self.conn.existing]

    def getbatcherrors(self):
        return self._batch_errors

    def fetchall(self):
        return self._rows

    def fetchone(self):
        return None


class FakeConn:
    def __init__(self, existing=()):
        self.log, self.existing = [], set(existing)

    def cursor(self):
        return FakeCursor(self)

    def commit(self):
        self.log.append(("commit",))

    def rollback(self):
        self.log.append(("rollback",))


def _applier(existing=()):
    a = OracleApplier({}, link_name="o2o", defer_constraints=False)
    a._conn = FakeConn(existing)
    a._schema_ready = True
    return a


def _ev(op, row, old=None, scn=1, xid="T1", commit=100):
    return CDCEvent(scn=scn, timestamp=datetime.now(), operation=op, schema="SRC",
                    table="T", row_data=row, old_data=old or {}, tx_id=xid, commit_scn=commit)


def test_insert_update_delete_sql_and_binds():
    a = _applier()
    a.apply(_ev(CDCOperation.INSERT, {"ID": 1, "NAME": "a", "AT": "2026-10-21 10:00:00.000000"}),
            "COPY1.T")
    a.apply(_ev(CDCOperation.UPDATE, {"NAME": "b"}, {"ID": 1, "NAME": "a"}), "COPY1.T")
    a.apply(_ev(CDCOperation.DELETE, {}, {"ID": 1, "NAME": "b"}), "COPY1.T")
    a.commit()
    dml = [x for x in a._conn.log if x[0] in ("execute", "executemany")
           and x[1].split()[0] in ("INSERT", "UPDATE", "DELETE")]
    assert dml[0][1] == 'INSERT INTO COPY1.T ("ID", "NAME", "AT") VALUES (:1, :2, :3)'
    # a one-row run is a plain execute; timestamps stay text (session masks
    # equal the reader's)
    assert dml[0][0] == "execute" and dml[0][2] == [1, "a", "2026-10-21 10:00:00.000000"]
    assert dml[1][1] == 'UPDATE COPY1.T SET "NAME" = :1 WHERE "ID" = :2' and dml[1][2] == ["b", 1]
    assert dml[2][1] == 'DELETE FROM COPY1.T WHERE "ID" = :1' and dml[2][2] == [1]


def test_replayed_insert_becomes_an_update():
    a = _applier(existing={2})
    for i in (1, 2, 3):
        a.apply(_ev(CDCOperation.INSERT, {"ID": i, "NAME": f"n{i}"}), "COPY1.T")
    a.commit()
    log = a._conn.log
    many = [x for x in log if x[0] == "executemany"]
    assert len(many) == 1 and len(many[0][2]) == 3          # one array insert
    upd = [x for x in log if x[0] == "execute" and x[1].startswith("UPDATE")]
    assert upd == [("execute", 'UPDATE COPY1.T SET "ID" = :1, "NAME" = :2 WHERE "ID" = :3',
                    [2, "n2", 2])]
    assert log[-1] == ("commit",)


def test_checkpoint_merged_in_the_same_commit():
    a = _applier()
    a.apply(_ev(CDCOperation.INSERT, {"ID": 1}, commit=4242), "COPY1.T")
    a.commit()
    log = a._conn.log
    merge = [i for i, x in enumerate(log) if x[0] == "execute" and x[1].startswith("MERGE INTO DBM_CDC_CHECKPOINT")]
    assert merge and log[merge[0]][2] == ["o2o", 4242, None]
    assert log[merge[0] + 1] == ("commit",)                  # data + checkpoint together


def test_no_release_savepoint_on_oracle():
    a = _applier()
    cur = a._conn.cursor()
    a._release_savepoint(cur)
    assert a._conn.log == []
