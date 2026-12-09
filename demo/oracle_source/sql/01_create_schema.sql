-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  01_create_schema.sql                                                      ║
-- ║  Run as SYSDBA. Creates the DEMO_SRC user (source schema) with the         ║
-- ║  grants required to exercise every feature DBMigrateAIPro touches:         ║
-- ║                                                                            ║
-- ║    • CREATE SESSION   — connect                                            ║
-- ║    • CREATE TABLE     — DDL                                                ║
-- ║    • CREATE SEQUENCE  — for surrogate-key generation in triggers           ║
-- ║    • CREATE PROCEDURE — for the PL/SQL package                             ║
-- ║    • CREATE TRIGGER   — for the audit + threshold triggers                 ║
-- ║    • CREATE MATERIALIZED VIEW — for the MV refresh demo                    ║
-- ║    • CREATE TYPE      — for XMLTYPE                                        ║
-- ║                                                                            ║
-- ║  EXECUTE on DBMS_LOCK + DBMS_OUTPUT is granted so the package can print    ║
-- ║  status during the demo.                                                   ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT Creating user DEMO_SRC ...

CREATE USER demo_src IDENTIFIED BY "DemoSrc#2026"
  DEFAULT TABLESPACE demo_data_tbs
  TEMPORARY TABLESPACE temp
  QUOTA UNLIMITED ON demo_data_tbs
  QUOTA UNLIMITED ON demo_index_tbs;

GRANT
  CREATE SESSION,
  CREATE TABLE,
  CREATE SEQUENCE,
  CREATE PROCEDURE,
  CREATE TRIGGER,
  CREATE MATERIALIZED VIEW,
  CREATE VIEW,
  CREATE SYNONYM,
  CREATE TYPE
TO demo_src;

GRANT EXECUTE ON DBMS_OUTPUT TO demo_src;
GRANT EXECUTE ON DBMS_LOCK   TO demo_src;
GRANT EXECUTE ON DBMS_STATS  TO demo_src;

PROMPT User DEMO_SRC created.
PROMPT Next: connect AS demo_src and run 02_ddl_tables.sql.
PROMPT
PROMPT   sqlplus demo_src/DemoSrc#2026@localhost:1521/FREEPDB1 @sql\02_ddl_tables.sql
