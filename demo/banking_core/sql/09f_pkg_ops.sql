-- Operations: GL, end-of-day, reporting, archiving, notifications, reconciliation.

CREATE OR REPLACE PACKAGE pkg_gl AS
  PROCEDURE build_journal_from_txns (p_date DATE);
  PROCEDURE post_journal (p_journal_id NUMBER);
  PROCEDURE roll_balances (p_period_code VARCHAR2);
  PROCEDURE close_period (p_period_code VARCHAR2);
  FUNCTION trial_balance_ok (p_period_code VARCHAR2) RETURN BOOLEAN;
  PROCEDURE age_suspense;
END pkg_gl;
/

CREATE OR REPLACE PACKAGE BODY pkg_gl AS
  FUNCTION period_id (p_code VARCHAR2) RETURN NUMBER IS
    l_id gl_period.gl_period_id%TYPE;
  BEGIN
    SELECT gl_period_id INTO l_id FROM gl_period WHERE period_code = p_code;
    RETURN l_id;
  END period_id;

  PROCEDURE build_journal_from_txns (p_date DATE) IS
    l_journal gl_journal.gl_journal_id%TYPE;
    l_period  gl_period.gl_period_id%TYPE;
  BEGIN
    SELECT gl_period_id INTO l_period FROM gl_period WHERE p_date BETWEEN period_start AND period_end;
    INSERT INTO gl_journal (journal_no, gl_period_id, journal_type, posting_date, description, journal_status)
    VALUES ('SYS' || TO_CHAR(p_date, 'YYYYMMDD'), l_period, 'SYSTEM', p_date, 'System journal for ' || TO_CHAR(p_date, 'DD-Mon-YYYY'), 'DRAFT')
    RETURNING gl_journal_id INTO l_journal;
    -- customer legs map to the product's control GL; GL legs post directly
    INSERT INTO gl_journal_line (gl_journal_id, line_no, gl_account_id, debit_amount, credit_amount, lcy_amount, narrative)
    SELECT l_journal, ROW_NUMBER() OVER (ORDER BY gl_account_id, dr_cr), gl_account_id,
           SUM(CASE WHEN dr_cr = 'D' THEN lcy_amount ELSE 0 END), SUM(CASE WHEN dr_cr = 'C' THEN lcy_amount ELSE 0 END),
           SUM(CASE WHEN dr_cr = 'D' THEN lcy_amount ELSE -lcy_amount END), 'Daily summary'
      FROM (SELECT NVL(l.gl_account_id, ga.gl_account_id) AS gl_account_id, l.dr_cr, l.lcy_amount
              FROM txn_leg l
              JOIN txn_header h ON h.txn_header_id = l.txn_header_id
              LEFT JOIN account a ON a.account_id = l.account_id
              LEFT JOIN gl_mapping gm ON gm.product_id = a.product_id AND gm.txn_code_id = h.txn_code_id
              LEFT JOIN gl_account ga ON ga.gl_chart_id = DECODE(l.dr_cr, 'D', gm.dr_gl_chart_id, gm.cr_gl_chart_id)
                                     AND ga.branch_id = a.branch_id AND ga.currency_id = a.currency_id
             WHERE h.posting_date = p_date AND h.txn_status IN ('POSTED', 'REVERSED'))
     WHERE gl_account_id IS NOT NULL
     GROUP BY gl_account_id, dr_cr;
  END build_journal_from_txns;

  PROCEDURE post_journal (p_journal_id NUMBER) IS
    l_dr NUMBER;
    l_cr NUMBER;
    l_period gl_journal.gl_period_id%TYPE;
  BEGIN
    SELECT SUM(debit_amount), SUM(credit_amount) INTO l_dr, l_cr FROM gl_journal_line WHERE gl_journal_id = p_journal_id;
    IF NVL(l_dr, 0) <> NVL(l_cr, 0) THEN
      RAISE pkg_errors.e_unbalanced_entry;
    END IF;
    UPDATE gl_journal SET journal_status = 'POSTED' WHERE gl_journal_id = p_journal_id AND journal_status = 'DRAFT'
    RETURNING gl_period_id INTO l_period;
    MERGE INTO gl_balance gb
    USING (SELECT gl_account_id, SUM(debit_amount) AS dr, SUM(credit_amount) AS cr
             FROM gl_journal_line WHERE gl_journal_id = p_journal_id GROUP BY gl_account_id) j
    ON (gb.gl_account_id = j.gl_account_id AND gb.gl_period_id = l_period)
    WHEN MATCHED THEN UPDATE SET period_debits = period_debits + j.dr, period_credits = period_credits + j.cr,
                                 closing_balance = opening_balance + period_debits + j.dr - period_credits - j.cr
    WHEN NOT MATCHED THEN INSERT (gl_account_id, gl_period_id, opening_balance, period_debits, period_credits, closing_balance)
                          VALUES (j.gl_account_id, l_period, 0, j.dr, j.cr, j.dr - j.cr);
  END post_journal;

  PROCEDURE roll_balances (p_period_code VARCHAR2) IS
    l_this gl_period%ROWTYPE;
    l_next gl_period.gl_period_id%TYPE;
  BEGIN
    SELECT * INTO l_this FROM gl_period WHERE period_code = p_period_code;
    SELECT gl_period_id INTO l_next FROM gl_period WHERE period_start = l_this.period_end + 1;
    INSERT INTO gl_balance (gl_account_id, gl_period_id, opening_balance, period_debits, period_credits, closing_balance)
    SELECT gb.gl_account_id, l_next,
           CASE WHEN gc.gl_type IN ('INCOME', 'EXPENSE') THEN 0 ELSE gb.closing_balance END, 0, 0,
           CASE WHEN gc.gl_type IN ('INCOME', 'EXPENSE') THEN 0 ELSE gb.closing_balance END
      FROM gl_balance gb
      JOIN gl_account ga ON ga.gl_account_id = gb.gl_account_id
      JOIN gl_chart gc ON gc.gl_chart_id = ga.gl_chart_id
     WHERE gb.gl_period_id = l_this.gl_period_id
       AND NOT EXISTS (SELECT 1 FROM gl_balance x WHERE x.gl_account_id = gb.gl_account_id AND x.gl_period_id = l_next);
  END roll_balances;

  FUNCTION trial_balance_ok (p_period_code VARCHAR2) RETURN BOOLEAN IS
    l_diff NUMBER;
    l_pid  gl_period.gl_period_id%TYPE := period_id(p_period_code);
  BEGIN
    SELECT NVL(SUM(period_debits) - SUM(period_credits), 0) INTO l_diff
      FROM gl_balance WHERE gl_period_id = l_pid;
    RETURN l_diff = 0;
  END trial_balance_ok;

  PROCEDURE close_period (p_period_code VARCHAR2) IS
    l_drafts PLS_INTEGER;
  BEGIN
    SELECT COUNT(*) INTO l_drafts FROM gl_journal j JOIN gl_period p ON p.gl_period_id = j.gl_period_id
     WHERE p.period_code = p_period_code AND j.journal_status = 'DRAFT';
    IF l_drafts > 0 THEN
      RAISE_APPLICATION_ERROR(-20210, l_drafts || ' draft journal(s) in period ' || p_period_code);
    ELSIF NOT trial_balance_ok(p_period_code) THEN
      RAISE pkg_errors.e_unbalanced_entry;
    END IF;
    roll_balances(p_period_code);
    UPDATE gl_period SET period_status = 'CLOSED' WHERE period_code = p_period_code;
  END close_period;

  PROCEDURE age_suspense IS
  BEGIN
    UPDATE suspense_entry se
       SET aged_days = TRUNC(SYSDATE) - TRUNC(CAST(se.created_at AS DATE)),
           entry_status = CASE WHEN TRUNC(SYSDATE) - TRUNC(CAST(se.created_at AS DATE)) > 180 AND se.amount < 100
                               THEN 'WRITTEN_OFF' ELSE se.entry_status END
     WHERE se.entry_status = 'OPEN';
  END age_suspense;
