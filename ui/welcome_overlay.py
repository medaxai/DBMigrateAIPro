"""
WelcomeOverlay — full-canvas splash shown when the tool first opens.

Layout:
   SOURCE DBs  ──flowing data──►  TARGET DBs
   (left column)   animated       (right column)

Clicking anywhere dismisses it and reveals the empty canvas.
"""
from __future__ import annotations

import math

from PyQt6.QtCore import (
    QPointF, QRectF, Qt, QTimer, pyqtSignal,
)
from PyQt6.QtGui import (
    QColor, QFont, QLinearGradient, QPainter,
    QPainterPath, QPen, QRadialGradient, QBrush,
)
from PyQt6.QtWidgets import QWidget


# ── Database catalogue ─────────────────────────────────────────────────────────
_DBS = [
    # (key,          display label,  icon,  hex colour)
    ("oracle",      "Oracle",        "OR",  "#f5a623"),
    ("postgres",    "PostgreSQL",    "PG",  "#336791"),
    ("mysql",       "MySQL",         "MY",  "#00758f"),
    ("mssql",       "SQL Server",    "MS",  "#cc2927"),
    ("mongodb",     "MongoDB",       "MG",  "#4db33d"),
    ("db2",         "IBM DB2",       "D2",  "#1f70c1"),
    ("mariadb",     "MariaDB",       "MA",  "#c0765a"),
    ("sqlite",      "SQLite",        "SL",  "#7a8b96"),
]

# Sources on the left, targets on the right
_SOURCES = _DBS[:4]           # Oracle, PG, MySQL, MSSQL
_TARGETS = _DBS[4:]           # MongoDB, DB2, MariaDB, SQLite


