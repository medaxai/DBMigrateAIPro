"""Extract the PostgreSQL manual (PDF) into a knowledge-base corpus.

    python scripts/ingest_pg_docs.py <postgresql-NN-A4.pdf> [--out ai/copilot/corpus/postgresql.jsonl.gz]

The PostgreSQL documentation is distributed under the PostgreSQL License
(copyright The PostgreSQL Global Development Group), which permits copying
and redistribution with the notice — kept on every record.

Only the parts that matter for an Oracle → PostgreSQL conversion are taken
(SQL language, PL/pgSQL, triggers, SQL command reference, error codes,
date/time, supplied extensions, limits). Each record is one section of the
manual: {id, version, section, title, page, text}, cut at the section
boundaries given by the PDF outline.
"""
from __future__ import annotations

import argparse
import gzip
import json
import re
import sys
from pathlib import Path

NOTICE = "PostgreSQL Documentation, (c) The PostgreSQL Global Development Group, PostgreSQL License."

#: Top-level outline titles whose sections are kept (prefix match).
KEEP = (
    "Chapter 4. SQL Syntax", "Chapter 5. Data Definition", "Chapter 6. Data Manipulation",
    "Chapter 7. Queries", "Chapter 8. Data Types", "Chapter 9. Functions and Operators",
    "Chapter 10. Type Conversion", "Chapter 11. Indexes", "Chapter 13. Concurrency Control",
    "Chapter 14. Performance Tips", "Chapter 37. Triggers", "Chapter 38. Event Triggers",
    "Chapter 41. PL/pgSQL", "SQL Commands", "Appendix A. PostgreSQL Error Codes",
    "Appendix B. Date/Time Support", "Appendix F. Additional Supplied Modules",
    "Appendix K. PostgreSQL Limits", "Appendix O. Obsolete or Renamed Features",
)


def _outline(reader):
    out = []

    def walk(items, depth, top):
        for x in items:
            if isinstance(x, list):
                walk(x, depth + 1, top)
                continue
            try:
                page = reader.get_destination_page_number(x)
            except Exception:
                continue
            # the outline uses non-breaking spaces ("Chapter\xa04.\xa0SQL Syntax")
            title = " ".join(str(x.title).split())
            t = top if depth > 1 else title
            out.append((depth, title, page, t if depth > 1 else title))
            if depth <= 1:
                top = title
    # depth 0 = parts, 1 = chapters/reference groups, 2+ = sections
    walk(reader.outline, 0, "")
    return out


def _clean(text: str) -> str:
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


def extract(pdf_path: str):
    import PyPDF2
    reader = PyPDF2.PdfReader(pdf_path)
    version = "unknown"
    first = reader.pages[0].extract_text() or ""
    vm = re.search(r"PostgreSQL\s+(\d+(?:\.\d+)?)", first)
    if vm:
        version = vm.group(1)
    entries = _outline(reader)
    # chapter (depth 1) each entry belongs to
    chapter, tagged = "", []
    for depth, title, page, _ in entries:
        if depth <= 1:
            chapter = title
        tagged.append((depth, title, page, chapter))
    pages_cache: dict = {}

    def page_text(i):
        if i not in pages_cache:
            pages_cache[i] = reader.pages[i].extract_text() or ""
        return pages_cache[i]

    records, used_ids, parents = [], set(), {}
    for idx, (depth, title, page, chapter) in enumerate(tagged):
        parents[depth] = title
        if depth < 2 and not (depth == 1 and title.startswith(("Appendix K", "Appendix A"))):
            continue
        if not chapter.startswith(KEEP):
            continue
        # the section ends where the NEXT outline entry starts (a sub-section
        # is its own record — a parent holding its children's text too would
        # be retrieved twice)
        end_page = len(reader.pages) - 1
        nxt_title = None
        if idx + 1 < len(tagged):
            _, nxt_title, end_page, _ = tagged[idx + 1]
        end_page = min(end_page, page + 25)              # guard against runaway sections
        text = "\n".join(page_text(p) for p in range(page, end_page + 1))
        def title_pattern(t: str) -> str:
            # the section title as printed: words separated by any whitespace
            # (the PDF text breaks lines and doubles spaces freely)
            return r"\s*".join(re.escape(w) for w in t.split()[:8])
        m = re.search(title_pattern(title), text)
        if m:
            text = text[m.start():]
        if nxt_title:
            m2 = re.search(title_pattern(nxt_title), text[len(title):])
            if m2:
                text = text[:len(title) + m2.start()]
        text = _clean(text)
        if len(text) < 80:
            continue
        sec = re.match(r"([A-Z]?\.?\d+(?:\.\d+)*)\.?\s", title)
        # Un-numbered sub-entries ("Description", "Examples" under every SQL
        # command) are named after their parent: "CREATE FUNCTION — Examples".
        shown = title if sec or depth <= 2 else f"{parents.get(depth - 1, '')} — {title}"
        base = f"pg{version.split('.')[0]}:" + (sec.group(1) if sec else re.sub(r"\W+", "_", shown)[:80])
        rid, n = base, 2
        while rid in used_ids:
            rid, n = f"{base}#{n}", n + 1
        used_ids.add(rid)
        records.append({
            "id": rid,
            "version": version, "section": shown, "chapter": chapter,
            "title": f"PostgreSQL {version}: {shown}", "page": page + 1,
            "text": text[:60000], "notice": NOTICE,
        })
    return version, records


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("pdf")
    ap.add_argument("--out", default=str(Path(__file__).resolve().parent.parent
                                        / "ai" / "copilot" / "corpus" / "postgresql.jsonl.gz"))
    a = ap.parse_args(argv)
    version, records = extract(a.pdf)
    out = Path(a.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with gzip.open(out, "wt", encoding="utf-8") as fh:
        for r in records:
            fh.write(json.dumps(r, ensure_ascii=False) + "\n")
    chars = sum(len(r["text"]) for r in records)
    print(f"PostgreSQL {version}: {len(records)} sections, {chars:,} characters -> {out} "
          f"({out.stat().st_size:,} bytes)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