END pkg_gl;
/

CREATE OR REPLACE PACKAGE pkg_notification AS
  FUNCTION render (p_template_code VARCHAR2, p_vars kv_list_t, p_language VARCHAR2 DEFAULT 'en') RETURN NCLOB;
  PROCEDURE notify (p_customer_id NUMBER, p_template_code VARCHAR2, p_vars kv_list_t);
  PROCEDURE send_pending (p_batch PLS_INTEGER DEFAULT 200);
END pkg_notification;
/

CREATE OR REPLACE PACKAGE BODY pkg_notification AS
  FUNCTION render (p_template_code VARCHAR2, p_vars kv_list_t, p_language VARCHAR2 DEFAULT 'en') RETURN NCLOB IS
    l_body NCLOB;
  BEGIN
    SELECT t.body_template INTO l_body
      FROM notification_template t JOIN language l ON l.language_id = t.language_id
     WHERE t.template_code = p_template_code AND l.lang_code = p_language;
    FOR i IN 1 .. p_vars.COUNT LOOP
      l_body := REPLACE(l_body, '{{' || p_vars(i).k || '}}', p_vars(i).v);
    END LOOP;
    RETURN l_body;
  END render;

  PROCEDURE notify (p_customer_id NUMBER, p_template_code VARCHAR2, p_vars kv_list_t) IS
    l_tpl  notification_template%ROWTYPE;
    l_to   customer_contact.contact_value%TYPE;
    l_body NCLOB;
  BEGIN
    SELECT * INTO l_tpl FROM notification_template WHERE template_code = p_template_code FETCH FIRST 1 ROW ONLY;
    SELECT MAX(contact_value) KEEP (DENSE_RANK FIRST ORDER BY is_primary DESC) INTO l_to
      FROM customer_contact
     WHERE customer_id = p_customer_id AND NVL(opted_out, 'N') = 'N'
       AND contact_type = CASE l_tpl.channel WHEN 'EMAIL' THEN 'EMAIL' ELSE 'MOBILE' END;
    IF l_to IS NULL THEN
      RETURN;
    END IF;
    l_body := render(p_template_code, p_vars);
    INSERT INTO notification (customer_id, notification_template_id, recipient, rendered_body, delivery_status)
    VALUES (p_customer_id, l_tpl.notification_template_id, l_to, l_body, 'QUEUED');
  END notify;

  PROCEDURE send_pending (p_batch PLS_INTEGER DEFAULT 200) IS
    CURSOR c_pending IS
      SELECT notification_id, recipient FROM notification WHERE delivery_status = 'QUEUED'
       ORDER BY notification_id FOR UPDATE SKIP LOCKED;
    TYPE t_ids IS TABLE OF notification.notification_id%TYPE;
    TYPE t_to IS TABLE OF notification.recipient%TYPE;
    l_ids t_ids;
    l_to  t_to;
  BEGIN
    OPEN c_pending;
    FETCH c_pending BULK COLLECT INTO l_ids, l_to LIMIT p_batch;
    CLOSE c_pending;
    FORALL i IN INDICES OF l_ids
      UPDATE notification SET delivery_status = 'SENT', sent_ts = SYSTIMESTAMP,
                              provider_ref = 'GW-' || RAWTOHEX(SYS_GUID())
       WHERE notification_id = l_ids(i);
  END send_pending;
