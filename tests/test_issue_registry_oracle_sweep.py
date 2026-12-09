"""Runtime detection + auto-fix for issues found in the 2026-11-17 web sweep.

Each error string is what python-oracledb / psycopg actually raise for the
situation; the detector must classify it and the fixer must either change the
run configuration (retry) or explain the remedy (no retry).
"""
import pytest

from ai.issue_registry import AutoFixer, IssueDetector, IssueType


@pytest.mark.parametrize("msg,expected", [
    ("ORA-01555: snapshot too old: rollback segment number 9 with name \"_SYSSMU9$\" too small",
     IssueType.SNAPSHOT_TOO_OLD),
    ("ORA-22924: snapshot too old", IssueType.SNAPSHOT_TOO_OLD),
    ("tables can have at most 1600 columns", IssueType.COLUMN_LIMIT),
    ("ORA-31541: Supplemental logging is not enabled in CDB$ROOT.", IssueType.SUPPLEMENTAL_LOGGING),
    ("ORA-01291: missing logfile", IssueType.REDO_UNAVAILABLE),
    ("DPY-6005: cannot connect to database. [SSL: CERTIFICATE_VERIFY_FAILED]", IssueType.TLS_REQUIRED),
    ("ORA-29024: Certificate validation failure", IssueType.TLS_REQUIRED),
    ('date/time field value out of range: "0000-01-02"', IssueType.INVALID_DATE),
    ('invalid byte sequence for encoding "UTF8": 0x92', IssueType.ENCODING_ERROR),
])
def test_detects(msg, expected):
    assert IssueDetector().detect(Exception(msg), table="T").issue_type is expected


def _fix(msg, config):
    issue = IssueDetector().detect(Exception(msg), table="T")
    return AutoFixer().fix(issue, config, None, "public")


def test_snapshot_too_old_shrinks_chunks_and_retries():
    r = _fix("ORA-01555: snapshot too old", {"batch_size": 50_000, "workers": 8})
    assert r.retry and r.config_changes == {"batch_size": 25_000, "workers": 4}


def test_tls_required_switches_to_tcps_once_then_explains_wallet():
    r = _fix("ORA-29024: Certificate validation failure", {})
    assert r.retry and r.config_changes["source_extra_params"]["protocol"] == "tcps"
    r2 = _fix("ORA-29024: Certificate validation failure",
              {"source_extra_params": {"protocol": "tcps"}})
    assert not r2.retry and "config_dir" in r2.description


@pytest.mark.parametrize("msg,needle", [
    ("tables can have at most 1600 columns", "1,600"),
    ("ORA-31541: Supplemental logging is not enabled", "ALTER PLUGGABLE DATABASE"),
    ("ORA-01291: missing logfile", "fresh initial load"),
])
def test_non_retryable_issues_explain_the_remedy(msg, needle):
    r = _fix(msg, {})
    assert not r.retry and needle in r.description
