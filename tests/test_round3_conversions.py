"""Views, package spec types and exceptions, associative arrays, hierarchical
queries with aliases and sibling order, dynamic SQL binds and the other
constructs found by running the code bench on SCOTT and ERAS."""
from schema.package_converter import PackageConverter
from schema.package_types import rename_types, spec_types
from schema.transpiler import PLSQLTranspiler
from schema.view_converter import view_ddl

SPEC = """PACKAGE pkg AS
  TYPE t_row IS RECORD (id NUMBER, name VARCHAR2(30));
  TYPE t_tab IS TABLE OF t_row;
  TYPE t_map IS TABLE OF NUMBER INDEX BY VARCHAR2(40);
  TYPE t_cur IS REF CURSOR RETURN emp%ROWTYPE;
  e_busy EXCEPTION;
  PRAGMA EXCEPTION_INIT(e_busy, -54);
  FUNCTION rows_of (p IN NUMBER) RETURN t_tab PIPELINED;
  PROCEDURE open_it (p_cur OUT t_cur);
  PROCEDURE lock_it (p IN NUMBER);
END pkg;"""

BODY = """PACKAGE BODY pkg AS
  FUNCTION rows_of (p IN NUMBER) RETURN t_tab PIPELINED IS
    r t_row;
  BEGIN
    FOR x IN (SELECT id, name FROM emp WHERE dept = p) LOOP
      r.id := x.id; r.name := x.name; PIPE ROW(r);
    END LOOP;
    RETURN;
  END rows_of;
  PROCEDURE open_it (p_cur OUT t_cur) IS BEGIN OPEN p_cur FOR SELECT * FROM emp; END open_it;
  PROCEDURE lock_it (p IN NUMBER) IS
    n NUMBER;
  BEGIN
    SELECT sal INTO n FROM emp WHERE id = p FOR UPDATE OF sal NOWAIT;
  EXCEPTION WHEN e_busy THEN NULL;
  END lock_it;
END pkg;"""


def test_spec_types_become_schema_types_named_after_the_package():
    sources, rename = spec_types("PKG", SPEC)
    assert rename["T_TAB"] == "PKG__T_TAB" and rename["T_CUR"] == "REFCURSOR"
    assert "TABLE OF PKG__T_ROW" in sources["PKG__T_TAB"]["TYPE"]
    assert rename_types("x pkg.t_row; y t_row; z 't_row'", rename) == "x PKG__T_ROW; y PKG__T_ROW; z 't_row'"


def test_package_with_spec_types_and_exceptions_converts():
    r = PackageConverter().convert("PKG", SPEC, BODY, target_schema="s")
    names = [n for n, _ in r.routines]
    assert names[:3] == ["pkg__t_map (TYPE)", "pkg__t_row (TYPE)", "pkg__t_tab (TYPE)"]
    text = dict(r.routines)
    assert 'CREATE DOMAIN "s".pkg__t_map AS jsonb' in text["pkg__t_map (TYPE)"]
    assert "RETURNS SETOF pkg__t_row" in text["ROWS_OF"].replace("PKG__T_ROW", "pkg__t_row")
    assert "OUT p_cur REFCURSOR" in text["OPEN_IT"] or "p_cur OUT REFCURSOR" in text["OPEN_IT"]
    lock = text["LOCK_IT"]
    assert "FOR UPDATE NOWAIT" in lock and "OF sal" not in lock
    assert "WHEN lock_not_available THEN" in lock          # spec exception, ORA-54


def test_associative_array_is_jsonb():
    src = """PROCEDURE p IS
  TYPE t_map IS TABLE OF NUMBER INDEX BY VARCHAR2(40);
  m t_map; k VARCHAR2(40); n NUMBER;
BEGIN
  m('a') := 1;
  n := m('a');
  k := m.FIRST;
  WHILE k IS NOT NULL LOOP k := m.NEXT(k); END LOOP;
  IF m.EXISTS('a') THEN m.DELETE('a'); END IF;
  n := m.COUNT;
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "m jsonb;" in out
    assert "m := jsonb_set(coalesce(m, '{}'::jsonb), ARRAY[('a')::text], to_jsonb(1));" in out
    assert "n := (m ->> ('a')::text)::NUMERIC;" in out
    assert 'min(__k COLLATE "C")' in out and "__k COLLATE \"C\" > (k)::text" in out
    assert "coalesce(m ? ('a')::text, false)" in out and "m := coalesce(m, '{}'::jsonb) - ('a')::text;" in out


def test_connect_by_with_alias_and_order_siblings():
    src = """PROCEDURE p (r IN NUMBER) IS BEGIN
  FOR x IN (SELECT a.id, a.name, LEVEL lvl FROM emp a START WITH a.id = r
            CONNECT BY PRIOR a.id = a.mgr ORDER SIBLINGS BY name) LOOP NULL; END LOOP;
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "FROM emp a" in out and "WHERE a.id = r" in out and "JOIN __hier ON a.mgr = __hier.id" in out
    assert "array_cat(ARRAY[a.name], NULL) AS __path" in out
    assert "FROM __hier a ORDER BY __path" in out


