"""Article bodies recovered from the website's JSX for the knowledge base."""

from __future__ import annotations

from ai.copilot.blog_text import DEFAULT_PAGE_TSX, article_bodies, jsx_to_text

COMPONENT = """
  const rows: { oracle: string; pg: string }[] = [
    { oracle: 'NUMBER(p,0)', pg: 'INTEGER' },
    { oracle: 'VARCHAR2(n)', pg: 'VARCHAR(n)' },
  ];
  // a comment with 'quoted words in it'
  return (
    <>
      <SectionHeading id="intro">Why Sequences Drift</SectionHeading>
      <Prose>
        After a load the sequence still sits at its start, so the <em>first</em>
        insert collides&apos;s key.{' '}Fix it with <code>setval</code>.
      </Prose>
      <CodeBlock lang="sql" code={`SELECT setval('s', (SELECT max(id) FROM t));

-- blank line above stays inside the block`} />
      {rows.map((r) => (
        <tr key={r.oracle}><td>{r.oracle}</td><td>{r.pg}</td></tr>
      ))}
      <SubHeading>{m.n}. {m.title}</SubHeading>
      <ul>
        <li>Check every sequence</li>
        <li>🔗 Related — Another Post</li>
      </ul>
    </>
  );
"""


def test_markup_becomes_markdown():
    text = jsx_to_text(COMPONENT)
    assert "## Why Sequences Drift" in text
    assert ("After a load the sequence still sits at its start, so the first insert "
            "collides's key. Fix it with setval.") in text
    assert "- Check every sequence" in text


def test_code_is_fenced_whole_with_its_language():
    text = jsx_to_text(COMPONENT)
    assert "```sql\nSELECT setval('s', (SELECT max(id) FROM t));\n\n-- blank line above" in text


def test_data_arrays_are_kept_and_markup_noise_is_not():
    text = jsx_to_text(COMPONENT)
    assert "NUMBER(p,0) — INTEGER" in text and "VARCHAR2(n) — VARCHAR(n)" in text
    assert "quoted words" not in text           # comment
    assert "### ." not in text                  # expression-only heading
    assert "Related" not in text                # cross-link box
    assert "</" not in text and "/>" not in text


def test_every_published_post_has_a_body():
    from ai.training.corpus_sources import blog_posts
    if not DEFAULT_PAGE_TSX.is_file():
        return
    bodies = article_bodies()
    posts = blog_posts()
    assert posts and all(p.slug in bodies for p in posts)
    assert all(len(bodies[p.slug]) > 1000 for p in posts)
    # Outside code fences (an XML sample in a fence is content, not markup).
    import re
    prose = [re.sub(r"```.*?```", "", b, flags=re.S) for b in bodies.values()]
    assert not any("</" in p or "/>" in p for p in prose), "no unparsed JSX tags"


def test_missing_page_yields_nothing(tmp_path):
    assert article_bodies(tmp_path / "nope.tsx") == {}
