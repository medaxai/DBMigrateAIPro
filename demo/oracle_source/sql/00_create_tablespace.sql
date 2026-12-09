-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  00_create_tablespace.sql                                                  ║
-- ║  Run as SYSDBA from the FREEPDB1 (or any pluggable database) container.    ║
-- ║                                                                            ║
-- ║  Allocates 80 GB across two tablespaces on D:\ora_db. This matches what    ║
-- ║  the data load needs:                                                      ║
-- ║    • DEMO_DATA_TBS    — table segments    (50 GB)                          ║
-- ║    • DEMO_INDEX_TBS   — index segments    (20 GB)                          ║
-- ║                                                                            ║
-- ║  Both AUTOEXTEND ON to a hard cap so we don't accidentally fill the disk.  ║
-- ║  Bigfile tablespaces avoid the 32 GB-per-datafile limit on smallfile TBS.  ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT Creating DEMO_DATA_TBS (50 GB, bigfile, autoextend to 60 GB) ...

CREATE BIGFILE TABLESPACE demo_data_tbs
  DATAFILE 'D:\ora_db\oradata\demo_data_01.dbf'
  SIZE 1G
  AUTOEXTEND ON NEXT 512M MAXSIZE 60G
  EXTENT MANAGEMENT LOCAL AUTOALLOCATE
  SEGMENT SPACE MANAGEMENT AUTO
  LOGGING;

PROMPT Creating DEMO_INDEX_TBS (20 GB, bigfile, autoextend to 25 GB) ...

CREATE BIGFILE TABLESPACE demo_index_tbs
  DATAFILE 'D:\ora_db\oradata\demo_index_01.dbf'
  SIZE 512M
  AUTOEXTEND ON NEXT 256M MAXSIZE 25G
  EXTENT MANAGEMENT LOCAL AUTOALLOCATE
  SEGMENT SPACE MANAGEMENT AUTO
  LOGGING;

PROMPT Tablespaces created. Run 01_create_schema.sql next.
