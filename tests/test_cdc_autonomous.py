"""CDC against Oracle Autonomous Database.

Oracle documents three LogMiner limits on Autonomous Database: ADD_LOGFILE /
REMOVE_LOGFILE are not allowed (START_LOGMNR takes an SCN or time range and
finds the logs itself), only one LogMiner session runs per database, and
archived redo is kept 7 days. Supplemental logging is enabled with ALTER
PLUGGABLE DATABASE, not ALTER DATABASE, and is not available on Always Free.
"""
from cdc.preflight import CDCPreflight, Level, PreflightReport
from connectors.oracle import autonomous_service


class _Cur:
    def __init__(self, answers):
        self.answers, self.rows = answers, []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, **binds):
        key = next((k for k in self.answers if k.lower() in sql.lower()), None)
        if key is None:
            raise AssertionError(f"unexpected query: {sql.strip()[:80]}")
        val = self.answers[key]
        if isinstance(val, Exception):
            raise val
        self.rows = list(val)

    def fetchone(self):
        return self.rows[0] if self.rows else None

    def fetchall(self):
        return list(self.rows)


class _Conn:
    def __init__(self, answers):
        self.answers = answers

    def cursor(self):
        return _Cur(self.answers)


def test_autonomous_service_detects_adb_and_on_prem():
    assert autonomous_service(_Conn({"CLOUD_SERVICE": [("OLTP",)]})) == "OLTP"
    assert autonomous_service(_Conn({"CLOUD_SERVICE": [(None,)]})) is None
    assert autonomous_service(_Conn({"CLOUD_SERVICE": RuntimeError("ORA-00904")})) is None


def test_supplemental_logging_remedy_uses_pluggable_database_on_adb():
    pf = CDCPreflight(_Conn({
        "CLOUD_SERVICE": [("OLTP",)],
        "SUPPLEMENTAL_LOG_DATA_MIN": [("NO",)],
        "DBA_SUPPLEMENTAL_LOGGING": [("NO",)],
    }), ["APP.ORDERS"])
    r = PreflightReport()
    pf.check_database_supplemental_logging(r)
    (c,) = r.checks
    assert c.level is Level.BLOCKER
    assert "ALTER PLUGGABLE DATABASE ADD SUPPLEMENTAL LOG DATA" in c.remedy
    assert "Always Free" in c.remedy


def test_pdb_level_logging_counts_on_adb():
    pf = CDCPreflight(_Conn({
        "CLOUD_SERVICE": [("DWCS",)],
        "SUPPLEMENTAL_LOG_DATA_MIN": [("NO",)],       # the CDB view
        "DBA_SUPPLEMENTAL_LOGGING": [("YES",)],       # this PDB
    }), ["APP.ORDERS"])
    r = PreflightReport()
    pf.check_database_supplemental_logging(r)
    assert r.checks[0].level is Level.OK


def test_on_prem_remedy_unchanged():
    pf = CDCPreflight(_Conn({
        "CLOUD_SERVICE": [(None,)],
        "SUPPLEMENTAL_LOG_DATA_MIN": [("NO",)],
    }), ["APP.ORDERS"])
    r = PreflightReport()
    pf.check_database_supplemental_logging(r)
    assert r.checks[0].remedy == "ALTER DATABASE ADD SUPPLEMENTAL LOG DATA;"


def test_autonomous_check_warns_about_retention_and_single_session():
    r = PreflightReport()
    CDCPreflight(_Conn({"CLOUD_SERVICE": [("OLTP",)]}), []).check_autonomous(r)
    (c,) = r.checks
    assert c.level is Level.WARN
    assert "7 days" in c.detail and "ONE LogMiner session" in c.detail
    r2 = PreflightReport()
    CDCPreflight(_Conn({"CLOUD_SERVICE": [(None,)]}), []).check_autonomous(r2)
    assert r2.checks == []


def test_logminer_reader_skips_add_logfile_on_adb():
    from cdc.logminer import LogMinerReader
    reader = LogMinerReader.__new__(LogMinerReader)
    assert reader._is_autonomous(_Conn({"CLOUD_SERVICE": [("OLTP",)]})) is True
    reader2 = LogMinerReader.__new__(LogMinerReader)
    assert reader2._is_autonomous(_Conn({"CLOUD_SERVICE": [(None,)]})) is False
