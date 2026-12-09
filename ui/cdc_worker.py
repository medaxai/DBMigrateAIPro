"""
CDCWorker — QThread wrapper around cdc.chain.CDCChain.

Starts CDC replication after the initial bulk load completes.
Emits status signals every second so the CDCPanel can
display live events/sec, lag and current table.

Supported source DBs : Oracle (LogMiner), MySQL (Binlog), PostgreSQL (Logical)
Supported target DBs : PostgreSQL
"""
from __future__ import annotations

import threading
import time
import traceback

from PyQt6.QtCore import QThread, pyqtSignal


class CDCWorker(QThread):
    """
    Signals
    -------
    cdc_status(events_per_sec, lag_ms, current_table)
        Emitted every second while CDC is running.
    cdc_error(message)
        Emitted when CDC cannot be started or encounters a fatal error.
    cdc_stopped()
        Emitted when CDC has cleanly shut down.
    bulk_progress(table, done, total)
        Emitted per-table during bulk load.
    """

    cdc_status    = pyqtSignal(float, int, str)   # ev/s, lag_ms, table
    cdc_stats     = pyqtSignal(dict)              # {total,inserts,updates,deletes,errors,rate,lag_ms}
    cdc_error     = pyqtSignal(str)
    cdc_stopped   = pyqtSignal()
    bulk_progress = pyqtSignal(str, int, int)      # table, rows_done, rows_total

    def __init__(
        self,
        source_config:  dict,
        source_db_type: str,          # "oracle" | "mysql" | "postgres"
        target_config:  dict,
        target_db_type: str,          # "postgres"
        table_map:      dict[str, str],  # {src_table: tgt_table}
        source_schema:  str = "",
        initial_load:   bool = True,   # bulk load before CDC
    ):
        super().__init__()
        self._src_cfg    = source_config
        self._src_type   = source_db_type.lower()
        self._tgt_cfg    = target_config
        self._tgt_type   = target_db_type.lower()
        self._table_map  = table_map
        self._src_schema = source_schema
        self._initial_load = initial_load
        self._stop_event = threading.Event()
        self._chain = None

    # ── Public ────────────────────────────────────────────────────────────────

    def stop(self) -> None:
        """Request a graceful shutdown.  CDC cleans up then emits cdc_stopped."""
        self._stop_event.set()
        if self._chain:
            self._chain.stop()

    # ── QThread entry ─────────────────────────────────────────────────────────

    def run(self) -> None:
        try:
            self.cdc_status.emit(0.0, 0, "Initializing CDC reader...")

            # STEP 1: Build reader and applier
            reader = self._build_reader()
            if reader is None:
                return  # error already emitted
            self.cdc_status.emit(0.0, 0, "Reader OK — initializing applier...")

            applier = self._build_applier()
            if applier is None:
                return  # error already emitted
            self.cdc_status.emit(0.0, 0, "Applier OK")

            # STEP 2: Test reader connection BEFORE bulk load
            try:
                self.cdc_status.emit(0.0, 0, "Testing source connection...")
                start_scn = reader.get_current_scn()
                self.cdc_status.emit(0.0, 0,
                    f"Source connected — current position: {start_scn}")
            except Exception as e:
                self.cdc_error.emit(
                    f"Cannot connect to source for CDC:\n{e}\n\n"
                    f"Check:\n"
                    f"  • Source DB is reachable\n"
                    f"  • User has CDC privileges\n"
                    f"  • For Oracle: EXECUTE on DBMS_LOGMNR, SELECT on V$DATABASE\n"
                    f"  • For PG: wal_level=logical in postgresql.conf"
                )
                return

            if self._stop_event.is_set():
                return

            # STEP 3: Initial bulk load (if enabled)
            if self._initial_load:
                self.cdc_status.emit(0.0, 0, "BULK LOAD starting...")
                bulk_ok, bulk_failed = self._run_bulk_load()

                if self._stop_event.is_set():
                    return

                if bulk_failed > 0 and bulk_ok == 0:
                    self.cdc_error.emit(
                        f"Bulk load FAILED for all {bulk_failed} tables. "
                        f"Cannot proceed to CDC. Check source/target connectivity."
                    )
                    return

                self.cdc_status.emit(0.0, 0,
                    f"Bulk load complete ({bulk_ok} OK, {bulk_failed} failed) "
                    f"— starting real-time CDC...")

            # STEP 4: Start real-time CDC replication
            from cdc.chain import CDCChain
            chain = CDCChain(f"cdc_{self._src_type}_to_{self._tgt_type}")
            chain.add_link(reader, applier, self._table_map)
            self._chain = chain

            # Pass resume position
            if start_scn is not None:
                for link in chain._links:
                    link.resume_pos = start_scn

            self.cdc_status.emit(0.0, 0, "Starting CDC chain...")
            chain.start()
            self.cdc_status.emit(0.0, 0, "CDC streaming — waiting for events...")

            # STEP 5: Poll loop with thread liveness checks
            last_count = 0
            last_ts = time.time()
            dead_checks = 0

            while not self._stop_event.is_set():
                time.sleep(1.0)
                now = time.time()

                # ── Check if chain threads are still alive ──────────
                alive_threads = [t for t in chain._threads if t.is_alive()]
                if not alive_threads and chain._threads:
                    dead_checks += 1
                    if dead_checks >= 3:
                        # All threads died — check error queue
                        errors = chain.get_errors()
                        if errors:
                            err_msgs = "; ".join(
                                e.get("error", "unknown") for e in errors[:3]
                            )
                            self.cdc_error.emit(
                                f"CDC streaming failed — all threads died.\n"
                                f"Errors: {err_msgs}"
                            )
                        else:
                            self.cdc_error.emit(
                                "CDC streaming stopped unexpectedly.\n"
                                "Check Oracle LogMiner privileges or PG replication slot."
                            )
                        break
                else:
                    dead_checks = 0

                # ── Aggregate stats ─────────────────────────────────
                total_applied = sum(lk.events_applied for lk in chain._links)
                total_errors  = sum(lk.errors for lk in chain._links)
                total_ins = sum(getattr(lk, "inserts", 0) for lk in chain._links)
                total_upd = sum(getattr(lk, "updates", 0) for lk in chain._links)
                total_del = sum(getattr(lk, "deletes", 0) for lk in chain._links)
                rate = (total_applied - last_count) / max(0.001, now - last_ts)
                lag = getattr(chain, "lag_ms", -1)
                self.cdc_stats.emit({
                    "total":   total_applied,
                    "inserts": total_ins,
                    "updates": total_upd,
                    "deletes": total_del,
                    "errors":  total_errors,
                    "rate":    rate,
                    "lag_ms":  int(lag),
                })

                # Status text
                if total_applied > 0:
                    table = f"{total_applied:,} events applied"
                    if total_errors > 0:
                        table += f" ({total_errors} errors)"
                elif alive_threads:
                    table = "waiting for changes..."
                else:
                    table = "no active threads"

                last_count = total_applied
                last_ts = now
                self.cdc_status.emit(rate, int(lag), table)

            # Graceful shutdown
            chain.stop()
            chain.join(timeout=10.0)

        except Exception as exc:
            self.cdc_error.emit(f"CDC fatal error:\n{exc}\n\n{traceback.format_exc()}")
        finally:
            self.cdc_stopped.emit()

    def _run_bulk_load(self) -> tuple[int, int]:
        """
        Run initial bulk load for all tables.
        Returns (ok_count, failed_count).
        """
        ok_count = 0
        failed_count = 0

        try:
            from core.engine import FlashMigrationEngine, MigrationConfig
            from connectors import get_connector

            src_cls = get_connector(self._src_type)
            tgt_cls = get_connector(self._tgt_type)

            src_tables = list(self._table_map.keys())
            tgt_tables = list(self._table_map.values())

            for i, (src_tbl, tgt_tbl) in enumerate(zip(src_tables, tgt_tables)):
                if self._stop_event.is_set():
                    break

                self.cdc_status.emit(0.0, 0, f"BULK [{i+1}/{len(src_tables)}] {src_tbl}")
                self.bulk_progress.emit(src_tbl, i, len(src_tables))

                try:
                    mc = MigrationConfig(
                        source_connector_cls=src_cls,
                        source_config=self._src_cfg,
                        source_schema=self._src_schema,
                        source_table=src_tbl,
                        target_connector_cls=tgt_cls,
                        target_config=self._tgt_cfg,
                        target_schema=self._tgt_cfg.get("schema", "public"),
                        target_table=tgt_tbl,
                        source_db_type=self._src_type,
                        target_db_type=self._tgt_type,
                        skip_post_data=True,
                        drop_target_if_exists=True,
                    )
                    engine = FlashMigrationEngine(mc)
                    engine.run()
                    ok_count += 1
                    self.cdc_status.emit(0.0, 0,
                        f"BULK [{i+1}/{len(src_tables)}] {src_tbl} — OK")
                except Exception as e:
                    failed_count += 1
                    self.cdc_error.emit(f"Bulk load failed for {src_tbl}: {e}")

            self.bulk_progress.emit("complete", len(src_tables), len(src_tables))

        except Exception as e:
            self.cdc_error.emit(f"Bulk load setup failed: {e}")

        return ok_count, failed_count

    # ── Helpers ───────────────────────────────────────────────────────────────

    def _build_reader(self):
        src = self._src_type
        if src == "oracle":
            try:
                from cdc.logminer import LogMinerReader
                return LogMinerReader(
                    self._src_cfg,
                    list(self._table_map.keys()),
                    schema=self._src_schema,
                )
            except Exception as exc:
                self.cdc_error.emit(
                    f"Oracle LogMiner init failed:\n{exc}\n\n"
                    f"Install: pip install oracledb\n"
                    f"Ensure Oracle user has:\n"
                    f"  • EXECUTE on DBMS_LOGMNR\n"
                    f"  • SELECT on V$DATABASE, V$LOGMNR_CONTENTS\n"
                    f"  • SELECT ANY TRANSACTION"
                )
                return None
        elif src == "mysql":
            try:
                from cdc.binlog import BinlogReader
                return BinlogReader(
                    self._src_cfg,
                    list(self._table_map.keys()),
                )
            except Exception as exc:
                self.cdc_error.emit(
                    f"MySQL Binlog reader init failed:\n{exc}\n\n"
                    f"Install: pip install mysql-replication\n"
                    f"Ensure MySQL has:\n"
                    f"  • binlog_format = ROW\n"
                    f"  • REPLICATION SLAVE privilege\n"
                    f"  • REPLICATION CLIENT privilege"
                )
                return None
        elif src == "postgres":
            try:
                from cdc.pg_logical import PGLogicalReader
                return PGLogicalReader(
                    self._src_cfg,
                    list(self._table_map.keys()),
                    schema=self._src_schema,
                )
            except ImportError:
                self.cdc_error.emit(
                    "PostgreSQL CDC requires psycopg installed.\n\n"
                    "Install: pip install psycopg[binary]\n"
                    "Configure postgresql.conf:\n"
                    "  wal_level = logical\n"
                    "Then restart PostgreSQL."
                )
                return None
            except Exception as exc:
                self.cdc_error.emit(f"PostgreSQL CDC init failed:\n{exc}")
                return None
        else:
            self.cdc_error.emit(
                f"CDC not supported for source '{self._src_type}'.\n"
                f"Supported sources: oracle, mysql, postgres."
            )
            return None

    def _build_applier(self):
        tgt = self._tgt_type
        if tgt == "postgres":
            try:
                from cdc.chain import PostgresApplier
                return PostgresApplier(self._tgt_cfg)
            except Exception as exc:
                self.cdc_error.emit(
                    f"PostgresApplier init failed:\n{exc}\n\n"
                    f"Install: pip install psycopg[binary]\n"
                    f"Ensure target PG is reachable."
                )
                return None
        elif tgt == "oracle":
            try:
                from cdc.chain import OracleApplier
                return OracleApplier(self._tgt_cfg)
            except Exception as exc:
                self.cdc_error.emit(f"OracleApplier init failed:\n{exc}")
                return None
        else:
            self.cdc_error.emit(
                f"CDC target '{self._tgt_type}' not yet supported.\n"
                f"Supported targets: postgres, oracle."
            )
            return None
