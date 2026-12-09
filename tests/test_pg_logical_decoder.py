"""pgoutput (protocol v1) decoding for PostgreSQL → PostgreSQL CDC."""

from __future__ import annotations

import struct

from cdc.logminer import CDCOperation
from cdc.pg_logical import PgOutputDecoder, int_to_lsn, lsn_to_int


def _s(text: str) -> bytes:
    return text.encode() + b"\x00"


def _tuple(*vals) -> bytes:
    out = struct.pack("!h", len(vals))
    for v in vals:
        if v is None:
            out += b"n"
        elif v == "<toast>":
            out += b"u"
        else:
            raw = v.encode("cp1252")
            out += b"t" + struct.pack("!i", len(raw)) + raw
    return out


BEGIN = b"B" + struct.pack("!qqi", 100, 0, 777)
REL = (b"R" + struct.pack("!i", 16384) + _s("app") + _s("orders") + b"d" + struct.pack("!h", 3)
       + b"\x01" + _s("id") + struct.pack("!ii", 20, -1)
       + b"\x00" + _s("note") + struct.pack("!ii", 25, -1)
       + b"\x00" + _s("big") + struct.pack("!ii", 25, -1))


def _commit(end_lsn: int) -> bytes:
    return b"C" + b"\x00" + struct.pack("!qqq", end_lsn - 40, end_lsn, 0)


def _decoder():
    d = PgOutputDecoder(encoding="cp1252")
    assert d.decode(1, BEGIN) == ("B", None)
    assert d.decode(1, REL) == ("-", None)
    return d


def test_lsn_round_trip():
    assert lsn_to_int("16/B374D848") == (0x16 << 32) + 0xB374D848
    assert int_to_lsn(lsn_to_int("16/B374D848")) == "16/B374D848"


def test_insert_values_nulls_and_server_encoding():
    d = _decoder()
    kind, ev = d.decode(5, b"I" + struct.pack("!i", 16384) + b"N" + _tuple("1", "für €", None))
    assert kind == "E" and ev.operation == CDCOperation.INSERT
    assert (ev.schema, ev.table, ev.tx_id) == ("app", "orders", "777")
    assert ev.row_data == {"id": "1", "note": "für €", "big": None}


def test_update_without_old_tuple_keys_on_the_new_primary_key():
    d = _decoder()
    _, ev = d.decode(6, b"U" + struct.pack("!i", 16384) + b"N" + _tuple("7", "x", "<toast>"))
    assert ev.operation == CDCOperation.UPDATE
    assert ev.row_data == {"id": "7", "note": "x"}      # unchanged TOAST left out
    assert ev.old_data == {"id": "7"}


def test_update_that_changes_the_key_carries_the_old_key():
    d = _decoder()
    _, ev = d.decode(6, b"U" + struct.pack("!i", 16384) + b"K" + _tuple("7", None, None)
                     + b"N" + _tuple("8", "x", "y"))
    assert ev.old_data["id"] == "7" and ev.row_data["id"] == "8"


def test_delete_keeps_only_key_columns():
    d = _decoder()
    _, ev = d.decode(7, b"D" + struct.pack("!i", 16384) + b"K" + _tuple("9", None, None))
    assert ev.operation == CDCOperation.DELETE and ev.old_data == {"id": "9"}


def test_commit_position_is_the_end_of_the_commit_record():
    d = _decoder()
    assert d.decode(8, _commit(5000)) == ("C", 5000)


def test_truncate_is_reported_not_silently_dropped():
    d = _decoder()
    d.decode(9, b"T" + struct.pack("!ib", 1, 0) + struct.pack("!i", 16384))
    assert d.truncated == ["app.orders"]
