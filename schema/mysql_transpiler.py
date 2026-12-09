"""
MySQL Stored Procedure / Function Transpiler → PostgreSQL PL/pgSQL.

Converts MySQL routines to PostgreSQL-compatible CREATE FUNCTION statements.
Handles common MySQL-specific syntax, built-in functions, and control flow.
"""
import re
from dataclasses import dataclass, field


@dataclass
class MySQLTranspileResult:
    original: str
    converted: str
    warnings: list[str] = field(default_factory=list)
    object_type: str = ""    # "procedure" / "function" / "trigger"
    object_name: str = ""

    @property
    def success(self) -> bool:
        return bool(self.converted.strip())


class MySQLTranspiler:
    """
    Converts MySQL stored procedures, functions, and triggers to PL/pgSQL.
    """

    def transpile(self, source: str) -> MySQLTranspileResult:
        """Transpile a single MySQL routine to PL/pgSQL."""
        warnings: list[str] = []
        obj_type, obj_name = self._detect_type(source)
        converted = source

        # Strip DELIMITER statements
        converted = re.sub(r'DELIMITER\s+\S+', '', converted, flags=re.IGNORECASE)
        converted = converted.replace('$$', '')

        if obj_type == "procedure":
            converted = self._convert_procedure(converted, obj_name, warnings)
        elif obj_type == "function":
            converted = self._convert_function(converted, obj_name, warnings)
        elif obj_type == "trigger":
            converted = self._convert_trigger(converted, obj_name, warnings)
        else:
            # Try generic conversion
            converted = self._convert_body(converted, warnings)

        return MySQLTranspileResult(
            original=source,
            converted=converted.strip(),
            warnings=warnings,
            object_type=obj_type,
            object_name=obj_name,
        )

    def _detect_type(self, source: str) -> tuple[str, str]:
        s = source.strip()
        m = re.search(r'CREATE\s+(?:DEFINER\s*=\s*\S+\s+)?PROCEDURE\s+`?(\w+)`?',
                       s, re.IGNORECASE)
        if m:
            return "procedure", m.group(1)
        m = re.search(r'CREATE\s+(?:DEFINER\s*=\s*\S+\s+)?FUNCTION\s+`?(\w+)`?',
                       s, re.IGNORECASE)
        if m:
            return "function", m.group(1)
        m = re.search(r'CREATE\s+(?:DEFINER\s*=\s*\S+\s+)?TRIGGER\s+`?(\w+)`?',
                       s, re.IGNORECASE)
        if m:
            return "trigger", m.group(1)
        return "unknown", "anonymous"

    def _convert_procedure(self, src: str, name: str, warnings: list) -> str:
        """Convert CREATE PROCEDURE to CREATE FUNCTION ... RETURNS void."""
        # Extract parameters
        params = self._extract_params(src)
        pg_params = self._convert_params(params)

        # Extract body
        body = self._extract_body(src)
        body = self._convert_body(body, warnings)

        return (
            f'CREATE OR REPLACE FUNCTION "{name}"({pg_params})\n'
            f'RETURNS void\n'
            f'LANGUAGE plpgsql\n'
            f'AS $body$\n'
            f'{body}\n'
            f'$body$;'
        )

    def _convert_function(self, src: str, name: str, warnings: list) -> str:
        """Convert CREATE FUNCTION to PL/pgSQL function."""
        params = self._extract_params(src)
        pg_params = self._convert_params(params)

        # Extract return type
        ret_match = re.search(r'RETURNS\s+(\w[\w(),.]+)', src, re.IGNORECASE)
        ret_type = self._map_type(ret_match.group(1)) if ret_match else "TEXT"

        body = self._extract_body(src)
        body = self._convert_body(body, warnings)

        # Ensure RETURN exists
        if "RETURN" not in body.upper():
            body = body.rstrip().rstrip(";")
            body += "\n  RETURN NULL;"
            warnings.append("Added RETURN NULL — review return value")

        return (
            f'CREATE OR REPLACE FUNCTION "{name}"({pg_params})\n'
            f'RETURNS {ret_type}\n'
            f'LANGUAGE plpgsql\n'
            f'AS $body$\n'
            f'{body}\n'
            f'$body$;'
        )

    def _convert_trigger(self, src: str, name: str, warnings: list) -> str:
        """Convert MySQL trigger to PG trigger + function."""
        # Extract timing and event
        tm = re.search(r'(BEFORE|AFTER)\s+(INSERT|UPDATE|DELETE)', src, re.IGNORECASE)
        timing = tm.group(1).upper() if tm else "AFTER"
        event = tm.group(2).upper() if tm else "INSERT"

        # Extract table
        tbl_m = re.search(r'ON\s+`?(\w+)`?', src, re.IGNORECASE)
        table = tbl_m.group(1) if tbl_m else "unknown_table"

        body = self._extract_body(src)
        body = self._convert_body(body, warnings)

        # Replace NEW./OLD.
        body = re.sub(r'\bNEW\.`?(\w+)`?', r'NEW.\1', body, flags=re.IGNORECASE)
        body = re.sub(r'\bOLD\.`?(\w+)`?', r'OLD.\1', body, flags=re.IGNORECASE)

        if not body.strip().upper().startswith("BEGIN"):
            body = f"BEGIN\n  {body}\n  RETURN NEW;\nEND;"
        elif "RETURN NEW" not in body.upper() and "RETURN OLD" not in body.upper():
            body = body.rstrip().rstrip(";")
            body = body + "\n  RETURN NEW;\nEND;"

        fn_name = f"trg_fn_{name}"
        return (
            f'CREATE OR REPLACE FUNCTION "{fn_name}"()\n'
            f'RETURNS TRIGGER\n'
            f'LANGUAGE plpgsql\n'
            f'AS $body$\n'
            f'{body}\n'
            f'$body$;\n\n'
            f'CREATE OR REPLACE TRIGGER "{name}"\n'
            f'{timing} {event} ON "{table}"\n'
            f'FOR EACH ROW\n'
            f'EXECUTE FUNCTION "{fn_name}"();'
        )

    def _extract_params(self, src: str) -> str:
        """Extract parameter list from CREATE PROCEDURE/FUNCTION."""
        m = re.search(r'\(([^)]*)\)', src)
        return m.group(1).strip() if m else ""

    def _convert_params(self, params_str: str) -> str:
        """Convert MySQL params to PG params."""
        if not params_str.strip():
            return ""
        parts = []
        for param in params_str.split(","):
            param = param.strip()
            if not param:
                continue
            # Strip IN/OUT/INOUT prefix
            param = re.sub(r'^\s*(IN|OUT|INOUT)\s+', '', param, flags=re.IGNORECASE)
            # Split name and type
            tokens = param.split()
            if len(tokens) >= 2:
                name = tokens[0].strip('`')
                mysql_type = " ".join(tokens[1:])
                pg_type = self._map_type(mysql_type)
                parts.append(f'"{name}" {pg_type}')
            else:
                parts.append(param)
        return ", ".join(parts)

    def _extract_body(self, src: str) -> str:
        """Extract the body (BEGIN...END block) from a routine."""
        m = re.search(r'\bBEGIN\b(.+?)(?:\bEND\b)', src, re.IGNORECASE | re.DOTALL)
        if m:
            return f"BEGIN\n{m.group(1).strip()}\nEND;"
        # Fallback: everything after AS/IS or first BEGIN
        m2 = re.search(r'(?:AS|IS)\s+(.+)', src, re.IGNORECASE | re.DOTALL)
        if m2:
            return m2.group(1).strip()
        return src

    def _convert_body(self, body: str, warnings: list) -> str:
        """Apply MySQL → PG syntax transformations to the routine body."""
        b = body

        # ── Built-in function replacements ────────────────────────
        b = re.sub(r'\bIFNULL\s*\(', 'COALESCE(', b, flags=re.IGNORECASE)
        b = re.sub(r'\bLAST_INSERT_ID\s*\(\)', 'lastval()', b, flags=re.IGNORECASE)
        b = re.sub(r'\bUNIX_TIMESTAMP\s*\(\)', "EXTRACT(EPOCH FROM NOW())::BIGINT", b, flags=re.IGNORECASE)
        b = re.sub(r'\bFROM_UNIXTIME\s*\(', "TO_TIMESTAMP(", b, flags=re.IGNORECASE)
        b = re.sub(r'\bDATE_FORMAT\s*\(([^,]+),\s*([^)]+)\)',
                   r'TO_CHAR(\1, \2)', b, flags=re.IGNORECASE)
        b = re.sub(r'\bSTR_TO_DATE\s*\(([^,]+),\s*([^)]+)\)',
                   r'TO_DATE(\1, \2)', b, flags=re.IGNORECASE)
        b = re.sub(r'\bGROUP_CONCAT\s*\(', 'STRING_AGG(', b, flags=re.IGNORECASE)
        b = re.sub(r'\bLIMIT\s+(\d+)\s*,\s*(\d+)', r'LIMIT \2 OFFSET \1', b, flags=re.IGNORECASE)

        # ── Control flow ──────────────────────────────────────────
        # WHILE...DO...END WHILE → WHILE...LOOP...END LOOP
        b = re.sub(r'\bWHILE\b(.+?)\bDO\b', r'WHILE\1 LOOP', b, flags=re.IGNORECASE | re.DOTALL)
        b = re.sub(r'\bEND\s+WHILE\b', 'END LOOP', b, flags=re.IGNORECASE)

        # REPEAT...UNTIL → LOOP + EXIT WHEN
        repeat_m = re.search(r'\bREPEAT\b(.+?)\bUNTIL\b(.+?)\bEND\s+REPEAT\b', b, re.IGNORECASE | re.DOTALL)
        if repeat_m:
            b = b[:repeat_m.start()] + f"LOOP\n{repeat_m.group(1)}\n  EXIT WHEN {repeat_m.group(2).strip()};\nEND LOOP" + b[repeat_m.end():]
            warnings.append("REPEAT...UNTIL converted to LOOP...EXIT WHEN")

        # LEAVE label → EXIT
        b = re.sub(r'\bLEAVE\s+\w+', 'EXIT', b, flags=re.IGNORECASE)
        # ITERATE label → CONTINUE
        b = re.sub(r'\bITERATE\s+\w+', 'CONTINUE', b, flags=re.IGNORECASE)

        # ── SIGNAL SQLSTATE → RAISE EXCEPTION ────────────────────
        b = re.sub(r"SIGNAL\s+SQLSTATE\s+'(\w+)'\s+SET\s+MESSAGE_TEXT\s*=\s*'([^']*)'",
                   r"RAISE EXCEPTION '\2'", b, flags=re.IGNORECASE)
        b = re.sub(r"SIGNAL\s+SQLSTATE\s+'(\w+)'",
                   r"RAISE EXCEPTION 'SQLSTATE \1'", b, flags=re.IGNORECASE)

        # ── Type references ───────────────────────────────────────
        b = re.sub(r'\bINT\b(?!\s*\()', 'INTEGER', b, flags=re.IGNORECASE)
        b = re.sub(r'\bDATETIME\b', 'TIMESTAMP', b, flags=re.IGNORECASE)
        b = re.sub(r'\bTINYINT\s*\(\s*1\s*\)', 'BOOLEAN', b, flags=re.IGNORECASE)

        # ── Strip backtick quoting ────────────────────────────────
        b = b.replace('`', '"')

        # ── DECLARE HANDLER → BEGIN...EXCEPTION ───────────────────
        handler_m = re.search(r'DECLARE\s+(CONTINUE|EXIT)\s+HANDLER\s+FOR\s+(.+?)\s+(.+?);',
                              b, re.IGNORECASE)
        if handler_m:
            warnings.append(f"DECLARE HANDLER converted — review EXCEPTION block")
            handler_body = handler_m.group(3)
            b = b[:handler_m.start()] + f"-- Handler: {handler_m.group(0)}" + b[handler_m.end():]

        return b

    def _map_type(self, mysql_type: str) -> str:
        """Map a MySQL type to PG type."""
        t = mysql_type.upper().strip().strip('`')
        _map = {
            "TINYINT": "SMALLINT", "SMALLINT": "SMALLINT",
            "MEDIUMINT": "INTEGER", "INT": "INTEGER", "INTEGER": "INTEGER",
            "BIGINT": "BIGINT", "DECIMAL": "NUMERIC", "FLOAT": "REAL",
            "DOUBLE": "DOUBLE PRECISION", "VARCHAR": "VARCHAR",
            "CHAR": "CHAR", "TEXT": "TEXT", "TINYTEXT": "TEXT",
            "MEDIUMTEXT": "TEXT", "LONGTEXT": "TEXT",
            "BLOB": "BYTEA", "DATE": "DATE", "DATETIME": "TIMESTAMP",
            "TIMESTAMP": "TIMESTAMPTZ", "TIME": "TIME",
            "YEAR": "SMALLINT", "ENUM": "TEXT", "SET": "TEXT[]",
            "JSON": "JSONB", "BIT": "BIT", "BOOLEAN": "BOOLEAN",
            "TINYINT(1)": "BOOLEAN",
        }
        # Check exact match first
        if t in _map:
            return _map[t]
        # Strip precision and check base type
        base = re.sub(r'\(.*\)', '', t).strip()
        if base in _map:
            return _map[base]
        return mysql_type  # pass through unknown types
