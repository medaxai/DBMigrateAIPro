"""
Regression tests for the FlashDirectPipe COPY text formatter (core/flash_pipe).

These cover three bugs found by dogfooding a real PG -> PG migration:
  1. jsonb/json values (dict/list from the driver) were emitted as Python
     repr (single quotes) -> invalid JSON for COPY.
  2. bytea as memoryview slipped past the bytes check -> raw bytes in stream.
  3. bytea hex was emitted with a single backslash; COPY TEXT interprets
     "\\xHH" itself, injecting raw NUL bytes. Must be double-backslashed.
"""
import json

from core.flash_pipe import _fmt_value, rows_to_pg_copy_bytes


class TestByteaFormatting:
    def test_bytes_double_backslash_hex(self):
        # COPY TEXT un-escapes "\\x..." to the literal "\x..." the bytea
        # parser expects. A single backslash would be a COPY hex-byte escape.
        assert _fmt_value(b"\x00\x00\x00\x01") == r"\\x00000001"

    def test_memoryview_handled_like_bytes(self):
        assert _fmt_value(memoryview(b"\xde\xad\xbe\xef")) == r"\\xdeadbeef"

    def test_bytearray_handled_like_bytes(self):
        assert _fmt_value(bytearray(b"\x01\x02")) == r"\\x0102"

    def test_no_raw_nul_in_copy_stream(self):
        out = rows_to_pg_copy_bytes([(1, b"\x00\x00\x00\x01")])
        assert b"\x00" not in out          # no raw NUL byte
        assert rb"\\x00000001" in out


class TestJsonFormatting:
    def test_dict_serialized_as_valid_json(self):
        field = _fmt_value({"tier": 1, "tags": ["a", "b"]})
        assert "'" not in field            # never Python repr quotes
        assert json.loads(field) == {"tier": 1, "tags": ["a", "b"]}

    def test_list_serialized_as_valid_json(self):
        assert json.loads(_fmt_value([1, 2, 3])) == [1, 2, 3]

    def test_unicode_preserved_in_json(self):
        field = _fmt_value({"name": "José"})
        assert "José" in field
        assert json.loads(field) == {"name": "José"}

    def test_json_tabs_newlines_escaped_for_copy(self):
        # A tab/newline inside a JSON string must not break the tab-delimited,
        # newline-terminated COPY framing.
        field = _fmt_value({"v": "a\tb\nc"})
        assert "\t" not in field           # real tab would split the COPY row
        assert "\n" not in field


class TestArrayFormatting:
    def test_int_array_literal(self):
        # hint="array" -> PG array literal {..}, NOT json [..]
        assert _fmt_value([1, 2, 3], "array") == "{1,2,3}"

    def test_text_array_elements_quoted(self):
        # Text elements are double-quoted so commas don't split the array.
        assert _fmt_value(["a", "b,c"], "array") == '{"a","b,c"}'

    def test_text_array_special_chars_no_raw_delimiters(self):
        # Quotes/backslashes must not leak raw tab/newline into the COPY row.
        out = _fmt_value(['q"x', "back\\slash", "line\tbreak"], "array")
        assert out.startswith("{") and out.endswith("}")
        assert "\t" not in out and "\n" not in out

    def test_array_with_null_element(self):
        assert _fmt_value([1, None, 3], "array") == "{1,NULL,3}"

    def test_list_without_hint_is_json(self):
        # No hint -> ambiguous list defaults to JSON (back-compat).
        import json as _j
        assert _j.loads(_fmt_value([1, 2, 3])) == [1, 2, 3]

    def test_rows_to_copy_uses_hints(self):
        out = rows_to_pg_copy_bytes([(1, [1, 2], {"k": "v"})], ["", "array", "json"])
        # array column -> {1,2}; json column -> {"k": "v"}
        assert b"{1,2}" in out
        assert b'{"k": "v"}' in out


class TestScalarsUnchanged:
    def test_none_is_copy_null(self):
        assert _fmt_value(None) == "\\N"

    def test_bool(self):
        assert _fmt_value(True) == "TRUE"
        assert _fmt_value(False) == "FALSE"

    def test_int(self):
        assert _fmt_value(42) == "42"

    def test_plain_string_escaped(self):
        assert _fmt_value("a\tb") == "a\\tb"