class WelcomeOverlay(QWidget):
    """
    Semi-transparent overlay drawn on top of MigrationCanvas.
    Emits  dismissed()  when the user clicks anywhere.
    """
    dismissed = pyqtSignal()

    _ANIM_SPEED = 0.008        # phase increment per tick (50 ms timer)
    _DOT_COUNT  = 5            # animated dots per connection line

    def __init__(self, parent: QWidget):
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, False)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self._phase = 0.0      # 0 → 1, loops

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(50)

        # resize to cover the parent canvas
        self._fit()

    # ── resize to parent ───────────────────────────────────────────────────────
    def _fit(self):
        if self.parent():
            self.setGeometry(self.parent().rect())

    def resizeEvent(self, event):
        super().resizeEvent(event)

    # called from canvas when it resizes
    def refit(self):
        self._fit()

    # ── animation tick ─────────────────────────────────────────────────────────
    def _tick(self):
        self._phase = (self._phase + self._ANIM_SPEED) % 1.0
        self.update()

    # ── dismiss on click ───────────────────────────────────────────────────────
    def mousePressEvent(self, event):
        self._timer.stop()
        self.dismissed.emit()
        self.hide()

    # ── painting ───────────────────────────────────────────────────────────────
    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        W, H = self.width(), self.height()

        # ── dark translucent background ────────────────────────────────────────
        p.fillRect(0, 0, W, H, QColor(6, 9, 18, 235))

        # ── subtle radial glow in centre ───────────────────────────────────────
        cx, cy = W / 2, H / 2
        glow = QRadialGradient(cx, cy, min(W, H) * 0.42)
        glow.setColorAt(0.0, QColor(0, 80, 140, 55))
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(0, 0, W, H, QBrush(glow))

        # ── title ──────────────────────────────────────────────────────────────
        self._draw_title(p, W, H)

        # ── layout db boxes ────────────────────────────────────────────────────
        src_pts = self._column_points(W * 0.18, H, len(_SOURCES))
        tgt_pts = self._column_points(W * 0.82, H, len(_TARGETS))

        # ── draw connection lines + animated dots ──────────────────────────────
        self._draw_connections(p, src_pts, tgt_pts)

        # ── draw db cards ──────────────────────────────────────────────────────
        for i, (key, label, icon, color) in enumerate(_SOURCES):
            self._draw_db_card(p, src_pts[i], icon, label, color, side="left")

        for i, (key, label, icon, color) in enumerate(_TARGETS):
            self._draw_db_card(p, tgt_pts[i], icon, label, color, side="right")

        # ── centre hub ─────────────────────────────────────────────────────────
        self._draw_centre_hub(p, cx, cy)

        # ── call-to-action at bottom ───────────────────────────────────────────
        self._draw_cta(p, W, H)

    # ── helpers ────────────────────────────────────────────────────────────────

    @staticmethod
    def _column_points(x: float, H: float, n: int) -> list[QPointF]:
        """Return n evenly-spaced QPointF along a vertical column."""
        margin = H * 0.22
        usable = H - 2 * margin
        step   = usable / max(n - 1, 1)
        return [QPointF(x, margin + i * step) for i in range(n)]

    def _draw_title(self, p: QPainter, W: float, H: float):
        # logo badge
        badge_r = QRectF(W / 2 - 26, H * 0.06, 52, 52)
        p.setBrush(QBrush(QColor("#f97316")))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawRoundedRect(badge_r, 10, 10)
        p.setPen(QColor("#08111d"))
        f = QFont("Consolas", 22, QFont.Weight.Black)
        p.setFont(f)
        p.drawText(badge_r, Qt.AlignmentFlag.AlignCenter, "DB")

        # title text
        p.setPen(QColor("#ffffff"))
        f2 = QFont("Segoe UI", 18, QFont.Weight.Bold)
        p.setFont(f2)
        p.drawText(QRectF(0, H * 0.06 + 56, W, 30),
                   Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                   "DBMigrate Pro")

        p.setPen(QColor("#6a80a8"))
        f3 = QFont("Segoe UI", 10)
        p.setFont(f3)
        p.drawText(QRectF(0, H * 0.06 + 86, W, 20),
                   Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                   "Universal Database Migration Platform")

    def _draw_centre_hub(self, p: QPainter, cx: float, cy: float):
        r = 38
        # outer glow ring
        pen = QPen(QColor(0, 212, 255, 60), 10)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawEllipse(QPointF(cx, cy), r + 8, r + 8)

        # pulsing inner circle (scale with phase)
        pulse = 1.0 + 0.06 * math.sin(self._phase * 2 * math.pi)
        grad = QRadialGradient(cx, cy, r * pulse)
        grad.setColorAt(0.0, QColor("#0a3060"))
        grad.setColorAt(0.6, QColor("#083050"))
        grad.setColorAt(1.0, QColor("#051828"))
        p.setBrush(QBrush(grad))
        p.setPen(QPen(QColor("#f97316"), 1.8))
        p.drawEllipse(QPointF(cx, cy), r * pulse, r * pulse)

        # "MIGRATE" label
        p.setPen(QColor("#f97316"))
        f = QFont("Consolas", 7, QFont.Weight.Bold)
        p.setFont(f)
        p.drawText(QRectF(cx - r, cy - 8, r * 2, 16),
                   Qt.AlignmentFlag.AlignCenter, "MIGRATE")

    def _draw_connections(self, p: QPainter, src_pts: list, tgt_pts: list):
        """Draw curved lines from each source to each target + flowing dots."""
        W = self.width()
        cx = W / 2

        all_pairs = [(s, t) for s in src_pts for t in tgt_pts]
        n_pairs   = len(all_pairs)

        for pair_idx, (s, t) in enumerate(all_pairs):
            # offset phase so dots stagger across lines
            ph = (self._phase + pair_idx / n_pairs) % 1.0

            # line colour — gradient left-to-right
            line_col = QColor(0, 212, 255, 18)
            pen = QPen(line_col, 1.0)
            pen.setStyle(Qt.PenStyle.SolidLine)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)

            path = self._make_path(s, QPointF(cx, (s.y() + t.y()) / 2),
                                   t, cx)
            p.drawPath(path)

            # animated dots along path
            for d in range(self._DOT_COUNT):
                t_val = (ph + d / self._DOT_COUNT) % 1.0
                pt    = path.pointAtPercent(t_val)
                tang  = path.pointAtPercent(min(t_val + 0.01, 1.0))
                # brightness: peak at mid-travel
                brightness = int(180 * math.sin(t_val * math.pi) ** 0.5)
                dot_col = QColor(0, 212, 255, max(40, brightness))
                p.setPen(Qt.PenStyle.NoPen)
                p.setBrush(QBrush(dot_col))
                p.drawEllipse(pt, 2.5, 2.5)

    @staticmethod
    def _make_path(p1: QPointF, mid: QPointF, p2: QPointF,
                   cx: float) -> QPainterPath:
        """Cubic bezier: src → centre-x anchor → target."""
        path = QPainterPath(p1)
        c1 = QPointF(cx, p1.y())
        c2 = QPointF(cx, p2.y())
        path.cubicTo(c1, c2, p2)
        return path

    def _draw_db_card(self, p: QPainter, pt: QPointF,
                      icon: str, label: str, color: str, side: str):
        """Draw one database card (box with icon + label)."""
        W_card, H_card = 90, 54
        x = pt.x() - W_card / 2
        y = pt.y() - H_card / 2
        rect = QRectF(x, y, W_card, H_card)

        col = QColor(color)

        # card background
        bg = QColor(col)
        bg.setAlpha(28)
        p.setBrush(QBrush(bg))
        p.setPen(QPen(QColor(color), 1.4))
        p.drawRoundedRect(rect, 8, 8)

        # icon circle
        ic_r = 14
        ic_cx = pt.x() + (-W_card * 0.25 if side == "right" else W_card * 0.25)
        ic_cy = pt.y() - 6
        ic_bg = QColor(col)
        ic_bg.setAlpha(55)
        p.setBrush(QBrush(ic_bg))
        p.setPen(QPen(QColor(color), 1.2))
        p.drawEllipse(QPointF(ic_cx, ic_cy), ic_r, ic_r)

        p.setPen(QColor(color))
        f = QFont("Consolas", 7, QFont.Weight.Bold)
        p.setFont(f)
        p.drawText(QRectF(ic_cx - ic_r, ic_cy - ic_r, ic_r * 2, ic_r * 2),
                   Qt.AlignmentFlag.AlignCenter, icon)

        # label
        p.setPen(QColor("#dce6f8"))
        f2 = QFont("Segoe UI", 8, QFont.Weight.DemiBold)
        p.setFont(f2)
        p.drawText(QRectF(x, pt.y() + 4, W_card, 18),
                   Qt.AlignmentFlag.AlignCenter, label)

        # connector port dot facing centre
        port_x = pt.x() + (W_card / 2 if side == "left" else -W_card / 2)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(QColor(color)))
        p.drawEllipse(QPointF(port_x, pt.y()), 4, 4)

    def _draw_cta(self, p: QPainter, W: float, H: float):
        """Bottom call-to-action with pulsing opacity."""
        alpha = int(160 + 90 * math.sin(self._phase * 2 * math.pi))
        col   = QColor(0, 212, 255, alpha)
        p.setPen(col)
        f = QFont("Segoe UI", 11, QFont.Weight.DemiBold)
        p.setFont(f)
        p.drawText(QRectF(0, H - 52, W, 24),
                   Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
                   "✦  Click anywhere to start building your pipeline  ✦")

        p.setPen(QColor(100, 130, 180, 120))
        f2 = QFont("Segoe UI", 9)
        p.setFont(f2)
        p.drawText(QRectF(0, H - 32, W, 20),
                   Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignVCenter,
                   "Drag Source and Target nodes onto the canvas, then connect them")
