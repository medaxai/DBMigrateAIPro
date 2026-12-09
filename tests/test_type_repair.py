"""Type-aware repair: Oracle's implicit conversions fixed using the target's
real column types (only when the column resolves unambiguously)."""
from schema.type_repair import repair

T = {"t": {"id": "numeric", "d": "timestamp without time zone", "n": "numeric", "s": "character varying"},
     "u": {"d2": "date", "x": "text"}}


def test_text_into_date_and_number_columns():
    out, notes = repair("INSERT INTO t (d, n, s) VALUES (TO_CHAR(now(),'DD-MON-YY'), '12', 'abc');", T)
    assert "VALUES (ora_to_date(TO_CHAR(now(),'DD-MON-YY')), ('12')::numeric, 'abc')" in out
    assert len(notes) == 2


def test_insert_select_keeps_aliases_and_maps_by_position():
    out, _ = repair("INSERT INTO t (s, d) SELECT 'a' AS s, TO_CHAR(now(),'DD')AS d FROM x;", T)
    assert "ora_to_date(TO_CHAR(now(),'DD'))AS d FROM x" in out
    out, _ = repair("INSERT INTO t SELECT 1, TO_CHAR(now()), 2, 'y' FROM x;", T)
    assert "ora_to_date(TO_CHAR(now()))" in out           # 2nd column of t is d


def test_update_set_from_text():
    out, _ = repair("UPDATE t x SET d = '01-JAN-24', n = n + 1, s = 'q' WHERE id = 1;", T)
    assert "SET d = ora_to_date('01-JAN-24'), n = n + 1, s = 'q' WHERE" in out


def test_nls_literal_compared_with_date_column():
    out, _ = repair("SELECT 1 FROM t a JOIN u b ON a.id = 1 WHERE a.d >= '01-JAN-24' "
                    "AND b.d2 < '2024-01-01' AND a.s = '01-JAN-24' AND '05-JAN-24' > d;", T)
    assert "a.d >= ora_to_date('01-JAN-24')" in out
    assert "b.d2 < '2024-01-01'" in out                   # ISO is fine as it is
    assert "a.s = '01-JAN-24'" in out                     # not a date column
    assert "ora_to_date('05-JAN-24') > d" in out


def test_between_and_unknown_columns():
    out, _ = repair("SELECT 1 FROM t WHERE d BETWEEN '01-JAN-24' AND '2024-02-01';", T)
    assert "d BETWEEN ora_to_date('01-JAN-24') AND '2024-02-01'" in out
    src = "SELECT 1 FROM t WHERE unknowncol > '01-JAN-24';"
    assert repair(src, T) == (src, [])                    # never guesses


def test_ambiguous_bare_column_is_left_alone():
    types = {"a": {"d": "timestamp without time zone"}, "b": {"d": "character varying"}}
    src = "SELECT 1 FROM a, b WHERE d > '01-JAN-24';"
    assert repair(src, types)[0] == src
