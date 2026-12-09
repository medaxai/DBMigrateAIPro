"""Tests for schema/trigger_converter.py — Oracle ALL_SOURCE trigger -> PG DDL."""

from __future__ import annotations

import pytest

from schema.trigger_converter import (
    convert_oracle_trigger,
    parse_oracle_trigger,
)

AUDIT = """\
TRIGGER trg_audit_orders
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
  INSERT INTO sales_audit (audit_id, audit_action, ss_ticket_number)
  VALUES (seq_audit_id.NEXTVAL, v_action,
          COALESCE(:NEW.ss_ticket_number, :OLD.ss_ticket_number));
END;
"""

ANONYMIZE = """\
TRIGGER trg_customer_anonymize_check
  BEFORE DELETE ON customer
  FOR EACH ROW
DECLARE
  v_open_orders NUMBER;
BEGIN
  SELECT COUNT(*) INTO v_open_orders FROM store_sales
   WHERE ss_customer_sk = :OLD.c_customer_sk;
  IF v_open_orders > 0 THEN
    RAISE_APPLICATION_ERROR(-20200,
      'Cannot delete customer ' || :OLD.c_customer_sk ||
      ' has ' || v_open_orders || ' order(s). Use anonymize_customer.');
  END IF;
END;
"""

THRESHOLD = """\
TRIGGER trg_inventory_lo_threshold
  AFTER UPDATE OF inv_quantity_on_hand ON inventory
  FOR EACH ROW
  WHEN (NEW.inv_quantity_on_hand < 50 AND OLD.inv_quantity_on_hand >= 50)
BEGIN
  INSERT INTO inventory_alerts (alert_id, inv_item_sk, qty_remaining)
  VALUES (seq_alert_id.NEXTVAL, :NEW.inv_item_sk, :NEW.inv_quantity_on_hand);
END;
"""


class TestParse:
    def test_audit_header(self):
        p = parse_oracle_trigger(AUDIT)
        assert p.name == "trg_audit_orders"
        assert p.timing == "AFTER"
        assert p.events == "INSERT OR UPDATE OR DELETE"
        assert p.table == "store_sales"
        assert p.when_clause == ""

    def test_threshold_when_and_update_of(self):
        p = parse_oracle_trigger(THRESHOLD)
        assert p.timing == "AFTER"
        assert p.events == "UPDATE OF inv_quantity_on_hand"
        assert p.table == "inventory"
        assert "inv_quantity_on_hand < 50" in p.when_clause
        assert ":" not in p.when_clause  # NEW/OLD normalised

    def test_tolerates_leading_create(self):
        p = parse_oracle_trigger("CREATE OR REPLACE " + AUDIT)
        assert p is not None and p.name == "trg_audit_orders"

    def test_non_trigger_returns_none(self):
        assert parse_oracle_trigger("PROCEDURE foo IS BEGIN NULL; END;") is None


