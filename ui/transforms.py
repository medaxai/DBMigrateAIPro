"""
Transform Engine — applies data transformations during migration.
Supports: filter rows, rename columns, cast types, add constants, expressions.
Transformations are applied in the Arrow buffer layer (zero-copy where possible).
"""
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

import pyarrow as pa
import pyarrow.compute as pc
from loguru import logger


# ── Transform definitions ─────────────────────────────────────

@dataclass
class FilterTransform:
    """Keep only rows matching a condition."""
    column: str
    operator: str   # eq | ne | gt | lt | gte | lte | contains | not_null | is_null
    value: Any = None

    def apply(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        col = batch.column(self.column)
        mask = {
            "eq":        lambda: pc.equal(col, self.value),
            "ne":        lambda: pc.not_equal(col, self.value),
            "gt":        lambda: pc.greater(col, self.value),
            "lt":        lambda: pc.less(col, self.value),
            "gte":       lambda: pc.greater_equal(col, self.value),
            "lte":       lambda: pc.less_equal(col, self.value),
            "contains":  lambda: pc.match_substring(col, self.value),
            "not_null":  lambda: pc.is_valid(col),
            "is_null":   lambda: pc.is_null(col),
        }.get(self.operator)

        if mask is None:
            logger.warning(f"Unknown filter operator: {self.operator}")
            return batch

        return batch.filter(mask())


@dataclass
class RenameTransform:
    """Rename one or more columns."""
    rename_map: dict[str, str]   # {old_name: new_name}

    def apply(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        new_names = [
            self.rename_map.get(name, name)
            for name in batch.schema.names
        ]
        return batch.rename_columns(new_names)


@dataclass
class CastTransform:
    """Cast a column to a different Arrow type."""
    column: str
    target_type: pa.DataType

    def apply(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        col_idx = batch.schema.get_field_index(self.column)
        if col_idx < 0:
            logger.warning(f"CastTransform: column '{self.column}' not found")
            return batch
        try:
            casted = pc.cast(batch.column(col_idx), self.target_type)
            return batch.set_column(col_idx, self.column, casted)
        except (pa.ArrowInvalid, pa.ArrowNotImplementedError) as e:
            logger.error(f"CastTransform failed for '{self.column}': {e}")
            return batch


@dataclass
class ConstantColumnTransform:
    """Add a new column with a constant value."""
    new_column: str
    value: Any
    arrow_type: pa.DataType = pa.string()

    def apply(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        const_array = pa.array(
            [self.value] * batch.num_rows, type=self.arrow_type
        )
        return batch.append_column(
            pa.field(self.new_column, self.arrow_type), const_array
        )


@dataclass
class DropColumnTransform:
    """Remove columns from the batch (e.g. columns not in target schema)."""
    columns: list[str]

    def apply(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        for col in self.columns:
            idx = batch.schema.get_field_index(col)
            if idx >= 0:
                batch = batch.remove_column(idx)
        return batch


@dataclass
class ExpressionTransform:
    """
    Apply a Python lambda expression to each row.
    For advanced transformations not covered by built-in transforms.
    WARNING: Slower than Arrow compute functions — use sparingly.
    """
    column: str
    expression: str   # Python expression string, e.g. "x.upper()"
    target_type: pa.DataType = pa.string()

    def apply(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        col_idx = batch.schema.get_field_index(self.column)
        if col_idx < 0:
            return batch
        try:
            fn = eval(f"lambda x: {self.expression}")
            col_data = batch.column(col_idx).to_pylist()
            transformed = [
                fn(v) if v is not None else None for v in col_data
            ]
            new_col = pa.array(transformed, type=self.target_type)
            return batch.set_column(col_idx, self.column, new_col)
        except Exception as e:
            logger.error(f"ExpressionTransform error for '{self.column}': {e}")
            return batch


# ── Transform pipeline ────────────────────────────────────────

class TransformPipeline:
    """
    Ordered chain of transforms applied to each Arrow RecordBatch.
    Transformations run in sequence: filter → rename → cast → add columns.
    """

    def __init__(self):
        self._transforms: list = []

    def add(self, transform) -> "TransformPipeline":
        self._transforms.append(transform)
        return self

    def filter(self, column: str, operator: str, value: Any = None) -> "TransformPipeline":
        return self.add(FilterTransform(column, operator, value))

    def rename(self, rename_map: dict[str, str]) -> "TransformPipeline":
        return self.add(RenameTransform(rename_map))

    def cast(self, column: str, target_type: pa.DataType) -> "TransformPipeline":
        return self.add(CastTransform(column, target_type))

    def add_constant(
        self, column: str, value: Any, arrow_type: pa.DataType = pa.string()
    ) -> "TransformPipeline":
        return self.add(ConstantColumnTransform(column, value, arrow_type))

    def drop(self, *columns: str) -> "TransformPipeline":
        return self.add(DropColumnTransform(list(columns)))

    def expression(
        self, column: str, expr: str, target_type: pa.DataType = pa.string()
    ) -> "TransformPipeline":
        return self.add(ExpressionTransform(column, expr, target_type))

    def apply(self, batch: pa.RecordBatch) -> pa.RecordBatch:
        """Apply all transforms in order to a RecordBatch."""
        for t in self._transforms:
            try:
                batch = t.apply(batch)
            except Exception as e:
                logger.error(f"Transform {t.__class__.__name__} failed: {e}")
        return batch

    def apply_to_bytes(self, ipc_bytes: bytes) -> bytes:
        """
        Apply pipeline to LZ4-compressed Arrow IPC bytes.
        Used in the extraction/loading pipeline for inline transformation.
        """
        import lz4.frame
        import io
        import pyarrow.ipc as ipc

        raw = lz4.frame.decompress(ipc_bytes)
        reader = ipc.open_stream(io.BytesIO(raw))
        batch = reader.read_next_batch()

        transformed = self.apply(batch)

        sink = io.BytesIO()
        with ipc.new_stream(sink, transformed.schema) as writer:
            writer.write_batch(transformed)
        return lz4.frame.compress(sink.getvalue(), compression_level=1)

    def is_empty(self) -> bool:
        return len(self._transforms) == 0

    def summary(self) -> list[str]:
        return [f"{t.__class__.__name__}" for t in self._transforms]


# ── Transform builder from column mapping ─────────────────────

def build_pipeline_from_mapping(mapping) -> TransformPipeline:
    """
    Build a TransformPipeline from a TableMapping (column_mapper.py).
    Called by the engine when a table has custom column mappings configured.
    """
    pipeline = TransformPipeline()

    # Collect renames
    rename_map = {}
    cols_to_drop = []

    for cm in mapping.column_mappings:
        if cm.transform == "skip" or not cm.enabled:
            cols_to_drop.append(cm.source_col)
            continue

        if cm.source_col != cm.target_col:
            rename_map[cm.source_col] = cm.target_col

        if cm.transform == "cast" and cm.transform_expr:
            # Parse type string to Arrow type
            arrow_type = _parse_arrow_type(cm.transform_expr)
            if arrow_type:
                pipeline.cast(cm.source_col, arrow_type)

        elif cm.transform == "constant" and cm.transform_expr:
            pipeline.add_constant(cm.source_col, cm.transform_expr)

        elif cm.transform == "filter" and cm.transform_expr:
            # Parse "column op value" from expression
            parts = cm.transform_expr.split(" ", 2)
            if len(parts) == 3:
                pipeline.filter(parts[0], parts[1], parts[2])

    if cols_to_drop:
        pipeline.drop(*cols_to_drop)

    if rename_map:
        pipeline.rename(rename_map)

    return pipeline


def _parse_arrow_type(type_str: str) -> Optional[pa.DataType]:
    """Parse a type string to an Arrow DataType."""
    _MAP = {
        "int32": pa.int32(), "int64": pa.int64(),
        "float32": pa.float32(), "float64": pa.float64(),
        "string": pa.string(), "bool": pa.bool_(),
        "date32": pa.date32(), "timestamp": pa.timestamp("us"),
        "binary": pa.binary(),
    }
    return _MAP.get(type_str.lower().strip())
