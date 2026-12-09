"""Post-data objects: failures are reported by name, and source states
(disabled triggers, disabled / NOVALIDATE foreign keys) carry across."""

from __future__ import annotations

from types import SimpleNamespace as NS

from connectors.base import ForeignKeyMeta, TriggerMeta
from schema.metadata_migrator import MetadataMigrator, _object_name


def _meta(fks=(), triggers=()):
    return NS(table_comment="", column_comments={}, primary_key=["ID"],
              unique_constraints=[], check_constraints=[], indexes=[],
              foreign_keys=list(fks), triggers=list(triggers), sequences=[],
              columns=[], column_defaults={})


def _fk(name, enabled=True, validated=True):
    return ForeignKeyMeta(name=name, columns=["DEPT_ID"], ref_schema="HR",
                          ref_table="DEPT", ref_columns=["ID"],
                          enabled=enabled, validated=validated)


def _trig(name, enabled=True):
    return TriggerMeta(name=name, timing="BEFORE", events=["INSERT"],
                       body="BEGIN :NEW.X := 1; END;", enabled=enabled)


class _Tgt:
    """Fake PG target: records SQL, fails statements containing a marker."""
    def __init__(self, fail_on=()):
        self.sql, self.fail_on = [], fail_on
        self._conn = NS(rollback=lambda: self.sql.append("ROLLBACK"))
    def fetchall(self, sql):
        self.sql.append(sql)
        for marker, msg in self.fail_on:
            if marker in sql:
                raise RuntimeError(msg + "\nDETAIL: more")
        return []


def _mm(tgt=None):
    return MetadataMigrator(None, tgt or _Tgt(), "oracle", "postgres")


class TestSourceStates:
    def test_disabled_fk_is_not_created_and_says_why(self):
        out = _mm().collect_all_sql(_meta(fks=[_fk("FK_OFF", enabled=False)]), "s", "emp")
        assert out["foreign_keys"] == []
        assert any("fk_emp_fk_off" in n and "disabled in the source" in n for n in out["notes"])

    def test_novalidate_fk_becomes_not_valid(self):
        out = _mm().collect_all_sql(_meta(fks=[_fk("FK_NV", validated=False)]), "s", "emp")
        assert out["foreign_keys"][0].endswith("NOT VALID;")
        assert any("NOT VALID" in n for n in out["notes"])

    def test_normal_fk_is_fully_validated(self):
        out = _mm().collect_all_sql(_meta(fks=[_fk("FK_OK")]), "s", "emp")
        assert "NOT VALID" not in out["foreign_keys"][0]
        assert out["notes"] == []

    def test_disabled_trigger_is_created_then_disabled(self):
        sqls = _mm()._build_trigger_ddl(_trig("TRG_OFF", enabled=False), "s", "emp")
        assert sqls[-1] == 'ALTER TABLE "s"."emp" DISABLE TRIGGER "TRG_OFF"'
        assert any(s.startswith('CREATE TRIGGER "TRG_OFF"') for s in sqls)

    def test_restore_script_does_not_enable_a_disabled_trigger(self):
        out = _mm().collect_all_sql(
            _meta(triggers=[_trig("TRG_ON"), _trig("TRG_OFF", enabled=False)]), "s", "emp")
        assert out["enable_triggers"] == ['ALTER TABLE "s"."emp" ENABLE TRIGGER "TRG_ON";']
        # USER, not ALL: ALL would also switch off FK enforcement (and needs superuser)
        assert out["disable_triggers"] == ['ALTER TABLE "s"."emp" DISABLE TRIGGER USER;']


class TestFailuresAreReported:
    def test_failed_fk_is_named_with_the_error(self):
        tgt = _Tgt(fail_on=[("FOREIGN KEY", 'insert or update on table "emp" violates '
                                            'foreign key constraint "fk_emp_fk1"')])
        res = _mm(tgt).apply_post_data(_meta(fks=[_fk("FK1")]), "s", "emp")
        assert res["foreign_keys"] == 0
        assert res["failed"] == [("FK", "fk_emp_fk1",
                                  'insert or update on table "emp" violates foreign key '
                                  'constraint "fk_emp_fk1"')]
        assert "ROLLBACK" in tgt.sql          # later objects can still run

    def test_success_has_no_failures(self):
        res = _mm().apply_post_data(_meta(fks=[_fk("FK1")]), "s", "emp")
        assert res["failed"] == [] and res["foreign_keys"] == 1 and res["primary_key"] is True

    def test_triggers_counted_once_each(self):
        res = _mm().apply_post_data(
            _meta(triggers=[_trig("T1"), _trig("T2"), _trig("T3", enabled=False)]), "s", "emp")
        assert res["triggers"] == 3

    def test_failed_trigger_is_named(self):
        tgt = _Tgt(fail_on=[('CREATE TRIGGER "T2"', 'relation "emp" does not exist')])
        res = _mm(tgt).apply_post_data(_meta(triggers=[_trig("T1"), _trig("T2")]), "s", "emp")
        assert res["triggers"] == 1
        assert res["failed"] == [("TRIGGER", "T2", 'relation "emp" does not exist')]

    def test_notes_are_returned(self):
        res = _mm().apply_post_data(_meta(fks=[_fk("FK_OFF", enabled=False)]), "s", "emp")
        assert len(res["notes"]) == 1 and res["failed"] == []


class TestFkPass:
    def test_first_pass_can_leave_fks_and_triggers_out(self):
        tgt = _Tgt()
        res = _mm(tgt).apply_post_data(_meta(fks=[_fk("FK1")], triggers=[_trig("T1")]),
                                       "s", "emp", include_fks=False, include_triggers=False)
        assert res["foreign_keys"] == 0 and res["triggers"] == 0
        assert not any("FOREIGN KEY" in s or "TRIGGER" in s for s in tgt.sql)

    def test_second_pass_creates_only_fks(self):
        tgt = _Tgt()
        res = _mm(tgt).apply_foreign_keys(_meta(fks=[_fk("FK1"), _fk("FK_OFF", enabled=False)]),
                                          "s", "emp")
        assert res == {"foreign_keys": 1, "failed": [], "notes": []}
        ddl = [q for q in tgt.sql if not q.startswith("SHOW")]   # version probe for the disabled FK
        assert len(ddl) == 1 and "FOREIGN KEY" in ddl[0]


def test_object_name_extraction():
    assert _object_name('ALTER TABLE "s"."t" ADD CONSTRAINT "fk_t_a" FOREIGN KEY ...') == "fk_t_a"
    assert _object_name('CREATE INDEX IF NOT EXISTS "idx_t_a" ON "s"."t" (a);') == "idx_t_a"
    assert _object_name('CREATE UNIQUE INDEX "ux" ON t (a)') == "ux"
    assert _object_name('COMMENT ON COLUMN "s"."t"."c" IS \'x\';') == '"s"."t"."c"'