END pkg_notification;
/

CREATE OR REPLACE PACKAGE pkg_reporting AS
  TYPE t_kv IS TABLE OF VARCHAR2(4000) INDEX BY VARCHAR2(128);
  FUNCTION run_query_to_csv (p_sql VARCHAR2) RETURN CLOB;
  FUNCTION branch_report (p_branch_code VARCHAR2) RETURN SYS_REFCURSOR;
  PROCEDURE build_mis_snapshot (p_date DATE);
  FUNCTION alm_report_xml (p_date DATE) RETURN XMLTYPE;
  PROCEDURE file_regulatory_return (p_code VARCHAR2, p_date DATE);
  PROCEDURE compute_capital_ratio (p_date DATE);
END pkg_reporting;
/

CREATE OR REPLACE PACKAGE BODY pkg_reporting AS
  FUNCTION run_query_to_csv (p_sql VARCHAR2) RETURN CLOB IS
    l_cur    INTEGER := DBMS_SQL.OPEN_CURSOR;
    l_cols   DBMS_SQL.DESC_TAB2;
    l_ncols  INTEGER;
    l_val    VARCHAR2(4000);
    l_out    CLOB;
    l_line   VARCHAR2(32767);
    l_rc     INTEGER;
  BEGIN
    DBMS_LOB.CREATETEMPORARY(l_out, TRUE);
    DBMS_SQL.PARSE(l_cur, p_sql, DBMS_SQL.NATIVE);
    DBMS_SQL.DESCRIBE_COLUMNS2(l_cur, l_ncols, l_cols);
    FOR i IN 1 .. l_ncols LOOP
      DBMS_SQL.DEFINE_COLUMN(l_cur, i, l_val, 4000);
      l_line := l_line || CASE WHEN i > 1 THEN ',' END || '"' || l_cols(i).col_name || '"';
    END LOOP;
    DBMS_LOB.WRITEAPPEND(l_out, LENGTH(l_line) + 1, l_line || CHR(10));
    l_rc := DBMS_SQL.EXECUTE(l_cur);
    WHILE DBMS_SQL.FETCH_ROWS(l_cur) > 0 LOOP
      l_line := NULL;
      FOR i IN 1 .. l_ncols LOOP
        DBMS_SQL.COLUMN_VALUE(l_cur, i, l_val);
        l_line := l_line || CASE WHEN i > 1 THEN ',' END || '"' || REPLACE(l_val, '"', '""') || '"';
      END LOOP;
      DBMS_LOB.WRITEAPPEND(l_out, LENGTH(l_line) + 1, l_line || CHR(10));
    END LOOP;
    DBMS_SQL.CLOSE_CURSOR(l_cur);
    RETURN l_out;
  EXCEPTION
    WHEN OTHERS THEN
      IF DBMS_SQL.IS_OPEN(l_cur) THEN
        DBMS_SQL.CLOSE_CURSOR(l_cur);
      END IF;
      RAISE;
  END run_query_to_csv;

  FUNCTION branch_report (p_branch_code VARCHAR2) RETURN SYS_REFCURSOR IS
    l_rc SYS_REFCURSOR;
  BEGIN
    OPEN l_rc FOR
      SELECT p.product_code, COUNT(*) AS accounts, SUM(a.ledger_balance) AS balance,
             SUM(CASE WHEN a.opened_on >= TRUNC(SYSDATE, 'MM') THEN 1 ELSE 0 END) AS opened_mtd
        FROM account a JOIN product p ON p.product_id = a.product_id JOIN branch b ON b.branch_id = a.branch_id
       WHERE b.branch_code = p_branch_code
       GROUP BY ROLLUP (p.product_code)
       ORDER BY p.product_code NULLS LAST;
    RETURN l_rc;
  END branch_report;

  PROCEDURE build_mis_snapshot (p_date DATE) IS
  BEGIN
    DELETE FROM mis_daily_snapshot WHERE business_date = p_date;
    INSERT /*+ APPEND */ INTO mis_daily_snapshot (business_date, branch_id, product_id, account_count, total_balance, new_accounts, closed_accounts)
    SELECT p_date, branch_id, product_id, COUNT(*), SUM(ledger_balance),
           COUNT(CASE WHEN opened_on = p_date THEN 1 END), COUNT(CASE WHEN closed_on = p_date THEN 1 END)
      FROM account
     GROUP BY branch_id, product_id;
    COMMIT;
  END build_mis_snapshot;

  FUNCTION alm_report_xml (p_date DATE) RETURN XMLTYPE IS
    l_ctx  DBMS_XMLGEN.CTXHANDLE;
    l_xml  CLOB;
  BEGIN
    l_ctx := DBMS_XMLGEN.NEWCONTEXT(
      'SELECT cu.iso_code AS "Currency", ab.bucket_label AS "Bucket", lg.inflows AS "Inflows", lg.outflows AS "Outflows", lg.gap AS "Gap" '
      || 'FROM liquidity_gap lg JOIN alm_bucket ab ON ab.alm_bucket_id = lg.alm_bucket_id '
      || 'JOIN currency cu ON cu.currency_id = lg.currency_id WHERE lg.reporting_date = :d ORDER BY cu.iso_code, ab.from_days');
    DBMS_XMLGEN.SETBINDVALUE(l_ctx, 'd', TO_CHAR(p_date, 'DD-MON-YYYY'));
    DBMS_XMLGEN.SETROWSETTAG(l_ctx, 'LiquidityGap');
    DBMS_XMLGEN.SETROWTAG(l_ctx, 'Row');
    DBMS_XMLGEN.SETNULLHANDLING(l_ctx, DBMS_XMLGEN.EMPTY_TAG);
    l_xml := DBMS_XMLGEN.GETXML(l_ctx);
    DBMS_XMLGEN.CLOSECONTEXT(l_ctx);
    RETURN CASE WHEN l_xml IS NOT NULL THEN XMLTYPE(l_xml) END;
  END alm_report_xml;

  PROCEDURE file_regulatory_return (p_code VARCHAR2, p_date DATE) IS
    l_xml XMLTYPE;
    l_csv CLOB;
    l_sum RAW(32);
  BEGIN
    CASE p_code
      WHEN 'ALM' THEN
        l_xml := alm_report_xml(p_date);
      WHEN 'NPA' THEN
        l_csv := run_query_to_csv('SELECT * FROM v_npa_by_class');
      ELSE
        RAISE_APPLICATION_ERROR(-20220, 'Unknown return ' || p_code);
    END CASE;
    IF l_xml IS NOT NULL THEN
      l_sum := pkg_audit.hash_details(l_xml.getclobval());
    ELSE
      l_sum := pkg_audit.hash_details(l_csv);
    END IF;
    INSERT INTO regulatory_report (report_code, reporting_date, report_xml, report_csv, report_status, checksum)
    VALUES (p_code, p_date, l_xml, l_csv, 'VALIDATED', l_sum);
  END file_regulatory_return;

  PROCEDURE compute_capital_ratio (p_date DATE) IS
    l_rwa_credit NUMBER;
  BEGIN
    SELECT SUM(la.principal_outstanding * CASE la.asset_class WHEN 'STANDARD' THEN 0.75 WHEN 'SMA0' THEN 0.75
                                                              WHEN 'SMA1' THEN 1 WHEN 'SMA2' THEN 1 ELSE 1.5 END)
      INTO l_rwa_credit FROM loan_account la;
    MERGE INTO capital_adequacy ca
    USING (SELECT p_date AS reporting_date FROM dual) s ON (ca.reporting_date = s.reporting_date)
    WHEN MATCHED THEN UPDATE SET rwa_credit = l_rwa_credit,
                                 car_pct = ROUND(100 * total_capital / NULLIF(l_rwa_credit + NVL(rwa_market, 0) + NVL(rwa_operational, 0), 0), 4)
    WHEN NOT MATCHED THEN INSERT (reporting_date, rwa_credit) VALUES (p_date, l_rwa_credit);
  END compute_capital_ratio;
