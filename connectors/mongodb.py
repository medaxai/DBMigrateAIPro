"""
MongoDB Connector — Phase 3
Supports MongoDB as both source and target.

Source: streams documents as flattened rows via aggregation cursor
Target: bulk insert via insert_many() in configurable batch sizes

Key design decisions:
  - Documents are flattened one level deep (nested dicts become JSON strings)
  - _id field mapped to _id VARCHAR (stored as string)
  - Arrow schema inferred from first N documents (configurable)
  - bulk_load uses ordered=False for max throughput
"""
from __future__ import annotations

import json
from typing import Any, Iterator

from loguru import logger

from .base import BaseConnector, ConnectionConfig, ColumnMeta, TableMeta


class MongoDBConnector(BaseConnector):
    """
    MongoDB connector.

    ConnectionConfig mapping:
      host     → MongoDB host (default: localhost)
      port     → MongoDB port (default: 27017)
      database → database name
      username → username (optional, leave blank for no-auth)
      password → password
      extra_params:
        auth_source  → authentication database (default: admin)
        replica_set  → replica set name for replication
        tls          → "true" to enable TLS
        schema_sample_size → N documents to sample for schema inference (default: 200)
    """

    DEFAULT_PORT = 27017

    def __init__(self, config: ConnectionConfig):
        super().__init__(config)
        self._client = None
        self._db = None

    # ── Connection ─────────────────────────────────────────────────────────────

    def connect(self):
        try:
            from pymongo import MongoClient
            from pymongo.errors import ConnectionFailure
        except ImportError:
            raise ImportError("pymongo is required: pip install pymongo")

        uri = self._build_uri()
        self._client = MongoClient(
            uri,
            serverSelectionTimeoutMS=10_000,
            connectTimeoutMS=10_000,
        )
        # Force connection check
        self._client.admin.command("ping")
        self._db = self._client[self.config.database]
        logger.info(f"MongoDB connected: {self.config.host}/{self.config.database}")

    def disconnect(self):
        if self._client:
            self._client.close()
            self._client = None
            self._db = None

    def _build_uri(self) -> str:
        host = self.config.host or "localhost"
        port = self.config.port or self.DEFAULT_PORT
        user = self.config.username
        pwd  = self.config.password
        extra = self.config.extra_params or {}

        if user and pwd:
            from urllib.parse import quote_plus
            auth_source = extra.get("auth_source", "admin")
            base = f"mongodb://{quote_plus(user)}:{quote_plus(pwd)}@{host}:{port}"
            base += f"/{self.config.database}?authSource={auth_source}"
        else:
            base = f"mongodb://{host}:{port}/{self.config.database}"

        if extra.get("replica_set"):
            sep = "&" if "?" in base else "?"
            base += f"{sep}replicaSet={extra['replica_set']}"
        if extra.get("tls", "").lower() == "true":
            sep = "&" if "?" in base else "?"
            base += f"{sep}tls=true"

        return base

    # ── Schema inference ───────────────────────────────────────────────────────

    def list_tables(self) -> list[str]:
        """Return collection names (MongoDB equivalent of tables)."""
        return self._db.list_collection_names()

    def get_table_meta(self, collection_name: str) -> TableMeta:
        """
        Infer schema by sampling N documents from the collection.
        MongoDB is schemaless so this is a best-effort inference.
        """
        sample_size = int((self.config.extra_params or {}).get("schema_sample_size", 200))
        collection = self._db[collection_name]

        # Sample documents
        docs = list(collection.aggregate([{"$sample": {"size": sample_size}}]))
        if not docs:
            # Empty collection
            return TableMeta(
                table_name=collection_name,
                columns=[ColumnMeta(name="_id", db_type="VARCHAR", nullable=False)],
                row_count=0,
                size_bytes=0,
            )

        # Infer columns from union of all sampled doc keys
        col_types: dict[str, str] = {}
        for doc in docs:
            for key, val in self._flatten_doc(doc).items():
                if key not in col_types:
                    col_types[key] = self._infer_type(val)

        columns = [
            ColumnMeta(
                name=col,
                db_type=col_types[col],
                nullable=(col != "_id"),
            )
            for col in col_types
        ]

        # Estimated row count
        row_count = collection.estimated_document_count()

        # Estimated size
        try:
            stats = self._db.command("collstats", collection_name)
            size_bytes = stats.get("size", 0)
        except Exception:
            size_bytes = 0

        return TableMeta(
            table_name=collection_name,
            columns=columns,
            row_count=row_count,
            size_bytes=size_bytes,
        )

    # ── Read ───────────────────────────────────────────────────────────────────

    def fetchone(self, sql_or_filter: str, *args, **kwargs) -> tuple | None:
        """Not applicable for MongoDB — returns first document as tuple."""
        collection_name = kwargs.get("collection", sql_or_filter)
        doc = self._db[collection_name].find_one()
        if doc is None:
            return None
        flat = self._flatten_doc(doc)
        return tuple(flat.values())

    def fetchall(self, collection_name: str, filter_dict: dict = None, limit: int = 0) -> list:
        collection = self._db[collection_name]
        cursor = collection.find(filter_dict or {})
        if limit:
            cursor = cursor.limit(limit)
        return [tuple(self._flatten_doc(doc).values()) for doc in cursor]

    def stream_rows(
        self,
        collection_name: str,
        where_clause: str = "",   # JSON filter string for MongoDB
        batch_size: int = 10_000,
        order_by: str = "",
    ) -> Iterator[tuple]:
        """
        Stream documents from a MongoDB collection as flat tuples.

        where_clause: JSON string filter, e.g. '{"status": "active"}'
        """
        collection = self._db[collection_name]
        filter_dict = json.loads(where_clause) if where_clause.strip() else {}

        cursor = collection.find(filter_dict).batch_size(batch_size)
        for doc in cursor:
            yield tuple(self._flatten_doc(doc).values())

    # ── Write (bulk_load) ──────────────────────────────────────────────────────

    def bulk_load(
        self,
        collection_name: str,
        data: bytes,                    # tab-delimited CSV bytes (from Arrow pipeline)
        columns: list[str] | None = None,
    ) -> int:
        """
        Bulk-insert rows into a MongoDB collection.

        For MongoDB target, converts tab-delimited rows back to documents
        and uses insert_many(ordered=False) for maximum throughput.
        """
        import io
        collection = self._db[collection_name]

        lines = data.decode("utf-8", errors="replace").splitlines()
        if not lines:
            return 0

        docs = []
        for line in lines:
            if not line.strip():
                continue
            fields = line.split("\t")
            if columns:
                doc = {col: (None if v == "\\N" else v) for col, v in zip(columns, fields)}
            else:
                doc = {f"col_{i}": (None if v == "\\N" else v) for i, v in enumerate(fields)}
            docs.append(doc)

        if docs:
            result = collection.insert_many(docs, ordered=False)
            inserted = len(result.inserted_ids)
            logger.debug(f"MongoDB inserted {inserted} documents into {collection_name}")
            return inserted
        return 0

    def bulk_load_documents(self, collection_name: str, docs: list[dict]) -> int:
        """Insert already-typed documents — the document-target load path.

        Unlike bulk_load() (which decodes tab-delimited strings and loses type
        fidelity), the caller passes native values (int, float, datetime, bytes,
        bool, None, nested dict/list, Decimal128) so BSON types are preserved.
        Uses insert_many(ordered=False) for throughput.

        Resilient to per-document failures: with ordered=False a bad document
        (e.g. a LOB that pushes the row past Mongo's 16 MB BSON limit) does not
        abort the batch — the good documents still land and the inserted count
        reflects reality, so the engine's count validation flags the shortfall
        instead of the whole job crashing.
        """
        if not docs:
            return 0
        collection = self._db[collection_name]
        try:
            result = collection.insert_many(docs, ordered=False)
            inserted = len(result.inserted_ids)
        except Exception as e:
            # BulkWriteError (and friends) carry the count that DID succeed.
            details = getattr(e, "details", None) or {}
            inserted = int(details.get("nInserted", 0))
            n_failed = len(docs) - inserted
            logger.warning(
                f"MongoDB bulk insert into {collection_name}: {inserted} ok, "
                f"{n_failed} document(s) rejected ({type(e).__name__}). "
                f"Count validation will report the shortfall."
            )
        logger.debug(f"MongoDB inserted {inserted} typed documents into {collection_name}")
        return inserted

    def create_collection(self, collection_name: str, drop_if_exists: bool = False):
        """Create a collection (MongoDB creates collections lazily; this is explicit)."""
        if drop_if_exists and collection_name in self._db.list_collection_names():
            self._db[collection_name].drop()
            logger.info(f"Dropped collection: {collection_name}")
        if collection_name not in self._db.list_collection_names():
            self._db.create_collection(collection_name)
            logger.info(f"Created collection: {collection_name}")

    def create_index(self, collection_name: str, fields: list[str], unique: bool = False):
        """Create an index on a collection."""
        from pymongo import ASCENDING
        key_spec = [(f, ASCENDING) for f in fields]
        self._db[collection_name].create_index(key_spec, unique=unique, background=True)
        logger.info(f"Index created on {collection_name}: {fields}")

    def count_documents(self, collection_name: str, filter_dict: dict | None = None) -> int:
        """Exact document count for a collection — used to validate a load."""
        return self._db[collection_name].count_documents(filter_dict or {})

    # ── Embedding support (fold child collections into parent documents) ────────

    def find_raw(self, collection_name: str, filter_dict: dict | None = None) -> list[dict]:
        """Return raw documents (NOT flattened) — the embedding pass needs the
        native nested/typed values to nest one collection inside another."""
        return list(self._db[collection_name].find(filter_dict or {}))

    def update_many_set(self, collection_name: str, filter_dict: dict, set_dict: dict) -> int:
        """$set fields on every matching document. Returns the matched count so
        the caller can detect orphaned rows (no parent to embed into)."""
        result = self._db[collection_name].update_many(filter_dict, {"$set": set_dict})
        return int(getattr(result, "matched_count", 0))

    def drop_collection(self, collection_name: str):
        """Drop a collection — used to remove a child collection once its rows
        have been embedded into the parent."""
        self._db[collection_name].drop()
        logger.info(f"Dropped collection: {collection_name}")

    def delete_documents_by_ids(self, collection_name: str, ids: list) -> int:
        """Delete documents by their _id — used to remove the successfully
        embedded child rows so the kept child collection is left holding only
        the orphans (no duplication between the parent array and the child
        collection). Returns the number deleted."""
        if not ids:
            return 0
        result = self._db[collection_name].delete_many({"_id": {"$in": ids}})
        return int(getattr(result, "deleted_count", 0))

    def test_connection(self) -> tuple[bool, str]:
        try:
            self.connect()
            collections = self.list_tables()
            self.disconnect()
            return True, f"Connected to {self.config.host}/{self.config.database} ({len(collections)} collections)"
        except Exception as e:
            return False, f"Connection failed: {e}"

    # ── DDL (no-op for MongoDB) ────────────────────────────────────────────────

    def create_table_from_ddl(self, ddl: str):
        """MongoDB has no DDL — creates collection with the name extracted from DDL."""
        import re
        m = re.search(r"CREATE\s+TABLE\s+(?:\w+\.)?(\w+)", ddl, re.IGNORECASE)
        if m:
            self.create_collection(m.group(1))

    def table_exists(self, table_name: str) -> bool:
        return table_name in self._db.list_collection_names()

    # ── Helpers ────────────────────────────────────────────────────────────────

    @staticmethod
    def _flatten_doc(doc: dict, max_depth: int = 1) -> dict:
        """
        Flatten one level of nested dicts.
        Deeper nesting → serialized as JSON string.
        """
        flat = {}
        for key, val in doc.items():
            if key == "_id":
                flat["_id"] = str(val)
            elif isinstance(val, dict) and max_depth > 0:
                for subkey, subval in val.items():
                    flat[f"{key}_{subkey}"] = (
                        json.dumps(subval) if isinstance(subval, (dict, list)) else subval
                    )
            elif isinstance(val, list):
                flat[key] = json.dumps(val)
            else:
                flat[key] = val
        return flat

    @staticmethod
    def _infer_type(val: Any) -> str:
        """Map a Python value to an approximate SQL-like type for schema reporting."""
        if val is None:
            return "TEXT"
        if isinstance(val, bool):
            return "BOOLEAN"
        if isinstance(val, int):
            return "BIGINT"
        if isinstance(val, float):
            return "DOUBLE PRECISION"
        if isinstance(val, (dict, list)):
            return "JSONB"
        return "TEXT"
