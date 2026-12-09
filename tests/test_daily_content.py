"""Tests for scripts/daily_content.py (calendar parse, tracker lookup, fallback)."""

from __future__ import annotations

import datetime as _dt
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import daily_content as dc  # noqa: E402


CAL = """
| Date   | Title | Category | Platform |
|--------|-------|----------|----------|
| Jun 7  | What a Migration Assessment Report Should Include | MIGRATION | BOTH |
| Jun 8  | Oracle Triggers in PostgreSQL: Full Migration Guide | ORACLE | BOTH |
| Jun 5  | Stakeholder Communication During a Database Migration | BUSINESS | LI |
"""


class TestCalendarParse:
    def test_parses_rows(self):
        entries = dc.parse_calendar(CAL)
        assert len(entries) == 3
        jun7 = next(e for e in entries if e.day == 7)
        assert jun7.month == 6 and jun7.platform == "BOTH"
        assert "Assessment Report" in jun7.title

    def test_entry_for_date(self):
        e = dc.entry_for(_dt.date(2026, 6, 8), CAL)
        assert e and e.title.startswith("Oracle Triggers")

    def test_entry_for_missing_date(self):
        assert dc.entry_for(_dt.date(2026, 6, 30), CAL) is None


TRACKER = """
## Jun 7 — What a Migration Assessment Report Should Include
**Link:** medaxai.com/blog/x
**Post:**

---

Most assessment reports are full of adjectives. A real one has a number behind every claim.

🔗 medaxai.com/blog/x

#OracleToPostgreSQL #DBMigrateAIPro

---
"""


class TestTrackerLookup:
    def test_finds_post_body(self):
        body = dc.find_tracker_post("What a Migration Assessment Report Should Include", TRACKER)
        assert body is not None
        assert "number behind every claim" in body
        assert body.startswith("Most assessment reports")

    def test_missing_returns_none(self):
        assert dc.find_tracker_post("Some Other Title", TRACKER) is None


class TestFallbackGeneration:
    def test_template_includes_title_and_tags(self):
        e = dc.CalendarEntry(6, 9, "Migrating Oracle Synonyms", "ORACLE", "BOTH")
        post = dc._template_post(e)
        assert "Migrating Oracle Synonyms" in post
        assert "#OracleToPostgreSQL" in post and "medaxai.com/blog" in post


POSTS_TS = """
export const POSTS: BlogPost[] = [
  {
    slug: 'what-a-migration-assessment-report-should-include',
    title: 'What a Migration Assessment Report Should Include',
    date: '2026-06-07',
  },
];
"""


