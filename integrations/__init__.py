"""
integrations — DBMigrateAIPro connections to outside systems (v1.3).

Currently: Git/GitHub sync for migration projects (version-control the schema,
converted code, and validation proof — not the bulk data).
"""

from __future__ import annotations

from .git_sync import (
    ExportResult,
    PRResult,
    create_pull_request,
    export_project,
    gh_available,
    is_git_repo,
    publish_to_github,
    validation_summary,
)

__all__ = [
    "ExportResult",
    "export_project",
    "is_git_repo",
    "PRResult",
    "create_pull_request",
    "publish_to_github",
    "validation_summary",
    "gh_available",
]
