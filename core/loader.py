"""
Parallel Flash Loader.
Receives Arrow IPC byte chunks from the extractor and bulk-loads them
into the target DB using the native COPY/BCP/bulk protocol.
"""
import time
from dataclasses import dataclass
from typing import Iterator

import pyarrow as pa
from loguru import logger

from .arrow_buffer import ArrowBufferManager
from .extractor import ExtractResult


@dataclass
class LoadResult:
    chunk_id: int
    rows_loaded: int
    elapsed_sec: float
    error: str = ""


def arrow_batch_to_documents(batch: "pa.RecordBatch", field_names: list[str] | None = None) -> list[dict]:
    """Convert a typed Arrow RecordBatch into BSON-ready documents.

    Each row becomes one document keyed by column name (lower-cased by default,
    matching the relational-target convention). Values keep their native types
    so MongoDB stores numbers as numbers, dates as ISODate, binary as Binary —
    with a small coercion pass for types BSON can't take directly:
      * Decimal      -> bson.Decimal128 (lossless) or str fallback
      * date (only)  -> datetime at midnight (BSON has no date-only type)
      * bytes        -> left as-is (pymongo encodes to Binary)
    """
    import datetime as _dt
    import decimal as _dec
    try:
        from bson import Decimal128 as _D128
    except Exception:
        _D128 = None

    src_names = list(batch.schema.names)
    out_names = field_names or [n.lower() for n in src_names]
    cols = {n: batch.column(i).to_pylist() for i, n in enumerate(src_names)}

    def _coerce(v):
        if v is None:
            return None
        if isinstance(v, _dec.Decimal):
            return _D128(v) if _D128 is not None else str(v)
        if isinstance(v, _dt.datetime):
            return v
        if isinstance(v, _dt.date):
            return _dt.datetime(v.year, v.month, v.day)
        return v

    n = batch.num_rows
    return [
        {out_names[j]: _coerce(cols[src_names[j]][i]) for j in range(len(src_names))}
        for i in range(n)
    ]


def _load_chunk(
    extract_result: ExtractResult,
    connector_cls: type,
    connector_config: dict,
    target_schema: str,
    target_table: str,
    columns: list[str],
    arrow_schema: pa.Schema,
    document_target: bool = False,
) -> LoadResult:
    """
    Runs inside a Ray worker process.
    Decompresses Arrow IPC → converts to COPY-friendly format → bulk loads.

    For document targets (MongoDB) the Arrow batch is converted to typed BSON
    documents and inserted via bulk_load_documents() — preserving numbers,
    dates, booleans and binary instead of stringifying everything through CSV.
    """
    t0 = time.perf_counter()
    if extract_result.error:
        return LoadResult(
            chunk_id=extract_result.chunk_id,
            rows_loaded=0,
            elapsed_sec=0,
            error=f"Skipped: extractor failed — {extract_result.error}",
        )

    try:
        from connectors.base import ConnectionConfig
        config = ConnectionConfig(**connector_config)
        connector = connector_cls(config)
        connector.connect()

        buf_mgr = ArrowBufferManager(schema=arrow_schema)

        if document_target:
            # Row → typed document path (relational source → MongoDB).
            docs: list[dict] = []
            for ipc_bytes in extract_result.ipc_batches:
                batch = buf_mgr.ipc_bytes_to_batch(ipc_bytes)
                docs.extend(arrow_batch_to_documents(batch))
            rows_loaded = connector.bulk_load_documents(target_table, docs)
        else:
            def csv_chunk_iter() -> Iterator[bytes]:
                for ipc_bytes in extract_result.ipc_batches:
                    batch = buf_mgr.ipc_bytes_to_batch(ipc_bytes)
                    yield buf_mgr.batch_to_csv_bytes(batch)

            rows_loaded = connector.bulk_load(
                table=target_table,
                schema=target_schema,
                data_iter=csv_chunk_iter(),
                columns=columns,
            )

        connector.disconnect()
        elapsed = time.perf_counter() - t0
        return LoadResult(
            chunk_id=extract_result.chunk_id,
            rows_loaded=rows_loaded,
            elapsed_sec=elapsed,
        )

    except Exception as e:
        return LoadResult(
            chunk_id=extract_result.chunk_id,
            rows_loaded=0,
            elapsed_sec=time.perf_counter() - t0,
            error=str(e),
        )


