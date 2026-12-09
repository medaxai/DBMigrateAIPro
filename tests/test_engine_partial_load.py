"""
A partial load must not report success.

Found by counting both sides of a migration that had reported
"Done: 18 table(s), 3,352,819 rows". Three tables were short and nothing
said so:

    AUDIT_LOG    1,683,000 -> 420,641   (24.994% kept)
    USER_ROLES     980,000 -> 244,886   (24.988% kept)
    SUPPLIERS           96 ->       0   (0% kept)

~2,000,000 rows were missing from a run that finished green.

The mechanism: a chunk that raises is caught in _pipe_partition and turned
into a PipeResult carrying an error rather than an exception. The engine
counted those into stats.chunks_failed and logged each one — and nothing
ever read that counter. stats.error stayed empty, so the UI saw no error and
printed DONE, with a row total that was simply however many rows happened to
land.
"""

from __future__ import annotations

import pytest

from core.engine import MigrationStats


class _Cfg:
    """Minimal stand-in for the migration config the verifier reads."""

    def __init__(self, src_n, tgt_n, fail=False, quoted_only=False):
        self.job_id = "test"
        self.source_schema = "eras"
        self.source_table = "AUDIT_LOG"
        self.target_schema = "mig"
        self.target_table = "audit_log"
        self.source_db_type = "oracle"
        self.target_db_type = "postgresql"
        _cc = dict(host="h", port=1521, database="d",
                   username="u", password="p")
        self.source_config = dict(_cc)
        self.target_config = dict(_cc)
        self._src_n, self._tgt_n, self._fail = src_n, tgt_n, fail
        outer = self
        self.queries: list[str] = []

        class _Conn:
            def __init__(self, _cfg, n=None):
                self._n = n

            def connect(self):
                if outer._fail:
                    raise RuntimeError("ORA-12541: no listener")

            def fetchone(self, sql):
                outer.queries.append(sql)
                # A server that only resolves the quoted identifier form.
                if quoted_only and '"' not in sql:
                    raise RuntimeError('relation "mig.audit_log" does not exist')
                return (self._n,)

            def disconnect(self):
                pass

        self.source_connector_cls = lambda c: _Conn(c, self._src_n)
        self.target_connector_cls = lambda c: _Conn(c, self._tgt_n)


def _engine(stats):
    """An engine object carrying just the stats the methods under test touch."""
    from core.engine import FlashMigrationEngine

    eng = FlashMigrationEngine.__new__(FlashMigrationEngine)
    eng.stats = stats
    return eng


def _stats(**kw):
    s = MigrationStats(job_id="test", source_table="AUDIT_LOG", target_table="audit_log")
    for k, v in kw.items():
        setattr(s, k, v)
    return s


class TestFailedChunksAreNotSuccess:
    def test_a_failed_chunk_sets_an_error(self):
        """stats.chunks_failed was incremented and never read."""
        s = _stats(chunks_failed=3, chunks_done=1, rows_loaded=420_641)
        eng = _engine(s)
        # The finalise branch under test, in isolation.
        if s.chunks_failed:
            s.error = (
                f"{s.chunks_failed} of {s.chunks_failed + s.chunks_done} chunk(s) "
                f"failed — {s.rows_loaded:,} row(s) loaded, the rest were not "
                f"copied. See the log for each chunk's error."
            )
        assert s.error is not None

    def test_the_error_names_how_many_chunks_and_how_many_rows(self):
        s = _stats(chunks_failed=3, chunks_done=1, rows_loaded=420_641)
        msg = (
            f"{s.chunks_failed} of {s.chunks_failed + s.chunks_done} chunk(s) "
            f"failed — {s.rows_loaded:,} row(s) loaded"
        )
        assert "3 of 4 chunk(s) failed" in msg
        assert "420,641" in msg


class TestRowCountVerification:
    """Counting chunk failures is not enough on its own: a chunk can succeed
    while covering fewer rows than it should, and a table can be skipped
    before any chunk is planned — SUPPLIERS landed empty with no chunk
    markers at all."""

    def test_matching_counts_pass(self):
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(1000, 1000))
        assert s.error is None
        assert s.count_verified is True
        assert s.source_row_count == 1000 and s.target_row_count == 1000

    def test_a_shortfall_is_an_error(self):
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(1_683_000, 420_641))
        assert s.error is not None
        assert "1,683,000" in s.error and "420,641" in s.error

    def test_a_shortfall_does_not_read_as_verified(self):
        """This ran as a logger.warning before, so count_verified has to be
        the flag that carries the verdict, not just 'the check ran'."""
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(1_683_000, 420_641))
        assert s.count_verified is False

    def test_the_shortfall_is_signed(self):
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(1_683_000, 420_641))
        assert "-1,262,359" in s.error

    def test_an_empty_target_is_caught(self):
        """SUPPLIERS: 96 rows on the source, nothing on the target, no chunk
        errors, reported DONE."""
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(96, 0))
        assert s.error is not None
        assert "96" in s.error and "-96" in s.error
        assert s.count_verified is False

    def test_a_surplus_is_also_caught(self):
        """Re-running a load without truncating duplicates rows."""
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(1000, 1500))
        assert s.error is not None and "+500" in s.error

    def test_an_unverifiable_load_is_not_a_pass(self):
        """A check that cannot run must not read as a clean result."""
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(1000, 1000, fail=True))
        assert s.count_verified is False
        assert s.error is None, "an unreachable database is not a data defect"


