-- Cards (authorisation, settlement, rewards, disputes), payments (routing, ISO 20022, bulk, SWIFT),
-- FX, treasury and trade finance.

CREATE OR REPLACE PACKAGE pkg_card AS
  TYPE t_auth_result IS RECORD (response_code CHAR(2), auth_code VARCHAR2(6), reason VARCHAR2(100));
  FUNCTION issue_card (p_account_no VARCHAR2, p_card_product_code VARCHAR2, p_embossed_name VARCHAR2) RETURN VARCHAR2;
  FUNCTION authorize (p_pan_token VARCHAR2, p_amount NUMBER, p_ccy CHAR, p_channel VARCHAR2, p_terminal_id VARCHAR2,
                      p_mcc CHAR, p_rrn VARCHAR2) RETURN t_auth_result;
  PROCEDURE settle_clearing (p_business_date DATE);
  PROCEDURE block_card (p_card_id NUMBER, p_action VARCHAR2, p_reason_code VARCHAR2);
  PROCEDURE generate_statements (p_statement_day PLS_INTEGER, p_date DATE DEFAULT TRUNC(SYSDATE));
  FUNCTION raise_dispute (p_card_transaction_id NUMBER, p_reason VARCHAR2, p_amount NUMBER) RETURN NUMBER;
  FUNCTION tokenize (p_pan VARCHAR2) RETURN VARCHAR2;
END pkg_card;
/

