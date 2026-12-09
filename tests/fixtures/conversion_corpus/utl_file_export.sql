CREATE OR REPLACE PROCEDURE export_ledger (p_dir IN VARCHAR2, p_file IN VARCHAR2) IS
  v_handle UTL_FILE.FILE_TYPE;
BEGIN
  v_handle := UTL_FILE.FOPEN(p_dir, p_file, 'W');
  FOR r IN (SELECT entry_id, amount FROM ledger ORDER BY entry_id) LOOP
    UTL_FILE.PUT_LINE(v_handle, r.entry_id || ',' || r.amount);
  END LOOP;
  UTL_FILE.FCLOSE(v_handle);
END export_ledger;
