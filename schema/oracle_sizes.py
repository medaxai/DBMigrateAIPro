"""Per-table storage on Oracle, LOBs included — shared by the assessment and
due diligence reports so the two cannot disagree.

``BLOCKS * 8192`` (what both reports used) counts the table segment only and
assumes an 8 KB block. LOB values over ~4 KB live in their own LOB segments:
on the ERAS schema 31.6 of 32.1 GB was LOB data, so the assessment reported
0.35 GB and AUDIT_LOG "134.7 MB" when it held 13.7 GB.
"""
from __future__ import annotations

from typing import Dict, Optional, Tuple

_DBA_SQL = """
    SELECT tname, SUM(tbytes), SUM(lbytes) FROM (
      SELECT segment_name AS tname, bytes AS tbytes, 0 AS lbytes
        FROM {seg} WHERE {own} AND segment_type IN
             ('TABLE', 'TABLE PARTITION', 'TABLE SUBPARTITION')
      UNION ALL
      SELECT l.table_name, 0, s.bytes
        FROM {lobs} l JOIN {seg} s ON {join} s.segment_name = l.segment_name
       WHERE {lown}
    ) GROUP BY tname
"""


def oracle_table_sizes(conn, schema: str) -> Tuple[Optional[Dict[str, Tuple[int, int]]], str]:
    """Return ({TABLE: (table_bytes, lob_bytes)}, source) or (None, reason).

    Tries DBA_SEGMENTS/DBA_LOBS (any schema), then USER_SEGMENTS/USER_LOBS
    (only when connected as the schema owner). ``conn`` is a connector with
    ``fetchall(sql, params)``."""
    attempts = (
        ("DBA_SEGMENTS", _DBA_SQL.format(
            seg="dba_segments", lobs="dba_lobs", own="owner = UPPER(:s)",
            join="s.owner = l.owner AND", lown="l.owner = UPPER(:s)"), {"s": schema}),
        ("USER_SEGMENTS", _DBA_SQL.format(
            seg="user_segments", lobs="user_lobs", own="1 = 1",
            join="", lown="1 = 1"), {}),
    )
    reason = "segment views not readable"
    for source, sql, params in attempts:
        try:
            if source == "USER_SEGMENTS":
                who = conn.fetchone("SELECT USER FROM dual")
                if not who or str(who[0]).upper() != schema.upper():
                    reason = "DBA_SEGMENTS not readable and not connected as the schema owner"
                    continue
            rows = conn.fetchall(sql, params)
            return {str(t): (int(tb or 0), int(lb or 0)) for t, tb, lb in rows}, source
        except Exception as exc:
            reason = f"{source}: {str(exc).splitlines()[0]}"
    return None, reason