CREATE OR REPLACE PACKAGE BODY pkg_card AS
  FUNCTION tokenize (p_pan VARCHAR2) RETURN VARCHAR2 IS
    l_token token_vault.pan_token%TYPE;
  BEGIN
    IF pkg_util.luhn_valid(p_pan) = 0 THEN
      RAISE_APPLICATION_ERROR(-20170, 'Invalid PAN check digit');
    END IF;
    SELECT RAWTOHEX(STANDARD_HASH(p_pan || pkg_util.get_param('TOKEN_SALT', 'salt'), 'MD5')) INTO l_token FROM dual;
    MERGE INTO token_vault tv
    USING (SELECT l_token AS pan_token FROM dual) s ON (tv.pan_token = s.pan_token)
    WHEN MATCHED THEN UPDATE SET last_used_ts = SYSTIMESTAMP
    WHEN NOT MATCHED THEN INSERT (pan_token, pan_cipher, key_version, created_ts)
                          VALUES (s.pan_token, UTL_RAW.CAST_TO_RAW(pkg_util.mask(p_pan, 4)), 1, SYSTIMESTAMP);
    RETURN l_token;
  END tokenize;

  FUNCTION issue_card (p_account_no VARCHAR2, p_card_product_code VARCHAR2, p_embossed_name VARCHAR2) RETURN VARCHAR2 IS
    l_acc  account%ROWTYPE;
    l_cp   card_product.card_product_id%TYPE;
    l_bin  VARCHAR2(6) := '412345';
    l_body VARCHAR2(15);
    l_pan  VARCHAR2(16);
    l_tok  VARCHAR2(32);
  BEGIN
    SELECT * INTO l_acc FROM account WHERE account_no = p_account_no AND account_status = 'ACTIVE';
    SELECT cp.card_product_id INTO l_cp FROM card_product cp JOIN product p ON p.product_id = cp.product_id
     WHERE p.product_code = p_card_product_code;
    l_body := l_bin || LPAD(TRUNC(DBMS_RANDOM.VALUE(0, 1E9)), 9, '0');
    FOR d IN 0 .. 9 LOOP
      IF pkg_util.luhn_valid(l_body || d) = 1 THEN
        l_pan := l_body || d;
        EXIT;
      END IF;
    END LOOP;
    l_tok := tokenize(l_pan);
    INSERT INTO card (card_product_id, account_id, customer_id, pan_token, pan_last4, expiry_month, embossed_name,
                      card_status, issued_on)
    VALUES (l_cp, l_acc.account_id, l_acc.customer_id, l_tok, SUBSTR(l_pan, -4),
            TO_CHAR(ADD_MONTHS(SYSDATE, 60), 'MM/YY'), UPPER(SUBSTR(p_embossed_name, 1, 26)), 'ISSUED', TRUNC(SYSDATE));
    INSERT INTO card_limit (card_id, channel, daily_limit, per_txn_limit)
    SELECT c.card_id, ch.column_value, 100000, 50000
      FROM card c, TABLE(varchar_tab_t('ATM', 'POS', 'ECOM', 'CONTACTLESS', 'INTL')) ch
     WHERE c.pan_token = l_tok;
    RETURN l_tok;
  END issue_card;

  FUNCTION authorize (p_pan_token VARCHAR2, p_amount NUMBER, p_ccy CHAR, p_channel VARCHAR2, p_terminal_id VARCHAR2,
                      p_mcc CHAR, p_rrn VARCHAR2) RETURN t_auth_result IS
    l_res      t_auth_result;
    l_card     card%ROWTYPE;
    l_limit    card_limit%ROWTYPE;
    l_used     NUMBER;
    l_avail    NUMBER;
    l_ccy_id   currency.currency_id%TYPE;
    l_term_id  merchant_terminal.merchant_terminal_id%TYPE;
    l_risk     BINARY_FLOAT := 0;
    l_mcc_risk mcc_code.risk_level%TYPE;
    PRAGMA AUTONOMOUS_TRANSACTION;
  BEGIN
    l_res.response_code := '00';
    BEGIN
      SELECT * INTO l_card FROM card WHERE pan_token = p_pan_token;
    EXCEPTION
      WHEN NO_DATA_FOUND THEN
        l_res.response_code := '14'; l_res.reason := 'Invalid card';
        RETURN l_res;
    END;
    SELECT currency_id INTO l_ccy_id FROM currency WHERE iso_code = p_ccy;
    SELECT MAX(merchant_terminal_id) INTO l_term_id FROM merchant_terminal WHERE terminal_id = p_terminal_id;
    SELECT NVL(MAX(risk_level), 'MEDIUM') INTO l_mcc_risk FROM mcc_code WHERE mcc = p_mcc;

    IF l_card.card_status <> 'ACTIVE' THEN
      l_res.response_code := CASE l_card.card_status WHEN 'HOTLISTED' THEN '41' WHEN 'EXPIRED' THEN '54' ELSE '62' END;
    ELSIF TO_DATE(l_card.expiry_month, 'MM/YY') < TRUNC(SYSDATE, 'MM') THEN
      l_res.response_code := '54';
    ELSE
      BEGIN
        SELECT * INTO l_limit FROM card_limit WHERE card_id = l_card.card_id AND channel = p_channel AND enabled = 'Y';
        SELECT NVL(SUM(amount), 0) INTO l_used FROM card_authorization
         WHERE card_id = l_card.card_id AND channel = p_channel AND auth_date = TRUNC(SYSDATE) AND response_code = '00';
        IF p_amount > l_limit.per_txn_limit OR l_used + p_amount > l_limit.daily_limit THEN
          l_res.response_code := '61';
        END IF;
      EXCEPTION
        WHEN NO_DATA_FOUND THEN
          l_res.response_code := '57';  -- channel disabled
      END;
      IF l_res.response_code = '00' THEN
        SELECT available_balance - NVL((SELECT SUM(hold_amount) FROM account_hold h WHERE h.account_id = a.account_id), 0)
          INTO l_avail FROM account a WHERE a.account_id = l_card.account_id;
        IF l_avail < p_amount THEN
          l_res.response_code := '51';
        END IF;
      END IF;
      l_risk := CASE l_mcc_risk WHEN 'HIGH' THEN 0.7 WHEN 'MEDIUM' THEN 0.3 ELSE 0.1 END
              + CASE WHEN p_channel = 'ECOM' THEN 0.2 ELSE 0 END;
      IF l_res.response_code = '00' AND l_risk >= 0.85 THEN
        l_res.response_code := '59';  -- suspected fraud
      END IF;
    END IF;
    IF l_res.response_code = '00' THEN
      l_res.auth_code := LPAD(TRUNC(DBMS_RANDOM.VALUE(0, 999999)), 6, '0');
      INSERT INTO account_hold (account_id, hold_type, hold_amount, placed_at, expires_at, hold_ref)
      VALUES (l_card.account_id, 'CHEQUE', p_amount, SYSTIMESTAMP, SYSTIMESTAMP + INTERVAL '7' DAY, 'AUTH' || p_rrn);
    END IF;
    INSERT INTO card_authorization (card_id, merchant_terminal_id, auth_code, rrn, auth_ts, auth_date, channel, amount,
                                    currency_id, response_code, risk_score)
    VALUES (l_card.card_id, l_term_id, l_res.auth_code, p_rrn, SYSTIMESTAMP, TRUNC(SYSDATE), p_channel, p_amount,
            l_ccy_id, l_res.response_code, l_risk);
    COMMIT;
    RETURN l_res;
  END authorize;

  PROCEDURE settle_clearing (p_business_date DATE) IS
  BEGIN
    INSERT INTO card_transaction (card_id, card_authorization_id, merchant_id, posted_on, amount, billing_amount,
                                  billing_currency_id, mcc_code_id, txn_type, is_emi)
    SELECT ca.card_id, ca.card_authorization_id, mt.merchant_id, p_business_date, ca.amount, ca.amount, ca.currency_id,
           m.mcc_code_id, CASE WHEN ca.channel = 'ATM' THEN 'CASH' ELSE 'PURCHASE' END, 'N'
      FROM card_authorization ca
      LEFT JOIN merchant_terminal mt ON mt.merchant_terminal_id = ca.merchant_terminal_id
      LEFT JOIN merchant m ON m.merchant_id = mt.merchant_id
     WHERE ca.auth_date = p_business_date AND ca.response_code = '00'
       AND NOT EXISTS (SELECT 1 FROM card_transaction ct WHERE ct.card_authorization_id = ca.card_authorization_id);
    DELETE FROM account_hold h
     WHERE h.hold_ref IN (SELECT 'AUTH' || ca.rrn FROM card_authorization ca WHERE ca.auth_date = p_business_date);
    MERGE INTO card_reward cr
    USING (SELECT cac.card_account_id, SUM(FLOOR(ct.billing_amount / 100) * NVL(cp.reward_rate, 1)) AS pts
             FROM card_transaction ct
             JOIN card c ON c.card_id = ct.card_id
             JOIN card_product cp ON cp.card_product_id = c.card_product_id
             JOIN card_account cac ON cac.account_id = c.account_id
            WHERE ct.posted_on = p_business_date AND ct.txn_type = 'PURCHASE'
            GROUP BY cac.card_account_id) s
    ON (cr.card_account_id = s.card_account_id)
    WHEN MATCHED THEN UPDATE SET points_balance = points_balance + s.pts
    WHEN NOT MATCHED THEN INSERT (card_account_id, points_balance, tier) VALUES (s.card_account_id, s.pts, 'SILVER');
  END settle_clearing;

  PROCEDURE block_card (p_card_id NUMBER, p_action VARCHAR2, p_reason_code VARCHAR2) IS
  BEGIN
    UPDATE card SET card_status = CASE p_action WHEN 'BLOCK' THEN 'BLOCKED' WHEN 'HOTLIST' THEN 'HOTLISTED'
                                                WHEN 'UNBLOCK' THEN 'ACTIVE' ELSE card_status END
     WHERE card_id = p_card_id;
    INSERT INTO card_block_hist (card_id, action, reason_code_id, acted_at)
    VALUES (p_card_id, p_action, (SELECT reason_code_id FROM reason_code WHERE reason_code = p_reason_code), SYSTIMESTAMP);
  END block_card;

  PROCEDURE generate_statements (p_statement_day PLS_INTEGER, p_date DATE DEFAULT TRUNC(SYSDATE)) IS
  BEGIN
    INSERT INTO card_statement (card_account_id, statement_date, due_date, total_due, min_due, previous_balance)
    SELECT ca.card_account_id, p_date, p_date + 20,
           ca.outstanding + NVL(spend.total, 0),
           GREATEST(ROUND((ca.outstanding + NVL(spend.total, 0)) * 0.05, 2), LEAST(200, ca.outstanding + NVL(spend.total, 0))),
           ca.outstanding
      FROM card_account ca
      LEFT JOIN (SELECT c.account_id, SUM(CASE WHEN ct.txn_type IN ('REFUND', 'PAYMENT') THEN -ct.billing_amount ELSE ct.billing_amount END) AS total
                   FROM card_transaction ct JOIN card c ON c.card_id = ct.card_id
                  WHERE ct.posted_on > ADD_MONTHS(p_date, -1) AND ct.posted_on <= p_date
                  GROUP BY c.account_id) spend ON spend.account_id = ca.account_id
     WHERE ca.statement_day = p_statement_day;
  END generate_statements;

  FUNCTION raise_dispute (p_card_transaction_id NUMBER, p_reason VARCHAR2, p_amount NUMBER) RETURN NUMBER IS
    l_id card_dispute.card_dispute_id%TYPE;
    l_amt card_transaction.billing_amount%TYPE;
  BEGIN
    SELECT billing_amount INTO l_amt FROM card_transaction WHERE card_transaction_id = p_card_transaction_id;
    IF p_amount > l_amt THEN
      RAISE_APPLICATION_ERROR(-20171, 'Disputed amount exceeds the transaction');
    END IF;
    INSERT INTO card_dispute (card_transaction_id, dispute_reason, disputed_amount, raised_on, dispute_status)
    VALUES (p_card_transaction_id, p_reason, p_amount, TRUNC(SYSDATE), 'OPEN')
    RETURNING card_dispute_id INTO l_id;
    RETURN l_id;
  END raise_dispute;
