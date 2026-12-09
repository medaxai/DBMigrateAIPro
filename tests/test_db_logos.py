"""Database brand logos (ui/db_logos.py): every palette entry renders, the
bundled marks are plain SVG, and brand colours bypass the light theme."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

LOGO_DIR = Path(__file__).resolve().parent.parent / "assets" / "db_logos"


def test_bundled_svgs_are_plain_paths():
    files = list(LOGO_DIR.glob("*.svg"))
    assert files
    for f in files:
        text = f.read_text(encoding="utf-8")
        assert set(re.findall(r"<([a-zA-Z]+)", text)) <= {"svg", "title", "path"}, f.name
        assert not re.search(r"script|href|onload", text, re.I), f.name


def test_every_mapped_slug_is_bundled():
    from ui.db_logos import LOGO_SLUG
    missing = {s for s in LOGO_SLUG.values() if not (LOGO_DIR / f"{s}.svg").exists()}
    assert not missing


@pytest.fixture(scope="module")
def qapp():
    from PyQt6.QtWidgets import QApplication
    return QApplication.instance() or QApplication([])


@pytest.mark.parametrize("db", ["oracle", "postgres", "mssql", "db2", "aws_rds_pg",
                                "azure_sql", "gcp_cloudsql_pg", "oci_oracle", "unknown_db"])
def test_every_database_gets_a_mark(qapp, db):
    from ui.db_logos import logo_pixmap
    img = logo_pixmap(db, 18).toImage()
    assert not img.isNull()
    opaque = sum(img.pixelColor(x, y).alpha() > 0
                 for x in range(img.width()) for y in range(img.height()))
    assert opaque > 20, f"{db} rendered blank"


def test_brand_colour_reaches_the_pixels(qapp):
    from ui.db_logos import logo_pixmap
    img = logo_pixmap("oracle", 32).toImage()
    reds = [img.pixelColor(x, y) for x in range(img.width()) for y in range(img.height())
            if img.pixelColor(x, y).alpha() == 255]
    assert any(c.red() > 230 and c.green() < 40 and c.blue() < 40 for c in reds)
