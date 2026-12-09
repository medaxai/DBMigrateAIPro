"""Text sort order: Oracle vs the target PostgreSQL database.

Oracle's default NLS_SORT is BINARY: text compares byte by byte, so
'B' < '_' < 'a' and upper case sorts before lower case. A PostgreSQL database
created with a language locale (en_US.UTF-8, English_United States.1252, an
ICU locale) compares linguistically instead, and every ORDER BY, <, >,
BETWEEN, MIN/MAX and range scan on text can return a different answer from
the same data, without an error. Nothing in the converted code shows it.

The check runs before a migration and says so plainly, with the fix. It does
not change any collation itself: that is a decision for the team (C order is
Oracle's and is faster; a linguistic order may be what users now expect).
"""

from __future__ import annotations

from typing import Optional

# Collations that order like Oracle's BINARY sort. C.UTF-8 orders by code
# point, which for UTF-8 is byte order.
_BINARY = {"c", "posix", "c.utf8", "c.utf-8", "ucs_basic"}


def oracle_sort(conn) -> str:
    """NLS_SORT the source database uses by default (session value first,
    which is what the application sees, then the database default)."""
    for view in ("nls_session_parameters", "nls_database_parameters"):
        try:
            rows = conn.fetchall(f"SELECT value FROM {view} WHERE parameter = 'NLS_SORT'")
            if rows and rows[0][0]:
                return str(rows[0][0]).upper()
        except Exception:
            continue
    return "BINARY"


def postgres_collation(conn) -> str:
    """The target database's default collation, ICU locale included."""
    try:
        rows = conn.fetchall(
            "SELECT datcollate, "
            "       CASE WHEN datlocprovider = 'i' THEN coalesce(datlocale, '') ELSE '' END "
            "FROM pg_database WHERE datname = current_database()")
    except Exception:
        # PostgreSQL < 17 has daticulocale instead of datlocale; < 15 neither
        rows = conn.fetchall("SELECT datcollate, '' FROM pg_database WHERE datname = current_database()")
    collate, icu = rows[0]
    return f"ICU {icu}" if icu else str(collate)


def collation_warning(oracle_nls_sort: str, pg_collation: str) -> Optional[str]:
    """A warning when the two orders differ, else None."""
    if oracle_nls_sort.upper() != "BINARY":
        if pg_collation.lower() in _BINARY:
            return (f"Oracle sorts text linguistically (NLS_SORT={oracle_nls_sort}); the target "
                    f"database sorts in byte order ({pg_collation}). ORDER BY and comparisons on "
                    f"text may return a different order. Choose a matching collation "
                    f"(CREATE COLLATION ... (provider = icu, ...)) for the affected columns.")
        return None                     # both linguistic: close, not identical; not flagged
    if pg_collation.lower() in _BINARY:
        return None
    return (f"Oracle sorts text in byte order (NLS_SORT=BINARY) but the target database collates as "
            f"'{pg_collation}'. ORDER BY, <, >, BETWEEN and MIN/MAX on text will order differently "
            f"from Oracle without any error (Oracle: 'B' < '_' < 'a'; a language locale: '_' < 'a' < 'B'). "
            f"To keep Oracle's order, create the target database with LOCALE 'C' "
            f"(CREATE DATABASE ... TEMPLATE template0 LOCALE 'C') or add COLLATE \"C\" to the text "
            f"columns; byte order is also faster to sort and lets LIKE 'abc%' use a plain index.")


def check(src_conn, tgt_conn) -> Optional[str]:
    """Both sides' sort order compared; None when they agree or cannot be read."""
    try:
        return collation_warning(oracle_sort(src_conn), postgres_collation(tgt_conn))
    except Exception:
        return None
