"""
VerificationPanel — standalone Merkle verification viewer.

Lets the user load a previous migration's 05_validation/ folder
and review the cryptographic partition-level comparison report
without re-running the migration.

Layout:
  ┌─────────────────────────────────────────────────────────────┐
  │  ✦ MERKLE VERIFICATION          [Open 05_validation/ folder]│
  ├─────────────────────────────────────────────────────────────┤
  │  [result banner: ✓ All match / ✕ Divergence detected]       │
  ├────────────┬────────────────────────────────────────────────┤
  │  Table     │  Partitions   Matched  Mismatched  Status       │
  │  ...       │  ...                                           │
  ├────────────┴────────────────────────────────────────────────┤
  │  Details panel (selected table → partition grid)            │
  └─────────────────────────────────────────────────────────────┘
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Optional

from PyQt6.QtCore import Qt, QThread, pyqtSignal
from PyQt6.QtWidgets import (
    QFileDialog, QFrame, QHBoxLayout, QLabel, QProgressBar,
    QPushButton, QScrollArea, QSizePolicy, QSplitter,
    QVBoxLayout, QWidget,
)


# ── Colour constants ───────────────────────────────────────────────────────────
_GREEN  = "#2dba6e"
_RED    = "#e05c6a"
_PURPLE = "#9d6fff"
_DIM    = "#3a4560"
_BG     = "#07090f"
_CARD   = "#0a0d16"
_BORDER = "#1a2535"


# ── CSS helpers ────────────────────────────────────────────────────────────────
_PANEL_CSS = f"background:{_BG}; color:#dce6f8; font-family:'Segoe UI',sans-serif;"

_BTN_CSS = (
    "QPushButton { background:#1a1035; border:1px solid #3a2a70; "
    "color:#9d6fff; font-size:11px; font-weight:700; "
    "border-radius:5px; padding:5px 14px; }"
    "QPushButton:hover { background:#251a4a; color:#c4b5fd; border-color:#7c3aed; }"
    "QPushButton:disabled { color:#2a2045; border-color:#1a1030; background:#0d0820; }"
)

_TABLE_HDR_CSS = (
    f"background:{_CARD}; border-bottom:1px solid {_BORDER};"
)

_ROW_EVEN_CSS = f"background:#06080f;"
_ROW_ODD_CSS  = f"background:{_BG};"


# ── Worker thread: loads roots JSON from disk ──────────────────────────────────
class _LoadWorker(QThread):
    loaded  = pyqtSignal(dict)   # emits the compare_report dict on success
    failed  = pyqtSignal(str)    # emits error message on failure

    def __init__(self, folder: Path, parent=None):
        super().__init__(parent)
        self._folder = folder

    def run(self):
        try:
            report_path = self._folder / "compare_report.json"
            if not report_path.exists():
                self.failed.emit(
                    f"compare_report.json not found in:\n{self._folder}\n\n"
                    "Run a migration with Merkle enabled first."
                )
                return
            with open(report_path, encoding="utf-8") as f:
                data = json.load(f)
            self.loaded.emit(data)
        except Exception as exc:
            self.failed.emit(str(exc))


# ── Partition mini-grid ────────────────────────────────────────────────────────
class _PartitionGrid(QWidget):
    """
    Compact dot grid showing per-partition match status.
    Green dot = match, red dot = mismatch, grey dot = not compared.
    """

    _DOT_SIZE  = 8
    _DOT_GAP   = 2
    _COLS      = 32

    def __init__(self, partitions: list[dict], parent=None):
        super().__init__(parent)
        self._partitions = partitions
        self._build()

    def _build(self):
        lay = QVBoxLayout(self)
        lay.setContentsMargins(0, 4, 0, 4)
        lay.setSpacing(2)

        row_lay: Optional[QHBoxLayout] = None
        for i, p in enumerate(self._partitions):
            if i % self._COLS == 0:
                row_w = QWidget()
                row_lay = QHBoxLayout(row_w)
                row_lay.setContentsMargins(0, 0, 0, 0)
                row_lay.setSpacing(self._DOT_GAP)
                lay.addWidget(row_w)

            dot = QLabel("●")
            dot.setFixedSize(self._DOT_SIZE + 4, self._DOT_SIZE + 4)
            matched = p.get("match", False)
            color   = _GREEN if matched else _RED
            dot.setStyleSheet(f"color:{color}; font-size:{self._DOT_SIZE}px;")
            dot.setToolTip(
                f"Partition {p.get('chunk_index', i)}: "
                f"{'MATCH' if matched else 'MISMATCH'}  "
                f"rows={p.get('row_count', '?')}"
            )
            if row_lay is not None:
                row_lay.addWidget(dot)

        if row_lay is not None:
            row_lay.addStretch()


# ── Table detail card ──────────────────────────────────────────────────────────
class _TableDetail(QWidget):
    """
    Shows per-table partition breakdown.
    Rendered when the user clicks a table row.
    """

    def __init__(self, table_data: dict, parent=None):
        super().__init__(parent)
        self.setStyleSheet(f"background:{_CARD}; border-radius:8px;")
        lay = QVBoxLayout(self)
        lay.setContentsMargins(14, 12, 14, 12)
        lay.setSpacing(8)

        name     = table_data.get("table_name", "?")
        total    = table_data.get("partition_count", 0)
        matched  = table_data.get("matched_partitions", 0)
        missed   = total - matched
        row_cnt  = table_data.get("total_rows", 0)

        # Header
        hdr = QLabel(f"<b>{name}</b>")
        hdr.setStyleSheet("color:#c4b5fd; font-size:13px;")
        lay.addWidget(hdr)

        # Stats row
        stats_lay = QHBoxLayout()
        stats_lay.setSpacing(20)
        for label, value, color in [
            ("Total partitions", str(total),   "#dce6f8"),
            ("Matched",          str(matched),  _GREEN),
            ("Mismatched",       str(missed),   _RED if missed else _DIM),
            ("Rows verified",    f"{row_cnt:,}", "#dce6f8"),
        ]:
            col = QVBoxLayout()
            v_lbl = QLabel(value)
            v_lbl.setStyleSheet(f"color:{color}; font-size:16px; font-weight:700;")
            k_lbl = QLabel(label)
            k_lbl.setStyleSheet(f"color:{_DIM}; font-size:9px; font-weight:600; letter-spacing:0.08em;")
            col.addWidget(v_lbl)
            col.addWidget(k_lbl)
            stats_lay.addLayout(col)
        stats_lay.addStretch()
        lay.addLayout(stats_lay)

        # Partition grid
        partitions = table_data.get("partitions", [])
        if partitions:
            grid_cap = QLabel("PARTITION MAP  (green = match · red = mismatch)")
            grid_cap.setStyleSheet(
                f"color:{_DIM}; font-size:9px; font-weight:600; "
                "letter-spacing:0.08em; margin-top:4px;"
            )
            lay.addWidget(grid_cap)
            grid = _PartitionGrid(partitions)
            lay.addWidget(grid)
        else:
            lay.addWidget(QLabel("No per-partition data available."))


# ── Main panel ─────────────────────────────────────────────────────────────────
class VerificationPanel(QWidget):
    """
    Standalone panel: load 05_validation/compare_report.json and display
    the Merkle comparison results without re-running a migration.
    """

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setStyleSheet(_PANEL_CSS)
        self._report: Optional[dict] = None
        self._worker: Optional[_LoadWorker] = None
        self._build_ui()

    # ── Build ──────────────────────────────────────────────────────────────────

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        # ── Top bar ───────────────────────────────────────────────────────────
        top_bar = QFrame()
        top_bar.setFixedHeight(48)
        top_bar.setStyleSheet(
            f"QFrame {{ background:{_CARD}; "
            f"border-bottom:1px solid {_BORDER}; }}"
        )
        tb_lay = QHBoxLayout(top_bar)
        tb_lay.setContentsMargins(16, 0, 16, 0)

        title_lbl = QLabel("✦  MERKLE VERIFICATION")
        title_lbl.setStyleSheet(
            f"color:{_PURPLE}; font-size:12px; font-weight:700; letter-spacing:0.10em;"
        )
        tb_lay.addWidget(title_lbl)

        tb_lay.addStretch()

        self._open_btn = QPushButton("Open 05_validation/ folder…")
        self._open_btn.setStyleSheet(_BTN_CSS)
        self._open_btn.setToolTip(
            "Select the 05_validation/ directory from a completed migration "
            "to load and inspect its compare_report.json"
        )
        self._open_btn.clicked.connect(self._choose_folder)
        tb_lay.addWidget(self._open_btn)

        outer.addWidget(top_bar)

        # ── Status area (banner + loading indicator) ───────────────────────
        self._status_area = QWidget()
        self._status_area.setFixedHeight(44)
        self._status_area.hide()
        sa_lay = QHBoxLayout(self._status_area)
        sa_lay.setContentsMargins(16, 0, 16, 0)

        self._status_icon = QLabel("")
        self._status_icon.setStyleSheet("font-size:16px; font-weight:700;")
        sa_lay.addWidget(self._status_icon)

        self._status_lbl = QLabel("")
        self._status_lbl.setStyleSheet("font-size:11px; font-weight:600;")
        sa_lay.addWidget(self._status_lbl)
        sa_lay.addStretch()

        self._open_html_btn = QPushButton("Open HTML Report")
        self._open_html_btn.setStyleSheet(_BTN_CSS)
        self._open_html_btn.hide()
        self._open_html_btn.clicked.connect(self._open_html_report)
        sa_lay.addWidget(self._open_html_btn)

        outer.addWidget(self._status_area)

        # ── Main content (splitter: table list | detail) ───────────────────
        self._content = QWidget()
        self._content.hide()
        content_lay = QVBoxLayout(self._content)
        content_lay.setContentsMargins(0, 0, 0, 0)
        content_lay.setSpacing(0)

        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.setStyleSheet("QSplitter::handle { background:#1a2535; height:2px; }")

        # Table list (top pane)
        self._table_list_widget = QWidget()
        self._table_list_widget.setStyleSheet(f"background:{_BG};")
        tl_lay = QVBoxLayout(self._table_list_widget)
        tl_lay.setContentsMargins(0, 0, 0, 0)
        tl_lay.setSpacing(0)

        # Table header row
        hdr_frame = QFrame()
        hdr_frame.setFixedHeight(28)
        hdr_frame.setStyleSheet(_TABLE_HDR_CSS)
        hdr_lay = QHBoxLayout(hdr_frame)
        hdr_lay.setContentsMargins(16, 0, 16, 0)
        for col_text, col_width in [
            ("Table", 220), ("Partitions", 90), ("Matched", 80),
            ("Mismatched", 90), ("Rows", 100), ("Status", 100),
        ]:
            lbl = QLabel(col_text.upper())
            lbl.setFixedWidth(col_width)
            lbl.setStyleSheet(
                f"color:{_DIM}; font-size:9px; font-weight:700; letter-spacing:0.08em;"
            )
            hdr_lay.addWidget(lbl)
        hdr_lay.addStretch()
        tl_lay.addWidget(hdr_frame)

        # Scrollable table rows
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setStyleSheet(f"QScrollArea {{ border:none; background:{_BG}; }}")
        self._table_rows_widget = QWidget()
        self._table_rows_widget.setStyleSheet(f"background:{_BG};")
        self._table_rows_lay = QVBoxLayout(self._table_rows_widget)
        self._table_rows_lay.setContentsMargins(0, 0, 0, 0)
        self._table_rows_lay.setSpacing(0)
        self._table_rows_lay.addStretch()
        scroll.setWidget(self._table_rows_widget)
        tl_lay.addWidget(scroll)

        splitter.addWidget(self._table_list_widget)

        # Detail pane (bottom)
        self._detail_scroll = QScrollArea()
        self._detail_scroll.setWidgetResizable(True)
        self._detail_scroll.setStyleSheet(
            f"QScrollArea {{ border-top:1px solid {_BORDER}; background:{_BG}; }}"
        )
        self._detail_placeholder = QLabel(
            "Click a table row above to see partition-level detail."
        )
        self._detail_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self._detail_placeholder.setStyleSheet(
            f"color:{_DIM}; font-size:12px; font-style:italic;"
        )
        self._detail_scroll.setWidget(self._detail_placeholder)
        splitter.addWidget(self._detail_scroll)

        splitter.setSizes([300, 200])
        content_lay.addWidget(splitter)
        outer.addWidget(self._content, 1)

        # ── Empty state ────────────────────────────────────────────────────
        self._empty_state = QWidget()
        empty_lay = QVBoxLayout(self._empty_state)
        empty_lay.setAlignment(Qt.AlignmentFlag.AlignCenter)

        em_icon = QLabel("✦")
        em_icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        em_icon.setStyleSheet(f"color:#2a1a50; font-size:48px;")
        empty_lay.addWidget(em_icon)

        em_title = QLabel("Merkle Verification")
        em_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        em_title.setStyleSheet(f"color:{_PURPLE}; font-size:18px; font-weight:700;")
        empty_lay.addWidget(em_title)

        em_desc = QLabel(
            "Load a completed migration's 05_validation/ folder to verify\n"
            "cryptographic partition-level data integrity."
        )
        em_desc.setAlignment(Qt.AlignmentFlag.AlignCenter)
        em_desc.setStyleSheet(f"color:{_DIM}; font-size:12px; line-height:1.6;")
        empty_lay.addWidget(em_desc)

        em_btn = QPushButton("Open 05_validation/ folder…")
        em_btn.setStyleSheet(_BTN_CSS)
        em_btn.clicked.connect(self._choose_folder)
        em_btn.setFixedWidth(220)
        empty_lay.addSpacing(12)
        empty_lay.addWidget(em_btn, alignment=Qt.AlignmentFlag.AlignCenter)

        outer.addWidget(self._empty_state, 1)

    # ── Folder selection ───────────────────────────────────────────────────────

    def _choose_folder(self):
        folder = QFileDialog.getExistingDirectory(
            self,
            "Select 05_validation/ directory",
            "",
            QFileDialog.Option.ShowDirsOnly,
        )
        if not folder:
            return
        self._load_folder(Path(folder))

    def _load_folder(self, folder: Path):
        self._open_btn.setEnabled(False)
        self._open_btn.setText("Loading…")
        self._status_area.hide()
        self._content.hide()
        self._empty_state.hide()

        self._worker = _LoadWorker(folder, parent=self)
        self._worker.loaded.connect(self._on_loaded)
        self._worker.failed.connect(self._on_failed)
        self._worker.start()
        self._current_folder = folder

    # ── Data handlers ──────────────────────────────────────────────────────────

    def _on_loaded(self, data: dict):
        self._open_btn.setEnabled(True)
        self._open_btn.setText("Open 05_validation/ folder…")
        self._report = data
        self._populate(data)

    def _on_failed(self, error: str):
        self._open_btn.setEnabled(True)
        self._open_btn.setText("Open 05_validation/ folder…")
        self._status_area.show()
        self._status_icon.setText("✕")
        self._status_icon.setStyleSheet(f"font-size:16px; font-weight:700; color:{_RED};")
        self._status_lbl.setText(error)
        self._status_lbl.setStyleSheet(f"font-size:11px; color:{_RED};")
        self._empty_state.show()

    def _populate(self, data: dict):
        all_match = data.get("all_match", False)
        tables    = data.get("tables", [])
        elapsed   = data.get("elapsed_sec", 0.0)
        total_rows = sum(t.get("total_rows", 0) for t in tables)

        # Status banner
        self._status_area.show()
        if all_match:
            self._status_icon.setText("✓")
            self._status_icon.setStyleSheet(
                f"font-size:16px; font-weight:700; color:{_GREEN}; margin-right:6px;"
            )
            self._status_lbl.setText(
                f"All partitions verified — cryptographic match confirmed  "
                f"({len(tables)} tables · {total_rows:,} rows · {elapsed:.1f}s)"
            )
            self._status_lbl.setStyleSheet(f"font-size:11px; color:{_GREEN}; font-weight:600;")
            self._status_area.setStyleSheet(
                f"background:#061a0e; border-bottom:1px solid #1a4028;"
            )
        else:
            self._status_icon.setText("✕")
            self._status_icon.setStyleSheet(
                f"font-size:16px; font-weight:700; color:{_RED}; margin-right:6px;"
            )
            self._status_lbl.setText(
                f"Divergence detected — check mismatched partitions below  "
                f"({len(tables)} tables · {total_rows:,} rows · {elapsed:.1f}s)"
            )
            self._status_lbl.setStyleSheet(f"font-size:11px; color:{_RED}; font-weight:600;")
            self._status_area.setStyleSheet(
                f"background:#1a060a; border-bottom:1px solid #4a1020;"
            )

        # HTML report button
        html_path = getattr(self, "_current_folder", None)
        if html_path and (html_path / "compare_report.html").exists():
            self._open_html_btn.show()

        # Clear table rows
        while self._table_rows_lay.count():
            child = self._table_rows_lay.takeAt(0)
            if child.widget():
                child.widget().deleteLater()

        # Build table rows
        for i, tbl in enumerate(tables):
            self._add_table_row(tbl, i, tables)

        self._table_rows_lay.addStretch()
        self._content.show()
        self._empty_state.hide()

    def _add_table_row(self, tbl: dict, idx: int, all_tables: list):
        name      = tbl.get("table_name", "?")
        total_p   = tbl.get("partition_count", 0)
        matched   = tbl.get("matched_partitions", 0)
        mismatched = total_p - matched
        rows      = tbl.get("total_rows", 0)
        ok        = mismatched == 0

        frame = QFrame()
        frame.setFixedHeight(32)
        frame.setStyleSheet(
            f"QFrame {{ background:{'#06080f' if idx % 2 == 0 else _BG}; "
            f"border-bottom:1px solid #0d1018; cursor:pointer; }}"
            "QFrame:hover { background:#0d1625; }"
        )
        lay = QHBoxLayout(frame)
        lay.setContentsMargins(16, 0, 16, 0)
        lay.setSpacing(0)

        for text, width, color in [
            (name,           220, "#c4b5fd" if not ok else "#dce6f8"),
            (str(total_p),    90, _DIM),
            (str(matched),    80, _GREEN),
            (str(mismatched), 90, _RED if mismatched else _DIM),
            (f"{rows:,}",    100, _DIM),
            ("✓ MATCH" if ok else "✕ MISMATCH", 100, _GREEN if ok else _RED),
        ]:
            lbl = QLabel(text)
            lbl.setFixedWidth(width)
            lbl.setStyleSheet(f"color:{color}; font-size:11px;")
            lay.addWidget(lbl)
        lay.addStretch()

        frame.mousePressEvent = lambda _e, t=tbl: self._show_detail(t)
        self._table_rows_lay.addWidget(frame)

    def _show_detail(self, tbl: dict):
        detail = _TableDetail(tbl)
        self._detail_scroll.setWidget(detail)

    def _open_html_report(self):
        folder = getattr(self, "_current_folder", None)
        if folder:
            import subprocess
            import sys
            html = folder / "compare_report.html"
            if html.exists():
                if sys.platform == "win32":
                    subprocess.Popen(["start", "", str(html)], shell=True)
                elif sys.platform == "darwin":
                    subprocess.Popen(["open", str(html)])
                else:
                    subprocess.Popen(["xdg-open", str(html)])