class TestBlogReconciliation:
    """The gap that let the blog fall 27 days behind the calendar.

    The job used to check only whether *today's* article existed, and only
    logged it. A day that slipped was never looked at again.
    """

    def test_slugify_matches_posts_convention(self):
        assert dc.slugify("Oracle Triggers in PostgreSQL: Full Migration Guide") == (
            "oracle-triggers-in-postgresql-full-migration-guide"
        )
        assert dc.slugify("AI & the DBA Role") == "ai-and-the-dba-role"

    def test_blog_exists_by_title(self):
        assert dc.blog_exists("What a Migration Assessment Report Should Include", POSTS_TS)

    def test_blog_exists_falls_back_to_slug(self):
        # Title reworded after publication; the slug is what stayed stable.
        assert dc.blog_exists(
            "What a Migration Assessment Report Should Include", POSTS_TS
        )
        assert not dc.blog_exists("Oracle Triggers in PostgreSQL: Full Migration Guide", POSTS_TS)

    def test_finds_every_owed_article_not_just_today(self):
        missing = dc.missing_blog_posts(
            _dt.date(2026, 6, 30), calendar_text=CAL, posts_text=POSTS_TS
        )
        titles = [e.title for e in missing]
        # Jun 8 is BOTH and unwritten → owed, even though "today" is Jun 30.
        assert "Oracle Triggers in PostgreSQL: Full Migration Guide" in titles
        # Jun 7 is written → not owed. Jun 5 is LI-only → never owed.
        assert "What a Migration Assessment Report Should Include" not in titles
        assert "Stakeholder Communication During a Database Migration" not in titles

    def test_future_entries_are_not_owed_yet(self):
        missing = dc.missing_blog_posts(
            _dt.date(2026, 6, 7), calendar_text=CAL, posts_text=POSTS_TS
        )
        assert missing == []

    def test_day_covered_by_a_different_post_is_not_a_gap(self):
        """Published topics have drifted from the planned ones — the Aug 1-4
        slots ran different articles than the calendar named. A day that has
        *an* article is not a hole, whatever its title."""
        posts = "date: '2026-06-08',\n  slug: 'something-else-entirely',"
        missing = dc.missing_blog_posts(
            _dt.date(2026, 6, 30), calendar_text=CAL, posts_text=posts
        )
        # Jun 8 ran a different article than planned — covered, not owed.
        assert 8 not in {e.day for e in missing}
        # Jun 7 really has nothing, so it stays on the list.
        assert 7 in {e.day for e in missing}

    def test_empty_day_is_a_gap(self):
        missing = dc.missing_blog_posts(
            _dt.date(2026, 6, 30), calendar_text=CAL, posts_text=""
        )
        # Jun 7 and Jun 8 are BOTH with nothing published; Jun 5 is LI-only.
        assert {e.day for e in missing} == {7, 8}

    def test_lookback_window_bounds_the_backlog(self):
        """The far back-catalogue holds entries deliberately never published;
        re-reporting them daily would make this noise instead of a worklist."""
        missing = dc.missing_blog_posts(
            _dt.date(2026, 6, 30), calendar_text=CAL, posts_text="", lookback_days=5
        )
        assert missing == []

    def test_calendar_year_rolls_over_at_month_wrap(self):
        cal = (
            "# MedaxAI Content Calendar — May 2026 → May 2027\n"
            "| Dec 1  | A December Post | AI | BOTH |\n"
            "| Jan 2  | A January Post | AI | BOTH |\n"
        )
        dated = dict((e.title, d) for d, e in dc.calendar_dates(cal))
        assert dated["A December Post"] == _dt.date(2026, 12, 1)
        assert dated["A January Post"] == _dt.date(2027, 1, 2)

    def test_backlog_renders_worklist(self):
        missing = dc.missing_blog_posts(
            _dt.date(2026, 6, 30), calendar_text=CAL, posts_text=POSTS_TS
        )
        out = dc.render_backlog(missing, _dt.date(2026, 6, 30))
        assert "1 article(s) owed" in out
        assert "oracle-triggers-in-postgresql-full-migration-guide" in out
        assert "2026-06-08" in out

    def test_backlog_renders_clear_when_level(self):
        out = dc.render_backlog([], _dt.date(2026, 6, 30))
        assert "0 article(s) owed" in out and "level with the calendar" in out


class TestLLMWiring:
    _E = dc.CalendarEntry(6, 9, "Migrating Oracle Synonyms", "ORACLE", "BOTH")

    def test_llm_post_none_on_rules_floor(self):
        # Default local engine has no GGUF model → rules floor → no LLM draft.
        assert dc._llm_post(self._E) is None

    def test_generate_prefers_llm_when_available(self, monkeypatch):
        monkeypatch.setattr(dc, "_llm_post", lambda e: "LLM-WRITTEN POST #DBMigrateAIPro")
        assert dc.generate_post(self._E) == "LLM-WRITTEN POST #DBMigrateAIPro"

    def test_generate_falls_back_to_template(self, monkeypatch):
        monkeypatch.setattr(dc, "_llm_post", lambda e: None)
        post = dc.generate_post(self._E)
        assert "Migrating Oracle Synonyms" in post and "#OracleToPostgreSQL" in post
