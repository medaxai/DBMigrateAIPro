"""
Article bodies for the knowledge base, recovered from the website's JSX.

The blog was indexed as title + excerpt only: the bodies live as React
components in ``website/app/blog/[slug]/page.tsx`` (one ``function …Article()``
per post, dispatched by the ``articleComponents`` map), which no Python
reader understood. This turns each component back into markdown-ish text:

  * ``<SectionHeading>`` / ``<SubHeading>`` → ``##`` / ``###`` headings, so
    the markdown chunker cuts at the article's own sections;
  * ``<Prose>``, ``<p>``, ``<li>``, table rows → paragraphs (cells joined
    with ``|``);
  * template literals — every ``<CodeBlock code={`…`}>`` and
    ``<code>{`…`}</code>`` — → fenced code blocks, which the chunker keeps
    whole;
  * prose-like string literals in the component's data arrays (the
    "ten mistakes" list, type maps) → one paragraph per source line.

A tolerant scanner, not a TSX parser: it tracks only JSX element / brace
nesting, strings, template literals and comments. Anything it cannot read
is skipped rather than guessed at, and a missing file yields ``{}``.
"""

from __future__ import annotations

import html
import re
from pathlib import Path
from typing import Dict, List, Optional

from loguru import logger

_REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_PAGE_TSX = _REPO_ROOT / "website" / "app" / "blog" / "[slug]" / "page.tsx"

_MAP_ENTRY = re.compile(r"^\s*'([a-z0-9-]+)'\s*:\s*(\w+)\s*,?\s*$")
_SPECIAL = re.compile(r"slug\s*===\s*'([a-z0-9-]+)'\s*\?\s*(\w+)")
#: Tags that start and end a paragraph. Everything else (em, strong, code,
#: Link, span, td) is inline.
_BLOCK = {"Prose", "p", "li", "SectionHeading", "SubHeading", "h1", "h2", "h3", "h4",
          "ul", "ol", "div", "table", "thead", "tbody", "tr", "pre", "CodeBlock",
          "main", "section", "blockquote"}
_HEADING = {"SectionHeading": "## ", "h2": "## ", "SubHeading": "### ", "h3": "### ",
            "h4": "### ", "h1": "## "}
#: An identifier-ish literal ('sql', 'step-1', 'text-white/70') is markup,
#: not text worth indexing.
_TOKENISH = re.compile(r"^[a-z0-9_]+(?:[-/.][a-z0-9_.]+)*$")
_TAG_NAME = re.compile(r"[A-Za-z][\w.]*")


def _prose_literal(s: str) -> bool:
    s = s.strip()
    return bool(s) and any(ch.isalpha() for ch in s) and not _TOKENISH.match(s)