class TestConvert:
    def _ddl(self, src, table):
        return convert_oracle_trigger(src, "demo_tgt", table)

    def test_structure_is_function_drop_create(self):
        fn, drop, create = self._ddl(AUDIT, "store_sales")
        assert fn.startswith('CREATE OR REPLACE FUNCTION')
        assert "RETURNS TRIGGER LANGUAGE plpgsql" in fn
        assert drop.startswith('DROP TRIGGER IF EXISTS "trg_audit_orders"')
        assert create.startswith('CREATE TRIGGER "trg_audit_orders"')
        # The fatal original bug: never emit a bare "TRIGGER name" / OR REPLACE TRIGGER
        for s in (fn, drop, create):
            assert "OR REPLACE TRIGGER" not in s
        assert not create.lstrip().upper().startswith("TRIGGER")

    def test_body_translations(self):
        fn, _, _ = self._ddl(AUDIT, "store_sales")
        assert "TG_OP = 'INSERT'" in fn
        assert "TG_OP = 'UPDATE'" in fn
        assert "INSERTING" not in fn and "UPDATING" not in fn
        assert "nextval('seq_audit_id')" in fn
        assert ":NEW" not in fn and ":OLD" not in fn
        assert "NEW.ss_ticket_number" in fn
        assert "RETURN COALESCE(NEW, OLD);" in fn

    def test_raise_application_error_with_embedded_parens(self):
        fn, _, _ = self._ddl(ANONYMIZE, "customer")
        assert "RAISE EXCEPTION '%'," in fn
        assert "RAISE_APPLICATION_ERROR" not in fn
        # message (with its 'order(s)' parens) survives intact
        assert "order(s). Use anonymize_customer." in fn
        assert "v_open_orders NUMERIC" in fn   # NUMBER -> NUMERIC in DECLARE

    def test_create_trigger_preserves_events_and_when(self):
        _, _, create = self._ddl(THRESHOLD, "inventory")
        assert "AFTER UPDATE OF inv_quantity_on_hand" in create
        assert 'ON "demo_tgt"."inventory"' in create
        assert "WHEN (NEW.inv_quantity_on_hand < 50 AND OLD.inv_quantity_on_hand >= 50)" in create
        assert "EXECUTE FUNCTION" in create

    def test_unparseable_raises(self):
        with pytest.raises(ValueError):
            convert_oracle_trigger("not a trigger at all", "demo_tgt", "t")


# ── FROM DUAL (SCOTT: 177 of 178 converted triggers failed on first INSERT) ──

SCOTT_SEQ_TRIGGER = """\
TRIGGER ad_insert
before insert on CIS_NETWORK_DATA
REFERENCING NEW AS NEW OLD AS OLD
for each row
begin
    select CIS_NETWORK_DATA_SEQ.nextval into :new.SNO from dual;
end;
"""


def test_select_nextval_into_new_from_dual_becomes_assignment():
    fn = convert_oracle_trigger(SCOTT_SEQ_TRIGGER, "s", "cis_network_data")[0]
    assert "NEW.SNO := nextval('CIS_NETWORK_DATA_SEQ');" in fn
    assert "dual" not in fn.lower()


def test_other_from_dual_is_dropped_and_owner_prefix_removed():
    src = SCOTT_SEQ_TRIGGER.replace(
        "select CIS_NETWORK_DATA_SEQ.nextval into :new.SNO from dual;",
        "select SCOTT.S1.nextval, sysdate into :new.A, :new.B from dual;")
    fn = convert_oracle_trigger(src, "s", "t")[0]
    assert "dual" not in fn.lower() and "SCOTT." not in fn
    assert "select nextval('S1'), date_trunc('second', LOCALTIMESTAMP) INTO STRICT NEW.A, NEW.B;" in fn


def test_owner_qualified_trigger_with_quoted_upper_case_columns():
    src = '''TRIGGER "SCOTT"."PH_MEDPLUS_PRESC_DTL"
   before insert on "SCOTT"."PH_MEDPLUS_PRESC_ISSUE_DTL_TBL"
   for each row
begin
   if inserting then
      if :NEW."PR_ISS_ITEM_CODE" is null then
         select PH_MEDPLUS_PRESC_ISSUE_DTL_SEQ.nextval into :NEW."PR_ISS_ITEM_CODE" from dual;
      end if;
   end if;
end;'''
    p = parse_oracle_trigger(src)
    assert p.name == "PH_MEDPLUS_PRESC_DTL" and p.table == "PH_MEDPLUS_PRESC_ISSUE_DTL_TBL"
    fn, _, create = convert_oracle_trigger(src, "s", "ph_medplus_presc_issue_dtl_tbl")
    assert "if NEW.pr_iss_item_code is null" in fn
    assert "NEW.pr_iss_item_code := nextval('PH_MEDPLUS_PRESC_ISSUE_DTL_SEQ');" in fn
    assert 'CREATE TRIGGER "PH_MEDPLUS_PRESC_DTL"' in create