END pkg_card;
/

CREATE OR REPLACE PACKAGE pkg_payment AS
  FUNCTION initiate (p_debit_account VARCHAR2, p_beneficiary_id NUMBER, p_amount NUMBER, p_ccy CHAR,
                     p_purpose VARCHAR2, p_remittance VARCHAR2, p_priority VARCHAR2 DEFAULT 'NORMAL') RETURN VARCHAR2;
  FUNCTION route (p_amount NUMBER, p_currency_id NUMBER, p_priority VARCHAR2) RETURN NUMBER;
  PROCEDURE set_status (p_payment_order_id NUMBER, p_status VARCHAR2, p_detail VARCHAR2 DEFAULT NULL);
  FUNCTION build_pacs008 (p_payment_order_id NUMBER) RETURN XMLTYPE;
  PROCEDURE release (p_payment_ref VARCHAR2);
  PROCEDURE process_bulk_file (p_file_ref VARCHAR2);
  PROCEDURE parse_mt103 (p_swift_message_id NUMBER);
  PROCEDURE publish_event (p_payment_order_id NUMBER, p_event VARCHAR2);
END pkg_payment;
/

CREATE OR REPLACE PACKAGE BODY pkg_payment AS
  FUNCTION route (p_amount NUMBER, p_currency_id NUMBER, p_priority VARCHAR2) RETURN NUMBER IS
    l_net payment_network.payment_network_id%TYPE;
  BEGIN
    SELECT payment_network_id INTO l_net FROM (
      SELECT r.payment_network_id
        FROM payment_routing_rule r JOIN payment_network n ON n.payment_network_id = r.payment_network_id
       WHERE r.is_active = 'Y'
         AND p_amount BETWEEN NVL(r.min_amount, 0) AND NVL(r.max_amount, 1E18)
         AND (r.currency_id IS NULL OR r.currency_id = p_currency_id)
         AND (p_priority = 'NORMAL' OR n.settlement_type IN ('RTGS', 'INSTANT'))
         AND (n.cutoff_time IS NULL OR SYSTIMESTAMP < CAST(TRUNC(SYSDATE) AS TIMESTAMP) + n.cutoff_time)
       ORDER BY r.priority_order)
    WHERE ROWNUM = 1;
    RETURN l_net;
  END route;

  PROCEDURE set_status (p_payment_order_id NUMBER, p_status VARCHAR2, p_detail VARCHAR2 DEFAULT NULL) IS
    l_old payment_order.pay_status%TYPE;
  BEGIN
    SELECT pay_status INTO l_old FROM payment_order WHERE payment_order_id = p_payment_order_id FOR UPDATE;
    UPDATE payment_order SET pay_status = p_status WHERE payment_order_id = p_payment_order_id;
    INSERT INTO payment_status_hist (payment_order_id, old_status, new_status, changed_ts, detail)
    VALUES (p_payment_order_id, l_old, p_status, SYSTIMESTAMP, p_detail);
    publish_event(p_payment_order_id, 'STATUS_' || p_status);
  END set_status;

  FUNCTION initiate (p_debit_account VARCHAR2, p_beneficiary_id NUMBER, p_amount NUMBER, p_ccy CHAR,
                     p_purpose VARCHAR2, p_remittance VARCHAR2, p_priority VARCHAR2 DEFAULT 'NORMAL') RETURN VARCHAR2 IS
    l_acc  account%ROWTYPE;
    l_ben  beneficiary%ROWTYPE;
    l_ccy  currency.currency_id%TYPE;
    l_ref  payment_order.payment_ref%TYPE := 'PAY' || TO_CHAR(SYSTIMESTAMP, 'YYYYMMDDHH24MISSFF4');
    l_id   payment_order.payment_order_id%TYPE;
    l_hits PLS_INTEGER;
    l_party party.party_id%TYPE;
  BEGIN
    SELECT * INTO l_acc FROM account WHERE account_no = p_debit_account;
    SELECT * INTO l_ben FROM beneficiary WHERE beneficiary_id = p_beneficiary_id AND customer_id = l_acc.customer_id;
    IF l_ben.cooling_until > SYSTIMESTAMP THEN
      RAISE_APPLICATION_ERROR(-20180, 'Beneficiary is in its cooling period until ' || TO_CHAR(l_ben.cooling_until, 'DD-Mon HH24:MI'));
    END IF;
    IF p_amount > NVL(l_ben.daily_limit, p_amount) THEN
      RAISE pkg_errors.e_limit_exceeded;
    END IF;
    SELECT currency_id INTO l_ccy FROM currency WHERE iso_code = p_ccy;
    INSERT INTO payment_order (payment_ref, debit_account_id, beneficiary_id, payment_network_id, amount, currency_id,
                               value_date, purpose_code, remittance_info, pay_status, priority, charges_bearer, created_ts)
    VALUES (l_ref, l_acc.account_id, p_beneficiary_id, route(p_amount, l_ccy, p_priority), p_amount, l_ccy,
            pkg_util.next_business_day(TRUNC(SYSDATE) - 1), p_purpose, p_remittance, 'CREATED', p_priority, 'SHA', SYSTIMESTAMP)
    RETURNING payment_order_id INTO l_id;
    INSERT INTO payment_party (payment_order_id, party_role, party_name, party_account)
    VALUES (l_id, 'CREDITOR', l_ben.beneficiary_name, l_ben.account_no);
    set_status(l_id, 'VALIDATED');
    SELECT c.party_id INTO l_party FROM customer c WHERE c.customer_id = l_acc.customer_id;
    l_hits := pkg_kyc.screen_party(l_party, 'PAYMENT');
    IF l_hits > 0 THEN
      set_status(l_id, 'SCREENING', l_hits || ' screening hit(s)');
    END IF;
    RETURN l_ref;
  END initiate;

  FUNCTION build_pacs008 (p_payment_order_id NUMBER) RETURN XMLTYPE IS
    l_xml XMLTYPE;
  BEGIN
    SELECT XMLELEMENT("Document", XMLATTRIBUTES('urn:iso:std:iso:20022:tech:xsd:pacs.008.001.08' AS "xmlns"),
             XMLELEMENT("FIToFICstmrCdtTrf",
               XMLELEMENT("GrpHdr",
                 XMLELEMENT("MsgId", po.payment_ref),
                 XMLELEMENT("CreDtTm", TO_CHAR(SYSTIMESTAMP, 'YYYY-MM-DD"T"HH24:MI:SS')),
                 XMLELEMENT("NbOfTxs", 1),
                 XMLELEMENT("SttlmInf", XMLELEMENT("SttlmMtd", 'CLRG'))),
               XMLELEMENT("CdtTrfTxInf",
                 XMLELEMENT("PmtId", XMLELEMENT("InstrId", po.payment_ref), XMLELEMENT("EndToEndId", po.payment_ref)),
                 XMLELEMENT("IntrBkSttlmAmt", XMLATTRIBUTES(cu.iso_code AS "Ccy"), TO_CHAR(po.amount, 'FM999999999990.00')),
                 XMLELEMENT("IntrBkSttlmDt", TO_CHAR(po.value_date, 'YYYY-MM-DD')),
                 XMLELEMENT("ChrgBr", DECODE(po.charges_bearer, 'OUR', 'DEBT', 'BEN', 'CRED', 'SHAR')),
                 XMLELEMENT("Dbtr", XMLELEMENT("Nm", TO_CHAR(p.display_name))),
                 XMLELEMENT("DbtrAcct", XMLELEMENT("Id", XMLELEMENT("IBAN", NVL(a.iban, a.account_no)))),
                 XMLELEMENT("CdtrAgt", XMLELEMENT("FinInstnId", XMLELEMENT("BICFI", bb.swift_bic))),
                 XMLELEMENT("Cdtr", XMLELEMENT("Nm", TO_CHAR(b.beneficiary_name))),
                 XMLELEMENT("CdtrAcct", XMLELEMENT("Id", XMLELEMENT("IBAN", b.account_no))),
                 XMLELEMENT("Purp", XMLELEMENT("Cd", po.purpose_code)),
                 XMLELEMENT("RmtInf", XMLELEMENT("Ustrd", po.remittance_info)))))
      INTO l_xml
      FROM payment_order po
      JOIN currency cu ON cu.currency_id = po.currency_id
      JOIN account a ON a.account_id = po.debit_account_id
      JOIN customer c ON c.customer_id = a.customer_id
      JOIN party p ON p.party_id = c.party_id
      JOIN beneficiary b ON b.beneficiary_id = po.beneficiary_id
      JOIN beneficiary_bank bb ON bb.beneficiary_bank_id = b.beneficiary_bank_id
     WHERE po.payment_order_id = p_payment_order_id;
    RETURN l_xml;
  END build_pacs008;

  PROCEDURE release (p_payment_ref VARCHAR2) IS
    l_po   payment_order%ROWTYPE;
    l_suspense gl_account.gl_account_id%TYPE;
    l_legs pkg_posting.t_legs;
    l_txn  NUMBER;
    l_xml  XMLTYPE;
    l_branch account.branch_id%TYPE;
  BEGIN
    SELECT * INTO l_po FROM payment_order WHERE payment_ref = p_payment_ref AND pay_status = 'VALIDATED' FOR UPDATE NOWAIT;
    SELECT ga.gl_account_id INTO l_suspense
      FROM gl_account ga JOIN account a ON a.branch_id = ga.branch_id AND a.currency_id = ga.currency_id
     WHERE a.account_id = l_po.debit_account_id AND ga.is_suspense = 'Y' AND ROWNUM = 1;
    l_legs(1).account_id := l_po.debit_account_id; l_legs(1).dr_cr := 'D'; l_legs(1).amount := l_po.amount; l_legs(1).currency_id := l_po.currency_id;
    l_legs(2).gl_account_id := l_suspense;        l_legs(2).dr_cr := 'C'; l_legs(2).amount := l_po.amount; l_legs(2).currency_id := l_po.currency_id;
    SELECT branch_id INTO l_branch FROM account WHERE account_id = l_po.debit_account_id;
    l_txn := pkg_posting.post(p_payment_ref, 'PAYOUT', l_branch, TRUNC(SYSDATE), l_legs,
                              SUBSTR(l_po.remittance_info, 1, 400));
    l_xml := build_pacs008(l_po.payment_order_id);
    INSERT INTO payment_message (payment_order_id, message_type, direction, message_xml, message_id, created_ts)
    VALUES (l_po.payment_order_id, 'pacs.008', 'OUT', l_xml, p_payment_ref, SYSTIMESTAMP);
    set_status(l_po.payment_order_id, 'SENT');
  EXCEPTION
    WHEN pkg_errors.e_resource_busy THEN
      RAISE_APPLICATION_ERROR(-20181, 'Payment ' || p_payment_ref || ' is being processed elsewhere');
  END release;

  PROCEDURE process_bulk_file (p_file_ref VARCHAR2) IS
    l_file   bulk_payment_file%ROWTYPE;
    l_text   CLOB;
    l_line   VARCHAR2(4000);
    l_pos    PLS_INTEGER := 1;
    l_next   PLS_INTEGER;
    l_seq    PLS_INTEGER := 0;
    l_dest   NUMBER := 1;
    l_src    NUMBER := 1;
    l_ctx    NUMBER := DBMS_LOB.DEFAULT_LANG_CTX;
    l_warn   NUMBER;
    l_ok     PLS_INTEGER := 0;
    l_bad    PLS_INTEGER := 0;
  BEGIN
    SELECT * INTO l_file FROM bulk_payment_file WHERE file_ref = p_file_ref FOR UPDATE;
    DBMS_LOB.CREATETEMPORARY(l_text, TRUE);
    DBMS_LOB.CONVERTTOCLOB(l_text, l_file.file_content, DBMS_LOB.LOBMAXSIZE, l_dest, l_src,
                           DBMS_LOB.DEFAULT_CSID, l_ctx, l_warn);
    LOOP
      l_next := DBMS_LOB.INSTR(l_text, CHR(10), l_pos);
      l_line := CASE WHEN l_next = 0 THEN DBMS_LOB.SUBSTR(l_text, 4000, l_pos)
                     ELSE DBMS_LOB.SUBSTR(l_text, LEAST(l_next - l_pos, 4000), l_pos) END;
      l_seq := l_seq + 1;
      IF l_seq > 1 AND TRIM(l_line) IS NOT NULL THEN  -- line 1 is the header
        BEGIN
          IF REGEXP_COUNT(l_line, ',') < 3 THEN
            RAISE VALUE_ERROR;
          END IF;
          INSERT INTO bulk_payment_item (bulk_payment_file_id, item_seq, raw_line, item_status)
          VALUES (l_file.bulk_payment_file_id, l_seq, l_line, 'PENDING');
          l_ok := l_ok + 1;
        EXCEPTION
          WHEN VALUE_ERROR THEN
            INSERT INTO bulk_payment_item (bulk_payment_file_id, item_seq, raw_line, item_status, error_text)
            VALUES (l_file.bulk_payment_file_id, l_seq, SUBSTR(l_line, 1, 4000), 'FAILED', 'Expected 4 fields');
            l_bad := l_bad + 1;
        END;
      END IF;
      EXIT WHEN l_next = 0;
      l_pos := l_next + 1;
    END LOOP;
    DBMS_LOB.FREETEMPORARY(l_text);
    UPDATE bulk_payment_file SET record_count = l_ok + l_bad,
                                 file_status = CASE WHEN l_bad = 0 THEN 'VALIDATED' ELSE 'REJECTED' END
     WHERE bulk_payment_file_id = l_file.bulk_payment_file_id;
  END process_bulk_file;

  PROCEDURE parse_mt103 (p_swift_message_id NUMBER) IS
    l_msg  swift_message%ROWTYPE;
    l_obj  JSON_OBJECT_T := JSON_OBJECT_T();
    l_tag  VARCHAR2(10);
    l_val  VARCHAR2(4000);
    i      PLS_INTEGER := 1;
  BEGIN
    SELECT * INTO l_msg FROM swift_message WHERE swift_message_id = p_swift_message_id;
    LOOP
      l_tag := REGEXP_SUBSTR(l_msg.raw_text, ':([0-9]{2}[A-Z]?):', 1, i, NULL, 1);
      EXIT WHEN l_tag IS NULL;
      l_val := REGEXP_SUBSTR(l_msg.raw_text, ':' || l_tag || ':([^:]*)', 1, 1, 'n', 1);
      l_obj.put(l_tag, TRIM(REPLACE(l_val, CHR(13))));
      i := i + 1;
    END LOOP;
    UPDATE swift_message SET parsed_fields = l_obj.to_clob() WHERE swift_message_id = p_swift_message_id;
  END parse_mt103;

  PROCEDURE publish_event (p_payment_order_id NUMBER, p_event VARCHAR2) IS
  BEGIN
    -- DBMS_AQ needs a direct grant: enqueue dynamically so the package compiles without it.
    EXECUTE IMMEDIATE q'[
      DECLARE
        l_opts  DBMS_AQ.ENQUEUE_OPTIONS_T;
        l_props DBMS_AQ.MESSAGE_PROPERTIES_T;
        l_id    RAW(16);
      BEGIN
        l_props.priority := 1;
        DBMS_AQ.ENQUEUE(queue_name => 'BANKCORE.PAYMENT_EVENTS_Q', enqueue_options => l_opts,
                        message_properties => l_props,
                        payload => txn_msg_t(:ref, NULL, NULL, NULL, :evt, SYSTIMESTAMP), msgid => l_id);
      END;]'
      USING TO_CHAR(p_payment_order_id), p_event;
  EXCEPTION
    WHEN OTHERS THEN
      pkg_errors.log_error('pkg_payment.publish_event', p_event);
  END publish_event;