END pkg_reporting;
/

CREATE OR REPLACE PACKAGE pkg_archive AS
  PROCEDURE archive_closed_accounts (p_older_than_months PLS_INTEGER DEFAULT 84);
  PROCEDURE drop_old_partitions (p_table VARCHAR2, p_keep_months PLS_INTEGER);
  PROCEDURE purge_api_logs (p_days PLS_INTEGER DEFAULT 90);
END pkg_archive;
/

CREATE OR REPLACE PACKAGE BODY pkg_archive AS
  PROCEDURE archive_closed_accounts (p_older_than_months PLS_INTEGER DEFAULT 84) IS
    TYPE t_ids IS TABLE OF ROWID;
    l_rowids t_ids;
    CURSOR c_old IS
      SELECT s.ROWID FROM account_statement s JOIN account a ON a.account_id = s.account_id
       WHERE a.account_status = 'CLOSED' AND a.closed_on < ADD_MONTHS(TRUNC(SYSDATE), -p_older_than_months);
  BEGIN
    OPEN c_old;
    LOOP
      FETCH c_old BULK COLLECT INTO l_rowids LIMIT 1000;
      EXIT WHEN l_rowids.COUNT = 0;
      FORALL i IN 1 .. l_rowids.COUNT
        UPDATE account_statement SET statement_pdf = EMPTY_BLOB(), statement_text = NULL WHERE ROWID = l_rowids(i);
      COMMIT;
    END LOOP;
    CLOSE c_old;
  END archive_closed_accounts;

  PROCEDURE drop_old_partitions (p_table VARCHAR2, p_keep_months PLS_INTEGER) IS
    l_high   VARCHAR2(4000);
    l_bound  DATE;
  BEGIN
    FOR p IN (SELECT partition_name, high_value, partition_position FROM user_tab_partitions
               WHERE table_name = UPPER(p_table) ORDER BY partition_position) LOOP
      l_high := p.high_value;  -- LONG column, fetched into VARCHAR2
      CONTINUE WHEN l_high = 'MAXVALUE' OR p.partition_position = 1;
      EXECUTE IMMEDIATE 'SELECT ' || l_high || ' FROM dual' INTO l_bound;
      IF l_bound < ADD_MONTHS(TRUNC(SYSDATE, 'MM'), -p_keep_months) THEN
        EXECUTE IMMEDIATE 'ALTER TABLE ' || DBMS_ASSERT.SIMPLE_SQL_NAME(p_table) || ' DROP PARTITION '
                          || DBMS_ASSERT.SIMPLE_SQL_NAME(p.partition_name) || ' UPDATE GLOBAL INDEXES';
        pkg_audit.log_event('PARTITION_DROPPED', p_table, p.partition_name);
      END IF;
    END LOOP;
  END drop_old_partitions;

  PROCEDURE purge_api_logs (p_days PLS_INTEGER DEFAULT 90) IS
  BEGIN
    DELETE FROM api_call_log WHERE request_ts < SYSTIMESTAMP - NUMTODSINTERVAL(p_days, 'DAY');
    COMMIT;
  END purge_api_logs;
