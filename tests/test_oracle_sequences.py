"""Oracle sequences are created on the target, and NEXTVAL keeps the real name."""
from schema.oracle_sequences import PG_BIGINT_MAX, migrate_oracle_sequences, sequence_ddl
from schema.transpiler import PLSQLTranspiler


def test_default_oracle_maxvalue_is_clamped_to_bigint():
    ddl = sequence_ddl("s", "BBD_SEQ", 1, 10**28 - 1, 1, "N", 20, 1041)
    assert f"MAXVALUE {PG_BIGINT_MAX}" in ddl
    assert "START WITH 1041" in ddl
    assert '"s"."bbd_seq"' in ddl and "NO CYCLE" in ddl and "CACHE 20" in ddl


def test_descending_cycling_sequence():
    ddl = sequence_ddl("s", "DOWN", -10**27, -1, -1, "Y", 0, -5)
    assert "INCREMENT BY -1" in ddl and f"MINVALUE {-PG_BIGINT_MAX - 1}" in ddl
    assert "MAXVALUE -1" in ddl and "START WITH -5" in ddl and " CYCLE" in ddl
    assert "CACHE 1" in ddl                     # Oracle NOCACHE = 0; PG needs >= 1


def test_start_is_kept_inside_bounds():
    assert "START WITH 100" in sequence_ddl("s", "X", 1, 100, 1, "N", 20, 120)


class _Src:
    def fetchall(self, sql, params):
        assert params == {"s": "SCOTT"}
        return [("A_SEQ", 1, 10**28, 1, "N", 20, 7), ("BAD", 1, 10**28, 1, "N", 20, 1)]


class _Tgt:
    def __init__(self):
        self.ran = []

    def execute(self, sql):
        if '"bad"' in sql:
            raise RuntimeError("permission denied for schema s\nDETAIL: x")
        self.ran.append(sql)


def test_one_failure_is_reported_and_the_rest_created():
    tgt = _Tgt()
    res = migrate_oracle_sequences(_Src(), tgt, "SCOTT", "s")
    assert res.created == ["A_SEQ"]
    assert res.failed == [("BAD", "permission denied for schema s")]
    assert len(tgt.ran) == 1 and len(res.ddl) == 2


def test_seq_prefixed_names_are_not_replaced_by_a_placeholder():
    out = PLSQLTranspiler().transpile(
        "CREATE OR REPLACE PROCEDURE p IS v NUMBER; BEGIN "
        "SELECT SEQ_ORDER_ID.NEXTVAL INTO v FROM DUAL; "
        "v := SCOTT.SEQ_LINE.CURRVAL; END;").converted
    assert "seq_name" not in out
    assert "nextval('SEQ_ORDER_ID')" in out
    assert "currval('SEQ_LINE')" in out and "SCOTT." not in out