END pkg_payment;
/

CREATE OR REPLACE PACKAGE pkg_fx AS
  FUNCTION quote (p_pair CHAR, p_side VARCHAR2) RETURN NUMBER;
  FUNCTION book_deal (p_counterparty_id NUMBER, p_type VARCHAR2, p_buy CHAR, p_sell CHAR, p_buy_amount NUMBER,
                      p_value_date DATE) RETURN VARCHAR2;
  PROCEDURE revalue_positions (p_date DATE DEFAULT TRUNC(SYSDATE));
  FUNCTION forward_points (p_spot NUMBER, p_r_base NUMBER, p_r_quote NUMBER, p_days PLS_INTEGER) RETURN NUMBER DETERMINISTIC;
END pkg_fx;
/

CREATE OR REPLACE PACKAGE BODY pkg_fx AS
  FUNCTION quote (p_pair CHAR, p_side VARCHAR2) RETURN NUMBER IS
    l_bid NUMBER;
    l_ask NUMBER;
  BEGIN
    SELECT bid_rate, ask_rate INTO l_bid, l_ask FROM (
      SELECT bid_rate, ask_rate FROM fx_rate_quote
       WHERE currency_pair = p_pair AND quoted_ts + NVL(valid_for, INTERVAL '1' MINUTE) > SYSTIMESTAMP
       ORDER BY quoted_ts DESC)
    WHERE ROWNUM = 1;
    RETURN CASE UPPER(p_side) WHEN 'BUY' THEN l_ask ELSE l_bid END;
  EXCEPTION
    WHEN NO_DATA_FOUND THEN
      RAISE_APPLICATION_ERROR(-20190, 'No live quote for ' || p_pair);
  END quote;

  FUNCTION forward_points (p_spot NUMBER, p_r_base NUMBER, p_r_quote NUMBER, p_days PLS_INTEGER) RETURN NUMBER DETERMINISTIC IS
  BEGIN
    RETURN ROUND(p_spot * ((1 + p_r_quote / 100 * p_days / 360) / (1 + p_r_base / 100 * p_days / 360) - 1), 6);
  END forward_points;

  FUNCTION book_deal (p_counterparty_id NUMBER, p_type VARCHAR2, p_buy CHAR, p_sell CHAR, p_buy_amount NUMBER,
                      p_value_date DATE) RETURN VARCHAR2 IS
    l_rate   NUMBER := quote(p_buy || '/' || p_sell, 'BUY');
    l_ref    fx_deal.deal_ref%TYPE := 'FX' || TO_CHAR(SYSTIMESTAMP, 'YYMMDDHH24MISSFF3');
    l_limit  counterparty_limit%ROWTYPE;
    l_lcy    NUMBER;
  BEGIN
    IF p_type = 'FORWARD' THEN
      l_rate := l_rate + forward_points(l_rate, 5.3, 6.5, p_value_date - TRUNC(SYSDATE));
    END IF;
    SELECT * INTO l_limit FROM counterparty_limit WHERE counterparty_id = p_counterparty_id AND limit_type = 'FX' FOR UPDATE;
    l_lcy := p_buy_amount * l_rate;
    IF l_limit.utilized + l_lcy > l_limit.limit_amount THEN
      RAISE pkg_errors.e_limit_exceeded;
    END IF;
    INSERT INTO fx_deal (deal_ref, counterparty_id, deal_type, buy_currency_id, sell_currency_id, buy_amount, sell_amount,
                         deal_rate, trade_date, value_date, dealer, deal_status)
    SELECT l_ref, p_counterparty_id, p_type, b.currency_id, s.currency_id, p_buy_amount, ROUND(l_lcy, 2), l_rate,
           TRUNC(SYSDATE), p_value_date, NVL(SYS_CONTEXT('BANK_CTX', 'APP_USER'), USER), 'BOOKED'
      FROM currency b, currency s WHERE b.iso_code = p_buy AND s.iso_code = p_sell;
    UPDATE counterparty_limit SET utilized = utilized + l_lcy WHERE counterparty_limit_id = l_limit.counterparty_limit_id;
    RETURN l_ref;
  END book_deal;

  PROCEDURE revalue_positions (p_date DATE DEFAULT TRUNC(SYSDATE)) IS
  BEGIN
    MERGE INTO treasury_position tp
    USING (SELECT ccy, SUM(spot) AS spot, SUM(fwd) AS fwd FROM (
             SELECT buy_currency_id AS ccy, CASE WHEN deal_type = 'SPOT' THEN buy_amount ELSE 0 END AS spot,
                    CASE WHEN deal_type <> 'SPOT' THEN buy_amount ELSE 0 END AS fwd
               FROM fx_deal WHERE deal_status IN ('BOOKED', 'CONFIRMED') AND value_date >= p_date
             UNION ALL
             SELECT sell_currency_id, CASE WHEN deal_type = 'SPOT' THEN -sell_amount ELSE 0 END,
                    CASE WHEN deal_type <> 'SPOT' THEN -sell_amount ELSE 0 END
               FROM fx_deal WHERE deal_status IN ('BOOKED', 'CONFIRMED') AND value_date >= p_date)
           GROUP BY ccy) s
    ON (tp.currency_id = s.ccy AND tp.position_date = p_date)
    WHEN MATCHED THEN UPDATE SET spot_position = s.spot, forward_position = s.fwd, net_position = s.spot + s.fwd
    WHEN NOT MATCHED THEN INSERT (currency_id, position_date, spot_position, forward_position, net_position)
                          VALUES (s.ccy, p_date, s.spot, s.fwd, s.spot + s.fwd);
  END revalue_positions;
