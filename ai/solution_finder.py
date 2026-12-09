"""
SolutionFinder — Internet-connected migration solution search.

Searches StackOverflow, PostgreSQL docs, Oracle docs, and DBA forums
for solutions to migration errors that the built-in AutoFixer cannot
resolve. Used only at EXPERT intelligence level.

Gracefully degrades: all network failures return an empty result list.
"""

from __future__ import annotations

import hashlib
import json
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Tuple

from loguru import logger

from .issue_registry import IssueType, MigrationIssue


# ── Data models ──────────────────────────────────────────────────────────────

@dataclass
class SolutionStep:
    """One step within a suggested fix."""
    description: str
    sql_command: Optional[str] = None
    config_change: Optional[Dict[str, Any]] = None


@dataclass
class SolutionResult:
    """A solution found online."""
    source_url:            str
    source_name:           str      # "StackOverflow", "PostgreSQL Docs", etc.
    title:                 str
    relevance_score:       float    # 0.0–1.0
    steps:                 List[SolutionStep] = field(default_factory=list)
    applicable_issue_types: List[IssueType] = field(default_factory=list)
    snippet:               str = ""    # Short excerpt
    fetched_at:            Optional[datetime] = None

    def to_dict(self) -> dict:
        return {
            "source_url": self.source_url,
            "source_name": self.source_name,
            "title": self.title,
            "relevance_score": round(self.relevance_score, 3),
            "steps": [{"description": s.description, "sql": s.sql_command} for s in self.steps],
            "snippet": self.snippet[:200],
        }


# ── Query templates per issue type ───────────────────────────────────────────

_QUERY_TEMPLATES: Dict[IssueType, str] = {
    IssueType.NULL_CONSTRAINT:        "{src} to {tgt} migration NOT NULL constraint violation",
    IssueType.DATA_TRUNCATION:        "{src} to {tgt} migration data truncation string too long",
    IssueType.TYPE_MISMATCH:          "{src} to {tgt} migration type mismatch cast error",
    IssueType.NUMBER_OVERFLOW:        "{src} to {tgt} migration numeric overflow out of range",
    IssueType.ENCODING_ERROR:         "{src} to {tgt} migration encoding UTF-8 invalid byte",
    IssueType.INVALID_DATE:           "{src} to {tgt} migration invalid date timestamp",
    IssueType.DUPLICATE_KEY:          "{src} to {tgt} migration duplicate key unique constraint",
    IssueType.LOB_CONVERSION:         "{src} to {tgt} migration LOB CLOB BLOB conversion error",
    IssueType.SPATIAL_TYPE:           "{src} to {tgt} migration SDO_GEOMETRY PostGIS spatial",
    IssueType.JSON_PARSE_ERROR:       "{src} to {tgt} migration JSON parse error",
    IssueType.TABLE_NOT_FOUND:        "{src} to {tgt} migration table does not exist",
    IssueType.SCHEMA_NOT_FOUND:       "{src} to {tgt} migration schema does not exist",
    IssueType.FOREIGN_KEY_VIOLATION:  "{src} to {tgt} migration foreign key violation order",
    IssueType.CHECK_CONSTRAINT:       "{src} to {tgt} migration check constraint violation",
    IssueType.OUT_OF_MEMORY:          "{src} to {tgt} migration out of memory batch size",
    IssueType.QUERY_TIMEOUT:          "{src} to {tgt} migration query timeout lock wait",
    IssueType.CONNECTION_LOST:        "{src} to {tgt} migration connection lost reset pipe",
    IssueType.TOO_MANY_CONNECTIONS:   "{src} to {tgt} migration too many connections pool",
    IssueType.INSUFFICIENT_PRIVILEGES: "{src} to {tgt} migration permission denied privilege",
    IssueType.OBJECT_LOCKED:          "{src} to {tgt} migration deadlock lock contention",
}


# ── SolutionFinder ───────────────────────────────────────────────────────────

