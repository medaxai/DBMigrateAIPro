"""
Pipeline Edge (Arrow) — animated Bezier curve between nodes.

When a migration is running, shows a floating badge centred on the curve:

        ┌──────────────────────────────┐
        │  EMPLOYEES → employees       │
        │  ████████████░░░  1.2M/5M   │
        │  87,400 rows/s   24%  0:14  │
        └──────────────────────────────┘

Call set_migration_status(...) every progress tick to refresh the badge.
Call clear_migration_status() when migration finishes.
"""
from __future__ import annotations

import math

from PyQt6.QtCore import QLineF, QPointF, QRectF, Qt, QTimer
from PyQt6.QtGui import (
    QBrush, QColor, QFont, QLinearGradient,
    QPainter, QPainterPath, QPen,
)
from PyQt6.QtWidgets import QGraphicsItem, QGraphicsPathItem


# ── Badge geometry (scene coords, same scale as nodes) ───────────────────────
_BADGE_W  = 220   # width  of the floating badge
_BADGE_H  = 52    # height of the floating badge
_BADGE_R  = 7     # corner radius
_BAR_H    = 5     # mini progress-bar height inside badge


class PipelineEdge(QGraphicsPathItem):
    """
    Animated Bezier curve connecting two nodes.
    Displays a floating progress badge when a migration is active.
    """

    def __init__(self, source_node, target_node):
        super().__init__()
        self.source = source_node
        self.target = target_node
        self._active       = False
        self._dash_offset  = 0.0
        self._mig: dict | None = None   # live migration status dict

        self.setZValue(0)
        self.setFlag(QGraphicsItem.GraphicsItemFlag.ItemIsSelectable, True)

        self._timer = QTimer()
        self._timer.timeout.connect(self._animate)
        self._timer.start(50)   # 20 fps

        self.update_path()

    # ── Public control ────────────────────────────────────────────────────────

    def set_active(self, active: bool) -> None:
        self._active = active
        if not active:
            self._mig = None
        self.update()

    def set_migration_status(
        self,
        table:     str,
        rows_done: int,
        rows_total: int,
        speed_rps: float,
        elapsed_sec: float,
    ) -> None:
        """
        Update the floating badge.  Call from _on_table_progress in main_window.
        Only the most-recently RUNNING table is shown.
        """
        pct = int(rows_done / rows_total * 100) if rows_total > 0 else 0
        m, s = divmod(int(elapsed_sec), 60)
        self._mig = {
            "table":     table,
            "rows_done": rows_done,
            "rows_total": rows_total,
            "speed":     speed_rps,
            "pct":       pct,
            "elapsed":   f"{m}:{s:02d}",
        }
        self.update()

    def clear_migration_status(self) -> None:
        self._mig = None
        self.update()

    # ── Path ──────────────────────────────────────────────────────────────────

    def update_path(self) -> None:
        if not self.source or not self.target:
            return
        src = self.source.output_port_pos()
        tgt = self.target.input_port_pos()
        dx  = abs(tgt.x() - src.x()) * 0.5
        c1  = QPointF(src.x() + dx, src.y())
        c2  = QPointF(tgt.x() - dx, tgt.y())
        path = QPainterPath(src)
        path.cubicTo(c1, c2, tgt)
        self.setPath(path)

    # ── Animation tick ────────────────────────────────────────────────────────

    def _animate(self) -> None:
        if self._active:
            self._dash_offset -= 2.0
            self.update()

    # ── Paint ─────────────────────────────────────────────────────────────────

    def paint(self, painter: QPainter, option, widget=None) -> None:
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        self.update_path()

        # ── Bezier curve ──────────────────────────────────────────────────
        if self._active:
            glow = QPen(QColor("#f9731628"), 10)
            glow.setCapStyle(Qt.PenCapStyle.RoundCap)
            painter.setPen(glow)
            painter.drawPath(self.path())

            pen = QPen(QColor("#f97316"), 2, Qt.PenStyle.CustomDashLine)
            pen.setDashPattern([8, 6])
            pen.setDashOffset(self._dash_offset)
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        else:
            pen = QPen(
                QColor("#f97316") if self.isSelected() else QColor("#2c3547"), 2
            )
            pen.setCapStyle(Qt.PenCapStyle.RoundCap)

        painter.setPen(pen)
        painter.drawPath(self.path())

        self._draw_arrowhead(painter)

        # ── Floating badge ────────────────────────────────────────────────
        if self._active and self._mig:
            self._draw_badge(painter)

    # ── Arrowhead ─────────────────────────────────────────────────────────────

    def _draw_arrowhead(self, painter: QPainter) -> None:
        path = self.path()
        if path.length() < 10:
            return
        p1 = path.pointAtPercent(0.95)
        p2 = path.pointAtPercent(1.0)
        angle = math.atan2(p2.y() - p1.y(), p2.x() - p1.x())
        aL, aA = 10, math.pi / 6
        pl = QPointF(p2.x() - aL * math.cos(angle - aA),
                     p2.y() - aL * math.sin(angle - aA))
        pr = QPointF(p2.x() - aL * math.cos(angle + aA),
                     p2.y() - aL * math.sin(angle + aA))
        arrow = QPainterPath()
        arrow.moveTo(p2)
        arrow.lineTo(pl)
        arrow.lineTo(pr)
        arrow.closeSubpath()
        color = QColor("#f97316") if self._active else QColor("#2c3547")
        painter.setBrush(QBrush(color))
        painter.setPen(Qt.PenStyle.NoPen)
        painter.drawPath(arrow)

    # ── Floating progress badge ───────────────────────────────────────────────

    def _draw_badge(self, painter: QPainter) -> None:
        st   = self._mig
        path = self.path()
        if path.length() < 60:
            return

        mid = path.pointAtPercent(0.5)
        bx  = mid.x() - _BADGE_W / 2
        by  = mid.y() - _BADGE_H / 2
        rect = QRectF(bx, by, _BADGE_W, _BADGE_H)

        # Outer glow
        glow_pen = QPen(QColor("#f9731622"), 12)
        painter.setPen(glow_pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(rect.adjusted(-4, -4, 4, 4), _BADGE_R + 3, _BADGE_R + 3)

        # Background
        painter.setBrush(QBrush(QColor("#09111d")))
        painter.setPen(QPen(QColor("#f97316"), 1))
        painter.drawRoundedRect(rect, _BADGE_R, _BADGE_R)

        # ── Line 1: table name + speed ────────────────────────────────────
        pad = 9
        line1_y = by + 8
        line1_h = 14

        painter.setFont(QFont("Consolas", 9, QFont.Weight.Bold))
        painter.setPen(QPen(QColor("#dce3f0")))
        tbl = st["table"]
        if len(tbl) > 26:
            tbl = tbl[:24] + "…"
        painter.drawText(
            QRectF(bx + pad, line1_y, _BADGE_W * 0.6 - pad, line1_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            tbl,
        )

        painter.setFont(QFont("Consolas", 8))
        painter.setPen(QPen(QColor("#f97316")))
        painter.drawText(
            QRectF(bx + _BADGE_W * 0.6, line1_y, _BADGE_W * 0.4 - pad, line1_h),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            self._fmt_speed(st["speed"]),
        )

        # ── Mini progress bar ─────────────────────────────────────────────
        bar_y   = by + 26
        bar_x   = bx + pad
        bar_w   = _BADGE_W - pad * 2

        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QBrush(QColor("#1a2535")))
        painter.drawRoundedRect(QRectF(bar_x, bar_y, bar_w, _BAR_H), 2, 2)

        pct = st["pct"]
        if pct > 0:
            fill_w = bar_w * pct / 100
            grad = QLinearGradient(bar_x, 0, bar_x + fill_w, 0)
            grad.setColorAt(0.0, QColor("#f97316"))
            grad.setColorAt(1.0, QColor("#9d6fff"))
            painter.setBrush(QBrush(grad))
            painter.drawRoundedRect(QRectF(bar_x, bar_y, fill_w, _BAR_H), 2, 2)

        # ── Line 3: rows + pct + elapsed ──────────────────────────────────
        line3_y = by + 35
        line3_h = 13

        r, t = st["rows_done"], st["rows_total"]
        if t > 0:
            rows_txt = f"{self._fmt_big(r)} / {self._fmt_big(t)}"
        else:
            rows_txt = f"{self._fmt_big(r)} rows"

        painter.setFont(QFont("Consolas", 8))
        painter.setPen(QPen(QColor("#6b7591")))
        painter.drawText(
            QRectF(bx + pad, line3_y, bar_w * 0.65, line3_h),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            rows_txt,
        )
        painter.setPen(QPen(QColor("#4a5568")))
        painter.drawText(
            QRectF(bx + bar_w * 0.65 + pad, line3_y, bar_w * 0.35 - pad, line3_h),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            f"{pct}%  {st['elapsed']}",
        )

    # ── Formatting helpers ────────────────────────────────────────────────────

    @staticmethod
    def _fmt_big(n: int) -> str:
        if n >= 1_000_000_000: return f"{n/1e9:.1f}B"
        if n >= 1_000_000:     return f"{n/1e6:.1f}M"
        if n >= 1_000:         return f"{n/1e3:.0f}K"
        return str(n)

    @staticmethod
    def _fmt_speed(rps: float) -> str:
        if rps >= 1_000_000: return f"{rps/1e6:.1f}M/s"
        if rps >= 1_000:     return f"{rps/1e3:.0f}K/s"
        return f"{rps:.0f}/s"