class ParallelLoader:
    """
    Loads extraction results into the target DB in parallel using Ray.
    Extraction and loading are pipelined — loaders start as soon as
    the first chunk finishes extraction.
    """

    def __init__(
        self,
        connector_cls: type,
        connector_config: dict,
        target_schema: str,
        target_table: str,
        columns: list[str],
        arrow_schema: pa.Schema,
        num_workers: int = 64,
        document_target: bool = False,
    ):
        self.connector_cls = connector_cls
        self.connector_config = connector_config
        self.target_schema = target_schema
        self.target_table = target_table
        self.columns = columns
        self.arrow_schema = arrow_schema
        self.num_workers = num_workers
        self.document_target = document_target

    def load_stream(
        self,
        extract_results: Iterator[ExtractResult],
        progress_callback=None,
    ) -> Iterator[LoadResult]:
        """
        Pipeline: as soon as an ExtractResult arrives, submit it for loading.
        Overlaps extraction and loading for maximum throughput.
        Tries Ray first; falls back to ThreadPoolExecutor on any Ray failure
        (Windows AssignProcessToJobObject, SIGTERM handler, ImportError, etc.).
        """
        # Materialise the stream into a list so we can retry with the fallback
        # if Ray initialisation fails before we've consumed any results.
        all_results = list(extract_results)

        try:
            import ray
            if not ray.is_initialized():
                ray.init(
                    ignore_reinit_error=True,
                    include_dashboard=False,
                    log_to_driver=False,
                    configure_logging=False,
                )
            yield from self._load_ray(all_results, progress_callback)
        except Exception as e:
            logger.warning(
                f"Ray unavailable for loader ({type(e).__name__}: {e}), "
                f"falling back to ThreadPoolExecutor"
            )
            yield from self._load_thread_pool(all_results, progress_callback)

    def _load_ray(self, all_results, progress_callback):
        """Ray-based parallel loading (preferred)."""
        import ray
        load_remote = ray.remote(_load_chunk)
        pending_futures: list = []
        total_loaded = 0

        for extract_result in all_results:
            future = load_remote.remote(
                extract_result=extract_result,
                connector_cls=self.connector_cls,
                connector_config=self.connector_config,
                target_schema=self.target_schema,
                target_table=self.target_table,
                columns=self.columns,
                arrow_schema=self.arrow_schema,
                document_target=self.document_target,
            )
            pending_futures.append(future)

            if len(pending_futures) >= self.num_workers:
                done, pending_futures = ray.wait(pending_futures, num_returns=1)
                result: LoadResult = ray.get(done[0])
                total_loaded += result.rows_loaded
                if progress_callback:
                    progress_callback(result)
                yield result

        while pending_futures:
            done, pending_futures = ray.wait(pending_futures, num_returns=1)
            result: LoadResult = ray.get(done[0])
            total_loaded += result.rows_loaded
            if progress_callback:
                progress_callback(result)
            yield result

        logger.info(f"Total rows loaded: {total_loaded:,}")

    def _load_thread_pool(self, all_results, progress_callback):
        """
        ThreadPoolExecutor fallback — works on all Windows configurations.
        Threads share the GIL but DB bulk-load is blocked on network I/O,
        so parallelism is fully effective.
        """
        if not all_results:
            logger.warning("[ThreadPool] No extract results to load — skipping")
            return

        from concurrent.futures import ThreadPoolExecutor, as_completed
        workers = max(1, min(self.num_workers, len(all_results), 32))
        logger.info(f"[ThreadPool] Submitting {len(all_results)} load tasks "
                    f"({workers} workers)")
        total_loaded = 0

        def _do_load(extract_result):
            return _load_chunk(
                extract_result=extract_result,
                connector_cls=self.connector_cls,
                connector_config=self.connector_config,
                target_schema=self.target_schema,
                target_table=self.target_table,
                columns=self.columns,
                arrow_schema=self.arrow_schema,
                document_target=self.document_target,
            )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {pool.submit(_do_load, r): r.chunk_id for r in all_results}
            for future in as_completed(futures):
                result: LoadResult = future.result()
                total_loaded += result.rows_loaded
                if progress_callback:
                    progress_callback(result)
                yield result

        logger.info(f"Total rows loaded: {total_loaded:,}")

    def load_single(self, extract_result: ExtractResult) -> LoadResult:
        """Load a single chunk synchronously (for testing)."""
        return _load_chunk(
            extract_result=extract_result,
            connector_cls=self.connector_cls,
            connector_config=self.connector_config,
            target_schema=self.target_schema,
            target_table=self.target_table,
            columns=self.columns,
            arrow_schema=self.arrow_schema,
            document_target=self.document_target,
        )