def test_dynamic_sql_binds_and_returning_into():
    src = """PROCEDURE p (r IN NUMBER) IS s VARCHAR2(200); n VARCHAR2(80); t VARCHAR2(5) := '10:30'; BEGIN
  s := 'UPDATE emp SET sal = sal WHERE id = :1 ' || 'RETURNING name INTO :2';
  EXECUTE IMMEDIATE s USING r RETURNING INTO n;
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    # The text is assembled at run time: renumbered (and RETURNING ... INTO :2
    # dropped) when it runs, by position as Oracle binds it.
    assert "EXECUTE ora_sql_pos(s) INTO n USING r;" in out and "'10:30'" in out


def test_forall_save_exceptions_collects_failures():
    src = """PROCEDURE p IS
  TYPE t_ids IS TABLE OF NUMBER INDEX BY PLS_INTEGER; v t_ids;
  e_bulk EXCEPTION; PRAGMA EXCEPTION_INIT(e_bulk, -24381);
BEGIN
  FORALL i IN 1 .. v.COUNT SAVE EXCEPTIONS UPDATE emp SET sal = 1 WHERE id = v(i);
EXCEPTION WHEN e_bulk THEN
  FOR j IN 1 .. SQL%BULK_EXCEPTIONS.COUNT LOOP
    DBMS_OUTPUT.PUT_LINE(SQL%BULK_EXCEPTIONS(j).ERROR_INDEX || SQLERRM(-SQL%BULK_EXCEPTIONS(j).ERROR_CODE));
  END LOOP;
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "EXCEPTION WHEN OTHERS THEN" in out and "__bulk_idx := __bulk_idx || i;" in out
    assert "USING ERRCODE = 'UB381'" in out and "WHEN SQLSTATE 'UB381'" in out
    assert "__bulk_idx[j]" in out and "__bulk_msg[j]" in out
    assert "__bulk_idx INTEGER[];" in out


def test_merge_alias_to_clob_and_pipelined_collection():
    src = """PROCEDURE p IS c CLOB; BEGIN
  c := TO_CLOB('x');
  MERGE INTO dept t USING (SELECT 1 id FROM DUAL) s ON (t.id = s.id)
  WHEN MATCHED THEN UPDATE SET t.name = 'a', t.loc = 1;
END;"""
    out = PLSQLTranspiler().transpile(src).converted
    assert "c := ('x')::text;" in out
    assert "UPDATE SET name = 'a', loc = 1" in out


def test_view_is_converted_with_oracle_column_names():
    ddl, _ = view_ddl("V_EMP", "SELECT e.id, NVL(d.name, '-') dn FROM emp e, dept d WHERE e.dept = d.id(+)",
                      ["ID", "DN"], "s")
    assert ddl.startswith('CREATE OR REPLACE VIEW "s"."v_emp" ("id", "dn") AS')
    assert "LEFT JOIN dept d ON e.dept = d.id" in ddl and "COALESCE(d.name, '-')" in ddl


def test_reverse_for_loop_bounds_are_swapped():
    out = PLSQLTranspiler().transpile(
        "PROCEDURE p IS BEGIN FOR i IN REVERSE 1..10 LOOP NULL; END LOOP; "
        "FOR j IN REVERSE lo + 1 .. hi(2) LOOP NULL; END LOOP; END;").converted
    assert "FOR i IN REVERSE 10 .. 1 LOOP" in out          # PL/pgSQL counts down from the first bound
    assert "FOR j IN REVERSE hi(2) .. lo + 1 LOOP" in out


def test_savepoint_around_exception_handler_is_dropped():
    out = PLSQLTranspiler().transpile(
        "PROCEDURE p IS BEGIN BEGIN SAVEPOINT s1; UPDATE emp SET sal = 1; "
        "EXCEPTION WHEN OTHERS THEN ROLLBACK TO s1; NULL; END; END;").converted
    assert "SAVEPOINT" not in out.upper() and "ROLLBACK TO" not in out.upper()


def test_savepoint_used_elsewhere_is_not_dropped_as_a_handler():
    # Not the exception-handler form, so it is never silently dropped; since the
    # ROLLBACK TO is the region's last statement it now converts exactly to a
    # sub-block that raises to undo its work (TXN-03, tests/test_savepoints.py).
    out = PLSQLTranspiler().transpile(
        "PROCEDURE p IS BEGIN SAVEPOINT s1; UPDATE emp SET sal = 1; IF 1 = 1 THEN NULL; END IF; "
        "ROLLBACK TO s1; END;").converted
    assert "UPDATE emp SET sal = 1" in out
    assert "RAISE EXCEPTION USING ERRCODE = 'P0S01'" in out and "WHEN SQLSTATE 'P0S01'" in out


def test_virtual_column_becomes_generated_stored_and_disabled_fk_by_version():
    from connectors.base import ColumnMeta, FullTableMeta, ForeignKeyMeta
    from schema.metadata_migrator import MetadataMigrator
    m = MetadataMigrator.__new__(MetadataMigrator)
    m.src_db, m.tgt_db = "oracle", "postgres"
    m._pg_version_num = 180000
    sql = m._virtual_column_sql('"s"."t"', ColumnMeta("TOTAL", "NUMBER", precision=12, scale=2),
                                'NVL("PRICE",0)*"QTY"')
    assert 'ADD COLUMN "total" NUMERIC(12,2) GENERATED ALWAYS AS (COALESCE(price,0)*qty) STORED;' in sql
    assert sql.startswith('SET LOCAL search_path TO "s", oracle_compat, public;')
