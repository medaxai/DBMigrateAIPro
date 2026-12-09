"""Oracle built-in packages (DBMS_*, UTL_*) → PostgreSQL.

One catalog, used three ways: the transpiler converts every AUTO / EXTENSION
member it can express (``convert_dbms_calls``), the assessment classifies the
calls it finds, and the client-facing mapping table is generated from it — so
the documentation cannot promise a conversion the tool does not perform.

Strategies
  AUTO       converted to native PostgreSQL, no extension needed
  EXTENSION  converted, needs a standard PostgreSQL extension (named)
  REDESIGN   no faithful equivalent; flagged with the recommended approach
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Callable, Dict, List, Optional, Tuple

AUTO, EXTENSION, REDESIGN = "AUTO", "EXTENSION", "REDESIGN"


@dataclass(frozen=True)
class Mapping:
    package: str
    member: str          # "*" = the whole package
    strategy: str
    postgres: str        # what it becomes
    note: str = ""
    extension: str = ""


CATALOG: List[Mapping] = [
    # ── output / diagnostics ─────────────────────────────────────────────
    Mapping("DBMS_OUTPUT", "PUT_LINE", AUTO, "RAISE NOTICE '%', text"),
    Mapping("DBMS_OUTPUT", "PUT", AUTO, "RAISE NOTICE '%', text"),
    Mapping("DBMS_OUTPUT", "NEW_LINE", AUTO, "RAISE NOTICE ''"),
    Mapping("DBMS_OUTPUT", "ENABLE / DISABLE", AUTO, "removed (no buffer to size)"),
    Mapping("DBMS_UTILITY", "FORMAT_ERROR_STACK", AUTO, "SQLERRM"),
    Mapping("DBMS_UTILITY", "FORMAT_ERROR_BACKTRACE", AUTO, "SQLERRM",
            "line numbers: GET STACKED DIAGNOSTICS ... = PG_EXCEPTION_CONTEXT"),
    Mapping("DBMS_UTILITY", "GET_TIME", AUTO,
            "(extract(epoch FROM clock_timestamp()) * 100)::bigint", "hundredths of a second"),
    Mapping("DBMS_UTILITY", "FORMAT_CALL_STACK", REDESIGN,
            "GET DIAGNOSTICS ... = PG_CONTEXT", "statement, not an expression"),
    # ── timing / randomness ──────────────────────────────────────────────
    Mapping("DBMS_LOCK", "SLEEP", AUTO, "PERFORM pg_sleep(seconds)"),
    Mapping("DBMS_SESSION", "SLEEP", AUTO, "PERFORM pg_sleep(seconds)"),
    Mapping("DBMS_RANDOM", "VALUE", AUTO, "random()  /  lo + random() * (hi - lo)"),
    Mapping("DBMS_RANDOM", "NORMAL", AUTO,
            "sqrt(-2 * ln(random())) * cos(2 * pi() * random())", "Box-Muller"),
    Mapping("DBMS_RANDOM", "STRING", AUTO,
            "substr(md5(random()::text) ..., 1, len)", "hex characters, not Oracle's alphabets"),
    Mapping("DBMS_RANDOM", "SEED", REDESIGN, "setseed(-1..1)", "different seed domain"),
    Mapping("DBMS_LOCK", "REQUEST / RELEASE", REDESIGN,
            "pg_advisory_lock(key) / pg_advisory_unlock(key)", "lock ids and modes differ"),
    # ── LOBs ─────────────────────────────────────────────────────────────
    Mapping("DBMS_LOB", "GETLENGTH", AUTO, "length(lob)"),
    Mapping("DBMS_LOB", "SUBSTR", AUTO, "substr(lob, offset, amount)", "argument order swapped"),
    Mapping("DBMS_LOB", "INSTR", AUTO, "position(pattern IN lob)", "2-argument form"),
    Mapping("DBMS_LOB", "APPEND", AUTO, "dest := dest || src"),
    Mapping("DBMS_LOB", "WRITEAPPEND", AUTO, "dest := dest || buffer"),
    Mapping("DBMS_LOB", "CREATETEMPORARY / FREETEMPORARY", AUTO,
            "removed (text/bytea are values, not locators)"),
    Mapping("DBMS_LOB", "COMPARE", AUTO, "CASE WHEN a = b THEN 0 ELSE 1 END", "equality only"),
    Mapping("DBMS_LOB", "OPEN / CLOSE / READ / WRITE", REDESIGN,
            "plain text/bytea assignment and substr()", "no locators in PostgreSQL"),
    # ── session / application info ───────────────────────────────────────
    Mapping("DBMS_APPLICATION_INFO", "SET_MODULE", AUTO,
            "PERFORM set_config('application_name', module, false)"),
    Mapping("DBMS_APPLICATION_INFO", "SET_ACTION", AUTO,
            "PERFORM set_config('dbmigrate.action', action, false)"),
    Mapping("DBMS_APPLICATION_INFO", "SET_CLIENT_INFO", AUTO,
            "PERFORM set_config('dbmigrate.client_info', info, false)"),
    Mapping("DBMS_SESSION", "SET_IDENTIFIER", AUTO,
            "PERFORM set_config('dbmigrate.client_identifier', id, false)"),
    Mapping("DBMS_SESSION", "SET_CONTEXT", AUTO,
            "PERFORM set_config('<namespace>.<attribute>', value, false)",
            "read back with current_setting(); not secured like an Oracle context"),
    # ── statistics / SQL safety / dynamic SQL ───────────────────────────
    Mapping("DBMS_STATS", "GATHER_TABLE_STATS", AUTO, "EXECUTE format('ANALYZE %I.%I', owner, table)"),
    Mapping("DBMS_STATS", "GATHER_SCHEMA_STATS", AUTO, "ANALYZE", "whole database; autovacuum also analyzes"),
    Mapping("DBMS_ASSERT", "ENQUOTE_NAME", AUTO, "quote_ident(name)"),
    Mapping("DBMS_ASSERT", "ENQUOTE_LITERAL", AUTO, "quote_literal(text)"),
    Mapping("DBMS_ASSERT", "SIMPLE_SQL_NAME", AUTO, "quote_ident(name)", "quotes rather than rejects"),
    Mapping("DBMS_ASSERT", "SQL_OBJECT_NAME", AUTO, "name, after a name::regclass existence check",
            "raises if the object does not exist"),
    Mapping("DBMS_SQL", "*", REDESIGN, "EXECUTE format(...) USING ...",
            "the cursor API (OPEN_CURSOR/PARSE/BIND/EXECUTE) becomes one EXECUTE"),
    # ── XML / raw / encoding / crypto ────────────────────────────────────
    Mapping("DBMS_XMLGEN", "GETXML", AUTO, "query_to_xml(query, true, false, '')::text"),
    Mapping("UTL_RAW", "CAST_TO_RAW", AUTO, "convert_to(text, 'UTF8')"),
    Mapping("UTL_RAW", "CAST_TO_VARCHAR2", AUTO, "convert_from(raw, 'UTF8')"),
    Mapping("UTL_RAW", "LENGTH", AUTO, "length(raw)"),
    Mapping("UTL_ENCODE", "BASE64_ENCODE", AUTO, "convert_to(encode(raw, 'base64'), 'UTF8')"),
    Mapping("UTL_ENCODE", "BASE64_DECODE", AUTO, "decode(convert_from(raw, 'UTF8'), 'base64')"),
    Mapping("DBMS_CRYPTO", "HASH", EXTENSION, "digest(data, 'sha256' | 'sha1' | 'md5')", extension="pgcrypto"),
    Mapping("DBMS_CRYPTO", "RANDOMBYTES", EXTENSION, "gen_random_bytes(n)", extension="pgcrypto"),
    Mapping("DBMS_CRYPTO", "ENCRYPT / DECRYPT", REDESIGN, "pgcrypto encrypt()/pgp_sym_encrypt()",
            "cipher, padding and key handling must be matched explicitly", "pgcrypto"),
    Mapping("UTL_MATCH", "EDIT_DISTANCE", EXTENSION, "levenshtein(a, b)", extension="fuzzystrmatch"),
    # ── messaging / scheduling ───────────────────────────────────────────
    Mapping("DBMS_ALERT", "SIGNAL", AUTO, "PERFORM dbms_alert.signal(name, message); PERFORM pg_notify(name, message)",
            "delivered on COMMIT, as in Oracle; pg_notify tells applications that LISTEN"),
    Mapping("DBMS_ALERT", "REGISTER / WAITONE / WAITANY / REMOVE", AUTO,
            "dbms_alert.* (orafce, or the compatibility pack)", "WAITONE/WAITANY become SELECT ... INTO"),
    Mapping("DBMS_PIPE", "*", AUTO, "dbms_pipe.* (orafce, or the compatibility pack's queue table)",
            "sent and received in their own session, as in Oracle; needs dblink, else delivered on COMMIT"),
    Mapping("DBMS_AQ / DBMS_AQADM", "*", AUTO, "dbms_aq.* / dbms_aqadm.* (compatibility pack queue table)",
            "ENQUEUE/DEQUEUE options, priority, delay, expiration, correlation, browse, multi-consumer; "
            "no exception queues, propagation or LISTEN"),
    Mapping("DBMS_SCHEDULER / DBMS_JOB", "*", EXTENSION, "cron.schedule(...)",
            "jobs are converted to pg_cron DDL by the job converter", "pg_cron"),
    # ── files / network / mail ───────────────────────────────────────────
    Mapping("UTL_FILE", "*", REDESIGN, "COPY / pg_read_file(), or move file I/O to the application",
            "server file access needs superuser or pg_read_server_files"),
    Mapping("UTL_HTTP", "*", EXTENSION, "http_get()/http_post()", "or move the call to the application", "http / pg_net"),
    Mapping("UTL_SMTP / UTL_MAIL", "*", REDESIGN, "send from the application or a notification worker"),
    # ── security / metadata / other ──────────────────────────────────────
    Mapping("DBMS_RLS", "ADD_POLICY", REDESIGN, "ALTER TABLE ... ENABLE ROW LEVEL SECURITY; CREATE POLICY",
            "predicate function becomes the policy USING clause"),
    Mapping("DBMS_REDACT", "*", REDESIGN, "masking views, or the anon extension"),
    Mapping("DBMS_METADATA", "GET_DDL", REDESIGN, "pg_get_functiondef() / pg_get_viewdef() / pg_dump"),
    Mapping("DBMS_FLASHBACK", "*", REDESIGN, "no equivalent — audit/history tables"),
    Mapping("DBMS_ERRLOG", "*", REDESIGN, "exception handler per row, or ON CONFLICT"),
    Mapping("DBMS_REDEFINITION", "*", REDESIGN, "pg_repack, or logical replication to a new table"),
]


def find_mapping(package: str, member: str) -> Optional[Mapping]:
    pkg, mem = package.upper(), member.upper()
    for m in CATALOG:
        pkgs = [p.strip() for p in m.package.split("/")]
        if pkg not in pkgs:
            continue
        members = [x.strip() for x in m.member.split("/")]
        if mem in members:
            return m
    for m in CATALOG:
        if pkg in [p.strip() for p in m.package.split("/")] and m.member == "*":
            return m
    return None


_CALL_RE = re.compile(r"\b((?:DBMS|UTL)_\w+)\s*\.\s*(\w+)", re.IGNORECASE)


def classify_calls(src: str) -> List[Tuple[str, str, Optional[Mapping]]]:
    """Every distinct PACKAGE.MEMBER referenced in ``src`` with its mapping
    (None = not in the catalog)."""
    seen, out = set(), []
    for m in _CALL_RE.finditer(src or ""):
        key = (m.group(1).upper(), m.group(2).upper())
        if key not in seen:
            seen.add(key)
            out.append((key[0], key[1], find_mapping(*key)))
    return out


# ── Conversion ───────────────────────────────────────────────────────────────

def _match_paren(s: str, open_idx: int) -> int:
    depth, i, in_str = 0, open_idx, False
    while i < len(s):
        ch = s[i]
        if in_str:
            if ch == "'":
                if i + 1 < len(s) and s[i + 1] == "'":
                    i += 2
                    continue
                in_str = False
        elif ch == "'":
            in_str = True
        elif ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def _split_args(s: str) -> List[str]:
    out, cur, depth, in_str, i = [], [], 0, False, 0
    while i < len(s):
        ch = s[i]
        if in_str:
            cur.append(ch)
            if ch == "'":
                if i + 1 < len(s) and s[i + 1] == "'":
                    cur.append("'")
                    i += 2
                    continue
                in_str = False
        elif ch == "'":
            in_str = True
            cur.append(ch)
        elif ch == "(":
            depth += 1
            cur.append(ch)
        elif ch == ")":
            depth -= 1
            cur.append(ch)
        elif ch == "," and depth == 0:
            out.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    if "".join(cur).strip():
        out.append("".join(cur).strip())
    return out


def _args(raw: List[str], names: List[str]) -> Dict[str, str]:
    """Positional and named (``x => v``) arguments by parameter name."""
    out: Dict[str, str] = {}
    pos = 0
    for a in raw:
        m = re.match(r"^\s*(\w+)\s*=>\s*(.+)$", a, re.DOTALL)
        if m:
            out[m.group(1).lower()] = m.group(2).strip()
        elif pos < len(names):
            out[names[pos]] = a
            pos += 1
    return out


Builder = Callable[[Dict[str, str]], Optional[str]]

# name → (parameter names, builder). A builder returning None leaves the call
# alone (unsupported argument shape) and the caller warns.
_CALLS: Dict[str, Tuple[List[str], Builder]] = {
    "DBMS_LOCK.SLEEP": (["seconds"], lambda a: f"PERFORM pg_sleep({a['seconds']})"),
    "DBMS_SESSION.SLEEP": (["seconds"], lambda a: f"PERFORM pg_sleep({a['seconds']})"),
    "DBMS_RANDOM.VALUE": (["low", "high"], lambda a: (
        f"(({a['low']}) + random() * (({a['high']}) - ({a['low']})))"
        if "low" in a and "high" in a else ("random()" if not a else None))),
    "DBMS_RANDOM.STRING": (["opt", "len"], lambda a: (
        f"substr(repeat(md5(random()::text), ceil(({a['len']}) / 32.0)::int), 1, {a['len']})"
        if "len" in a else None)),
    "DBMS_LOB.GETLENGTH": (["lob"], lambda a: f"pg_catalog.length({a['lob']})" if "lob" in a else None),
    "DBMS_LOB.SUBSTR": (["lob", "amount", "offset"], lambda a: (
        f"substr({a['lob']}, {a.get('offset', '1')}, {a.get('amount', '32767')})" if "lob" in a else None)),
    "DBMS_LOB.INSTR": (["lob", "pattern", "offset", "nth"], lambda a: (
        f"position({a['pattern']} IN {a['lob']})"
        if "lob" in a and "pattern" in a and a.get("offset", "1") == "1" and a.get("nth", "1") == "1"
        else (f"oracle_instr({a['lob']}, {a['pattern']}, {a.get('offset', '1')}, {a.get('nth', '1')})"
              if "lob" in a and "pattern" in a else None))),
    # READ(lob, amount IN OUT, offset, buffer OUT): amount comes back as what
    # was read; reading past the end raises NO_DATA_FOUND, as in Oracle.
    "DBMS_LOB.READ": (["lob_loc", "amount", "offset", "buffer"], lambda a: (
        # pg_catalog.length: ora_length gives NULL for '', and '' is what
        # substr returns past the end
        f"{a['buffer']} := substr({a['lob_loc']}, ({a['offset']})::int, ({a['amount']})::int); "
        f"IF coalesce(pg_catalog.length({a['buffer']}), 0) = 0 THEN RAISE no_data_found; END IF; "
        f"{a['amount']} := pg_catalog.length({a['buffer']})"
        if {"lob_loc", "amount", "offset", "buffer"} <= a.keys() else None)),
    # CONVERTTOCLOB(dest IN OUT, src_blob, amount, dest_offset IN OUT,
    # src_offset IN OUT, blob_csid, lang_context IN OUT, warning OUT): the
    # bytes decoded and written into dest at dest_offset; both offsets move
    # past what was read and written, as in Oracle.
    "DBMS_LOB.CONVERTTOCLOB": (["dest_lob", "src_blob", "amount", "dest_offset", "src_offset",
                                "blob_csid", "lang_context", "warning"], lambda a: _to_clob(a)),
    # (compatibility pack: SET_CONTEXT records each attribute so that
    # CLEAR_ALL_CONTEXT can find them; custom settings are not in pg_settings)
    "DBMS_SESSION.CLEAR_CONTEXT": (["namespace", "client_identifier", "attribute"], lambda a: (
        f"PERFORM ora_clear_context({a['namespace']}, NULL, {a['attribute']})"
        if "attribute" in a and "namespace" in a else (
            f"PERFORM ora_clear_all_context({a['namespace']})" if "namespace" in a else None))),
    "DBMS_SESSION.CLEAR_ALL_CONTEXT": (["namespace"], lambda a: (
        f"PERFORM ora_clear_all_context({a['namespace']})" if "namespace" in a else None)),
    # UTL_CALL_STACK.CONCATENATE_SUBPROGRAM(UTL_CALL_STACK.SUBPROGRAM(n)): the
    # name of the n-th routine on the stack, "PROC" or "PKG.PROC".
    "UTL_CALL_STACK.CONCATENATE_SUBPROGRAM": (["qualified_name"], lambda a: (
        lambda m: f"ora_call_stack_subprogram({m.group(1)})" if m else None)(
            re.fullmatch(r"(?is)\s*UTL_CALL_STACK\s*\.\s*SUBPROGRAM\s*\((.+)\)\s*", a.get("qualified_name", "")))),
    "UTL_CALL_STACK.DYNAMIC_DEPTH": ([], lambda a: "ora_call_stack_depth()"),
    # 0 when equal, -1 / 1 by order, as Oracle; with an amount and offsets
    # only those ranges are compared (they were silently ignored before)
    "DBMS_LOB.COMPARE": (["lob_1", "lob_2", "amount", "offset_1", "offset_2"], lambda a: (
        (lambda x, y: f"(CASE WHEN {x} = {y} THEN 0 WHEN {x} < {y} THEN -1 ELSE 1 END)")(
            *((a["lob_1"], a["lob_2"]) if "amount" not in a else
              (f"substr({a['lob_1']}, ({a.get('offset_1', '1')})::int, ({a['amount']})::int)",
               f"substr({a['lob_2']}, ({a.get('offset_2', '1')})::int, ({a['amount']})::int)")))
        if "lob_1" in a and "lob_2" in a else None)),
    "DBMS_LOB.APPEND": (["dest_lob", "src_lob"], lambda a: (
        f"{a['dest_lob']} := {a['dest_lob']} || {a['src_lob']}" if len(a) == 2 else None)),
    "DBMS_LOB.WRITEAPPEND": (["lob_loc", "amount", "buffer"], lambda a: (
        f"{a['lob_loc']} := {a['lob_loc']} || {a['buffer']}" if "buffer" in a else None)),
    "DBMS_LOB.CREATETEMPORARY": (["lob_loc", "cache", "dur"],
                                 lambda a: "NULL /* temporary LOB not needed in PostgreSQL */"),
    "DBMS_LOB.FREETEMPORARY": (["lob_loc"], lambda a: "NULL /* temporary LOB not needed in PostgreSQL */"),
    "DBMS_UTILITY.GET_TIME": ([], lambda a: "(extract(epoch FROM clock_timestamp()) * 100)::bigint"),
    "DBMS_APPLICATION_INFO.SET_MODULE": (["module_name", "action_name"], lambda a: (
        f"PERFORM set_config('application_name', {a['module_name']}, false)" if "module_name" in a else None)),
    "DBMS_APPLICATION_INFO.SET_ACTION": (["action_name"], lambda a: (
        f"PERFORM set_config('dbmigrate.action', {a['action_name']}, false)" if "action_name" in a else None)),
    "DBMS_APPLICATION_INFO.SET_CLIENT_INFO": (["client_info"], lambda a: (
        f"PERFORM set_config('dbmigrate.client_info', {a['client_info']}, false)" if "client_info" in a else None)),
    "DBMS_SESSION.SET_IDENTIFIER": (["client_id"], lambda a: (
        f"PERFORM set_config('dbmigrate.client_identifier', {a['client_id']}, false)" if "client_id" in a else None)),
    "DBMS_SESSION.SET_CONTEXT": (["namespace", "attribute", "value"], lambda a: (
        f"PERFORM ora_set_context({a['namespace']}, {a['attribute']}, {a['value']})"
        if {"namespace", "attribute", "value"} <= a.keys() else None)),
    "DBMS_STATS.GATHER_TABLE_STATS": (["ownname", "tabname"], lambda a: (
        f"EXECUTE format('ANALYZE %I.%I', lower({a['ownname']}), lower({a['tabname']}))"
        if "ownname" in a and "tabname" in a else None)),
    "DBMS_STATS.GATHER_SCHEMA_STATS": (["ownname"], lambda a: "ANALYZE"),
    "DBMS_ASSERT.ENQUOTE_NAME": (["str", "capitalize"], lambda a: f"quote_ident({a['str']})" if "str" in a else None),
    "DBMS_ASSERT.ENQUOTE_LITERAL": (["str"], lambda a: f"quote_literal({a['str']})" if "str" in a else None),
    "DBMS_ASSERT.SIMPLE_SQL_NAME": (["str"], lambda a: f"quote_ident({a['str']})" if "str" in a else None),
    # Oracle returns the name unchanged once it is known to exist; ::regclass
    # raises if it does not (as SQL_OBJECT_NAME does) and the CASE keeps the
    # original text (regclass::text drops a schema already on search_path).
    "DBMS_ASSERT.SQL_OBJECT_NAME": (["str"], lambda a: (
        f"(CASE WHEN ({a['str']})::regclass IS NOT NULL THEN {a['str']} END)" if "str" in a else None)),
    "DBMS_XMLGEN.GETXML": (["sqlquery"], lambda a: (
        f"query_to_xml({a['sqlquery']}, true, false, '')::text" if len(a) == 1 else None)),
    "UTL_RAW.CAST_TO_RAW": (["c"], lambda a: f"convert_to({a['c']}, 'UTF8')" if "c" in a else None),
    "UTL_RAW.CAST_TO_VARCHAR2": (["r"], lambda a: f"convert_from({a['r']}, 'UTF8')" if "r" in a else None),
    "UTL_RAW.LENGTH": (["r"], lambda a: f"length({a['r']})" if "r" in a else None),
    "UTL_ENCODE.BASE64_ENCODE": (["r"], lambda a: f"convert_to(encode({a['r']}, 'base64'), 'UTF8')" if "r" in a else None),
    "UTL_ENCODE.BASE64_DECODE": (["r"], lambda a: f"decode(convert_from({a['r']}, 'UTF8'), 'base64')" if "r" in a else None),
    "DBMS_CRYPTO.RANDOMBYTES": (["number_bytes"], lambda a: (
        f"gen_random_bytes({a['number_bytes']})" if "number_bytes" in a else None)),
    "DBMS_CRYPTO.HASH": (["src", "typ"], lambda a: _crypto_hash(a)),
    "DBMS_CRYPTO.ENCRYPT": (["src", "typ", "key", "iv"], lambda a: _crypto_cipher(a, "encrypt")),
    "DBMS_CRYPTO.DECRYPT": (["src", "typ", "key", "iv"], lambda a: _crypto_cipher(a, "decrypt")),
    "UTL_I18N.STRING_TO_RAW": (["data", "dst_charset"], lambda a: (
        f"convert_to({a['data']}, {_pg_charset(a.get('dst_charset'))})" if "data" in a else None)),
    "UTL_I18N.RAW_TO_CHAR": (["data", "src_charset"], lambda a: (
        f"convert_from({a['data']}, {_pg_charset(a.get('src_charset'))})" if "data" in a else None)),
    # Oracle's UTL_MATCH works on the bytes of the strings (measured on 19c:
    # 'Ünïcödé' / 'Unicode' is edit distance 8) and gives -1 / 0 for an
    # empty or NULL argument: compatibility pack functions, not levenshtein().
    "UTL_MATCH.EDIT_DISTANCE": (["s1", "s2"], lambda a: (
        f"utl_match_edit_distance({a['s1']}, {a['s2']})" if len(a) == 2 else None)),
    "UTL_MATCH.EDIT_DISTANCE_SIMILARITY": (["s1", "s2"], lambda a: (
        f"utl_match_edit_distance_similarity({a['s1']}, {a['s2']})" if len(a) == 2 else None)),
    "UTL_MATCH.JARO_WINKLER": (["s1", "s2"], lambda a: (
        f"utl_match_jaro_winkler({a['s1']}, {a['s2']})" if len(a) == 2 else None)),
    "UTL_MATCH.JARO_WINKLER_SIMILARITY": (["s1", "s2"], lambda a: (
        f"utl_match_jaro_winkler_similarity({a['s1']}, {a['s2']})" if len(a) == 2 else None)),
    "DBMS_ALERT.SIGNAL": (["name", "message"], lambda a: (
        f"PERFORM dbms_alert.signal({a['name']}, {a['message']}); "
        f"PERFORM pg_notify({a['name']}, {a['message']})" if len(a) == 2 else None)),
    "DBMS_OUTPUT.ENABLE": (["buffer_size"], lambda a: "NULL /* output buffer not needed in PostgreSQL */"),
    "DBMS_OUTPUT.DISABLE": ([], lambda a: "NULL /* output buffer not needed in PostgreSQL */"),
    "DBMS_OUTPUT.NEW_LINE": ([], lambda a: "RAISE NOTICE ''"),
}

_HASH_ALGO = {"HASH_MD5": "md5", "HASH_SH1": "sha1", "HASH_SH256": "sha256",
              "HASH_SH384": "sha384", "HASH_SH512": "sha512", "1": "md4", "2": "md5",
              "3": "sha1", "4": "sha256", "5": "sha384", "6": "sha512"}


def _pg_charset(cs: Optional[str]) -> str:
    """Oracle character set name → PostgreSQL encoding name (a literal)."""
    if not cs:
        return "'UTF8'"
    name = cs.strip().strip("'").upper()
    return "'" + {"AL32UTF8": "UTF8", "UTF8": "UTF8", "WE8ISO8859P1": "LATIN1", "WE8MSWIN1252": "WIN1252",
                  "US7ASCII": "SQL_ASCII", "AL16UTF16": "UTF8"}.get(name, name) + "'"


#: DBMS_CRYPTO cipher constants → pgcrypto's type string parts.
_CIPHER = {"ENCRYPT_AES128": "aes", "ENCRYPT_AES192": "aes", "ENCRYPT_AES256": "aes",
           "ENCRYPT_DES": "des", "ENCRYPT_3DES": "3des", "ENCRYPT_3DES_2KEY": "3des", "ENCRYPT_BLOWFISH": "bf",
           "DES_CBC_PKCS5": "des-cbc/pad:pkcs", "DES3_CBC_PKCS5": "3des-cbc/pad:pkcs",
           "AES_CBC_PKCS5": "aes-cbc/pad:pkcs"}
_CHAIN = {"CHAIN_CBC": "cbc", "CHAIN_ECB": "ecb"}
_PAD = {"PAD_PKCS5": "pkcs", "PAD_NONE": "none", "PAD_ZERO": None}


def _crypto_cipher(a: Dict[str, str], op: str) -> Optional[str]:
    """DBMS_CRYPTO.ENCRYPT/DECRYPT(src, typ, key[, iv]) → pgcrypto
    encrypt[_iv]/decrypt[_iv](src, key, 'algo-mode/pad:p'). ``typ`` is the
    sum of a cipher, a chaining and a padding constant; Oracle's default IV
    is all zeros, as is pgcrypto's without one. Key length picks AES-128/
    192/256 in both."""
    if not {"src", "typ", "key"} <= a.keys():
        return None
    parts = [p.split(".")[-1].strip().upper() for p in re.split(r"\s*\+\s*", a["typ"])]
    algo = next((_CIPHER[p] for p in parts if p in _CIPHER), None)
    if algo is None:
        return None
    if "/" not in algo:
        chain = next((_CHAIN[p] for p in parts if p in _CHAIN), "cbc")
        pad = next((_PAD[p] for p in parts if p in _PAD), "pkcs")
        if pad is None:                       # PAD_ZERO: no pgcrypto equivalent
            return None
        algo = f"{algo}-{chain}/pad:{pad}"
    fn = op + ("_iv" if "iv" in a else "")
    iv = f", {a['iv']}" if "iv" in a else ""
    return f"{fn}({a['src']}, {a['key']}{iv}, '{algo}')"


#: Oracle character set ids (DBMS_LOB csid arguments) -> PostgreSQL encodings
_CSID = {"873": "UTF8", "871": "UTF8", "178": "WIN1252", "31": "LATIN1", "1": "SQL_ASCII"}


def _to_clob(a: Dict[str, str]) -> Optional[str]:
    need = ("dest_lob", "src_blob", "amount", "dest_offset", "src_offset")
    if not all(k in a for k in need):
        return None
    d, s, amt, do, so = (a[k] for k in need)
    csid = (a.get("blob_csid") or "0").strip()
    # DEFAULT_CSID (0): the database character set, which the target's is
    enc = f"'{_CSID[csid]}'" if csid in _CSID else "current_setting('server_encoding')"
    # pg_catalog.length / ''::text: written as PostgreSQL means them (the
    # converter's Oracle rules would make length('') NULL and '' NULL)
    n = f"least(({amt})::numeric, pg_catalog.length({s}) - ({so}) + 1)::int"
    piece = f"convert_from(substring({s} FROM ({so})::int FOR {n}), {enc})"
    out = (f"{d} := overlay(coalesce({d}, ''::text) PLACING {piece} FROM ({do})::int); "
           f"{do} := ({do}) + pg_catalog.length({piece}); {so} := ({so}) + {n}")
    if "warning" in a:
        out += f"; {a['warning']} := 0"
    return out


def _crypto_hash(a: Dict[str, str]) -> Optional[str]:
    if "src" not in a or "typ" not in a:
        return None
    typ = a["typ"].split(".")[-1].strip().upper()
    algo = _HASH_ALGO.get(typ)
    return f"digest({a['src']}, '{algo}')" if algo else None

# Members used without parentheses (functions with no arguments).
_NO_PAREN = {
    # DBMS_LOB constants (Oracle's values)
    "DBMS_LOB.LOBMAXSIZE": "18446744073709551615",
    "DBMS_LOB.DEFAULT_CSID": "0",
    "DBMS_LOB.DEFAULT_LANG_CTX": "0",
    "DBMS_LOB.NO_WARNING": "0",
    "DBMS_LOB.WARN_INCONVERTIBLE_CHAR": "1",
    "UTL_CALL_STACK.DYNAMIC_DEPTH": "ora_call_stack_depth()",
    # DBMS_PARALLEL_EXECUTE task / chunk states (Oracle's values)
    "DBMS_PARALLEL_EXECUTE.CREATED": "1", "DBMS_PARALLEL_EXECUTE.CHUNKING": "2",
    "DBMS_PARALLEL_EXECUTE.CHUNKING_FAILED": "3", "DBMS_PARALLEL_EXECUTE.NO_CHUNKS": "4",
    "DBMS_PARALLEL_EXECUTE.CHUNKED": "5", "DBMS_PARALLEL_EXECUTE.PROCESSING": "6",
    "DBMS_PARALLEL_EXECUTE.FINISHED": "7", "DBMS_PARALLEL_EXECUTE.FINISHED_WITH_ERROR": "8",
    "DBMS_PARALLEL_EXECUTE.CRASHED": "9", "DBMS_PARALLEL_EXECUTE.UNASSIGNED": "0",
    "DBMS_PARALLEL_EXECUTE.ASSIGNED": "1", "DBMS_PARALLEL_EXECUTE.PROCESSED": "2",
    "DBMS_PARALLEL_EXECUTE.PROCESSED_WITH_ERROR": "3",
    "DBMS_SQL.NATIVE": "1", "DBMS_SQL.V6": "0", "DBMS_SQL.V7": "2",
    "DBMS_RANDOM.VALUE": "random()",
    "DBMS_RANDOM.NORMAL": "(sqrt(-2 * ln(random())) * cos(2 * pi() * random()))",
    "DBMS_UTILITY.FORMAT_ERROR_STACK": "SQLERRM",
    "DBMS_UTILITY.FORMAT_ERROR_BACKTRACE": "SQLERRM",
    "DBMS_UTILITY.GET_TIME": "(extract(epoch FROM clock_timestamp()) * 100)::bigint",
    "DBMS_OUTPUT.NEW_LINE": "RAISE NOTICE ''",
    "DBMS_OUTPUT.DISABLE": "NULL /* output buffer not needed in PostgreSQL */",
    "DBMS_OUTPUT.ENABLE": "NULL /* output buffer not needed in PostgreSQL */",
}


def convert_dbms_calls(src: str, warnings: List[str]) -> Tuple[str, List[str]]:
    """Rewrite catalogued DBMS_/UTL_ calls in a PL/SQL body. Returns (src,
    extensions needed). Unconvertible calls are left as written and warned
    about with the catalog's recommended approach."""
    extensions: set = set()
    for name, (params, build) in _CALLS.items():
        pkg, mem = name.split(".")
        pattern = re.compile(rf"\b{pkg}\s*\.\s*{mem}\s*\(", re.IGNORECASE)
        for m in reversed(list(pattern.finditer(src))):
            open_idx = m.end() - 1
            close = _match_paren(src, open_idx)
            if close == -1:
                continue
            args = _args(_split_args(src[open_idx + 1:close]), params)
            out = build(args)
            if out is None:
                warnings.append(f"{name}: argument form not converted automatically — "
                                f"{_advice(pkg, mem)}")
                continue
            src = src[:m.start()] + out + src[close + 1:]
            mp = find_mapping(pkg, mem)
            if mp and mp.extension:
                extensions.add(mp.extension)
    for name, out in _NO_PAREN.items():
        pkg, mem = name.split(".")
        src, n = re.subn(rf"\b{pkg}\s*\.\s*{mem}\b(?!\s*\()", out, src, flags=re.IGNORECASE)
        if n and mem == "FORMAT_ERROR_BACKTRACE":
            warnings.append("DBMS_UTILITY.FORMAT_ERROR_BACKTRACE → SQLERRM (message only); for line "
                            "numbers use GET STACKED DIAGNOSTICS v := PG_EXCEPTION_CONTEXT")
    # Whatever is left: catalogued REDESIGN or unknown — say what to do.
    for pkg, mem, mp in classify_calls(src):
        if pkg == "DBMS_OUTPUT" and mem in ("PUT_LINE", "PUT"):
            continue                          # handled by the transpiler
        if pkg in ("DBMS_PIPE", "DBMS_AQ", "DBMS_AQADM", "DBMS_ALERT"):
            continue                          # transpiler.convert_dbms_pipe / _aq_alert + compat pack
        if pkg in ("DBMS_SQL", "DBMS_XMLGEN", "UTL_FILE", "UTL_SMTP", "UTL_HTTP", "UTL_TCP",
                   "DBMS_PARALLEL_EXECUTE"):
            continue                          # emulated at run time (schema/compat_packages.py)
        warnings.append(f"{pkg}.{mem}: {_advice(pkg, mem)}")
        if mp and mp.extension:
            extensions.add(mp.extension)
    for ext in sorted(extensions):
        warnings.append(f"requires the {ext} extension: CREATE EXTENSION IF NOT EXISTS {ext};")
    return src, sorted(extensions)


def _advice(pkg: str, mem: str) -> str:
    mp = find_mapping(pkg, mem)
    if mp is None:
        return "no PostgreSQL mapping known — review manually"
    txt = f"use {mp.postgres}"
    if mp.note:
        txt += f" ({mp.note})"
    if mp.extension:
        txt += f" [extension: {mp.extension}]"
    return txt