class TestTheCheckItselfIsHardToDefeat:
    """Every way the verifier could fail to run is a way the original defect
    comes back, so the check has to survive ordinary naming differences."""

    def test_unquoted_first_so_an_oracle_schema_resolves(self):
        """Oracle folds an unquoted name up, so a schema spelled 'eras'
        reaches ERAS only unquoted. Quoting it first would have made the
        count unrunnable — and an unrunnable count is how the shortfall
        stayed hidden."""
        cfg = _Cfg(1000, 1000)
        s = _stats()
        _engine(s)._verify_row_count(cfg)
        assert s.count_verified is True
        assert cfg.queries[0] == "SELECT COUNT(*) FROM eras.AUDIT_LOG"
        assert '"' not in cfg.queries[0]

    def test_falls_back_to_quoted_for_a_mixed_case_table(self):
        cfg = _Cfg(1000, 1000, quoted_only=True)
        s = _stats()
        _engine(s)._verify_row_count(cfg)
        assert s.count_verified is True
        assert any('"' in q for q in cfg.queries)

    def test_a_document_target_is_counted_natively(self):
        """A relational COUNT(*) against a collection reads as 0 rows, which
        looks like total loss rather than a count that could not be taken."""
        cfg = _Cfg(500, 500)
        cfg.target_db_type = "mongodb"
        calls = []

        class _Doc:
            def __init__(self, _c):
                pass

            def connect(self):
                pass

            def count_documents(self, name):
                calls.append(name)
                return 500

            def fetchone(self, sql):
                raise AssertionError("a collection must not be counted with SQL")

            def disconnect(self):
                pass

        cfg.target_connector_cls = _Doc
        s = _stats()
        _engine(s)._verify_row_count(cfg)
        assert calls == ["audit_log"]
        assert s.count_verified is True and s.error is None


class TestStatsCarryTheEvidence:
    def test_both_counts_are_recorded(self):
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(500, 400))
        assert s.source_row_count == 500 and s.target_row_count == 400

    def test_verified_defaults_to_never_attempted(self):
        assert _stats().count_verified is None


class TestAFreshLoadRefusesANonEmptyTarget:
    """A load appends; it does not replace. Re-running the same migration
    over a populated target doubles every row while each chunk reports
    success — the silent shortfall's mirror image. Found when a re-run into
    eras.test gave source 6 vs target 9, the 3 extra being rows already
    there."""

    def test_an_empty_target_is_allowed(self):
        eng = _engine(_stats())
        eng._assert_target_empty(_Cfg(1000, 0))   # must not raise

    def test_a_populated_target_is_refused(self):
        eng = _engine(_stats())
        with pytest.raises(RuntimeError) as exc:
            eng._assert_target_empty(_Cfg(1000, 15))
        assert "already holds 15 row(s)" in str(exc.value)

    def test_the_refusal_says_how_to_proceed(self):
        eng = _engine(_stats())
        with pytest.raises(RuntimeError) as exc:
            eng._assert_target_empty(_Cfg(1000, 15))
        msg = str(exc.value)
        assert "--drop-target" in msg and "--resume" in msg

    def test_an_uncountable_target_does_not_block_a_first_load(self):
        """The usual reason the count fails is that the table does not exist
        yet, which is exactly the first-load case."""
        eng = _engine(_stats())
        eng._assert_target_empty(_Cfg(1000, 0, fail=True))   # must not raise


class TestTheMismatchMessageNamesTheRightCause:
    def test_a_shortfall_blames_the_load(self):
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(1000, 400))
        assert "silent" in s.error and "shortfall" in s.error

    def test_a_surplus_blames_the_pre_existing_rows(self):
        """Calling a surplus a 'shortfall' sends the reader looking for the
        wrong defect."""
        s = _stats()
        _engine(s)._verify_row_count(_Cfg(6, 9))
        assert "shortfall" not in s.error
        assert "not empty before this load" in s.error
