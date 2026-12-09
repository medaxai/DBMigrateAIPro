"""A foreign key PostgreSQL rejects for incompatible key types is retried
after aligning the referencing column to the referenced key's type."""
from schema.metadata_migrator import MetadataMigrator

FK = ('ALTER TABLE "s"."child" ADD CONSTRAINT "fk_c" FOREIGN KEY ("pid") '
      'REFERENCES "s"."parent" ("id") ON DELETE NO ACTION ON UPDATE NO ACTION;')


class _Tgt:
    def __init__(self):
        self.ran, self.aligned = [], False
        self._conn = None

    def fetchall(self, sql, params=None):
        if sql.startswith("SELECT format_type"):
            rel = params[0]
            return [("bigint",)] if "parent" in rel else [("bigint" if self.aligned else "numeric(30,0)",)]
        self.ran.append(sql)
        if "ALTER COLUMN" in sql:
            self.aligned = True
            return []
        if "FOREIGN KEY" in sql and not self.aligned:
            raise RuntimeError('foreign key constraint "fk_c" cannot be implemented\nDETAIL: ...')
        return []


def _mig(tgt):
    m = MetadataMigrator.__new__(MetadataMigrator)
    m.tgt = tgt
    return m


def test_mismatched_key_type_is_aligned_and_fk_created():
    tgt, notes = _Tgt(), []
    assert _mig(tgt)._exec_fk(FK, notes) is None
    assert any('ALTER COLUMN "pid" TYPE bigint USING "pid"::bigint' in s for s in tgt.ran)
    assert notes and "numeric(30,0) -> bigint" in notes[0]


def test_other_fk_errors_are_returned_unchanged():
    class T(_Tgt):
        def fetchall(self, sql, params=None):
            raise RuntimeError("insert or update violates foreign key constraint")
    assert "violates" in _mig(T())._exec_fk(FK, [])
