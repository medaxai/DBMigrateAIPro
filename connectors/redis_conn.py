"""
Redis Connector — uses redis-py.

Treats Redis as a key-value / hash store that can act as SOURCE or TARGET.

Source patterns supported:
  - Hash keys (HGETALL) — each hash becomes one row
  - List keys (LRANGE) — each element becomes one row with a single 'value' column
  - Sorted-set keys (ZRANGE WITHSCORES) — rows with {member, score} columns
  - String keys (GET) — rows with {key, value} columns

Target pattern:
  - Each row dict is stored as a Redis hash: HSET <prefix>:<pk_value> field value ...

ConnectionConfig mapping:
  host      → Redis host (default: localhost)
  port      → Redis port (default: 6379)
  database  → Redis DB index as string (default: "0")
  password  → Redis AUTH password (optional)
  ssl       → bool, use SSL/TLS
  extra_params:
    key_prefix     → key namespace prefix for scan/write (default: "")
    key_pattern    → SCAN pattern filter (default: "*")
    key_type       → "hash" | "list" | "zset" | "string" (default: "hash")
    scan_count     → SCAN COUNT hint per iteration (default: 1000)
    socket_timeout → seconds (default: 10)
    max_connections → connection pool size (default: 20)
    decode_responses → bool (default: True)
"""
from __future__ import annotations

import json
from typing import Any, Iterator, Optional

from loguru import logger

from .base import BaseConnector, ColumnMeta, ConnectionConfig, TableMeta, FullTableMeta


