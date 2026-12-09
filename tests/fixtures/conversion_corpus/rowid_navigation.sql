CREATE OR REPLACE PROCEDURE dedupe_contacts IS
BEGIN
  DELETE FROM contacts c
   WHERE c.ROWID > (SELECT MIN(d.ROWID) FROM contacts d
                     WHERE d.email = c.email);
  COMMIT;
END dedupe_contacts;
