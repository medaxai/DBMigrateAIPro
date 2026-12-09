"""
ai.training — pipeline that turns DBMigrateAIPro's owned assets into a
fine-tuning corpus for the local model.

GPU-free. Produces chat-format JSONL the LoRA/QLoRA training script consumes.
See ``docs/specs/v1.2_dbmigrateai_local_model.md`` for the end-to-end plan.
"""

from __future__ import annotations

from .dataset_builder import (
    SYSTEM_PROMPT,
    TrainingExample,
    build_all_examples,
    build_dataset,
    build_examples,
)

__all__ = [
    "SYSTEM_PROMPT",
    "TrainingExample",
    "build_examples",
    "build_all_examples",
    "build_dataset",
]
