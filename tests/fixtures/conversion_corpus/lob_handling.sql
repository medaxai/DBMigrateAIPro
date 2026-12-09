CREATE OR REPLACE PROCEDURE store_document (
  p_doc_id  IN NUMBER,
  p_content IN CLOB
) IS
  v_len NUMBER;
BEGIN
  v_len := DBMS_LOB.GETLENGTH(p_content);
  IF v_len = 0 THEN
    RAISE_APPLICATION_ERROR(-20020, 'Empty document');
  END IF;

  INSERT INTO documents (doc_id, content, byte_size, stored_on)
  VALUES (p_doc_id, p_content, v_len, SYSDATE);
END store_document;
