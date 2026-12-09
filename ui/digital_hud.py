"""
Digital HUD — Translucent monitoring overlay.

A frameless, semi-transparent window that displays live migration + CDC
metrics in a futuristic heads-up-display style:
  - Glowing circular KPI nodes with icons
  - Dotted flow lines connecting them
  - Live event stream at the bottom
  - Error pulse when critical issues occur

Triggered:
  - Auto-shown on migration start / CDC start / error events
  - Manually toggled via the Monitoring button in side panel
"""
from __future__ import annotations

import time
from datetime import datetime

from PyQt6.QtCore import (
    Qt, QTimer, QPointF, QPropertyAnimation, QEasingCurve,
    pyqtProperty, pyqtSignal, QRectF,
)
from PyQt6.QtGui import (
    QColor, QPainter, QPen, QBrush, QRadialGradient,
    QLinearGradient, QFont, QPainterPath,
)
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QFrame, QTextEdit, QGraphicsDropShadowEffect,
)

# Theme import
try:
    from .theme import T
except Exception:
    class T:
        ACCENT     = "#f97316"
        ACCENT_DIM = "#ea5a0c"
        GREEN      = "#3fdb8b"
        RED        = "#ff5570"
        AMBER      = "#ffb547"
        TEXT       = "#e6ebf5"
        TEXT_SEC   = "#a8b3c7"
        TEXT_MUTED = "#6b7591"
        BG_DEEP    = "#06080d"


# ── Glowing KPI node ─────────────────────────────────────────────────────────

class GlowNode(QWidget):
    """A glowing circular metric node with an icon and label."""

    def __init__(self, icon: str, label: str, color: str = "#f97316",
                 parent=None):
        super().__init__(parent)
        self._icon  = icon
        self._label = label
        self._value = "--"
        self._color = QColor(color)
        self._active = False
        self._pulse  = 0.0
        self.setFixedSize(110, 130)

        # Pulse animation for active state
        self._pulse_timer = QTimer(self)
        self._pulse_timer.timeout.connect(self._on_pulse)
        self._pulse_dir = 1

    def set_value(self, value: str):
        self._value = value
        self.update()

    def set_active(self, active: bool):
        if active and not self._active:
            self._pulse_timer.start(40)
        elif not active and self._active:
            self._pulse_timer.stop()
            self._pulse = 0.0
        self._active = active
        self.update()

    def set_color(self, color: str):
        self._color = QColor(color)
        self.update()

    def _on_pulse(self):
        self._pulse += 0.04 * self._pulse_dir
        if self._pulse >= 1.0:
            self._pulse = 1.0
            self._pulse_dir = -1
        elif self._pulse <= 0.0:
            self._pulse = 0.0
            self._pulse_dir = 1
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        cx, cy = self.width() // 2, 52
        r = 34

        # Outer glow ring (pulse when active)
        glow_r = r + 10 + (self._pulse * 8 if self._active else 0)
        glow = QRadialGradient(QPointF(cx, cy), glow_r)
        c = QColor(self._color)
        c.setAlphaF(0.35 + (self._pulse * 0.3 if self._active else 0))
        glow.setColorAt(0.55, c)
        c2 = QColor(self._color)
        c2.setAlphaF(0.0)
        glow.setColorAt(1.0, c2)
        p.setBrush(QBrush(glow))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QPointF(cx, cy), glow_r, glow_r)

        # Main ring (thin circle)
        pen = QPen(self._color, 1.5)
        p.setPen(pen)
        p.setBrush(QBrush(QColor(6, 10, 16, 180)))
        p.drawEllipse(QPointF(cx, cy), r, r)

        # Inner arc accent
        pen2 = QPen(self._color, 2)
        p.setPen(pen2)
        p.drawArc(int(cx - r + 4), int(cy - r + 4),
                  int((r - 4) * 2), int((r - 4) * 2),
                  45 * 16, 90 * 16)

        # Icon (emoji) in center
        p.setPen(QPen(QColor(self._color).lighter(130)))
        f = QFont("Segoe UI Emoji", 18)
        p.setFont(f)
        icon_rect = QRectF(cx - r, cy - r + 4, r * 2, r * 2 - 8)
        p.drawText(icon_rect,
                   Qt.AlignmentFlag.AlignCenter,
                   self._icon)

        # Value below circle
        p.setPen(QPen(QColor(T.TEXT)))
        val_font = QFont("Inter", 11, QFont.Weight.Bold)
        p.setFont(val_font)
        p.drawText(QRectF(0, 93, self.width(), 16),
                   Qt.AlignmentFlag.AlignCenter, self._value)

        # Label under value
        p.setPen(QPen(QColor(T.TEXT_MUTED)))
        lbl_font = QFont("Inter", 8)
        lbl_font.setLetterSpacing(QFont.SpacingType.PercentageSpacing, 110)
        p.setFont(lbl_font)
        p.drawText(QRectF(0, 110, self.width(), 14),
                   Qt.AlignmentFlag.AlignCenter, self._label.upper())


