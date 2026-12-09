"""
Apache Arrow IPC Buffer Manager.
Converts raw DB rows into columnar Arrow RecordBatches for zero-copy
high-speed transfer between extractor and loader workers.
"""
import io
from typing import Any, Iterator

import pyarrow as pa
import pyarrow.ipc as ipc
import lz4.frame


# Default batch size: 200 k rows per Arrow RecordBatch.
# Larger batches = fewer IPC round-trips = higher GB/hr on 1 TB tables.
# The engine's _auto_tune() scales batch_size further based on table size.
DEFAULT_BATCH_ROWS = 200_000


class ArrowBufferManager:
    """
    Converts raw row data → Arrow RecordBatch → LZ4-compressed IPC bytes.
    Loaders decompress and write directly to target using COPY/bulk APIs.
    """

    def __init__(self, schema: pa.Schema, batch_rows: int = DEFAULT_BATCH_ROWS):
        self.schema = schema
        self.batch_rows = batch_rows

    # ──────────────────────────────────────────────
    # Encoding (extractor side)
    # ──────────────────────────────────────────────

    def rows_to_batches(
        self, rows: Iterator[tuple]
    ) -> Iterator[pa.RecordBatch]:
        """Convert an iterator of row tuples into Arrow RecordBatches."""
        buf: list[tuple] = []
        for row in rows:
            buf.append(row)
            if len(buf) >= self.batch_rows:
                yield self._make_batch(buf)
                buf.clear()
        if buf:
            yield self._make_batch(buf)

    def _make_batch(self, rows: list[tuple]) -> pa.RecordBatch:
        """
        Convert a list of row-tuples to an Arrow RecordBatch.

        Handles the common Oracle edge-cases that break vanilla pa.array():
          • decimal.Decimal returned for NUMBER columns
          • datetime / date / time objects for DATE/TIMESTAMP
          • Any other unexpected Python type (falls back to string)

        Uses column *names* (not the schema object) for from_arrays() so that
        type-fallback columns don't cause a schema-mismatch error.
        """
        import decimal as _dec

        if not rows:
            # Empty result — return zero-row batch that matches the schema
            return pa.record_batch(
                {self.schema.field(i).name: pa.array([], type=self.schema.field(i).type)
                 for i in range(len(self.schema))},
                schema=self.schema,
            )

        # Transpose: list-of-rows → list-of-columns
        cols = [list(col) for col in zip(*rows)]
        col_names = [self.schema.field(i).name for i in range(len(self.schema))]
        arrays = []

        for i, field in enumerate(self.schema):
            col_data = cols[i]

            # ── Pre-coerce types that Arrow can't auto-convert ────────
            if pa.types.is_floating(field.type) or pa.types.is_integer(field.type):
                # Oracle NUMBER may come back as decimal.Decimal; convert to float
                col_data = [
                    float(v) if isinstance(v, _dec.Decimal) else v
                    for v in col_data
                ]
            elif pa.types.is_decimal(field.type):
                # Decimal128 target (document fidelity): python-oracledb returns
                # NUMBER(p,s) as float by default, and pa.array(floats, decimal128)
                # raises — which previously dropped the whole column to the string
                # fallback (money landed in MongoDB as "12500.25" strings). Build
                # exact Decimals via Decimal(str(v)) (no binary-float drift),
                # quantized to the field scale, so the values become a lossless
                # BSON Decimal128. PG returns Decimal already — this handles both.
                _q = _dec.Decimal(1).scaleb(-field.type.scale)

                def _to_dec(v, _q=_q):
                    if v is None:
                        return None
                    try:
                        d = v if isinstance(v, _dec.Decimal) else _dec.Decimal(str(v))
                        return d.quantize(_q, rounding=_dec.ROUND_HALF_UP)
                    except (_dec.InvalidOperation, ValueError, TypeError):
                        return v  # let the string fallback preserve a weird value

                col_data = [_to_dec(v) for v in col_data]

            # ── Primary attempt: Arrow native conversion ──────────────
            try:
                arrays.append(pa.array(col_data, type=field.type))
                continue
            except (pa.ArrowInvalid, pa.ArrowTypeError, TypeError):
                pass

            # ── Numeric secondary: stringify then cast ────────────────
            if pa.types.is_floating(field.type) or pa.types.is_integer(field.type):
                try:
                    arrays.append(pa.array(
                        [float(v) if v is not None else None for v in col_data],
                        type=field.type,
                    ))
                    continue
                except Exception:
                    pass

            # ── Ultimate fallback: store as string ────────────────────
            # Use col_name not schema to avoid type-conflict in from_arrays
            arrays.append(pa.array(
                [str(v) if v is not None else None for v in col_data],
                type=pa.string(),
            ))

        # Build batch using names only — avoids raising on any string-fallback columns
        return pa.RecordBatch.from_arrays(arrays, names=col_names)

    def batch_to_ipc_bytes(self, batch: pa.RecordBatch) -> bytes:
        """Serialize a RecordBatch to IPC bytes, then LZ4-compress."""
        sink = io.BytesIO()
        with ipc.new_stream(sink, batch.schema) as writer:
            writer.write_batch(batch)
        raw = sink.getvalue()
        return lz4.frame.compress(raw, compression_level=1)  # level 1 = max speed

    # ──────────────────────────────────────────────
    # Decoding (loader side)
    # ──────────────────────────────────────────────

    def ipc_bytes_to_batch(self, data: bytes) -> pa.RecordBatch:
        """Decompress and deserialize IPC bytes back to a RecordBatch."""
        raw = lz4.frame.decompress(data)
        reader = ipc.open_stream(io.BytesIO(raw))
        return reader.read_next_batch()

    def batch_to_rows(self, batch: pa.RecordBatch) -> Iterator[tuple]:
        """Convert an Arrow RecordBatch back to row tuples (for INSERT fallback)."""
        columns = [col.to_pylist() for col in batch.columns]
        for row in zip(*columns):
            yield row

    def batch_to_csv_bytes(self, batch: pa.RecordBatch) -> bytes:
        """
        Serialise a RecordBatch to PostgreSQL COPY text-format bytes.

        Format: tab-delimited, one row per line, NULL → \\N.
        Special chars inside field values are backslash-escaped per the
        PostgreSQL COPY text-protocol spec (\\\\, \\n, \\r, \\t).

        Handles every Python type that Oracle / Arrow may produce:
          int / float / bool → plain string
          decimal.Decimal    → plain string (no scientific notation)
          datetime / date / time → ISO string PostgreSQL accepts
          bytes (BYTEA)      → \\x<hex>  (PostgreSQL hex escape)
          everything else    → str() with special-char escaping
        """
        import decimal as _dec
        import datetime as _dt

        # Backslash escaping for text values (applied AFTER type conversion)
        _ESCAPE = str.maketrans({
            "\\": "\\\\",
            "\n": "\\n",
            "\r": "\\r",
            "\t": "\\t",
        })

        def _fmt(v) -> str:
            if v is None:
                return "\\N"
            # bool must come before int (bool is a subclass of int in Python)
            if isinstance(v, bool):
                return "TRUE" if v else "FALSE"
            if isinstance(v, int):
                return str(v)
            if isinstance(v, float):
                # Guard against nan/inf which PostgreSQL won't accept as NUMERIC
                import math
                if math.isnan(v) or math.isinf(v):
                    from core.flash_pipe import _float_special
                    return _float_special(v)
                return repr(v)          # repr gives full precision, e.g. 1.5 not 1.4999...
            if isinstance(v, _dec.Decimal):
                return str(v)           # always decimal notation, no 'E+nn'
            # Dates, time zones and intervals: one formatter for both paths.
            from core.flash_pipe import fmt_temporal
            t = fmt_temporal(v)
            if t is not None:
                return t
            if isinstance(v, bytes):
                return "\\x" + v.hex()  # PostgreSQL bytea hex format
            # Generic: stringify then escape special chars
            return str(v).translate(_ESCAPE)

        columns = [col.to_pylist() for col in batch.columns]
        lines: list[str] = []
        for row in zip(*columns):
            lines.append("\t".join(_fmt(v) for v in row))

        return ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")

    # ──────────────────────────────────────────────
    # Schema helpers
    # ──────────────────────────────────────────────

    @staticmethod
    def infer_schema_from_cursor(cursor_description: list) -> pa.Schema:
        """
        Build an Arrow schema from a DB-API2 cursor.description.
        cursor.description items: (name, type_code, display_size, internal_size,
                                    precision, scale, null_ok)
        """
        import pyarrow as pa

        # DB type_code → Arrow type heuristic
        # Real connector overrides this with exact type mapping
        TYPE_MAP = {
            1: pa.string(),        # VARCHAR / string types
            2: pa.float64(),       # NUMERIC / NUMBER
            3: pa.int64(),         # INTEGER
            4: pa.float32(),       # FLOAT
            5: pa.float64(),       # DOUBLE
            8: pa.float64(),       # DOUBLE PRECISION
            10: pa.date32(),       # DATE
            11: pa.timestamp("us"),# DATETIME
            12: pa.string(),       # VARCHAR
        }

        fields = []
        for col in cursor_description:
            name = col[0]
            type_code = col[1]
            arrow_type = TYPE_MAP.get(type_code, pa.string())
            fields.append(pa.field(name, arrow_type, nullable=True))
        return pa.schema(fields)

    @staticmethod
    def build_schema(columns: list[tuple[str, pa.DataType]]) -> pa.Schema:
        """Build schema from list of (name, arrow_type) tuples."""
        return pa.schema([pa.field(name, dtype) for name, dtype in columns])
