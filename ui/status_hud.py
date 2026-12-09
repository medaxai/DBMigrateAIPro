"""
StatusHUD -- Frameless, always-on-top, semi-transparent overlay widget
showing real-time migration status with a futuristic digital aesthetic.

All elements are drawn via QPainter (double-buffered to a QPixmap first
for flicker-free rendering on Windows).  Animated at 50 ms intervals.
"""
from __future__ import annotations

import math
from collections import deque
from typing import List, Optional

from PyQt6.QtCore import (
    QPointF, QRectF, Qt, QTimer, pyqtSignal, QPoint,
)
from PyQt6.QtGui import (
    QColor, QConicalGradient, QFont, QLinearGradient,
    QPainter, QPainterPath, QPen, QPixmap, QBrush,
    QRadialGradient, QMouseEvent, QPaintEvent,
)
from PyQt6.QtWidgets import QWidget

from ai.autopilot import AutoPilotStatus, Phase


# ── Colour palette ───────────────────────────────────────────────────────────

C_BG     = QColor(6, 9, 18, 210)
C_ACCENT = QColor(0, 212, 255)
C_GREEN  = QColor(45, 186, 110)
C_RED    = QColor(255, 77, 106)
C_ORANGE = QColor(255, 159, 67)
C_YELLOW = QColor(255, 208, 0)
C_PURPLE = QColor(167, 139, 250)
C_TEXT   = QColor(201, 209, 217)
C_MUTED  = QColor(139, 148, 158)
C_BORDER = QColor(30, 37, 51)

# Fonts (cached for reuse) ────────────────────────────────────────────────────

def _font(family: str = "Segoe UI", size: int = 10,
          bold: bool = False, mono: bool = False) -> QFont:
    f = QFont("Consolas" if mono else family, size)
    if bold:
        f.setWeight(QFont.Weight.Bold)
    return f

_F_TITLE   = _font(size=12, bold=True)
_F_BIG     = _font(size=22, bold=True)
_F_MEDIUM  = _font(size=14, bold=True)
_F_SMALL   = _font(size=10)
_F_TINY    = _font(size=8)
_F_KPI_VAL = _font(size=16, bold=True)
_F_KPI_LBL = _font(size=8)
_F_MONO    = _font(size=10, mono=True)
_F_MONO_SM = _font(size=8, mono=True)
_F_TICKER  = _font(size=9)

# ── Helpers ──────────────────────────────────────────────────────────────────

def _fmt_count(n: int) -> str:
    if n >= 1_000_000:
        return f"{n / 1_000_000:.1f}M"
    if n >= 1_000:
        return f"{n / 1_000:.1f}K"
    return str(n)