END pkg_fx;
/

CREATE OR REPLACE PACKAGE pkg_treasury AS
  PROCEDURE accrue_bond_interest (p_date DATE DEFAULT TRUNC(SYSDATE));
  PROCEDURE mark_to_market (p_date DATE DEFAULT TRUNC(SYSDATE));
  FUNCTION bond_price (p_face NUMBER, p_coupon NUMBER, p_yield NUMBER, p_years NUMBER, p_freq PLS_INTEGER DEFAULT 2) RETURN NUMBER DETERMINISTIC;
  FUNCTION mm_interest (p_principal NUMBER, p_rate NUMBER, p_start DATE, p_end DATE, p_basis VARCHAR2) RETURN NUMBER;
END pkg_treasury;
/

CREATE OR REPLACE PACKAGE BODY pkg_treasury AS
  FUNCTION bond_price (p_face NUMBER, p_coupon NUMBER, p_yield NUMBER, p_years NUMBER, p_freq PLS_INTEGER DEFAULT 2) RETURN NUMBER DETERMINISTIC IS
    l_n     PLS_INTEGER := CEIL(p_years * p_freq);
    l_c     NUMBER := p_face * p_coupon / 100 / p_freq;
    l_y     NUMBER := p_yield / 100 / p_freq;
    l_price NUMBER := 0;
  BEGIN
    FOR t IN 1 .. l_n LOOP
      l_price := l_price + l_c / POWER(1 + l_y, t);
    END LOOP;
    RETURN ROUND(l_price + p_face / POWER(1 + l_y, l_n), 4);
  END bond_price;

  FUNCTION mm_interest (p_principal NUMBER, p_rate NUMBER, p_start DATE, p_end DATE, p_basis VARCHAR2) RETURN NUMBER IS
  BEGIN
    RETURN ROUND(p_principal * p_rate / 100 * pkg_interest.day_count_factor(p_start, p_end, p_basis), 2);
  END mm_interest;

  PROCEDURE accrue_bond_interest (p_date DATE DEFAULT TRUNC(SYSDATE)) IS
  BEGIN
    UPDATE bond_holding bh
       SET accrued_interest = (SELECT ROUND(bh.face_amount * b.coupon_rate / 100 *
                                            (p_date - ADD_MONTHS(b.maturity_date, -12 / NULLIF(b.coupon_frequency, 0) *
                                              CEIL(MONTHS_BETWEEN(b.maturity_date, p_date) / (12 / NULLIF(b.coupon_frequency, 0))))) / 365, 2)
                                 FROM bond b WHERE b.bond_id = bh.bond_id)
     WHERE EXISTS (SELECT 1 FROM bond b WHERE b.bond_id = bh.bond_id AND b.maturity_date > p_date);
  END accrue_bond_interest;

  PROCEDURE mark_to_market (p_date DATE DEFAULT TRUNC(SYSDATE)) IS
  BEGIN
    UPDATE bond_holding bh
       SET market_value = (SELECT ROUND(bh.face_amount * sp.clean_price / 100, 2)
                             FROM security_price sp
                            WHERE sp.bond_id = bh.bond_id
                              AND sp.price_date = (SELECT MAX(price_date) FROM security_price x WHERE x.bond_id = bh.bond_id AND x.price_date <= p_date))
     WHERE bh.portfolio IN ('AFS', 'HFT');
  END mark_to_market;
