"""Shared pytest fixtures / environment normalization.

mongomock reads its emulated server version from ``SERVER_VERSION =
os.getenv('MONGODB', '5.0.5')``. On Windows, environment-variable names are
case-insensitive, so a machine with MongoDB installed (which exports a
``mongodb`` PATH-helper variable) satisfies mongomock's ``MONGODB`` lookup and
poisons ``SERVER_VERSION`` with a filesystem path. mongomock then crashes the
moment any test hits a version-gated code path (e.g. ``update_many``) while
parsing that "version".

Normalize it once, for the whole suite, if it isn't a valid dotted version.
"""
import mongomock


def _looks_like_version(v: str) -> bool:
    parts = str(v).split(".")
    return len(parts) >= 2 and all(p.isdigit() for p in parts)


if not _looks_like_version(getattr(mongomock, "SERVER_VERSION", "")):
    mongomock.SERVER_VERSION = "5.0.5"


# The knowledge base picks MiniLM automatically when the model is cached on
# the machine. Tests assert rankings produced by the deterministic hashing
# embedder, so pin it for the suite; tests of the semantic path opt back in.
import os as _os

_os.environ.setdefault("DBMIGRATE_KB_EMBEDDER", "hashing")

# Tests that run main.py's CLI add the tool's file log sink. Point it at a
# throwaway folder: the suite was writing its deliberate failures into the
# user's real ~/.dbmigratepro/logs, where they read as the app's own errors.
import tempfile as _tempfile

_os.environ.setdefault("DBMIGRATE_LOG_DIR", _tempfile.mkdtemp(prefix="dbm_test_logs_"))
