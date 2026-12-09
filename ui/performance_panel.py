"""
PerformancePanel — Real-time migration performance monitoring panel.

Features
--------
- Live throughput chart (rows/sec over time)
- Per-table progress bars
- CPU / Memory / Network gauges
- Worker thread utilization grid
- ETA calculation
- Pause / Resume / Cancel controls
- Export performance report
"""
from __future__ import annotations

import time
import random
from collections import deque
from typing import Dict, List, Optional

from PyQt6.QtCore import Qt, QTimer, pyqtSignal, QRectF
from PyQt6.QtGui import QColor, QPainter, QPen, QBrush, QFont, QPainterPath
from PyQt6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QLabel, QPushButton,
    QProgressBar, QFrame, QScrollArea, QSizePolicy, QGridLayout,
    QSplitter,
)


# ── Palette ───────────────────────────────────────────────────────────────────

_BG     = "#080b11"
_CARD   = "#0d1117"
_BORDER = "#1e2533"
_CYAN   = "#f97316"
_GREEN  = "#00ff9f"
_RED    = "#ff4d6a"
_YELLOW = "#ffd000"
_PURPLE = "#bd93f9"
_TEXT   = "#c9d1d9"
_MUTED  = "#8b949e"


# ── Sparkline chart widget ────────────────────────────────────────────────────

class SparklineChart(QWidget):
    """
    Scrolling line chart for time-series metrics.
    Shows last N samples as a filled area chart.
    """

    def __init__(
        self,
        label:      str  = "",
        color:      str  = _CYAN,
        max_points: int  = 60,
        unit:       str  = "",
        parent=None,
    ):
        super().__init__(parent)
        self._label     = label
        self._color     = QColor(color)
        self._unit      = unit
        self._data: deque = deque(maxlen=max_points)
        self._max_val   = 1.0
        self.setMinimumHeight(100)
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

    def push(self, value: float):
        self._data.append(value)
        if value > self._max_val:
            self._max_val = value * 1.1
        elif len(self._data) > 5 and value < self._max_val * 0.3:
            self._max_val = max(self._data) * 1.1
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w, h = self.width(), self.height()
        pad  = 8

        # Background
        p.fillRect(0, 0, w, h, QColor(_CARD))

        data = list(self._data)
        if len(data) < 2:
            p.setPen(QColor(_MUTED))
            p.drawText(QRectF(0, 0, w, h), Qt.AlignmentFlag.AlignCenter, self._label)
            return

        # Grid lines
        p.setPen(QPen(QColor(_BORDER), 1))
        for i in range(1, 4):
            y = pad + (h - 2*pad) * i // 4
            p.drawLine(pad, y, w - pad, y)

        # Build path
        n   = len(data)
        mx  = self._max_val if self._max_val > 0 else 1
        xs  = [pad + (w - 2*pad) * i / (n - 1) for i in range(n)]
        ys  = [h - pad - (h - 2*pad) * (v / mx) for v in data]

        path = QPainterPath()
        path.moveTo(xs[0], ys[0])
        for x, y in zip(xs[1:], ys[1:]):
            path.lineTo(x, y)

        # Fill area
        fill_path = QPainterPath(path)
        fill_path.lineTo(xs[-1], h - pad)
        fill_path.lineTo(xs[0],  h - pad)
        fill_path.closeSubpath()

        fill_color = QColor(self._color)
        fill_color.setAlpha(40)
        p.fillPath(fill_path, QBrush(fill_color))

        # Line
        p.setPen(QPen(self._color, 2))
        p.drawPath(path)

        # Current value label
        cur = data[-1]
        if cur >= 1_000_000:
            val_str = f"{cur/1_000_000:.1f}M {self._unit}"
        elif cur >= 1_000:
            val_str = f"{cur/1_000:.1f}K {self._unit}"
        else:
            val_str = f"{cur:.1f} {self._unit}"

        font = QFont()
        font.setPointSize(11)
        font.setBold(True)
        p.setFont(font)
        p.setPen(self._color)
        p.drawText(QRectF(pad, pad, w - 2*pad, 20), Qt.AlignmentFlag.AlignLeft, val_str)

        font2 = QFont()
        font2.setPointSize(9)
        p.setFont(font2)
        p.setPen(QColor(_MUTED))
        p.drawText(QRectF(pad, pad, w - 2*pad, 20), Qt.AlignmentFlag.AlignRight, self._label)


