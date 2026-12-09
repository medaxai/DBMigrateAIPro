"""
A task that cannot succeed should stop trying.

Two incremental tasks on this machine had been failing identically on every
app start for weeks — the target tables have no primary key, so the configured
upsert key cannot exist. Retrying a configuration error forever buries the
transient failures that do deserve a retry.
"""

from __future__ import annotations

import pytest

from core.pg_incremental import _is_permanent_failure


class TestPermanentFailureDetection:
    @pytest.mark.parametrize(
        "message",
        [
            'Table "public"."orders" has no primary key or unique constraint '
            "to upsert on (configured pk_column='id' does not exist on the "
            "table). Incremental upsert needs a conflict key.",
            "column \"updated_at\" does not exist on the table",
            "Unknown sync mode: banana",
            # Two tasks here pointed at a dropped database and failed every
            # 5 minutes for days (~580 identical log lines).
            'connection failed: connection to server at "127.0.0.1", port 5432 '
            'failed: FATAL:  database "db2" does not exist',
            'FATAL:  role "etl_user" does not exist',
            'FATAL:  password authentication failed for user "pg_user"',
        ],
    )
    def test_configuration_errors_are_permanent(self, message):
        assert _is_permanent_failure(Exception(message)) is True

    @pytest.mark.parametrize(
        "message",
        [
            "connection to server at 10.0.0.4 failed: timeout expired",
            "deadlock detected",
            "could not serialize access due to concurrent update",
            "server closed the connection unexpectedly",
            # The initial copy creates a missing target table; keep retrying.
            'relation "public.orders" does not exist',
            'FATAL:  the database system is starting up',
        ],
    )
    def test_transient_errors_are_not_permanent(self, message):
        """These must keep retrying — parking them would stall replication."""
        assert _is_permanent_failure(Exception(message)) is False

    def test_matching_is_case_insensitive(self):
        assert _is_permanent_failure(
            Exception("Table X HAS NO PRIMARY KEY OR UNIQUE CONSTRAINT to upsert on")
        ) is True


class _StubStore:
    """Records what the runner did, without touching disk or a database."""

    def __init__(self):
        self.statuses: list = []
        self.upserted: list = []

    def update_status(self, task_id, status, error=None, rows=None):
        self.statuses.append((task_id, status, error))

    def upsert(self, task):
        self.upserted.append(task)


class TestRunnerParksPermanentFailures:
    def _run(self, monkeypatch, error_text):
        import core.pg_incremental as pg

        task = pg.SyncTask(
            task_id="t1",
            src_dsn="postgresql://x/src",
            tgt_dsn="postgresql://x/tgt",
            table="orders",
        )
        # The runner's first act is to count rows in the target; fail there so
        # the error travels the same path a real sync failure would.
        def boom(_dsn):
            raise RuntimeError(error_text)

        monkeypatch.setattr(pg, "_connect", boom)
        store = _StubStore()
        runner = pg.TaskRunner(store)
        runner._run_task(task)
        return task, store

    def test_configuration_failure_pauses_and_disables(self, monkeypatch):
        task, store = self._run(
            monkeypatch,
            'Table "public"."orders" has no primary key or unique constraint '
            "to upsert on",
        )
        from core.pg_incremental import SyncStatus

        assert task.enabled is False, "a task that cannot succeed must stop running"
        assert store.statuses[-1][1] == SyncStatus.PAUSED
        assert store.upserted, "the disabled flag must be persisted"

    def test_transient_failure_stays_enabled_for_retry(self, monkeypatch):
        task, store = self._run(monkeypatch, "connection timed out")
        from core.pg_incremental import SyncStatus

        assert task.enabled is True
        assert store.statuses[-1][1] == SyncStatus.ERROR
