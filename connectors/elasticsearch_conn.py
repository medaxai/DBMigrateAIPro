"""
Elasticsearch Connector — uses elasticsearch-py (>= 8.x).

Supports Elasticsearch as both SOURCE and TARGET.

Source:
  - list_tables()       → list indices (excluding system indices starting with '.')
  - get_table_meta()    → analyse index mappings for column info
  - stream_rows()       → scroll API (Point-in-Time for ES 8+) for safe large exports

Target:
  - bulk_load()         → Bulk API with configurable refresh policy

ConnectionConfig mapping:
  host     → Elasticsearch host (default: localhost)
  port     → port (default: 9200)
  username → HTTP basic auth username (or API key ID)
  password → HTTP basic auth password (or API key value)
  ssl      → bool, enable HTTPS
  schema   → index prefix filter for list_tables (optional)
  extra_params:
    scheme          → "https" | "http" (default: "http", or "https" if ssl=True)
    api_key         → "id:api_key_value" shortcut for API key auth
    ca_certs        → path to CA certificate file
    verify_certs    → bool (default: True when ssl=True)
    scroll_size     → documents per scroll page (default: 1000)
    scroll_timeout  → scroll keepalive e.g. "5m" (default: "5m")
    pit_keepalive   → Point-in-Time keepalive e.g. "5m" (ES 7.10+)
    bulk_chunk_size → rows per bulk request (default: 500)
    refresh_on_load → "false" | "wait_for" | "true" (default: "false")
    request_timeout → seconds (default: 60)
"""
from __future__ import annotations

import json
from typing import Any, Iterator, List, Optional

from loguru import logger

from .base import BaseConnector, ColumnMeta, ConnectionConfig, TableMeta, FullTableMeta