class _Scanner:
    """One pass over a component body. See the module docstring."""

    def __init__(self, src: str) -> None:
        self.s = src
        self.i = 0
        self.out: List[str] = []      # finished paragraphs
        self.inline: List[str] = []   # current paragraph pieces
        self.data: List[str] = []     # literals seen on the current js line
        self.prefix = ""              # heading / list marker for current paragraph
        self.stack: List[str] = []    # "E:<tag>" element (text mode) / "B" brace (js mode)

    # ── output ──────────────────────────────────────────────────────────
    def flush(self) -> None:
        text = re.sub(r"\s+", " ", "".join(self.inline)).strip().strip("|").strip()
        # Skip what is left of markup filled by expressions: "### ." from
        # <SubHeading>{m.n}. {m.title}</SubHeading>, a bare "The fix:" label.
        # And the "🔗 Related — <other post>" cross-links: navigation, not
        # content, and short enough to win ranking ties as a chunk.
        stub = (sum(ch.isalpha() for ch in text) < 2
                or (text.endswith(":") and len(text) < 25)
                or text.startswith("🔗"))
        if text and not stub:
            self.out.append(self.prefix + text)
        self.inline, self.prefix = [], ""

    def flush_data(self) -> None:
        if self.data:
            self.out.append(" — ".join(self.data))
            self.data = []

    def code(self, body: str, lang: str = "") -> None:
        self.flush()
        body = body.strip("\n")
        if body.strip():
            self.out.append(f"```{lang}\n{body}\n```")

    # ── lexing helpers ──────────────────────────────────────────────────
    def read_quoted(self) -> str:
        q = self.s[self.i]
        j = self.i + 1
        buf = []
        while j < len(self.s) and self.s[j] != q:
            if self.s[j] == "\\" and j + 1 < len(self.s):
                buf.append(self.s[j + 1])
                j += 2
                continue
            if self.s[j] == "\n":           # unterminated: not a string after all
                break
            buf.append(self.s[j])
            j += 1
        self.i = j + 1
        return "".join(buf)

    def read_template(self) -> str:
        j = self.i + 1
        buf = []
        while j < len(self.s) and self.s[j] != "`":
            if self.s[j] == "\\" and j + 1 < len(self.s):
                buf.append(self.s[j + 1])
                j += 2
                continue
            buf.append(self.s[j])
            j += 1
        self.i = j + 1
        return "".join(buf)

    def skip_comment(self) -> bool:
        if self.s.startswith("//", self.i):
            nl = self.s.find("\n", self.i)
            self.i = len(self.s) if nl < 0 else nl
            return True
        if self.s.startswith("/*", self.i):
            end = self.s.find("*/", self.i + 2)
            self.i = len(self.s) if end < 0 else end + 2
            return True
        return False

    def looks_like_tag(self, in_text: bool = False) -> bool:
        """``<`` starts JSX when a tag name, ``/`` or ``>`` follows. In JSX
        text that is all it takes (text cannot hold a raw ``<``, and a
        closing tag is usually glued to a word: ``word</Prose>``). In code it
        must also not be glued to an identifier, which would make it a
        comparison or a type argument (``Record<string, …>``)."""
        nxt = self.s[self.i + 1:self.i + 2]
        if not (nxt.isalpha() or nxt in ("/", ">")):
            return False
        if in_text:
            return True
        k = self.i - 1
        while k >= 0 and self.s[k] in " \t\r\n":
            k -= 1
        return k < 0 or not (self.s[k].isalnum() or self.s[k] in "_.)]")

    # ── tags ────────────────────────────────────────────────────────────
    def read_tag(self) -> None:
        """Consume ``<…>``: open, close, self-closing or fragment. Attribute
        template literals (``code={`…`}``) become code blocks."""
        s = self.s
        self.i += 1
        closing = s.startswith("/", self.i)
        if closing:
            self.i += 1
        m = _TAG_NAME.match(s, self.i)
        name = m.group(0) if m else ""
        self.i = m.end() if m else self.i
        lang, attr, self_closing = "", "", False
        while self.i < len(s):
            ch = s[self.i]
            if ch == ">":
                self.i += 1
                break
            if ch == "/" and s.startswith("/>", self.i):
                self_closing = True
                self.i += 2
                break
            if ch in "\"'":
                val = self.read_quoted()
                if attr == "lang":
                    lang = val
                continue
            if ch == "{":
                depth, self.i = 1, self.i + 1
                while self.i < len(s) and depth:
                    c = s[self.i]
                    if c == "`":
                        body = self.read_template()
                        if attr == "code":
                            self.code(body, lang)
                        continue
                    if c in "\"'":
                        self.read_quoted()
                        continue
                    depth += {"{": 1, "}": -1}.get(c, 0)
                    self.i += 1
                continue
            am = re.match(r"[\w-]+", s[self.i:])
            if am:
                attr = am.group(0)
                self.i += am.end()
                continue
            self.i += 1

        base = name.split(".")[-1]
        if closing:
            if base in _BLOCK:
                self.flush()
            elif base in ("td", "th"):
                self.inline.append(" | ")
            while self.stack:
                top = self.stack.pop()
                if top == f"E:{name}":
                    break
            return
        if base in _BLOCK:
            self.flush()
            self.prefix = _HEADING.get(base, "- " if base == "li" else "")
        if not self_closing:
            self.stack.append(f"E:{name}")

    # ── main loop ───────────────────────────────────────────────────────
    def run(self) -> List[str]:
        s = self.s
        while self.i < len(s):
            in_text = bool(self.stack) and self.stack[-1].startswith("E:")
            ch = s[self.i]
            if in_text:
                if ch == "<" and self.looks_like_tag(in_text=True):
                    self.read_tag()
                elif ch == "{":
                    self.stack.append("B")
                    self.i += 1
                else:
                    j = self.i
                    while j < len(s) and s[j] not in "<{":
                        j += 1
                    self.inline.append(html.unescape(s[self.i:j]))
                    self.i = j if j > self.i else self.i + 1
                continue
            # js mode
            if self.skip_comment():
                continue
            if ch == "`":
                self.code(self.read_template())
            elif ch in "\"'":
                lit = self.read_quoted()
                inside_jsx = len(self.stack) >= 2 and self.stack[-2].startswith("E:")
                if inside_jsx:
                    self.inline.append(lit)          # {' '} or {"text"}
                elif _prose_literal(lit):
                    self.data.append(lit.strip())
            elif ch == "<" and self.looks_like_tag():
                self.flush_data()
                self.read_tag()
            elif ch == "{":
                self.stack.append("B")
                self.i += 1
            elif ch == "}":
                if self.stack and self.stack[-1] == "B":
                    self.stack.pop()
                self.i += 1
            elif ch == "\n":
                self.flush_data()
                self.i += 1
            else:
                self.i += 1
        self.flush()
        self.flush_data()
        return self.out


def jsx_to_text(body: str) -> str:
    """A component body as paragraphs separated by blank lines."""
    return "\n\n".join(_Scanner(body).run())


def _function_bodies(src: str) -> Dict[str, str]:
    """Top-level ``function Name(…) {`` … the ``}`` that closes it at column 0."""
    lines = src.splitlines()
    bodies: Dict[str, str] = {}
    i = 0
    while i < len(lines):
        m = re.match(r"^function (\w+)\(", lines[i])
        if not m:
            i += 1
            continue
        j = i + 1
        while j < len(lines) and lines[j] != "}":
            j += 1
        bodies[m.group(1)] = "\n".join(lines[i + 1:j])
        i = j + 1
    return bodies


def article_bodies(page_path: Optional[Path] = None) -> Dict[str, str]:
    """``{slug: body text}`` for every article the page dispatches to."""
    path = Path(page_path) if page_path else DEFAULT_PAGE_TSX
    if not path.is_file():
        logger.debug(f"[blog_text] {path} not found; no article bodies")
        return {}
    src = path.read_text(encoding="utf-8")
    slug_to_fn: Dict[str, str] = {}
    start = src.find("const articleComponents")
    if start >= 0:
        for line in src[start:src.find("};", start)].splitlines():
            m = _MAP_ENTRY.match(line)
            if m:
                slug_to_fn[m.group(1)] = m.group(2)
    for m in _SPECIAL.finditer(src):
        slug_to_fn.setdefault(m.group(1), m.group(2))
    bodies = _function_bodies(src)
    out: Dict[str, str] = {}
    for slug, fn in slug_to_fn.items():
        if fn in bodies:
            text = jsx_to_text(bodies[fn])
            if text.strip():
                out[slug] = text
    logger.debug(f"[blog_text] recovered {len(out)}/{len(slug_to_fn)} article bodies")
    return out