END pkg_archive;
/

CREATE OR REPLACE PACKAGE pkg_recon AS
  PROCEDURE match_nostro (p_nostro_account_id NUMBER, p_tolerance NUMBER DEFAULT 0.01);
  PROCEDURE ledger_vs_gl (p_date DATE);
END pkg_recon;
/

CREATE OR REPLACE PACKAGE BODY pkg_recon AS
  PROCEDURE match_nostro (p_nostro_account_id NUMBER, p_tolerance NUMBER DEFAULT 0.01) IS
  BEGIN
    UPDATE nostro_recon nr
       SET match_status = CASE WHEN ABS(NVL(nr.our_amount, 0) - NVL(nr.their_amount, 0)) <= p_tolerance THEN 'MATCHED'
                               WHEN nr.our_amount IS NOT NULL AND nr.their_amount IS NOT NULL THEN 'PARTIAL'
                               ELSE 'UNMATCHED' END
     WHERE nr.nostro_account_id = p_nostro_account_id AND nr.match_status <> 'FORCE';
    UPDATE nostro_account na
       SET statement_balance = (SELECT SUM(their_amount) FROM nostro_recon r WHERE r.nostro_account_id = na.nostro_account_id),
           book_balance = (SELECT SUM(our_amount) FROM nostro_recon r WHERE r.nostro_account_id = na.nostro_account_id)
     WHERE na.nostro_account_id = p_nostro_account_id;
  END match_nostro;

  PROCEDURE ledger_vs_gl (p_date DATE) IS
    l_diff NUMBER;
  BEGIN
    FOR r IN (SELECT a.branch_id, a.currency_id, SUM(a.ledger_balance) AS ledger
                FROM account a WHERE a.account_status <> 'CLOSED' GROUP BY a.branch_id, a.currency_id)
    LOOP
      SELECT NVL(SUM(gb.closing_balance), 0) - r.ledger INTO l_diff
        FROM gl_balance gb
        JOIN gl_account ga ON ga.gl_account_id = gb.gl_account_id
        JOIN gl_period gp ON gp.gl_period_id = gb.gl_period_id
       WHERE ga.branch_id = r.branch_id AND ga.currency_id = r.currency_id
         AND p_date BETWEEN gp.period_start AND gp.period_end AND ga.is_suspense = 'N';
      IF ABS(l_diff) > 0.01 THEN
        pkg_audit.log_event('LEDGER_GL_BREAK', 'BRANCH', r.branch_id || '/' || r.currency_id,
                            JSON_OBJECT('difference' VALUE l_diff, 'date' VALUE TO_CHAR(p_date, 'YYYY-MM-DD')));
      END IF;
    END LOOP;
  END ledger_vs_gl;
