"""
Database brand logos for the palette, canvas nodes and Migration Builder.

Marks live in ``assets/db_logos`` (Simple Icons, single-colour SVG; see the
README there for source and trademark notes). They are rendered in the
vendor's brand colour, or in white on a coloured surface such as a canvas
node header. Vendors whose marks are not bundled get a monogram badge in
their brand colour, so every database still has a recognisable identity.

Colours are written into the SVG text rather than built as QColor, so the
light theme's colour transform (ui/theme_light.py) never alters a brand.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Optional

from PyQt6 import QtGui
from PyQt6.QtCore import QByteArray, QRectF, Qt
from PyQt6.QtGui import QFont, QIcon, QPainter, QPixmap

# Qt's own QColor even when the light theme has swapped in its converting
# subclass (ui/theme_light.py): brand colours must reach the screen as-is.
_QColorBase = next(c for c in QtGui.QColor.__mro__ if c.__name__ == "QColor"
                   and c.__module__.startswith("PyQt6"))

_DIR = Path(__file__).resolve().parent.parent / "assets" / "db_logos"

#: db_type (and Migration Builder icon keys) → Simple Icons slug.
LOGO_SLUG = {
    "oracle": "oracle", "oci_oracle": "oracle", "oci": "oracle", "aws_rds_oracle": "oracle",
    "postgres": "postgresql", "postgresql": "postgresql", "pg": "postgresql",
    "oci_pg": "postgresql",
    "mysql": "mysql", "oci_mysql": "mysql",
    "mariadb": "mariadb",
    "mongodb": "mongodb", "mongo": "mongodb",
    "snowflake": "snowflake", "snow": "snowflake",
    "bigquery": "googlebigquery", "bq": "googlebigquery",
    "redshift": "amazonredshift",
    "cassandra": "apachecassandra",
    "sybase": "sap", "hana": "sap",
    "aws": "amazonrds", "aws_rds_pg": "amazonrds", "aws_rds_mysql": "amazonrds",
    "aws_rds_mssql": "amazonrds", "aws_aurora_pg": "amazonrds",
    "aws_aurora_mysql": "amazonrds",
    "gcp": "googlecloud", "gcp_cloudsql_pg": "googlecloud",
    "gcp_cloudsql_mysql": "googlecloud",
}

#: Brand colour per slug (Simple Icons' published hex) and for monograms.
BRAND_HEX = {
    "oracle": "#F80000", "postgresql": "#4169E1", "mysql": "#4479A1",
    "mariadb": "#003545", "mongodb": "#47A248", "snowflake": "#29B5E8",
    "googlebigquery": "#669DF6", "amazonredshift": "#8C4FFF",
    "apachecassandra": "#1287B1", "sap": "#0FAAFF", "amazonrds": "#527FFF",
    "googlecloud": "#4285F4",
    # monograms
    "mssql": "#CC2927", "azure": "#0078D4", "db2": "#052FAD",
}

#: Vendors without a bundled mark: (badge text, colour key).
MONOGRAM = {
    "mssql": ("SQL", "mssql"), "sqlserver": ("SQL", "mssql"),
    "azure": ("Az", "azure"), "azure_sql": ("Az", "azure"),
    "azure_pg": ("Az", "azure"), "azure_mysql": ("Az", "azure"),
    "db2": ("Db2", "db2"),
}


@lru_cache(maxsize=64)
def _svg_text(slug: str) -> Optional[str]:
    path = _DIR / f"{slug}.svg"
    try:
        return path.read_text(encoding="utf-8")
    except OSError:
        return None


def brand_colour(db_type: str) -> str:
    key = (db_type or "").lower()
    if key in LOGO_SLUG:
        return BRAND_HEX.get(LOGO_SLUG[key], "#64748B")
    if key in MONOGRAM:
        return BRAND_HEX[MONOGRAM[key][1]]
    return "#64748B"


@lru_cache(maxsize=256)
def logo_pixmap(db_type: str, size: int = 18, colour: str = "", dpr: float = 2.0) -> QPixmap:
    """The database's mark, *size* px square (device-independent), in
    *colour* (default: its brand colour). Unknown types get a neutral
    database monogram."""
    key = (db_type or "").lower()
    pm = QPixmap(int(size * dpr), int(size * dpr))
    pm.fill(Qt.GlobalColor.transparent)
    pm.setDevicePixelRatio(dpr)
    painter = QPainter(pm)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing)
    slug = LOGO_SLUG.get(key)
    svg = _svg_text(slug) if slug else None
    if svg:
        from PyQt6.QtSvg import QSvgRenderer
        fill = colour or BRAND_HEX.get(slug, "#64748B")
        renderer = QSvgRenderer(QByteArray(svg.replace("<svg ", f'<svg fill="{fill}" ', 1).encode()))
        renderer.render(painter, QRectF(0, 0, size, size))
    else:
        text, ckey = MONOGRAM.get(key, ("DB", ""))
        bg = BRAND_HEX.get(ckey, "#64748B")
        on_colour = bool(colour)               # drawing onto a coloured surface
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(_QColorBase(255, 255, 255, 235) if on_colour else _QColorBase(bg))
        painter.drawRoundedRect(QRectF(0, 0, size, size), size * 0.22, size * 0.22)
        f = QFont("Segoe UI", max(5, int(size * (0.34 if len(text) > 2 else 0.42))))
        f.setBold(True)
        painter.setFont(f)
        painter.setPen(_QColorBase(bg) if on_colour else _QColorBase(255, 255, 255))
        painter.drawText(QRectF(0, 0, size, size), Qt.AlignmentFlag.AlignCenter, text)
    painter.end()
    return pm


def logo_icon(db_type: str, size: int = 18) -> QIcon:
    return QIcon(logo_pixmap(db_type, size))