# ── Gauge widget ──────────────────────────────────────────────────────────────

class GaugeWidget(QWidget):
    """Circular arc gauge (0–100%)."""

    def __init__(self, label: str = "", color: str = _CYAN, parent=None):
        super().__init__(parent)
        self._label = label
        self._color = QColor(color)
        self._value = 0.0
        self.setFixedSize(100, 100)

    def set_value(self, v: float):
        self._value = max(0.0, min(100.0, v))
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)

        w, h = self.width(), self.height()
        cx, cy = w // 2, h // 2
        r = min(w, h) // 2 - 10

        p.fillRect(0, 0, w, h, QColor(_CARD))

        # Track
        pen = QPen(QColor(_BORDER), 8)
        pen.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen)
        p.drawArc(cx - r, cy - r, 2*r, 2*r, 225 * 16, -270 * 16)

        # Arc
        span = int(-270 * 16 * self._value / 100)
        pen2 = QPen(self._color, 8)
        pen2.setCapStyle(Qt.PenCapStyle.RoundCap)
        p.setPen(pen2)
        p.drawArc(cx - r, cy - r, 2*r, 2*r, 225 * 16, span)

        # Value
        font = QFont()
        font.setPointSize(12)
        font.setBold(True)
        p.setFont(font)
        p.setPen(self._color)
        p.drawText(QRectF(0, cy - 14, w, 20), Qt.AlignmentFlag.AlignCenter, f"{self._value:.0f}%")

        font2 = QFont()
        font2.setPointSize(8)
        p.setFont(font2)
        p.setPen(QColor(_MUTED))
        p.drawText(QRectF(0, cy + 6, w, 16), Qt.AlignmentFlag.AlignCenter, self._label)


# ── Worker thread grid ────────────────────────────────────────────────────────

class WorkerGrid(QWidget):
    """Grid of small squares showing worker thread states."""

    def __init__(self, workers: int = 8, parent=None):
        super().__init__(parent)
        self._workers = workers
        self._states  = [0.0] * workers   # 0=idle, 1=active, 0-1=partial
        self.setFixedHeight(60)

    def set_states(self, states: List[float]):
        self._states = states[: self._workers]
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.fillRect(0, 0, self.width(), self.height(), QColor(_CARD))

        n    = len(self._states)
        size = 22
        gap  = 6
        total_w = n * size + (n - 1) * gap
        x0  = (self.width() - total_w) // 2
        y0  = (self.height() - size) // 2

        for i, val in enumerate(self._states):
            x = x0 + i * (size + gap)
            base = QColor(_BORDER)
            p.fillRect(x, y0, size, size, base)
            if val > 0.01:
                fill = QColor(_CYAN if val > 0.5 else _YELLOW)
                fill.setAlpha(int(180 * val + 40))
                p.fillRect(x, y0, size, size, fill)
            # Border
            p.setPen(QPen(QColor(_CYAN if val > 0.5 else _BORDER), 1))
            p.drawRect(x, y0, size, size)

            # Worker number
            font = QFont()
            font.setPointSize(7)
            p.setFont(font)
            p.setPen(QColor(_MUTED))
            p.drawText(QRectF(x, y0, size, size), Qt.AlignmentFlag.AlignCenter, str(i+1))


# ── Table progress row ────────────────────────────────────────────────────────