END pkg_treasury;
/

CREATE OR REPLACE PACKAGE pkg_trade_finance AS
  FUNCTION issue_lc (p_customer_no VARCHAR2, p_beneficiary VARCHAR2, p_amount NUMBER, p_ccy CHAR, p_expiry DATE,
                     p_type VARCHAR2, p_terms CLOB) RETURN VARCHAR2;
  PROCEDURE amend_lc (p_lc_no VARCHAR2, p_new_amount NUMBER DEFAULT NULL, p_new_expiry DATE DEFAULT NULL, p_summary VARCHAR2);
  FUNCTION check_documents (p_lc_document_id NUMBER) RETURN VARCHAR2;
  PROCEDURE expire_instruments (p_date DATE DEFAULT TRUNC(SYSDATE));
  FUNCTION mt700 (p_lc_no VARCHAR2) RETURN CLOB;
END pkg_trade_finance;
/

CREATE OR REPLACE PACKAGE BODY pkg_trade_finance AS
  FUNCTION issue_lc (p_customer_no VARCHAR2, p_beneficiary VARCHAR2, p_amount NUMBER, p_ccy CHAR, p_expiry DATE,
                     p_type VARCHAR2, p_terms CLOB) RETURN VARCHAR2 IS
    l_no letter_of_credit.lc_no%TYPE := 'LC' || TO_CHAR(SYSDATE, 'YYYY') || LPAD(seq_lc_no.NEXTVAL, 8, '0');
    l_cust customer.customer_id%TYPE;
    l_ccy  currency.currency_id%TYPE;
  BEGIN
    SELECT customer_id INTO l_cust FROM customer WHERE customer_no = p_customer_no;
    SELECT currency_id INTO l_ccy FROM currency WHERE iso_code = p_ccy;
    IF p_expiry <= TRUNC(SYSDATE) THEN
      RAISE_APPLICATION_ERROR(-20200, 'Expiry must be in the future');
    END IF;
    INSERT INTO letter_of_credit (lc_no, applicant_customer_id, beneficiary_name, lc_amount, currency_id, issue_date,
                                  expiry_date, lc_type, tolerance_pct, lc_terms, lc_status)
    VALUES (l_no, l_cust, p_beneficiary, p_amount, l_ccy, TRUNC(SYSDATE), p_expiry, p_type, 5, p_terms, 'ISSUED');
    RETURN l_no;
  END issue_lc;

  PROCEDURE amend_lc (p_lc_no VARCHAR2, p_new_amount NUMBER DEFAULT NULL, p_new_expiry DATE DEFAULT NULL, p_summary VARCHAR2) IS
    l_lc letter_of_credit%ROWTYPE;
    l_n  PLS_INTEGER;
  BEGIN
    SELECT * INTO l_lc FROM letter_of_credit WHERE lc_no = p_lc_no FOR UPDATE;
    SELECT NVL(MAX(amendment_no), 0) + 1 INTO l_n FROM lc_amendment WHERE letter_of_credit_id = l_lc.letter_of_credit_id;
    INSERT INTO lc_amendment (letter_of_credit_id, amendment_no, amended_on, change_summary, new_amount, new_expiry, mt707_text)
    VALUES (l_lc.letter_of_credit_id, l_n, TRUNC(SYSDATE), p_summary, p_new_amount, p_new_expiry,
            ':20:' || p_lc_no || CHR(10) || ':26E:' || l_n || CHR(10)
            || CASE WHEN p_new_amount IS NOT NULL THEN ':32B:' || p_new_amount || CHR(10) END
            || CASE WHEN p_new_expiry IS NOT NULL THEN ':31E:' || TO_CHAR(p_new_expiry, 'YYMMDD') || CHR(10) END);
    UPDATE letter_of_credit
       SET lc_amount = NVL(p_new_amount, lc_amount), expiry_date = NVL(p_new_expiry, expiry_date), lc_status = 'AMENDED'
     WHERE letter_of_credit_id = l_lc.letter_of_credit_id;
  END amend_lc;

  FUNCTION check_documents (p_lc_document_id NUMBER) RETURN VARCHAR2 IS
    l_doc lc_document%ROWTYPE;
    l_lc  letter_of_credit%ROWTYPE;
    l_issues VARCHAR2(4000);
    l_shipped DATE;
  BEGIN
    SELECT * INTO l_doc FROM lc_document WHERE lc_document_id = p_lc_document_id;
    SELECT * INTO l_lc FROM letter_of_credit WHERE letter_of_credit_id = l_doc.letter_of_credit_id;
    IF l_doc.presented_on > l_lc.expiry_date THEN
      l_issues := l_issues || 'Presented after expiry; ';
    END IF;
    SELECT MAX(shipped_on) INTO l_shipped FROM trade_shipment ts WHERE ts.letter_of_credit_id = l_lc.letter_of_credit_id;
    IF l_doc.presented_on > NVL(l_shipped, l_doc.presented_on) + 21 THEN
      l_issues := l_issues || 'Presented more than 21 days after shipment; ';
    END IF;
    UPDATE lc_document SET doc_status = CASE WHEN l_issues IS NULL THEN 'COMPLIANT' ELSE 'DISCREPANT' END,
                           discrepancies = l_issues
     WHERE lc_document_id = p_lc_document_id;
    RETURN NVL(l_issues, 'COMPLIANT');
  END check_documents;

  PROCEDURE expire_instruments (p_date DATE DEFAULT TRUNC(SYSDATE)) IS
  BEGIN
    UPDATE letter_of_credit SET lc_status = 'EXPIRED' WHERE expiry_date < p_date AND lc_status IN ('ISSUED', 'AMENDED');
    FOR bg IN (SELECT bg_no FROM bank_guarantee WHERE NVL(claim_expiry, expiry_date) < p_date) LOOP
      pkg_audit.log_event('BG_EXPIRED', 'BANK_GUARANTEE', bg.bg_no);
    END LOOP;
  END expire_instruments;

  FUNCTION mt700 (p_lc_no VARCHAR2) RETURN CLOB IS
    l_out CLOB;
  BEGIN
    SELECT ':27:1/1' || CHR(10) || ':40A:IRREVOCABLE' || CHR(10) || ':20:' || lc.lc_no || CHR(10)
           || ':31C:' || TO_CHAR(lc.issue_date, 'YYMMDD') || CHR(10)
           || ':31D:' || TO_CHAR(lc.expiry_date, 'YYMMDD') || CHR(10)
           || ':50:' || TO_CHAR(p.display_name) || CHR(10)
           || ':59:' || TO_CHAR(lc.beneficiary_name) || CHR(10)
           || ':32B:' || cu.iso_code || TO_CHAR(lc.lc_amount, 'FM999999999990D00', 'NLS_NUMERIC_CHARACTERS='', ''') || CHR(10)
           || ':39A:' || lc.tolerance_pct || '/' || lc.tolerance_pct || CHR(10)
           || ':45A:' || DBMS_LOB.SUBSTR(lc.lc_terms, 3000, 1)
      INTO l_out
      FROM letter_of_credit lc
      JOIN customer c ON c.customer_id = lc.applicant_customer_id
      JOIN party p ON p.party_id = c.party_id
      JOIN currency cu ON cu.currency_id = lc.currency_id
     WHERE lc.lc_no = p_lc_no;
    RETURN l_out;
  END mt700;
END pkg_trade_finance;
/