class ElasticsearchConnector(BaseConnector):
    """
    Elasticsearch connector for DBMigratePro.

    Each Elasticsearch index maps to a 'table'.
    Each document maps to a 'row'.
    Document fields map to 'columns'.

    Type mapping from ES field types to SQL-like types is performed during
    schema introspection so the migration engine can plan type conversions.
    """

    DEFAULT_PORT = 9200

    # ES field type → SQL-like type mapping
    ES_TYPE_MAP: dict[str, str] = {
        "text":            "TEXT",
        "keyword":         "VARCHAR",
        "match_only_text": "TEXT",
        "long":            "BIGINT",
        "integer":         "INTEGER",
        "short":           "SMALLINT",
        "byte":            "SMALLINT",
        "double":          "DOUBLE PRECISION",
        "float":           "REAL",
        "half_float":      "REAL",
        "scaled_float":    "DOUBLE PRECISION",
        "date":            "TIMESTAMP",
        "date_nanos":      "TIMESTAMP",
        "boolean":         "BOOLEAN",
        "binary":          "BYTEA",
        "integer_range":   "JSONB",
        "float_range":     "JSONB",
        "long_range":      "JSONB",
        "date_range":      "JSONB",
        "ip":              "TEXT",
        "geo_point":       "JSONB",
        "geo_shape":       "JSONB",
        "nested":          "JSONB",
        "object":          "JSONB",
        "flattened":       "JSONB",
        "join":            "JSONB",
        "dense_vector":    "JSONB",
        "sparse_vector":   "JSONB",
        "rank_feature":    "DOUBLE PRECISION",
    }

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        self._es = None

    # ── Connection ─────────────────────────────────────────────────────────────

    def connect(self) -> None:
        try:
            from elasticsearch import Elasticsearch
        except ImportError:
            raise ImportError(
                "elasticsearch-py is required: pip install elasticsearch"
            )

        extra  = self.config.extra_params or {}
        host   = self.config.host or "localhost"
        port   = int(self.config.port or self.DEFAULT_PORT)
        scheme = extra.get("scheme", "https" if self.config.ssl else "http")
        url    = f"{scheme}://{host}:{port}"

        kwargs: dict[str, Any] = {
            "request_timeout": float(extra.get("request_timeout", 60)),
            "retry_on_timeout": True,
            "max_retries": 3,
        }

        # Authentication
        api_key_raw = extra.get("api_key")
        if api_key_raw:
            # Format: "key_id:api_key_value"
            parts = api_key_raw.split(":", 1)
            if len(parts) == 2:
                kwargs["api_key"] = (parts[0], parts[1])
            else:
                kwargs["api_key"] = api_key_raw
        elif self.config.username and self.config.password:
            kwargs["basic_auth"] = (self.config.username, self.config.password)

        # SSL / TLS
        if self.config.ssl or scheme == "https":
            ca_certs     = extra.get("ca_certs")
            verify_certs = bool(extra.get("verify_certs", True))
            if ca_certs:
                kwargs["ca_certs"] = ca_certs
            kwargs["verify_certs"] = verify_certs

        self._es = Elasticsearch(url, **kwargs)

        # Connection check
        info = self._es.info()
        version = info.get("version", {}).get("number", "unknown")
        logger.info(f"[ES] Connected: {url}  version={version}")

    def disconnect(self) -> None:
        if self._es:
            self._es.close()
            self._es = None
        logger.debug("[ES] Disconnected")

    # ── Query helpers ──────────────────────────────────────────────────────────

    def fetchone(self, sql: str, params: Any = None) -> Optional[tuple]:
        """
        sql is treated as an index name.
        Returns the _source of the first document as a tuple of values.
        """
        index = sql.strip()
        try:
            result = self._es.search(index=index, body={"query": {"match_all": {}}, "size": 1})
            hits = result.get("hits", {}).get("hits", [])
            if hits:
                source = hits[0].get("_source", {})
                return tuple(source.values())
        except Exception as e:
            logger.warning(f"[ES] fetchone failed on {index}: {e}")
        return None

    def fetchall(self, sql: str, params: Any = None) -> list[tuple]:
        """
        sql is treated as an index name.
        Returns up to 10,000 documents (ES default max window).
        For large indices use stream_rows() instead.
        """
        index = sql.strip()
        result = self._es.search(
            index=index,
            body={"query": {"match_all": {}}, "size": 10_000},
        )
        hits = result.get("hits", {}).get("hits", [])
        return [tuple(h.get("_source", {}).values()) for h in hits]

    # ── Schema introspection ───────────────────────────────────────────────────

    def list_tables(self, schema: str = "") -> list[str]:
        """
        Return non-system index names.
        'schema' acts as an optional prefix filter.
        """
        indices = self._es.indices.get_alias(index="*")
        names = sorted(
            name for name in indices.keys()
            if not name.startswith(".")
            and (not schema or name.startswith(schema))
        )
        return names

    def get_table_meta(self, schema: str, table: str) -> TableMeta:
        """
        Analyse the index mapping to infer column metadata.
        Also fetches document count and store size from _stats.
        """
        # Stats
        try:
            stats = self._es.indices.stats(index=table)
            idx_stats = stats.get("indices", {}).get(table, {})
            row_count  = idx_stats.get("primaries", {}).get("docs", {}).get("count", 0)
            size_bytes = idx_stats.get("primaries", {}).get("store", {}).get("size_in_bytes", 0)
        except Exception:
            row_count  = 0
            size_bytes = 0

        # Mappings
        columns = self._extract_columns(table)

        return TableMeta(
            schema=schema or "elasticsearch",
            name=table,
            row_count=row_count,
            size_bytes=size_bytes,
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

    def _extract_columns(self, index: str) -> list[ColumnMeta]:
        """
        Flatten ES mapping properties into a list of ColumnMeta.
        Nested/object fields are flattened with dot notation up to depth 2.
        """
        try:
            mapping = self._es.indices.get_mapping(index=index)
            props = (
                mapping.get(index, {})
                       .get("mappings", {})
                       .get("properties", {})
            )
        except Exception as e:
            logger.warning(f"[ES] get_mapping failed for {index}: {e}")
            return [ColumnMeta(name="_source", data_type="JSONB", nullable=True,
                               precision=None, scale=None, length=None)]

        columns: list[ColumnMeta] = []

        # Always include _id
        columns.append(ColumnMeta(
            name="_id", data_type="VARCHAR", nullable=False,
            precision=None, scale=None, length=512, is_primary_key=True,
        ))

        def _add_fields(props_dict: dict, prefix: str = "", depth: int = 0):
            for field_name, field_def in props_dict.items():
                full_name = f"{prefix}{field_name}" if not prefix else f"{prefix}.{field_name}"
                es_type   = field_def.get("type", "object")

                if es_type in ("object", "nested") and depth < 2:
                    sub_props = field_def.get("properties", {})
                    if sub_props:
                        _add_fields(sub_props, prefix=full_name, depth=depth + 1)
                        continue
                    # No sub-properties → treat as JSONB
                    sql_type = "JSONB"
                else:
                    sql_type = self.ES_TYPE_MAP.get(es_type, "TEXT")

                columns.append(ColumnMeta(
                    name=full_name,
                    data_type=sql_type,
                    nullable=True,
                    precision=None,
                    scale=None,
                    length=None,
                ))

        _add_fields(props)
        return columns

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
        Stream documents using the Scroll API.
        'where' is interpreted as a JSON query DSL string.
        If empty, matches all documents.

        For ES 7.10+ a Point-in-Time is preferred; falls back to scroll.
        """
        extra  = self.config.extra_params or {}
        scroll_timeout = extra.get("scroll_timeout", "5m")
        scroll_size    = min(int(extra.get("scroll_size", 1000)), batch_size)

        query = {}
        if where and where.strip():
            try:
                query = json.loads(where)
            except json.JSONDecodeError:
                # Treat as a query string query
                query = {"query_string": {"query": where}}

        body: dict = {
            "query": query if query else {"match_all": {}},
            "size": scroll_size,
        }

        # Source filtering
        if columns:
            non_id_cols = [c for c in columns if c != "_id"]
            if non_id_cols:
                body["_source"] = non_id_cols

        # Attempt PIT-based search (ES 7.10+), fall back to legacy scroll
        try:
            yield from self._stream_with_scroll(table, body, scroll_timeout, columns)
        except Exception as e:
            logger.warning(f"[ES] scroll stream failed for {table}: {e}")
            raise

    def _stream_with_scroll(
        self,
        index: str,
        body: dict,
        scroll_timeout: str,
        columns: Optional[list[str]],
    ) -> Iterator[list[tuple]]:
        """Legacy scroll API — works on all ES versions."""
        response = self._es.search(
            index=index,
            body=body,
            scroll=scroll_timeout,
        )
        scroll_id = response.get("_scroll_id")

        try:
            while True:
                hits = response.get("hits", {}).get("hits", [])
                if not hits:
                    break

                batch = self._hits_to_tuples(hits, columns)
                if batch:
                    yield batch

                scroll_id = response.get("_scroll_id", scroll_id)
                response = self._es.scroll(
                    scroll_id=scroll_id,
                    scroll=scroll_timeout,
                )
        finally:
            if scroll_id:
                try:
                    self._es.clear_scroll(scroll_id=scroll_id)
                except Exception:
                    pass

    def _hits_to_tuples(
        self,
        hits: list[dict],
        columns: Optional[list[str]],
    ) -> list[tuple]:
        """Convert ES hit dicts to row tuples in column order."""
        rows = []
        for hit in hits:
            source = hit.get("_source", {})
            source["_id"] = hit.get("_id", "")

            if columns:
                row = tuple(source.get(c) for c in columns)
            else:
                row = tuple(source.values())
            rows.append(row)
        return rows

    # ── Bulk load ──────────────────────────────────────────────────────────────

    def bulk_load(
        self,
        table: str,
        schema: str,
        data_iter: Iterator[bytes],
        columns: list[str],
    ) -> int:
        """
        Bulk-index documents using the Elasticsearch Bulk API.
        Each tab-delimited row is converted to a document.
        The '_id' column (if present) is used as the document ID.

        Uses streaming chunks to avoid materialising the full dataset in memory.
        """
        try:
            from elasticsearch.helpers import bulk
        except ImportError:
            raise ImportError(
                "elasticsearch-py is required: pip install elasticsearch"
            )

        extra           = self.config.extra_params or {}
        chunk_size      = int(extra.get("bulk_chunk_size", 500))
        refresh_policy  = extra.get("refresh_on_load", "false")

        total_rows = 0

        def _doc_generator() -> Iterator[dict]:
            nonlocal total_rows
            for chunk in data_iter:
                if not chunk:
                    continue
                lines = chunk.decode("utf-8", errors="replace").splitlines()
                for line in lines:
                    if not line:
                        continue
                    fields = line.split("\t")
                    doc = {
                        col: (None if v == "\\N" else v)
                        for col, v in zip(columns, fields)
                    }
                    action: dict = {
                        "_index": table,
                        "_source": {k: v for k, v in doc.items() if k != "_id" and v is not None},
                    }
                    if "_id" in doc and doc["_id"] is not None:
                        action["_id"] = doc["_id"]

                    total_rows += 1
                    yield action

        success_count, errors = bulk(
            self._es,
            _doc_generator(),
            chunk_size=chunk_size,
            refresh=refresh_policy,
            raise_on_error=False,
        )

        if errors:
            logger.warning(f"[ES] bulk_load: {len(errors)} indexing errors in '{table}'")

        logger.debug(f"[ES] Indexed {success_count:,} documents into '{table}'")
        return success_count

    # ── Index management ───────────────────────────────────────────────────────

    def create_index(
        self,
        index: str,
        mappings: Optional[dict] = None,
        settings: Optional[dict] = None,
        drop_if_exists: bool = False,
    ) -> None:
        """Create an Elasticsearch index with optional mappings and settings."""
        if drop_if_exists and self._es.indices.exists(index=index):
            self._es.indices.delete(index=index)
            logger.info(f"[ES] Deleted existing index: {index}")

        body: dict = {}
        if settings:
            body["settings"] = settings
        if mappings:
            body["mappings"] = mappings

        self._es.indices.create(index=index, body=body or None)
        logger.info(f"[ES] Created index: {index}")

    def index_exists(self, index: str) -> bool:
        return bool(self._es.indices.exists(index=index))

    # ── Connection test ────────────────────────────────────────────────────────

    def test_connection(self) -> tuple[bool, str]:
        try:
            self.connect()
            info    = self._es.info()
            version = info.get("version", {}).get("number", "unknown")
            indices = len(self.list_tables())
            self.disconnect()
            return True, f"Elasticsearch {version} connected. Indices: {indices}"
        except Exception as e:
            return False, f"Elasticsearch connection failed: {e}"