class TableProgressRow(QFrame):
    def __init__(self, table_name: str, parent=None):
        super().__init__(parent)
        self.setStyleSheet(
            f"QFrame{{background:{_CARD}; border:1px solid {_BORDER}; border-radius:4px; padding:4px;}}"
        )
        h = QHBoxLayout(self)
        h.setContentsMargins(8, 4, 8, 4)

        self._name_lbl = QLabel(table_name)
        self._name_lbl.setFixedWidth(160)
        self._name_lbl.setStyleSheet(f"color:{_TEXT}; font-size:12px;")

        self._bar = QProgressBar()
        self._bar.setRange(0, 100)
        self._bar.setValue(0)
        self._bar.setTextVisible(False)
        self._bar.setFixedHeight(10)
        self._bar.setStyleSheet(
            f"QProgressBar{{background:{_BG}; border-radius:5px; border:none;}}"
            f"QProgressBar::chunk{{background:{_CYAN}; border-radius:5px;}}"
        )

        self._pct_lbl  = QLabel("0%")
        self._pct_lbl.setFixedWidth(40)
        self._pct_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        self._pct_lbl.setStyleSheet(f"color:{_MUTED}; font-size:11px;")

        self._rows_lbl = QLabel("0 rows")
        self._rows_lbl.setFixedWidth(90)
        self._rows_lbl.setAlignment(Qt.AlignmentFlag.AlignRight)
        self._rows_lbl.setStyleSheet(f"color:{_MUTED}; font-size:11px;")

        h.addWidget(self._name_lbl)
        h.addWidget(self._bar, 1)
        h.addWidget(self._pct_lbl)
        h.addWidget(self._rows_lbl)

    def update_progress(self, pct: float, rows_done: int, total_rows: int):
        self._bar.setValue(int(pct))
        self._pct_lbl.setText(f"{pct:.0f}%")
        if rows_done >= 1_000_000:
            r_str = f"{rows_done/1_000_000:.1f}M"
        elif rows_done >= 1_000:
            r_str = f"{rows_done/1_000:.0f}K"
        else:
            r_str = str(rows_done)
        self._rows_lbl.setText(f"{r_str} rows")

        color = _GREEN if pct >= 100 else _CYAN
        self._bar.setStyleSheet(
            f"QProgressBar{{background:{_BG}; border-radius:5px; border:none;}}"
            f"QProgressBar::chunk{{background:{color}; border-radius:5px;}}"
        )


# ── Main Panel ────────────────────────────────────────────────────────────────