class SolutionFinder:
    """Search online resources for migration error solutions.

    Parameters
    ----------
    timeout : float
        HTTP request timeout in seconds.
    max_results : int
        Maximum results to return per search.
    cache_ttl : int
        Cache time-to-live in seconds (default 1 hour).
    """

    _STACKOVERFLOW_API = "https://api.stackexchange.com/2.3/search/advanced"
    _DBA_SE_API = "https://api.stackexchange.com/2.3/search/advanced"

    def __init__(
        self,
        timeout: float = 10.0,
        max_results: int = 5,
        cache_ttl: int = 3600,
    ):
        self._timeout = timeout
        self._max_results = max_results
        self._cache_ttl = cache_ttl
        self._cache: Dict[str, Tuple[float, List[SolutionResult]]] = {}

    # ── Public API ───────────────────────────────────────────────────────

    def search(
        self,
        issue: MigrationIssue,
        source_db: str = "",
        target_db: str = "",
    ) -> List[SolutionResult]:
        """Search online for solutions to an issue.

        Returns results sorted by relevance_score descending.
        Returns empty list on any network failure.
        """
        cache_key = self._cache_key(issue)
        cached = self._check_cache(cache_key)
        if cached is not None:
            return cached

        query = self._build_query(issue, source_db, target_db)
        if not query:
            return []

        results: List[SolutionResult] = []

        # Search StackOverflow
        so_results = self._search_stackoverflow(query, "stackoverflow")
        results.extend(so_results)

        # Search DBA StackExchange
        dba_results = self._search_stackoverflow(query, "dba")
        results.extend(dba_results)

        # Rank and deduplicate
        results = self._rank_results(results, issue)
        results = results[: self._max_results]

        # Cache
        self._cache[cache_key] = (time.time(), results)

        logger.info(
            f"[SolutionFinder] Found {len(results)} result(s) for "
            f"{issue.issue_type.name} ({source_db}→{target_db})"
        )
        return results

    def clear_cache(self):
        """Clear the in-memory result cache."""
        self._cache.clear()

    # ── Query building ───────────────────────────────────────────────────

    def _build_query(self, issue: MigrationIssue, src: str, tgt: str) -> str:
        """Build a search query from the issue details."""
        template = _QUERY_TEMPLATES.get(issue.issue_type, "")
        if template:
            query = template.format(
                src=src or "database",
                tgt=tgt or "database",
            )
        else:
            # Fallback: use the raw error snippet
            query = f"database migration {issue.issue_type.name} error"

        # Append the first meaningful fragment of the raw error (ORA codes, etc.)
        error_snippet = self._extract_error_code(issue.raw_error)
        if error_snippet:
            query = f"{error_snippet} {query}"

        return query.strip()

    def _extract_error_code(self, raw: str) -> str:
        """Extract Oracle/PG/MySQL error codes from raw error text."""
        # ORA-NNNNN
        m = re.search(r"ORA-\d{5}", raw)
        if m:
            return m.group(0)
        # PostgreSQL SQLSTATE
        m = re.search(r"SQLSTATE\[([A-Z0-9]{5})\]", raw)
        if m:
            return f"SQLSTATE {m.group(1)}"
        # MySQL error code
        m = re.search(r"MySQL.*?(\d{4})", raw)
        if m:
            return f"MySQL error {m.group(1)}"
        return ""

    # ── StackOverflow / StackExchange search ─────────────────────────────

    def _search_stackoverflow(
        self, query: str, site: str = "stackoverflow"
    ) -> List[SolutionResult]:
        """Search StackOverflow or DBA StackExchange."""
        params = {
            "order": "desc",
            "sort": "relevance",
            "q": query,
            "site": site,
            "pagesize": min(self._max_results, 5),
            "filter": "default",
        }
        if site == "stackoverflow":
            params["tagged"] = "database-migration"

        url = f"{self._STACKOVERFLOW_API}?{urllib.parse.urlencode(params)}"

        try:
            req = urllib.request.Request(
                url,
                headers={"Accept-Encoding": "gzip", "User-Agent": "DBMigratePro/1.0"},
            )
            with urllib.request.urlopen(req, timeout=self._timeout) as resp:
                # Handle gzip
                data = resp.read()
                if resp.headers.get("Content-Encoding") == "gzip":
                    import gzip
                    data = gzip.decompress(data)
                body = json.loads(data)
        except Exception as exc:
            logger.debug(f"[SolutionFinder] {site} search failed: {exc}")
            return []

        results = []
        for item in body.get("items", []):
            title = item.get("title", "")
            link = item.get("link", "")
            score = item.get("score", 0)
            answer_count = item.get("answer_count", 0)
            is_answered = item.get("is_answered", False)

            # Compute relevance score (0–1)
            relevance = min(1.0, (
                0.3 * min(score / 50, 1.0) +
                0.3 * min(answer_count / 5, 1.0) +
                0.2 * (1.0 if is_answered else 0.0) +
                0.2  # base relevance for being a result
            ))

            tags = item.get("tags", [])
            snippet = ", ".join(tags[:5]) if tags else ""

            source_name = "StackOverflow" if site == "stackoverflow" else "DBA StackExchange"
            results.append(SolutionResult(
                source_url=link,
                source_name=source_name,
                title=self._decode_html(title),
                relevance_score=round(relevance, 3),
                snippet=snippet,
                fetched_at=datetime.now(),
                applicable_issue_types=[],
            ))

        return results

    # ── Ranking ──────────────────────────────────────────────────────────

    def _rank_results(
        self, results: List[SolutionResult], issue: MigrationIssue
    ) -> List[SolutionResult]:
        """Re-rank results by relevance to the specific issue."""
        issue_keywords = {
            issue.issue_type.name.lower(),
            (issue.table or "").lower(),
        }
        # Add words from the error message
        for word in re.findall(r"\w+", issue.message.lower()):
            if len(word) > 3:
                issue_keywords.add(word)

        for r in results:
            title_words = set(re.findall(r"\w+", r.title.lower()))
            overlap = len(issue_keywords & title_words)
            # Boost score by keyword overlap
            boost = min(0.3, overlap * 0.05)
            r.relevance_score = min(1.0, r.relevance_score + boost)

        results.sort(key=lambda r: -r.relevance_score)
        return results

    # ── Cache ────────────────────────────────────────────────────────────

    def _cache_key(self, issue: MigrationIssue) -> str:
        raw_hash = hashlib.md5(issue.raw_error.encode("utf-8", "replace")).hexdigest()[:10]
        return f"{issue.issue_type.name}:{raw_hash}"

    def _check_cache(self, key: str) -> Optional[List[SolutionResult]]:
        entry = self._cache.get(key)
        if entry is None:
            return None
        ts, results = entry
        if time.time() - ts > self._cache_ttl:
            del self._cache[key]
            return None
        return results

    # ── Utilities ────────────────────────────────────────────────────────

    @staticmethod
    def _decode_html(text: str) -> str:
        """Decode common HTML entities."""
        import html
        return html.unescape(text)