# ── Flow line between nodes ──────────────────────────────────────────────────

class FlowCanvas(QWidget):
    """Draws animated dotted connection lines between KPI nodes."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self._connections: list[tuple[QPointF, QPointF, QColor]] = []
        self._dash_offset = 0.0
        self._timer = QTimer(self)
        self._timer.timeout.connect(self._tick)
        self._timer.start(60)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)

    def _tick(self):
        self._dash_offset -= 0.6
        if self._dash_offset < -20:
            self._dash_offset = 0
        self.update()

    def set_connections(self, connections):
        """connections = [(from_point, to_point, color), ...]"""
        self._connections = connections
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        for src, dst, color in self._connections:
            pen = QPen(color, 1.5, Qt.PenStyle.CustomDashLine)
            pen.setDashPattern([3, 5])
            pen.setDashOffset(self._dash_offset)
            p.setPen(pen)
            p.drawLine(src, dst)
            # Arrowhead
            self._draw_arrow(p, src, dst, color)

    def _draw_arrow(self, p, src, dst, color):
        import math
        dx = dst.x() - src.x()
        dy = dst.y() - src.y()
        d = math.hypot(dx, dy)
        if d < 1:
            return
        ux, uy = dx / d, dy / d
        # Place arrow near destination
        tip_x = dst.x() - ux * 8
        tip_y = dst.y() - uy * 8
        back_x = tip_x - ux * 8
        back_y = tip_y - uy * 8
        left_x = back_x - uy * 5
        left_y = back_y + ux * 5
        right_x = back_x + uy * 5
        right_y = back_y - ux * 5
        path = QPainterPath()
        path.moveTo(tip_x, tip_y)
        path.lineTo(left_x, left_y)
        path.lineTo(right_x, right_y)
        path.closeSubpath()
        p.setPen(Qt.PenStyle.NoPen)
        p.setBrush(QBrush(color))
        p.drawPath(path)


# ── Main HUD widget ──────────────────────────────────────────────────────────

class DigitalHUD(QWidget):
    """
    Translucent monitoring overlay.

    Can be used as:
      - Frameless floating dialog (call show_overlay())
      - Embedded widget (use as QWidget directly)
    """

    closed = pyqtSignal()

    def __init__(self, parent=None, embedded: bool = False):
        super().__init__(parent)
        self._embedded = embedded
        self._events: list[dict] = []
        self._start_time: float | None = None
        self._last_event_time = time.time()

        if not embedded:
            # Frameless, translucent floating window
            self.setWindowFlags(
                Qt.WindowType.FramelessWindowHint
                | Qt.WindowType.Tool
                | Qt.WindowType.WindowStaysOnTopHint
            )
            self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
            self.setMinimumSize(720, 480)
            self.resize(820, 540)

        self._build_ui()

        # Uptime timer
        self._uptime_timer = QTimer(self)
        self._uptime_timer.timeout.connect(self._update_uptime)
        self._uptime_timer.start(1000)

    # ── UI ────────────────────────────────────────────────────────────────

    def _build_ui(self):
        root = QVBoxLayout(self)
        root.setContentsMargins(12, 12, 12, 12)
        root.setSpacing(10)

        # Glass frame — translucent, bordered
        self._glass = QFrame()
        self._glass.setObjectName("hud_glass")
        self._glass.setStyleSheet("""
            QFrame#hud_glass {
                background: rgba(8, 14, 24, 0.82);
                border: 1px solid rgba(249, 115, 22, 0.35);
                border-radius: 14px;
            }
        """)

        # Subtle drop-shadow for the glass effect
        shadow = QGraphicsDropShadowEffect(self)
        shadow.setBlurRadius(40)
        shadow.setColor(QColor(0, 212, 255, 80))
        shadow.setOffset(0, 0)
        self._glass.setGraphicsEffect(shadow)

        glay = QVBoxLayout(self._glass)
        glay.setContentsMargins(18, 14, 18, 14)
        glay.setSpacing(10)

        # Title bar
        glay.addLayout(self._build_title_bar())

        # Status line
        self._status_lbl = QLabel("Idle — waiting for migration / CDC events…")
        self._status_lbl.setStyleSheet(
            "color:#6b7591; font-size:10px; letter-spacing:0.05em;"
        )
        glay.addWidget(self._status_lbl)

        # Flow canvas + KPI nodes
        flow_container = QWidget()
        flow_container.setMinimumHeight(160)
        self._flow_canvas = FlowCanvas(flow_container)
        self._flow_canvas.setGeometry(0, 0, 800, 160)

        # Layout nodes horizontally: Source -> Extract -> Transform -> Load -> Target
        nodes_row = QHBoxLayout(flow_container)
        nodes_row.setContentsMargins(0, 10, 0, 10)
        nodes_row.setSpacing(10)

        self._node_src    = GlowNode("🗄", "Source",    "#58a6ff")
        self._node_extr   = GlowNode("⬇", "Extract",   "#f97316")
        self._node_tfm    = GlowNode("⚡", "Transform", "#a78bfa")
        self._node_load   = GlowNode("⬆", "Load",      "#3fdb8b")
        self._node_tgt    = GlowNode("📦", "Target",    "#ffb547")

        for n in (self._node_src, self._node_extr, self._node_tfm,
                  self._node_load, self._node_tgt):
            nodes_row.addWidget(n)

        glay.addWidget(flow_container)

        # Update flow lines on resize
        flow_container.resizeEvent = self._update_flow_lines

        # KPI metrics row (secondary)
        kpi_row = QHBoxLayout()
        kpi_row.setSpacing(12)
        self._kpi_throughput = self._kpi_card("0", "rows/sec", "#f97316")
        self._kpi_tables     = self._kpi_card("0/0", "tables",   "#3fdb8b")
        self._kpi_events     = self._kpi_card("0", "events",    "#a78bfa")
        self._kpi_errors     = self._kpi_card("0", "errors",    "#ff5570")
        self._kpi_uptime     = self._kpi_card("00:00:00", "uptime", "#ffb547")
        for w in (self._kpi_throughput, self._kpi_tables,
                  self._kpi_events, self._kpi_errors, self._kpi_uptime):
            kpi_row.addWidget(w)
        glay.addLayout(kpi_row)

        # Event stream
        stream_lbl = QLabel("⟶  LIVE EVENT STREAM")
        stream_lbl.setStyleSheet(
            "color:#f97316; font-size:9px; font-weight:bold; "
            "letter-spacing:0.15em; padding-top:4px;"
        )
        glay.addWidget(stream_lbl)

        self._stream = QTextEdit()
        self._stream.setReadOnly(True)
        self._stream.setFont(QFont("JetBrains Mono", 9))
        self._stream.setStyleSheet("""
            QTextEdit {
                background: rgba(0, 0, 0, 0.4);
                color: #a8b3c7;
                border: 1px solid rgba(249, 115, 22, 0.15);
                border-radius: 6px;
                padding: 8px;
            }
        """)
        self._stream.setFixedHeight(120)
        glay.addWidget(self._stream)

        root.addWidget(self._glass)

    def _build_title_bar(self) -> QHBoxLayout:
        row = QHBoxLayout()
        row.setSpacing(10)

        # Pulse indicator
        self._pulse_dot = QLabel("●")
        self._pulse_dot.setStyleSheet(
            "color:#3fdb8b; font-size:14px;"
        )
        row.addWidget(self._pulse_dot)

        # Title
        title = QLabel("DBMIGRATEPRO · LIVE HUD")
        title.setStyleSheet(
            "color:#e6ebf5; font-size:13px; font-weight:bold; "
            "letter-spacing:0.25em;"
        )
        row.addWidget(title)

        # Subtitle / badge
        self._badge = QLabel("MONITORING")
        self._badge.setStyleSheet(
            "color:#f97316; font-size:9px; font-weight:bold; "
            "letter-spacing:0.15em; "
            "background: rgba(249, 115, 22, 0.12); "
            "border: 1px solid rgba(249, 115, 22, 0.4); "
            "border-radius: 10px; "
            "padding: 2px 10px; margin-left: 8px;"
        )
        row.addWidget(self._badge)

        row.addStretch()

        # Close button (only in floating mode)
        if not self._embedded:
            close_btn = QPushButton("✕")
            close_btn.setFixedSize(28, 24)
            close_btn.setStyleSheet("""
                QPushButton {
                    background: rgba(255, 85, 112, 0.08);
                    color: #ff5570;
                    border: 1px solid rgba(255, 85, 112, 0.3);
                    border-radius: 4px;
                    font-size: 13px; font-weight: bold;
                }
                QPushButton:hover {
                    background: rgba(255, 85, 112, 0.2);
                }
            """)
            close_btn.clicked.connect(self.close)
            row.addWidget(close_btn)

        return row

    def _kpi_card(self, value: str, label: str, color: str) -> QFrame:
        card = QFrame()
        card.setStyleSheet(f"""
            QFrame {{
                background: rgba(0, 0, 0, 0.3);
                border: 1px solid {color}33;
                border-radius: 8px;
            }}
        """)
        l = QVBoxLayout(card)
        l.setContentsMargins(10, 8, 10, 8)
        l.setSpacing(2)

        val = QLabel(value)
        val.setStyleSheet(
            f"color:{color}; font-size:16px; font-weight:bold; "
            f"background:transparent; border:none;"
        )
        val.setAlignment(Qt.AlignmentFlag.AlignCenter)

        lbl = QLabel(label.upper())
        lbl.setStyleSheet(
            "color:#6b7591; font-size:8px; font-weight:bold; "
            "letter-spacing:0.15em; background:transparent; border:none;"
        )
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)

        l.addWidget(val)
        l.addWidget(lbl)

        # Store refs for updates
        card._val_lbl = val
        return card

    def _update_flow_lines(self, _event=None):
        """Recalculate arrow positions between KPI nodes."""
        nodes = [self._node_src, self._node_extr, self._node_tfm,
                 self._node_load, self._node_tgt]
        if not nodes[0].parent():
            return

        parent = nodes[0].parent()
        self._flow_canvas.setGeometry(0, 0, parent.width(), parent.height())

        connections = []
        colors = ["#58a6ff", "#f97316", "#a78bfa", "#3fdb8b"]
        for i in range(len(nodes) - 1):
            a, b = nodes[i], nodes[i + 1]
            # Right edge of a -> left edge of b (circle center at y=52)
            ax = a.x() + a.width() - 18
            ay = a.y() + 52
            bx = b.x() + 18
            by = b.y() + 52
            connections.append(
                (QPointF(ax, ay), QPointF(bx, by), QColor(colors[i]))
            )
        self._flow_canvas.set_connections(connections)
        self._flow_canvas.raise_()

    # ── Public API ────────────────────────────────────────────────────────

    def start_session(self, kind: str = "MIGRATION"):
        """Called when migration or CDC starts."""
        self._start_time = time.time()
        self._badge.setText(kind.upper())
        self._badge.setStyleSheet(self._badge.styleSheet().replace(
            "#f97316", "#3fdb8b"))
        self._pulse_dot.setStyleSheet("color:#3fdb8b; font-size:14px;")
        self._status_lbl.setText(f"{kind} active — streaming telemetry…")
        self._status_lbl.setStyleSheet(
            "color:#3fdb8b; font-size:10px; letter-spacing:0.05em;")

        # Activate all pipeline nodes
        for n in (self._node_src, self._node_extr, self._node_tfm,
                  self._node_load, self._node_tgt):
            n.set_active(True)

        self.log_event(f"▶ {kind} session started", "ok")

    def stop_session(self):
        """Called when migration / CDC stops."""
        self._badge.setText("IDLE")
        self._pulse_dot.setStyleSheet("color:#6b7591; font-size:14px;")
        self._status_lbl.setText("Session ended — telemetry paused")
        self._status_lbl.setStyleSheet(
            "color:#6b7591; font-size:10px; letter-spacing:0.05em;")

        for n in (self._node_src, self._node_extr, self._node_tfm,
                  self._node_load, self._node_tgt):
            n.set_active(False)

        self.log_event("■ Session stopped", "info")

    def update_throughput(self, rows_per_sec: float):
        self._kpi_throughput._val_lbl.setText(f"{rows_per_sec:,.0f}")

    def update_tables(self, done: int, total: int):
        self._kpi_tables._val_lbl.setText(f"{done}/{total}")

    def update_events(self, count: int):
        self._kpi_events._val_lbl.setText(f"{count:,}")

    def update_errors(self, count: int):
        self._kpi_errors._val_lbl.setText(f"{count:,}")
        if count > 0:
            self._kpi_errors.setStyleSheet(
                "QFrame { background: rgba(255,85,112,0.15); "
                "border: 1px solid rgba(255,85,112,0.5); border-radius: 8px; }"
            )

    def log_event(self, message: str, level: str = "info"):
        """Append a line to the event stream."""
        ts = datetime.now().strftime("%H:%M:%S")
        colors = {
            "ok":    "#3fdb8b",
            "info":  "#f97316",
            "warn":  "#ffb547",
            "error": "#ff5570",
        }
        color = colors.get(level, "#a8b3c7")
        line = (
            f'<span style="color:#3d4660">[{ts}]</span> '
            f'<span style="color:{color}">{message}</span>'
        )
        self._stream.append(line)
        sb = self._stream.verticalScrollBar()
        sb.setValue(sb.maximum())

    def notify_error(self, message: str):
        """Pulse red and log an error event."""
        self.log_event(f"✖ {message}", "error")

    def _update_uptime(self):
        if self._start_time:
            elapsed = int(time.time() - self._start_time)
            h, r = divmod(elapsed, 3600)
            m, s = divmod(r, 60)
            self._kpi_uptime._val_lbl.setText(
                f"{h:02d}:{m:02d}:{s:02d}")

    # ── Events ────────────────────────────────────────────────────────────

    def closeEvent(self, event):
        self.closed.emit()
        super().closeEvent(event)

    def mousePressEvent(self, event):
        """Enable drag-to-move for frameless window."""
        if not self._embedded and event.button() == Qt.MouseButton.LeftButton:
            self._drag_pos = event.globalPosition().toPoint() - self.frameGeometry().topLeft()
            event.accept()

    def mouseMoveEvent(self, event):
        if (not self._embedded
                and event.buttons() & Qt.MouseButton.LeftButton
                and hasattr(self, '_drag_pos')):
            self.move(event.globalPosition().toPoint() - self._drag_pos)
            event.accept()


# ── Demo launcher ────────────────────────────────────────────────────────────

if __name__ == "__main__":
    import sys
    from PyQt6.QtWidgets import QApplication
    app = QApplication(sys.argv)
    try:
        from ui.theme import apply_theme
        apply_theme(app)
    except Exception:
        pass
    hud = DigitalHUD()
    hud.show()
    hud.start_session("MIGRATION")
    hud.log_event("Connected to Oracle source", "ok")
    hud.log_event("Fetching schema metadata...", "info")
    hud.update_tables(3, 17)
    hud.update_throughput(2500)
    hud.update_events(4200)
    sys.exit(app.exec())