def _fmt_eta(seconds: float) -> str:
    if seconds <= 0 or seconds > 360_000:
        return "--:--:--"
    h, rem = divmod(int(seconds), 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def _fmt_speed(rps: float) -> str:
    if rps >= 1_000_000:
        return f"{rps / 1_000_000:.1f}M/s"
    if rps >= 1_000:
        return f"{rps / 1_000:.1f}K/s"
    return f"{rps:.0f}/s"


def _lerp_color(a: QColor, b: QColor, t: float) -> QColor:
    t = max(0.0, min(1.0, t))
    return QColor(
        int(a.red()   + (b.red()   - a.red())   * t),
        int(a.green() + (b.green() - a.green()) * t),
        int(a.blue()  + (b.blue()  - a.blue())  * t),
        int(a.alpha() + (b.alpha() - a.alpha()) * t),
    )


# ── StatusHUD ────────────────────────────────────────────────────────────────

class StatusHUD(QWidget):
    """
    Frameless, always-on-top, semi-transparent HUD overlay that displays
    real-time migration progress, KPIs, a throughput sparkline, current
    table indicator, and a scrolling issue ticker.
    """

    closed = pyqtSignal()

    _WIDTH  = 320
    _HEIGHT = 480

    # Layout constants
    _HEADER_H       = 40
    _ARC_SIZE        = 120
    _ARC_TOP         = 48
    _KPI_TOP         = 178
    _KPI_CELL_W      = 93
    _KPI_CELL_H      = 48
    _KPI_COLS        = 3
    _KPI_ROWS        = 2
    _SPARK_TOP       = 282
    _SPARK_H         = 56
    _TABLE_TOP       = 346
    _TABLE_H         = 52
    _TICKER_TOP      = 406
    _TICKER_H        = 30
    _PAD             = 20

    def __init__(self, parent=None):
        super().__init__(
            parent,
            Qt.WindowType.FramelessWindowHint
            | Qt.WindowType.WindowStaysOnTopHint
            | Qt.WindowType.Tool,
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setFixedSize(self._WIDTH, self._HEIGHT)

        # ── state ────────────────────────────────────────────────────────────
        self._phase: Phase = Phase.IDLE
        self._phase_label: str = "IDLE"
        self._progress: float = 0.0
        self._tables_done: int = 0
        self._tables_total: int = 0
        self._rows_done: int = 0
        self._rows_total: int = 0
        self._throughput: float = 0.0
        self._issues: int = 0
        self._fixed: int = 0
        self._eta_seconds: float = 0.0
        self._current_table: str = ""
        self._current_table_rows_done: int = 0
        self._current_table_rows_total: int = 0
        self._current_table_pct: float = 0.0

        # sparkline data
        self._spark_data: deque[float] = deque(maxlen=30)
        self._spark_max: float = 1.0

        # issue ticker
        self._ticker_text: str = ""
        self._ticker_color: QColor = C_MUTED
        self._ticker_offset: float = 0.0

        # animation phase 0..1
        self._phase_anim: float = 0.0

        # drag support
        self._drag_pos: Optional[QPoint] = None

        # double-buffer pixmap
        self._buffer: Optional[QPixmap] = None

        # ── animation timer (50 ms ~ 20 fps) ────────────────────────────────
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(50)

    # ── Public API ───────────────────────────────────────────────────────────

    def update_status(self, status: AutoPilotStatus) -> None:
        """Receive a status snapshot from AutoPilot."""
        self._phase = status.phase
        self._phase_label = status.phase_label
        self._progress = status.progress_pct
        self._tables_done = status.tables_done
        self._tables_total = status.tables_total
        self._rows_done = status.rows_done
        self._rows_total = status.rows_total
        self._throughput = status.throughput
        self._issues = status.issues_detected
        self._fixed = status.issues_fixed
        self._eta_seconds = status.eta_seconds
        self._current_table = status.current_table

        # sparkline
        if status.throughput > 0:
            self._spark_data.append(status.throughput)
            if status.throughput > self._spark_max:
                self._spark_max = status.throughput * 1.1
            elif len(self._spark_data) > 5:
                local_max = max(self._spark_data)
                if local_max < self._spark_max * 0.4:
                    self._spark_max = local_max * 1.2

        # current table progress from table_results
        for tr in status.table_results:
            if tr.table_name == status.current_table:
                self._current_table_rows_done = tr.rows_done
                self._current_table_rows_total = tr.rows_total
                self._current_table_pct = (
                    100.0 * tr.rows_done / tr.rows_total
                    if tr.rows_total > 0 else 0.0
                )
                break

        # issue ticker — show latest issue from table_results
        latest_issue = ""
        latest_severity = "info"
        for tr in reversed(status.table_results):
            if tr.issues:
                iss = tr.issues[-1]
                latest_issue = f"[{iss.severity.name}] {iss.description}"
                latest_severity = iss.severity.name
                break
        if latest_issue and latest_issue != self._ticker_text:
            self._ticker_text = latest_issue
            self._ticker_offset = float(self._WIDTH)
            if latest_severity == "CRITICAL":
                self._ticker_color = C_RED
            elif latest_severity == "WARNING":
                self._ticker_color = C_ORANGE
            else:
                self._ticker_color = C_YELLOW

    # ── Animation tick ───────────────────────────────────────────────────────

    def _tick(self) -> None:
        self._phase_anim = (self._phase_anim + 0.02) % 1.0

        # scroll ticker
        if self._ticker_text:
            self._ticker_offset -= 1.8
            text_w = len(self._ticker_text) * 7
            if self._ticker_offset < -text_w:
                self._ticker_offset = float(self._WIDTH)

        # decrement ETA
        if self._eta_seconds > 0:
            self._eta_seconds = max(0.0, self._eta_seconds - 0.05)

        self.update()

    # ── Drag support ─────────────────────────────────────────────────────────

    def mousePressEvent(self, ev: QMouseEvent) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            # close button hit-test (top-right 28x28)
            if ev.position().x() > self._WIDTH - 36 and ev.position().y() < 36:
                self._timer.stop()
                self.closed.emit()
                self.close()
                return
            self._drag_pos = ev.globalPosition().toPoint() - self.frameGeometry().topLeft()
        ev.accept()

    def mouseMoveEvent(self, ev: QMouseEvent) -> None:
        if self._drag_pos is not None and ev.buttons() & Qt.MouseButton.LeftButton:
            self.move(ev.globalPosition().toPoint() - self._drag_pos)
        ev.accept()

    def mouseReleaseEvent(self, ev: QMouseEvent) -> None:
        self._drag_pos = None
        ev.accept()

    # ── Painting (double-buffered) ───────────────────────────────────────────

    def paintEvent(self, event: QPaintEvent) -> None:
        W, H = self._WIDTH, self._HEIGHT

        # paint into off-screen buffer
        if self._buffer is None or self._buffer.size() != self.size():
            self._buffer = QPixmap(self.size())
        self._buffer.fill(QColor(0, 0, 0, 0))

        p = QPainter(self._buffer)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setRenderHint(QPainter.RenderHint.TextAntialiasing)

        self._paint_background(p, W, H)
        self._paint_header(p, W)
        self._paint_progress_arc(p, W)
        self._paint_kpi_grid(p, W)
        self._paint_sparkline(p, W)
        self._paint_current_table(p, W)
        self._paint_ticker(p, W)
        self._paint_close_button(p, W)

        p.end()

        # blit buffer to widget
        wp = QPainter(self)
        wp.drawPixmap(0, 0, self._buffer)
        wp.end()

    # ── Background ───────────────────────────────────────────────────────────

    def _paint_background(self, p: QPainter, W: int, H: int) -> None:
        path = QPainterPath()
        path.addRoundedRect(QRectF(0, 0, W, H), 14, 14)
        p.setClipPath(path)

        # solid dark bg
        p.fillRect(0, 0, W, H, C_BG)

        # subtle radial glow behind the arc
        cx, cy = W / 2, self._ARC_TOP + self._ARC_SIZE / 2
        glow = QRadialGradient(cx, cy, 100)
        glow.setColorAt(0.0, QColor(0, 100, 160, 30))
        glow.setColorAt(1.0, QColor(0, 0, 0, 0))
        p.fillRect(0, 0, W, H, QBrush(glow))

        # border
        p.setClipping(False)
        border_pen = QPen(C_BORDER, 1.0)
        p.setPen(border_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawRoundedRect(QRectF(0.5, 0.5, W - 1, H - 1), 14, 14)

    # ── Header ───────────────────────────────────────────────────────────────

    def _paint_header(self, p: QPainter, W: int) -> None:
        # Title
        p.setFont(_F_TITLE)
        p.setPen(C_ACCENT)
        p.drawText(QRectF(self._PAD, 10, W - 80, 22),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   "DBMigratePro HUD")

        # Pulsing phase dot
        pulse = 0.5 + 0.5 * math.sin(self._phase_anim * 2 * math.pi)
        dot_color = self._phase_dot_color()
        dot_color.setAlpha(int(120 + 135 * pulse))
        dot_x = self._PAD + 138
        dot_y = 20
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(dot_color))
        p.drawEllipse(QPointF(dot_x, dot_y), 4, 4)

        # glow ring around dot
        glow_col = QColor(dot_color)
        glow_col.setAlpha(int(40 * pulse))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.setPen(QPen(glow_col, 1.5))
        p.drawEllipse(QPointF(dot_x, dot_y), 7 + 2 * pulse, 7 + 2 * pulse)

        # Phase label text
        p.setFont(_F_TINY)
        p.setPen(C_MUTED)
        p.drawText(QRectF(dot_x + 12, 12, 100, 16),
                   Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft,
                   self._phase_label)

    def _phase_dot_color(self) -> QColor:
        if self._phase in (Phase.DONE,):
            return QColor(C_GREEN)
        if self._phase in (Phase.FAILED,):
            return QColor(C_RED)
        if self._phase in (Phase.PAUSED, Phase.AWAITING_APPROVAL):
            return QColor(C_YELLOW)
        if self._phase in (Phase.FIXING,):
            return QColor(C_ORANGE)
        return QColor(C_ACCENT)

    # ── Close button ─────────────────────────────────────────────────────────

    def _paint_close_button(self, p: QPainter, W: int) -> None:
        cx, cy = W - 22, 18
        r = 10
        # hover region bg
        bg = QColor(C_RED)
        bg.setAlpha(25)
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(bg))
        p.drawEllipse(QPointF(cx, cy), r, r)
        # X
        p.setPen(QPen(C_RED, 1.6))
        d = 4
        p.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))
        p.drawLine(QPointF(cx + d, cy - d), QPointF(cx - d, cy + d))

    # ── Circular progress arc ────────────────────────────────────────────────

    def _paint_progress_arc(self, p: QPainter, W: int) -> None:
        size = self._ARC_SIZE
        cx = W / 2
        cy = self._ARC_TOP + size / 2
        r = size / 2 - 8
        arc_rect = QRectF(cx - r, cy - r, r * 2, r * 2)
        pen_w = 8
        start_angle = 90 * 16   # 12 o'clock in Qt angles

        # track arc (full circle)
        track_pen = QPen(C_BORDER, pen_w)
        track_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(track_pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawArc(arc_rect, 0, 360 * 16)

        # progress arc
        if self._progress > 0:
            span = -int(360 * 16 * self._progress / 100.0)
            t = self._progress / 100.0
            arc_color = _lerp_color(C_ACCENT, C_GREEN, t)
            arc_pen = QPen(arc_color, pen_w)
            arc_pen.setCapStyle(Qt.PenCapStyle.RoundCap)
            p.setPen(arc_pen)
            p.drawArc(arc_rect, start_angle, span)

        # centre: percentage
        p.setFont(_F_BIG)
        p.setPen(C_TEXT)
        p.drawText(QRectF(cx - r, cy - 16, r * 2, 32),
                   Qt.AlignmentFlag.AlignCenter,
                   f"{self._progress:.0f}%")

        # phase label below percentage
        p.setFont(_F_TINY)
        p.setPen(C_MUTED)
        p.drawText(QRectF(cx - r, cy + 14, r * 2, 16),
                   Qt.AlignmentFlag.AlignCenter,
                   self._phase_label)

    # ── KPI grid (2x3) ──────────────────────────────────────────────────────

    def _paint_kpi_grid(self, p: QPainter, W: int) -> None:
        kpis = [
            (_fmt_count(self._tables_done) + "/" + _fmt_count(self._tables_total),
             "Tables", C_GREEN),
            (_fmt_count(self._rows_done),
             "Rows", C_ACCENT),
            (_fmt_speed(self._throughput),
             "Speed", C_PURPLE),
            (str(self._issues),
             "Issues", C_RED if self._issues > 0 else C_ORANGE),
            (str(self._fixed),
             "Fixed", C_GREEN),
            (_fmt_eta(self._eta_seconds),
             "ETA", C_YELLOW),
        ]

        grid_w = self._KPI_CELL_W * self._KPI_COLS
        x0 = (W - grid_w) / 2
        y0 = self._KPI_TOP

        for idx, (value, label, color) in enumerate(kpis):
            col = idx % self._KPI_COLS
            row = idx // self._KPI_COLS
            cx = x0 + col * self._KPI_CELL_W + self._KPI_CELL_W / 2
            cy = y0 + row * self._KPI_CELL_H

            # value
            p.setFont(_F_KPI_VAL)
            p.setPen(color)
            p.drawText(QRectF(cx - 46, cy, 92, 22),
                       Qt.AlignmentFlag.AlignCenter, value)

            # label
            p.setFont(_F_KPI_LBL)
            p.setPen(C_MUTED)
            p.drawText(QRectF(cx - 46, cy + 22, 92, 14),
                       Qt.AlignmentFlag.AlignCenter, label)

        # separator line below KPI grid
        sep_y = y0 + self._KPI_ROWS * self._KPI_CELL_H + 4
        p.setPen(QPen(C_BORDER, 0.5))
        p.drawLine(QPointF(self._PAD, sep_y), QPointF(W - self._PAD, sep_y))

    # ── Sparkline ────────────────────────────────────────────────────────────

    def _paint_sparkline(self, p: QPainter, W: int) -> None:
        x0 = self._PAD
        y0 = self._SPARK_TOP
        sw = W - 2 * self._PAD
        sh = self._SPARK_H
        pad = 4

        # label
        p.setFont(_F_TINY)
        p.setPen(C_MUTED)
        p.drawText(QRectF(x0, y0 - 14, sw, 14),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom,
                   "THROUGHPUT")

        # background area
        bg = QColor(C_BORDER)
        bg.setAlpha(30)
        p.fillRect(QRectF(x0, y0, sw, sh), bg)

        # grid lines
        grid_pen = QPen(QColor(30, 37, 51, 68), 0.5)
        p.setPen(grid_pen)
        for i in range(1, 4):
            gy = y0 + sh * i / 4
            p.drawLine(QPointF(x0, gy), QPointF(x0 + sw, gy))

        data = list(self._spark_data)
        if len(data) < 2:
            p.setFont(_F_SMALL)
            p.setPen(C_MUTED)
            p.drawText(QRectF(x0, y0, sw, sh),
                       Qt.AlignmentFlag.AlignCenter, "Waiting for data...")
            return

        n = len(data)
        mx = self._spark_max if self._spark_max > 0 else 1.0
        xs = [x0 + pad + (sw - 2 * pad) * i / (n - 1) for i in range(n)]
        ys = [y0 + sh - pad - (sh - 2 * pad) * (v / mx) for v in data]

        # build path
        line_path = QPainterPath()
        line_path.moveTo(xs[0], ys[0])
        for x, y in zip(xs[1:], ys[1:]):
            line_path.lineTo(x, y)

        # filled area
        fill_path = QPainterPath(line_path)
        fill_path.lineTo(xs[-1], y0 + sh - pad)
        fill_path.lineTo(xs[0], y0 + sh - pad)
        fill_path.closeSubpath()

        fill_col = QColor(C_ACCENT)
        fill_col.setAlpha(40)
        p.fillPath(fill_path, QBrush(fill_col))

        # line
        p.setPen(QPen(C_ACCENT, 1.5))
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPath(line_path)

        # latest value dot
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(C_ACCENT))
        p.drawEllipse(QPointF(xs[-1], ys[-1]), 3, 3)

        # current value label
        p.setFont(_F_MONO_SM)
        p.setPen(C_ACCENT)
        p.drawText(QRectF(x0, y0, sw, 14),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop,
                   _fmt_speed(data[-1]))

    # ── Current table indicator ──────────────────────────────────────────────

    def _paint_current_table(self, p: QPainter, W: int) -> None:
        x0 = self._PAD
        y0 = self._TABLE_TOP
        tw = W - 2 * self._PAD

        # section label
        p.setFont(_F_TINY)
        p.setPen(C_MUTED)
        p.drawText(QRectF(x0, y0, tw, 14),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom,
                   "CURRENT TABLE")

        if not self._current_table:
            p.setFont(_F_MONO)
            p.setPen(QColor(C_MUTED))
            p.drawText(QRectF(x0, y0 + 14, tw, 20),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       "-- none --")
            return

        # table name
        p.setFont(_F_MONO)
        p.setPen(C_TEXT)
        name_rect = QRectF(x0, y0 + 14, tw, 18)
        p.drawText(name_rect,
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   self._current_table)

        # mini progress bar (4px height)
        bar_y = y0 + 34
        bar_h = 4
        # track
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(C_BORDER))
        p.drawRoundedRect(QRectF(x0, bar_y, tw, bar_h), 2, 2)
        # fill
        fill_w = tw * self._current_table_pct / 100.0
        if fill_w > 0:
            fill_col = _lerp_color(C_ACCENT, C_GREEN,
                                   self._current_table_pct / 100.0)
            p.setBrush(QBrush(fill_col))
            p.drawRoundedRect(QRectF(x0, bar_y, fill_w, bar_h), 2, 2)

        # row counter
        p.setFont(_F_MONO_SM)
        p.setPen(C_MUTED)
        counter = (f"{_fmt_count(self._current_table_rows_done)}"
                   f" / {_fmt_count(self._current_table_rows_total)}")
        p.drawText(QRectF(x0, bar_y + 6, tw, 14),
                   Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop,
                   counter)

    # ── Issue ticker ─────────────────────────────────────────────────────────

    def _paint_ticker(self, p: QPainter, W: int) -> None:
        x0 = self._PAD
        y0 = self._TICKER_TOP
        tw = W - 2 * self._PAD

        # section label
        p.setFont(_F_TINY)
        p.setPen(C_MUTED)
        p.drawText(QRectF(x0, y0 - 14, tw, 14),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignBottom,
                   "ISSUES")

        if not self._ticker_text:
            p.setFont(_F_TICKER)
            p.setPen(QColor(C_MUTED))
            p.drawText(QRectF(x0, y0, tw, self._TICKER_H),
                       Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                       "No issues detected")
            return

        # clip to ticker region
        p.save()
        p.setClipRect(QRectF(x0, y0, tw, self._TICKER_H))

        # scrolling text
        p.setFont(_F_TICKER)
        p.setPen(self._ticker_color)
        text_x = x0 + self._ticker_offset
        p.drawText(QRectF(text_x, y0, 2000, self._TICKER_H),
                   Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
                   self._ticker_text)

        p.restore()

        # separator above ticker
        p.setPen(QPen(C_BORDER, 0.5))
        p.drawLine(QPointF(x0, y0 - 16), QPointF(x0 + tw, y0 - 16))

    # ── Cleanup ──────────────────────────────────────────────────────────────

    def closeEvent(self, event) -> None:
        self._timer.stop()
        self.closed.emit()
        super().closeEvent(event)
