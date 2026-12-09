-- ╔════════════════════════════════════════════════════════════════════════════╗
-- ║  05_plsql_triggers.sql                                                     ║
-- ║                                                                            ║
-- ║  3 triggers covering the patterns DBMigrateAIPro converts:                 ║
-- ║    • Row-level AFTER INSERT/UPDATE/DELETE  (audit pattern)                 ║
-- ║    • Row-level AFTER UPDATE conditional    (threshold alert)               ║
-- ║    • Row-level BEFORE DELETE               (cascade-style pre-action)      ║
-- ║                                                                            ║
-- ║  The tool converts each into a PG trigger function + CREATE TRIGGER.       ║
-- ║                                                                            ║
-- ║  NOTE: Triggers are disabled during bulk data load (see 99_post_load.sql)  ║
-- ║  and re-enabled afterwards. This is the production migration pattern.      ║
-- ╚════════════════════════════════════════════════════════════════════════════╝

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  trg_audit_orders — row-level audit on store_sales
PROMPT     Demos: AFTER trigger with FOR EACH ROW, IF INSERTING/UPDATING/DELETING
PROMPT ─────────────────────────────────────────────────────────────────────────

CREATE OR REPLACE TRIGGER trg_audit_orders
  AFTER INSERT OR UPDATE OR DELETE ON store_sales
  FOR EACH ROW
DECLARE
  v_action CHAR(1);
BEGIN
  IF INSERTING THEN
    v_action := 'I';
  ELSIF UPDATING THEN
    v_action := 'U';
  ELSE
    v_action := 'D';
  END IF;

  INSERT INTO sales_audit (
    audit_id, audit_action, ss_ticket_number, ss_item_sk, ss_net_paid
  ) VALUES (
    seq_audit_id.NEXTVAL,
    v_action,
    COALESCE(:NEW.ss_ticket_number, :OLD.ss_ticket_number),
    COALESCE(:NEW.ss_item_sk,       :OLD.ss_item_sk),
    COALESCE(:NEW.ss_net_paid,      :OLD.ss_net_paid)
  );
END;
/

SHOW ERRORS TRIGGER trg_audit_orders

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  trg_inventory_lo_threshold — conditional alert
PROMPT     Demos: AFTER UPDATE WHEN clause, multi-table trigger logic
PROMPT ─────────────────────────────────────────────────────────────────────────

CREATE OR REPLACE TRIGGER trg_inventory_lo_threshold
  AFTER UPDATE OF inv_quantity_on_hand ON inventory
  FOR EACH ROW
  WHEN (NEW.inv_quantity_on_hand < 50 AND OLD.inv_quantity_on_hand >= 50)
BEGIN
  -- Fire only on the "crosses below threshold" transition — not on every
  -- low-stock update — so we don't spam the alerts table.
  INSERT INTO inventory_alerts (
    alert_id, inv_item_sk, inv_warehouse_sk, qty_remaining, threshold
  ) VALUES (
    seq_alert_id.NEXTVAL,
    :NEW.inv_item_sk,
    :NEW.inv_warehouse_sk,
    :NEW.inv_quantity_on_hand,
    50
  );
END;
/

SHOW ERRORS TRIGGER trg_inventory_lo_threshold

PROMPT ─────────────────────────────────────────────────────────────────────────
PROMPT  trg_customer_anonymize_check — BEFORE DELETE compliance guard
PROMPT     Demos: BEFORE trigger, RAISE_APPLICATION_ERROR conversion
PROMPT ─────────────────────────────────────────────────────────────────────────

CREATE OR REPLACE TRIGGER trg_customer_anonymize_check
  BEFORE DELETE ON customer
  FOR EACH ROW
DECLARE
  v_open_orders NUMBER;
BEGIN
  -- Refuse to hard-delete customers with order history — they must be
  -- anonymized via pkg_sales_analytics.anonymize_customer instead.
  SELECT COUNT(*)
    INTO v_open_orders
    FROM store_sales
   WHERE ss_customer_sk = :OLD.c_customer_sk;

  IF v_open_orders > 0 THEN
    RAISE_APPLICATION_ERROR(
      -20200,
      'Cannot delete customer ' || :OLD.c_customer_sk ||
      ' — has ' || v_open_orders || ' order(s). Use anonymize_customer.'
    );
  END IF;
END;
/

SHOW ERRORS TRIGGER trg_customer_anonymize_check

PROMPT
PROMPT 3 triggers created. They are disabled by default during bulk load;
PROMPT 99_post_load.sql re-enables them.
