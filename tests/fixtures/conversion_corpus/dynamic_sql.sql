CREATE OR REPLACE PROCEDURE purge_partition (p_table IN VARCHAR2, p_part IN VARCHAR2) IS
  v_sql   VARCHAR2(4000);
  v_rows  NUMBER;
BEGIN
  v_sql := 'ALTER TABLE ' || p_table || ' TRUNCATE PARTITION ' || p_part;
  EXECUTE IMMEDIATE v_sql;

  v_sql := 'SELECT COUNT(*) FROM ' || p_table;
  EXECUTE IMMEDIATE v_sql INTO v_rows;

  DBMS_OUTPUT.PUT_LINE('Remaining rows: ' || v_rows);
END purge_partition;
