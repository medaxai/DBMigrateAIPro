"""
Parallel Flash Extractor.
Spawns N Ray workers, each reading one partition chunk simultaneously.
Converts data to Apache Arrow IPC bytes on the fly.
"""
import time
from dataclasses import dataclass
from typing import Iterator

import pyarrow as pa
from loguru import logger

from .arrow_buffer import ArrowBufferManager
from .partition import Partition


@dataclass
class ExtractResult:
    chunk_id: int
    ipc_batches: list[bytes]   # LZ4-compressed Arrow IPC bytes
    rows_extracted: int
    elapsed_sec: float
    error: str = ""


def _extract_chunk(
    partition: Partition,
    connector_cls: type,
    connector_config: dict,
    schema: pa.Schema,
    columns: list[str],
    batch_size: int,
) -> ExtractResult:
    """
    Runs inside a Ray worker process.
    Each call handles exactly one partition chunk.
    """
    t0 = time.perf_counter()
    try:
        # Re-create connector inside worker (connections are not picklable)
        from connectors.base import ConnectionConfig
        config = ConnectionConfig(**connector_config)
        connector = connector_cls(config)
        connector.connect()

        buf_mgr = ArrowBufferManager(schema=schema, batch_rows=batch_size)
        ipc_batches = []
        total_rows = 0

        row_stream = connector.stream_rows(
            table=partition.table_name,
            where=partition.where_clause,
            columns=columns,
            batch_size=batch_size,
        )

        for batch_rows in row_stream:
            # Convert row batch → Arrow batch → LZ4-IPC bytes
            arrow_batch = buf_mgr._make_batch(batch_rows)
            ipc_bytes = buf_mgr.batch_to_ipc_bytes(arrow_batch)
            ipc_batches.append(ipc_bytes)
            total_rows += len(batch_rows)

        connector.disconnect()
        elapsed = time.perf_counter() - t0

        return ExtractResult(
            chunk_id=partition.chunk_id,
            ipc_batches=ipc_batches,
            rows_extracted=total_rows,
            elapsed_sec=elapsed,
        )

    except Exception as e:
        return ExtractResult(
            chunk_id=partition.chunk_id,
            ipc_batches=[],
            rows_extracted=0,
            elapsed_sec=time.perf_counter() - t0,
            error=str(e),
        )


class ParallelExtractor:
    """
    Orchestrates parallel extraction of all table partitions using Ray.
    All chunks run concurrently — this is what gives Flash its speed.
    """

    def __init__(
        self,
        connector_cls: type,
        connector_config: dict,
        schema: pa.Schema,
        columns: list[str],
        num_workers: int = 64,
        batch_size: int = 10_000,
    ):
        self.connector_cls = connector_cls
        self.connector_config = connector_config
        self.schema = schema
        self.columns = columns
        self.num_workers = num_workers
        self.batch_size = batch_size

    def extract_all(
        self,
        partitions: list[Partition],
        progress_callback=None,
    ) -> Iterator[ExtractResult]:
        """
        Submit all partitions to Ray workers concurrently.
        Falls back to ThreadPoolExecutor on ANY Ray failure (ImportError,
        Windows AssignProcessToJobObject, SIGTERM handler, etc.).
        Threads are sufficient — DB extraction is I/O-bound, not CPU-bound.
        Yields ExtractResult as each chunk finishes (order not guaranteed).
        """
        try:
            import ray
            yield from self._extract_ray(partitions, progress_callback)
            return
        except Exception as e:
            logger.warning(
                f"Ray unavailable ({type(e).__name__}: {e}), "
                f"falling back to ThreadPoolExecutor"
            )
            yield from self._extract_thread_pool(partitions, progress_callback)

    def _extract_ray(self, partitions, progress_callback):
        """Ray-based parallel extraction (preferred — bypasses GIL)."""
        import ray
        if not ray.is_initialized():
            ray.init(
                num_cpus=self.num_workers,
                ignore_reinit_error=True,
                include_dashboard=False,
                log_to_driver=False,
                configure_logging=False,
            )

        extract_remote = ray.remote(_extract_chunk)
        futures = [
            extract_remote.remote(
                partition=p,
                connector_cls=self.connector_cls,
                connector_config=self.connector_config,
                schema=self.schema,
                columns=self.columns,
                batch_size=self.batch_size,
            )
            for p in partitions
        ]
        logger.info(f"[Ray] Submitted {len(futures)} parallel extraction tasks")
        remaining = list(futures)
        completed = 0
        while remaining:
            done, remaining = ray.wait(remaining, num_returns=1, timeout=300)
            for ref in done:
                result: ExtractResult = ray.get(ref)
                completed += 1
                if result.error:
                    logger.error(f"Chunk {result.chunk_id} failed: {result.error}")
                else:
                    mb_s = (result.rows_extracted * 100 / 1024 / 1024 / result.elapsed_sec
                            if result.elapsed_sec > 0 else 0)
                    logger.debug(f"Chunk {result.chunk_id}: {result.rows_extracted:,} rows "
                                 f"in {result.elapsed_sec:.2f}s (~{mb_s:.0f} MB/s)")
                if progress_callback:
                    progress_callback(completed, len(partitions), result)
                yield result

    def _extract_thread_pool(self, partitions, progress_callback):
        """
        ThreadPoolExecutor fallback — zero subprocess spawning so it works
        in all Windows environments regardless of Job Object restrictions.
        I/O-bound DB reads are not GIL-limited, so threads are fully parallel.
        """
        if not partitions:
            logger.warning("[ThreadPool] No partitions to extract — skipping")
            return

        from concurrent.futures import ThreadPoolExecutor, as_completed
        workers = max(1, min(self.num_workers, len(partitions), 32))
        logger.info(f"[ThreadPool] Submitting {len(partitions)} extraction tasks "
                    f"({workers} workers)")
        args = [
            (p, self.connector_cls, self.connector_config,
             self.schema, self.columns, self.batch_size)
            for p in partitions
        ]
        completed = 0
        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_extract_chunk, *a): a[0].chunk_id for a in args}
            for future in as_completed(futures):
                result: ExtractResult = future.result()
                completed += 1
                if progress_callback:
                    progress_callback(completed, len(partitions), result)
                yield result

    def extract_single(self, partition: Partition) -> ExtractResult:
        """Extract a single partition synchronously (for testing/small tables)."""
        return _extract_chunk(
            partition=partition,
            connector_cls=self.connector_cls,
            connector_config=self.connector_config,
            schema=self.schema,
            columns=self.columns,
            batch_size=self.batch_size,
        )
