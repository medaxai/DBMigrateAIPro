-- ============================================================================
-- CHAR(n) keeps its blank padding in Oracle's string functions
-- Written for:  Oracle Database 19c, schema BANKCORE (any schema works)
-- Run with:     sqlplus bankcore@//localhost:1521/migret @char_padding_oracle.sql
-- ============================================================================
SET LINESIZE 120
SET PAGESIZE 100
SET TAB OFF
COLUMN check_name FORMAT A34
COLUMN oracle_result FORMAT A16

CREATE TABLE demo_char_padding (
  branch_code CHAR(5),        -- fixed length: Oracle stores 'A1' as 'A1   '
  branch_name VARCHAR2(10)
);

INSERT INTO demo_char_padding VALUES ('A1', 'A1');
COMMIT;

SELECT 'LENGTH(branch_code)'            AS check_name, TO_CHAR(LENGTH(branch_code))           AS oracle_result FROM demo_char_padding UNION ALL
SELECT 'LENGTH(branch_name)',                          TO_CHAR(LENGTH(branch_name))                            FROM demo_char_padding UNION ALL
SELECT '''['' || branch_code || '']''',               '[' || branch_code || ']'                                FROM demo_char_padding UNION ALL
SELECT 'SUBSTR(branch_code, 3)',                      '[' || SUBSTR(branch_code, 3) || ']'                     FROM demo_char_padding UNION ALL
SELECT 'INSTR(branch_code, '' '')',                   TO_CHAR(INSTR(branch_code, ' '))                         FROM demo_char_padding UNION ALL
SELECT 'REPLACE(branch_code, '' '', ''_'')',          REPLACE(branch_code, ' ', '_')                           FROM demo_char_padding UNION ALL
SELECT 'RPAD(branch_code, 7, ''*'')',                 RPAD(branch_code, 7, '*')                                FROM demo_char_padding UNION ALL
SELECT 'branch_code = ''A1''',                        CASE WHEN branch_code = 'A1' THEN 'TRUE' ELSE 'FALSE' END FROM demo_char_padding UNION ALL
SELECT 'branch_code = branch_name',                   CASE WHEN branch_code = branch_name THEN 'TRUE' ELSE 'FALSE' END FROM demo_char_padding UNION ALL
SELECT 'branch_code = TRIM(branch_code)',             CASE WHEN branch_code = TRIM(branch_code) THEN 'TRUE' ELSE 'FALSE' END FROM demo_char_padding UNION ALL
SELECT 'branch_code > branch_name',                   CASE WHEN branch_code > branch_name THEN 'TRUE' ELSE 'FALSE' END FROM demo_char_padding;

-- Bonus: REGEXP_REPLACE replaces EVERY match unless told otherwise
SELECT REGEXP_REPLACE('aaa', 'a', 'b')    AS all_matches,
       REGEXP_REPLACE('aaa', 'a', 'b', 2) AS from_position_2
FROM dual;

DROP TABLE demo_char_padding PURGE;
EXIT