class RedisConnector(BaseConnector):
    """
    Redis connector for DBMigratePro.

    'Tables' in Redis are logical groupings of keys sharing a common prefix/pattern.
    The connector discovers key groups by scanning the keyspace and grouping
    by prefix (the part before the first ':' separator).
    """

    DEFAULT_PORT = 6379

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        self._client = None
        self._pool = None

    # ── Connection ─────────────────────────────────────────────────────────────

    def connect(self) -> None:
        try:
            import redis
        except ImportError:
            raise ImportError("redis-py is required: pip install redis")

        extra = self.config.extra_params or {}
        host  = self.config.host or "localhost"
        port  = int(self.config.port or self.DEFAULT_PORT)
        db    = int(self.config.database or 0)
        pwd   = self.config.password or None
        ssl   = self.config.ssl

        socket_timeout  = float(extra.get("socket_timeout", 10))
        max_connections = int(extra.get("max_connections", 20))
        decode_responses = bool(extra.get("decode_responses", True))

        self._pool = redis.ConnectionPool(
            host=host,
            port=port,
            db=db,
            password=pwd,
            ssl=ssl,
            socket_timeout=socket_timeout,
            socket_connect_timeout=socket_timeout,
            max_connections=max_connections,
            decode_responses=decode_responses,
        )
        self._client = redis.Redis(connection_pool=self._pool)
        # Ping to verify connection
        self._client.ping()
        logger.info(f"[Redis] Connected: {host}:{port}/{db}")

    def disconnect(self) -> None:
        if self._client:
            self._client.close()
            self._client = None
        if self._pool:
            self._pool.disconnect()
            self._pool = None
        logger.debug("[Redis] Disconnected")

    # ── Query helpers ──────────────────────────────────────────────────────────

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        """
        For Redis, sql is interpreted as a key name.
        Returns a tuple (key, value) for string keys, or tuple of (field, value)
        pairs for hash keys.
        """
        key = sql.strip()
        key_type = self._client.type(key)
        if key_type == "hash":
            data = self._client.hgetall(key)
            if data:
                items = list(data.items())
                return tuple(v for _, v in items[:1])
        elif key_type == "string":
            val = self._client.get(key)
            return (val,) if val is not None else None
        return None

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        """
        sql is interpreted as a key PATTERN for KEYS command.
        Returns list of (key, value) tuples.
        CAUTION: Uses KEYS — only for small datasets or debugging.
        """
        pattern = sql.strip() or "*"
        keys = self._client.keys(pattern)
        results = []
        for key in keys:
            key_type = self._client.type(key)
            if key_type == "string":
                val = self._client.get(key)
                results.append((key, val))
            elif key_type == "hash":
                data = self._client.hgetall(key)
                results.append(tuple(data.values()))
        return results

    # ── Schema introspection ───────────────────────────────────────────────────

    def list_tables(self, schema: str = "") -> list[str]:
        """
        Discover key 'groups' by SCAN + prefix extraction.
        Groups keys by the portion before the first ':'.
        Returns unique prefixes as pseudo-table names.
        """
        extra = self.config.extra_params or {}
        key_pattern = extra.get("key_pattern", "*")
        scan_count  = int(extra.get("scan_count", 1000))

        prefixes: set[str] = set()
        cursor = 0
        sample_limit = 5000  # scan up to 5000 keys for discovery

        scanned = 0
        while scanned < sample_limit:
            cursor, keys = self._client.scan(cursor=cursor, match=key_pattern, count=scan_count)
            for key in keys:
                k = key if isinstance(key, str) else key.decode("utf-8", errors="replace")
                prefix = k.split(":")[0] if ":" in k else k
                prefixes.add(prefix)
            scanned += len(keys)
            if cursor == 0:
                break

        return sorted(prefixes) if prefixes else ["default"]

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        """
        Infer schema by sampling hash keys with the given prefix.
        Collects all field names across sample_size hashes to build column list.
        """
        extra = self.config.extra_params or {}
        scan_count  = int(extra.get("scan_count", 1000))
        sample_size = int(extra.get("schema_sample_size", 100))
        pattern = f"{table}:*" if table != "default" else "*"

        sampled_keys: list[str] = []
        cursor = 0
        while len(sampled_keys) < sample_size:
            cursor, keys = self._client.scan(cursor=cursor, match=pattern, count=scan_count)
            sampled_keys.extend(
                k if isinstance(k, str) else k.decode("utf-8", errors="replace")
                for k in keys
            )
            if cursor == 0:
                break

        sampled_keys = sampled_keys[:sample_size]

        # Collect field names and infer types from sampled hashes
        field_types: dict[str, str] = {}
        for key in sampled_keys:
            key_type = self._client.type(key)
            if key_type == "hash":
                data = self._client.hgetall(key)
                for field, val in data.items():
                    if field not in field_types:
                        field_types[field] = self._infer_type(val)

        if not field_types:
            # Fallback: generic key/value schema
            field_types = {"key": "TEXT", "value": "TEXT"}

        columns = [
            ColumnMeta(
                name=fname,
                data_type=ftype,
                nullable=True,
                precision=None,
                scale=None,
                length=None,
                is_primary_key=False,
            )
            for fname, ftype in field_types.items()
        ]

        # Approximate key count
        dbsize = self._client.dbsize()

        return TableMeta(
            schema=schema or "redis",
            name=table,
            row_count=dbsize,
            size_bytes=0,  # Redis does not expose per-prefix size easily
            columns=columns,
        )

    def get_full_table_meta(self, schema: str, table: str) -> FullTableMeta:
        base = self.get_table_meta(schema, table)
        return FullTableMeta(
            schema=base.schema,
            name=base.name,
            row_count=base.row_count,
            size_bytes=base.size_bytes,
            columns=base.columns,
        )

    # ── Data streaming ─────────────────────────────────────────────────────────

    def stream_rows(
        self,
        table: str,
        where: str = "",
        columns: Optional[list[str]] = None,
        batch_size: int = 10_000,
        order_by: str = "",
    ) -> Iterator[list[tuple]]:
        """
        Stream rows via SCAN + per-key retrieval.

        For hash keys (most common): yields batches of value-tuples using HGETALL.
        For list keys: yields each element as a single-value tuple.
        For sorted-set keys: yields (member, score) tuples.
        For string keys: yields (key, value) tuples.

        The 'table' argument is the key prefix (or exact key for non-hash types).
        'where' is currently ignored (Redis has no server-side filtering).
        """
        extra = self.config.extra_params or {}
        key_type_hint = extra.get("key_type", "hash").lower()
        scan_count    = int(extra.get("scan_count", 1000))
        pattern       = f"{table}:*" if table != "default" else "*"

        batch: list[tuple] = []
        cursor = 0

        while True:
            cursor, keys = self._client.scan(cursor=cursor, match=pattern, count=scan_count)

            for key in keys:
                k = key if isinstance(key, str) else key.decode("utf-8", errors="replace")
                actual_type = self._client.type(k)

                row: Optional[tuple] = None

                if actual_type == "hash" or key_type_hint == "hash":
                    data = self._client.hgetall(k)
                    if data:
                        if columns:
                            row = tuple(data.get(c, None) for c in columns)
                        else:
                            row = tuple(data.values())

                elif actual_type == "list" or key_type_hint == "list":
                    elements = self._client.lrange(k, 0, -1)
                    for elem in elements:
                        batch.append((k, elem))
                        if len(batch) >= batch_size:
                            yield batch
                            batch = []
                    continue

                elif actual_type == "zset" or key_type_hint == "zset":
                    members = self._client.zrange(k, 0, -1, withscores=True)
                    for member, score in members:
                        batch.append((k, member, score))
                        if len(batch) >= batch_size:
                            yield batch
                            batch = []
                    continue

                else:  # string
                    val = self._client.get(k)
                    row = (k, val)

                if row is not None:
                    batch.append(row)
                    if len(batch) >= batch_size:
                        yield batch
                        batch = []

            if cursor == 0:
                break

        if batch:
            yield batch

    # ── Bulk load ──────────────────────────────────────────────────────────────

    def bulk_load(
        self,
        table: str,
        schema: str,
        data_iter: Iterator[bytes],
        columns: list[str],
    ) -> int:
        """
        Load rows into Redis as hash sets.
        Each row becomes: HSET <table>:<row_index> col1 val1 col2 val2 ...

        If 'id' or the first column is present, it is used as the key suffix.
        Uses a pipeline for batched round-trips (~10x faster than individual HSET).
        """
        total_rows = 0
        row_idx    = 0

        pipeline = self._client.pipeline(transaction=False)
        PIPE_BATCH = 500  # flush pipeline every N commands

        for chunk in data_iter:
            if not chunk:
                continue
            lines = chunk.decode("utf-8", errors="replace").splitlines()
            for line in lines:
                if not line:
                    continue
                fields = line.split("\t")
                row_dict = {
                    col: (None if v == "\\N" else v)
                    for col, v in zip(columns, fields)
                }

                # Determine Redis key
                key_field = "id" if "id" in row_dict else (columns[0] if columns else None)
                key_suffix = row_dict.get(key_field, row_idx) if key_field else row_idx
                redis_key  = f"{table}:{key_suffix}"

                # Filter out None values (HSET does not accept None)
                hset_mapping = {k: str(v) for k, v in row_dict.items() if v is not None}
                if hset_mapping:
                    pipeline.hset(redis_key, mapping=hset_mapping)

                row_idx    += 1
                total_rows += 1

                if total_rows % PIPE_BATCH == 0:
                    pipeline.execute()
                    pipeline = self._client.pipeline(transaction=False)

        # Flush remaining
        pipeline.execute()
        logger.debug(f"[Redis] Loaded {total_rows:,} rows into prefix '{table}'")
        return total_rows

    # ── Connection test ────────────────────────────────────────────────────────

    def test_connection(self) -> tuple[bool, str]:
        try:
            self.connect()
            info = self._client.info("server")
            version = info.get("redis_version", "unknown")
            dbsize  = self._client.dbsize()
            self.disconnect()
            return True, f"Redis {version} connected. Keys in DB: {dbsize}"
        except Exception as e:
            return False, f"Redis connection failed: {e}"

    # ── Helpers ────────────────────────────────────────────────────────────────

    @staticmethod
    def _infer_type(val: Any) -> str:
        """Heuristically infer a SQL-like type from a Redis string value."""
        if val is None:
            return "TEXT"
        s = str(val).strip()
        # Integer?
        try:
            int(s)
            return "BIGINT"
        except ValueError:
            pass
        # Float?
        try:
            float(s)
            return "DOUBLE PRECISION"
        except ValueError:
            pass
        # JSON?
        if s.startswith(("{", "[")):
            try:
                json.loads(s)
                return "JSONB"
            except Exception:
                pass
        # Boolean?
        if s.lower() in ("true", "false", "1", "0", "yes", "no"):
            return "BOOLEAN"
        return "TEXT"