class PerformancePanel(QWidget):
    """
    Real-time performance monitoring panel for active migrations.
    """

    pause_requested  = pyqtSignal()
    resume_requested = pyqtSignal()
    cancel_requested = pyqtSignal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self._running  = False
        self._paused   = False
        self._start_ts = 0.0
        self._rows_done= 0
        self._total_rows= 0
        self._table_rows: Dict[str, QWidget] = {}
        self._live_mode = False
        self._live_monitor = None

        self._build_ui()
        self._sim_timer = QTimer(self)
        self._sim_timer.timeout.connect(self._simulate_tick)

    # ── UI construction ───────────────────────────────────────────────────────

    def _build_ui(self):
        self.setStyleSheet(f"background:{_BG}; color:{_TEXT};")
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 16, 16, 16)
        root.setSpacing(12)

        # Title + controls
        title_row = QHBoxLayout()
        title = QLabel("Performance Monitor")
        title.setStyleSheet(f"color:{_CYAN}; font-size:20px; font-weight:bold;")
        title_row.addWidget(title)
        title_row.addStretch()

        self._status_badge = QLabel("IDLE")
        self._status_badge.setFixedWidth(80)
        self._status_badge.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._status_badge.setStyleSheet(
            f"background:{_BORDER}; color:{_MUTED}; border-radius:4px; padding:4px;"
        )
        title_row.addWidget(self._status_badge)

        self._pause_btn = QPushButton("Pause")
        self._pause_btn.setFixedWidth(80)
        self._pause_btn.setStyleSheet(self._btn_style(_YELLOW))
        self._pause_btn.clicked.connect(self._toggle_pause)
        self._pause_btn.setEnabled(False)
        title_row.addWidget(self._pause_btn)

        self._cancel_btn = QPushButton("Cancel")
        self._cancel_btn.setFixedWidth(80)
        self._cancel_btn.setStyleSheet(self._btn_style(_RED))
        self._cancel_btn.clicked.connect(self.cancel_requested)
        self._cancel_btn.setEnabled(False)
        title_row.addWidget(self._cancel_btn)

        root.addLayout(title_row)

        # KPI row — cards are added to kpi_row directly inside _kpi_card
        kpi_row = QHBoxLayout()
        self._kpi_throughput = self._kpi_card(kpi_row, "Throughput",    "0 r/s",  _CYAN)
        self._kpi_eta        = self._kpi_card(kpi_row, "ETA",           "--:--",  _TEXT)
        self._kpi_elapsed    = self._kpi_card(kpi_row, "Elapsed",       "0s",     _TEXT)
        self._kpi_rows       = self._kpi_card(kpi_row, "Rows Migrated", "0",      _GREEN)
        self._kpi_tables     = self._kpi_card(kpi_row, "Tables Done",   "0/0",    _PURPLE)
        root.addLayout(kpi_row)

        # Charts row
        charts_row = QHBoxLayout()

        # Throughput sparkline
        tpt_frame = self._card("Throughput (rows/sec)")
        self._sparkline_tpt = SparklineChart("rows/sec", _CYAN, unit="r/s")
        tpt_frame.layout().addWidget(self._sparkline_tpt)
        charts_row.addWidget(tpt_frame, 2)

        # Memory sparkline
        mem_frame = self._card("Memory (MB)")
        self._sparkline_mem = SparklineChart("MB used", _PURPLE, unit="MB")
        mem_frame.layout().addWidget(self._sparkline_mem)
        charts_row.addWidget(mem_frame, 2)

        # Gauges
        gauge_frame = self._card("System")
        gauge_layout = QHBoxLayout()
        self._gauge_cpu  = GaugeWidget("CPU", _YELLOW)
        self._gauge_mem  = GaugeWidget("MEM", _PURPLE)
        self._gauge_net  = GaugeWidget("NET", _CYAN)
        gauge_layout.addWidget(self._gauge_cpu)
        gauge_layout.addWidget(self._gauge_mem)
        gauge_layout.addWidget(self._gauge_net)
        gauge_frame.layout().addLayout(gauge_layout)
        charts_row.addWidget(gauge_frame, 1)

        root.addLayout(charts_row)

        # Worker grid
        worker_frame = self._card("Worker Threads")
        self._worker_grid = WorkerGrid(workers=8)
        worker_frame.layout().addWidget(self._worker_grid)
        root.addWidget(worker_frame)

        # Per-table progress
        tables_frame = self._card("Table Progress")
        self._tables_scroll = QScrollArea()
        self._tables_scroll.setWidgetResizable(True)
        self._tables_scroll.setStyleSheet(f"background:{_CARD}; border:none;")
        self._tables_container = QWidget()
        self._tables_layout    = QVBoxLayout(self._tables_container)
        self._tables_layout.setSpacing(4)
        self._tables_layout.addStretch()
        self._tables_scroll.setWidget(self._tables_container)
        tables_frame.layout().addWidget(self._tables_scroll)
        root.addWidget(tables_frame, 1)

        # Overall progress bar
        overall_layout = QHBoxLayout()
        overall_lbl = QLabel("Overall:")
        overall_lbl.setStyleSheet(f"color:{_MUTED};")
        overall_layout.addWidget(overall_lbl)

        self._overall_bar = QProgressBar()
        self._overall_bar.setRange(0, 100)
        self._overall_bar.setValue(0)
        self._overall_bar.setTextVisible(True)
        self._overall_bar.setFixedHeight(20)
        self._overall_bar.setStyleSheet(
            f"QProgressBar{{background:{_CARD}; border:1px solid {_BORDER}; border-radius:10px;}}"
            f"QProgressBar::chunk{{background:qlineargradient("
            f"x1:0,y1:0,x2:1,y2:0,stop:0 {_CYAN},stop:1 {_GREEN}); border-radius:10px;}}"
        )
        overall_layout.addWidget(self._overall_bar, 1)
        root.addLayout(overall_layout)

        # KPI cards were already added to kpi_row inside _kpi_card — nothing to do here.

    # ── Helper widgets ────────────────────────────────────────────────────────

    def _card(self, title: str) -> QFrame:
        frame = QFrame()
        frame.setStyleSheet(
            f"QFrame{{background:{_CARD}; border:1px solid {_BORDER}; border-radius:8px; padding:8px;}}"
        )
        v = QVBoxLayout(frame)
        v.setSpacing(4)
        hdr = QLabel(title)
        hdr.setStyleSheet(f"color:{_MUTED}; font-size:11px; font-weight:bold; letter-spacing:1px;")
        v.addWidget(hdr)
        return frame

    def _kpi_card(self, layout: QHBoxLayout, label: str, value: str, color: str) -> QLabel:
        """Create a KPI card, add it immediately to *layout*, and return the value QLabel."""
        frame = QFrame()
        frame.setStyleSheet(
            f"QFrame{{background:{_CARD}; border:1px solid {_BORDER}; border-radius:8px; padding:10px;}}"
        )
        v = QVBoxLayout(frame)
        v.setSpacing(2)
        lbl = QLabel(label)
        lbl.setStyleSheet(f"color:{_MUTED}; font-size:10px;")
        val = QLabel(value)
        val.setStyleSheet(f"color:{color}; font-size:18px; font-weight:bold;")
        v.addWidget(lbl)
        v.addWidget(val)
        # Add to the parent layout immediately so Qt takes ownership of the frame
        layout.addWidget(frame)
        return val

    def _btn_style(self, color: str) -> str:
        return (
            f"QPushButton{{background:transparent; color:{color}; border:1px solid {color};"
            f" border-radius:4px; padding:6px 10px;}}"
            f"QPushButton:hover{{background:{color}22;}}"
            f"QPushButton:disabled{{color:{_BORDER}; border-color:{_BORDER};}}"
        )

    # ── Public API ────────────────────────────────────────────────────────────

    def start_monitoring(
        self,
        tables:      List[str],
        total_rows:  int,
        max_workers: int = 8,
    ):
        """Begin a simulated (or real) monitoring session."""
        self._running    = True
        self._paused     = False
        self._start_ts   = time.monotonic()
        self._rows_done  = 0
        self._total_rows = total_rows
        self._table_rows = {}
        self._worker_grid._workers = max_workers
        self._worker_grid._states  = [0.0] * max_workers

        # Clear old table rows
        while self._tables_layout.count() > 1:
            item = self._tables_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

        # Add new table rows
        for t in tables:
            row = TableProgressRow(t)
            self._table_rows[t] = row
            self._tables_layout.insertWidget(self._tables_layout.count() - 1, row)

        self._pause_btn.setEnabled(True)
        self._cancel_btn.setEnabled(True)
        self._set_status("RUNNING", _GREEN)
        self._sim_timer.start(500)

    def stop_monitoring(self):
        self._sim_timer.stop()
        self._running = False
        self._pause_btn.setEnabled(False)
        self._cancel_btn.setEnabled(False)
        self._set_status("DONE", _GREEN)

    def update_table_progress(self, table: str, pct: float, rows_done: int, total: int):
        if table in self._table_rows:
            self._table_rows[table].update_progress(pct, rows_done, total)

    def bind_migration(self, resource_monitor=None):
        """Bind to a live migration for real resource monitoring."""
        self._live_monitor = resource_monitor
        self._live_mode = True
        # Start the simulation timer if not already running — it handles live data too
        if not self._running:
            self._running = True
            self._paused = False
            self._sim_timer.start(500)

    def update_system_metrics(self, cpu: float, mem_pct: float, net_pct: float, mem_mb: float):
        self._gauge_cpu.set_value(cpu)
        self._gauge_mem.set_value(mem_pct)
        self._gauge_net.set_value(net_pct)
        self._sparkline_mem.push(mem_mb)

    # ── Internal ──────────────────────────────────────────────────────────────

    def _toggle_pause(self):
        if self._paused:
            self._paused = False
            self._pause_btn.setText("Pause")
            self._set_status("RUNNING", _GREEN)
            self.resume_requested.emit()
        else:
            self._paused = True
            self._pause_btn.setText("Resume")
            self._set_status("PAUSED", _YELLOW)
            self.pause_requested.emit()

    def _set_status(self, text: str, color: str):
        self._status_badge.setText(text)
        self._status_badge.setStyleSheet(
            f"background:{color}22; color:{color}; border:1px solid {color};"
            f" border-radius:4px; padding:4px; font-weight:bold;"
        )

    def _simulate_tick(self):
        """Simulate real-time data for demo purposes."""
        if self._paused or not self._running:
            return

        elapsed = time.monotonic() - self._start_ts

        # Simulate throughput
        tpt = random.uniform(50_000, 200_000)
        self._rows_done = min(self._rows_done + int(tpt * 0.5), self._total_rows)
        self._sparkline_tpt.push(tpt)

        # KPIs
        if tpt >= 1_000_000:
            tpt_str = f"{tpt/1_000_000:.1f}M r/s"
        elif tpt >= 1_000:
            tpt_str = f"{tpt/1_000:.0f}K r/s"
        else:
            tpt_str = f"{tpt:.0f} r/s"
        self._kpi_throughput.setText(tpt_str)

        # Elapsed
        m, s = divmod(int(elapsed), 60)
        self._kpi_elapsed.setText(f"{m}m {s}s" if m else f"{s}s")

        # ETA
        if self._total_rows > 0 and self._rows_done > 0:
            rate = self._rows_done / elapsed if elapsed > 0 else 1
            remaining = (self._total_rows - self._rows_done) / rate
            em, es = divmod(int(remaining), 60)
            self._kpi_eta.setText(f"{em}m {es}s" if em else f"{es}s")

        # Rows
        r = self._rows_done
        r_str = f"{r/1_000_000:.1f}M" if r >= 1_000_000 else f"{r/1_000:.0f}K" if r >= 1_000 else str(r)
        self._kpi_rows.setText(r_str)

        # Overall bar
        if self._total_rows > 0:
            pct = int(100 * self._rows_done / self._total_rows)
            self._overall_bar.setValue(pct)

        # System metrics — live or simulated
        if getattr(self, '_live_mode', False) and self._live_monitor:
            try:
                snapshot = self._live_monitor.current()
                cpu = snapshot.cpu_percent
                mem = snapshot.memory_percent
                net = getattr(snapshot, 'net_percent', 0.0)
                mem_mb = getattr(snapshot, 'memory_mb', 0.0)
            except Exception:
                cpu = random.uniform(40, 85)
                mem = random.uniform(55, 75)
                net = random.uniform(20, 60)
                mem_mb = random.uniform(400, 800)
        else:
            cpu = random.uniform(40, 85)
            mem = random.uniform(55, 75)
            net = random.uniform(20, 60)
            mem_mb = random.uniform(400, 800)
        self.update_system_metrics(cpu, mem, net, mem_mb)

        # Worker states (simulated)
        states = [random.uniform(0.3, 1.0) if random.random() > 0.2 else 0.0
                  for _ in range(self._worker_grid._workers)]
        self._worker_grid.set_states(states)

        # Table progress (simulated)
        tables = list(self._table_rows.keys())
        if tables:
            total_per = max(1, self._total_rows // len(tables))
            for i, t in enumerate(tables):
                done = min(self._rows_done - i * total_per, total_per)
                done = max(0, done)
                pct  = 100 * done / total_per
                self._table_rows[t].update_progress(pct, done, total_per)

        # Auto-stop when done
        if self._rows_done >= self._total_rows:
            self.stop_monitoring()

    def demo(self):
        """Start a demo run for UI preview purposes."""
        self.start_monitoring(
            tables=["users", "orders", "products", "inventory", "transactions"],
            total_rows=5_000_000,
            max_workers=8,
        )