END pkg_recon;
/

CREATE OR REPLACE PACKAGE pkg_eod AS
  PROCEDURE run (p_business_date DATE DEFAULT TRUNC(SYSDATE));
  PROCEDURE snapshot_balances (p_date DATE);
  FUNCTION last_successful RETURN DATE;
END pkg_eod;
/

CREATE OR REPLACE PACKAGE BODY pkg_eod AS
  g_run_id eod_run.eod_run_id%TYPE;

  PROCEDURE step (p_seq PLS_INTEGER, p_name VARCHAR2, p_block VARCHAR2) IS
    l_start TIMESTAMP := SYSTIMESTAMP;
    l_id    eod_step.eod_step_id%TYPE;
    l_rows  PLS_INTEGER;
  BEGIN
    INSERT INTO eod_step (eod_run_id, step_seq, step_name, step_status, started_at)
    VALUES (g_run_id, p_seq, p_name, 'RUNNING', l_start)
    RETURNING eod_step_id INTO l_id;
    COMMIT;
    DBMS_APPLICATION_INFO.SET_ACTION('EOD ' || p_seq || ' ' || p_name);
    EXECUTE IMMEDIATE 'BEGIN ' || p_block || ' END;';
    l_rows := SQL%ROWCOUNT;
    UPDATE eod_step SET step_status = 'DONE', finished_at = SYSTIMESTAMP, rows_processed = l_rows WHERE eod_step_id = l_id;
    COMMIT;
  EXCEPTION
    WHEN OTHERS THEN
      ROLLBACK;
      UPDATE eod_step SET step_status = 'FAILED', finished_at = SYSTIMESTAMP,
                          error_text = DBMS_UTILITY.FORMAT_ERROR_STACK || DBMS_UTILITY.FORMAT_ERROR_BACKTRACE
       WHERE eod_step_id = l_id;
      COMMIT;
      RAISE;
  END step;

  PROCEDURE snapshot_balances (p_date DATE) IS
  BEGIN
    MERGE INTO account_balance_hist h
    USING (SELECT a.account_id, a.ledger_balance, a.available_balance,
                  (SELECT NVL(SUM(ia.accrued_amount), 0) FROM interest_accrual ia
                    WHERE ia.account_id = a.account_id AND ia.is_capitalized = 'N') AS accrued,
                  (SELECT COUNT(*) FROM txn_leg l JOIN txn_header th ON th.txn_header_id = l.txn_header_id
                    WHERE l.account_id = a.account_id AND th.posting_date = p_date) AS cnt
             FROM account a WHERE a.account_status <> 'CLOSED') s
    ON (h.account_id = s.account_id AND h.balance_date = p_date)
    WHEN MATCHED THEN UPDATE SET ledger_balance = s.ledger_balance, available_balance = s.available_balance,
                                 accrued_interest = s.accrued, txn_count = s.cnt
    WHEN NOT MATCHED THEN INSERT (account_id, balance_date, ledger_balance, available_balance, accrued_interest, txn_count)
                          VALUES (s.account_id, p_date, s.ledger_balance, s.available_balance, s.accrued, s.cnt);
  END snapshot_balances;

  PROCEDURE run (p_business_date DATE DEFAULT TRUNC(SYSDATE)) IS
    l_d VARCHAR2(40) := 'DATE ''' || TO_CHAR(p_business_date, 'YYYY-MM-DD') || '''';
  BEGIN
    INSERT INTO eod_run (business_date, started_at, run_status) VALUES (p_business_date, SYSTIMESTAMP, 'RUNNING')
    RETURNING eod_run_id INTO g_run_id;
    COMMIT;
    DBMS_APPLICATION_INFO.SET_MODULE('EOD', p_business_date);
    step(10, 'Card clearing', 'pkg_card.settle_clearing(' || l_d || ');');
    step(20, 'Interest accrual', 'pkg_interest.accrue_daily(' || l_d || ');');
    step(30, 'Penal interest', 'pkg_collections.apply_penal_interest(' || l_d || ');');
    step(40, 'Asset classification', 'pkg_provisioning.classify_assets(' || l_d || ');');
    step(50, 'Term deposit maturities', 'pkg_deposit.process_maturities(' || l_d || ');');
    step(60, 'Standing instructions', 'run_standing_instructions(' || l_d || ');');
    step(70, 'Balance snapshot', 'pkg_eod.snapshot_balances(' || l_d || ');');
    step(80, 'GL journal', 'pkg_gl.build_journal_from_txns(' || l_d || ');');
    step(90, 'AML rules', 'pkg_aml.run_all_rules(' || l_d || ');');
    step(100, 'CTR', 'pkg_aml.build_ctr(' || l_d || ');');
    step(110, 'MIS snapshot', 'pkg_reporting.build_mis_snapshot(' || l_d || ');');
    step(120, 'Limit reset', 'pkg_limits.reset_daily;');
    step(130, 'Dormancy', 'pkg_account.mark_dormant;');
    step(140, 'Trade expiry', 'pkg_trade_finance.expire_instruments(' || l_d || ');');
    IF LAST_DAY(p_business_date) = p_business_date THEN
      step(200, 'Interest capitalisation', 'pkg_interest.capitalize(' || l_d || ');');
      step(210, 'ECL provisioning', 'pkg_provisioning.compute_ecl(' || l_d || ');');
      step(220, 'Maintenance fees', 'pkg_fees.monthly_maintenance(ADD_MONTHS(TRUNC(' || l_d || ', ''MM''), 1));');
    END IF;
    UPDATE eod_run SET run_status = 'COMPLETED', finished_at = SYSTIMESTAMP, elapsed = SYSTIMESTAMP - started_at
     WHERE eod_run_id = g_run_id;
    COMMIT;
  EXCEPTION
    WHEN OTHERS THEN
      UPDATE eod_run SET run_status = 'FAILED', finished_at = SYSTIMESTAMP WHERE eod_run_id = g_run_id;
      COMMIT;
      pkg_errors.log_error('pkg_eod.run', TO_CHAR(p_business_date, 'YYYY-MM-DD'));
      RAISE;
  END run;

  FUNCTION last_successful RETURN DATE IS
    l_d DATE;
  BEGIN
    SELECT MAX(business_date) INTO l_d FROM eod_run WHERE run_status = 'COMPLETED';
    RETURN l_d;
  END last_successful;
END pkg_eod;
/
