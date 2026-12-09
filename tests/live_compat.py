"""Live tests run converted code the way a migration does: with the Oracle
compatibility pack installed (committed, so a dblink session sees it too) and
on the search path. Converted || chains call its ora_str()."""

from schema.compat_pack import COMPAT_SCHEMA, install


def install_compat(conn) -> str:
    """Install the pack through ``conn`` (psycopg or psycopg2) and commit;
    returns the schema name to put on the search path."""
    was = conn.autocommit
    conn.autocommit = False
    try:
        failed = install(conn.cursor())
        conn.commit()
    finally:
        conn.autocommit = was
    assert not [f for f in failed if "ora_str" in f or "ora_num_text" in f], failed
    return COMPAT_SCHEMA
